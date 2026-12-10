"""What only one API process can hold is reached from every process (BOSSAPP-1642, 2026-12-10).

A build's runtime services are that build's child processes; a sample's stand-in gateway is a
socket one process binds. Both were found through a dict in the owner's memory, so with N API
workers another process answered "this build declares no runtime services" and "the stand-in is
not running", and a start on another process tried to bind the port a second time.

Who owns each is now a row (runtime_supervisors, standin_gateways), and what only the owner can
do is asked of it (owner_requests). Real separate processes (api_process_child):

  * the runtime tool called on this process answers from the sibling that runs the services;
  * a stand-in a sibling serves: its status here is the sibling's own, a start here finds it
    instead of binding again, a stop here stops it there;
  * once the owner died, nothing answers for it, and a start here serves the stand-in itself.

Real Postgres; loopback only.
"""
from __future__ import annotations

import socket
import time
import uuid
from types import SimpleNamespace

import pytest

from apps.api.tests.test_background_jobs_run_once_across_api_processes import (
    PROJECT,
    api_workers,
    ask,
    kill,
)
from boss_engine.services import owner_requests, runtime_services, standin_gateway


class _Services:
    """The services of a build, as the sibling holds them (a stub of RuntimeSupervisor.act)."""

    def act(self, action: str, name: str = "", lines: int = 80) -> dict:
        import os

        if action == "stop":
            return {"name": name, "running": False, "pid": os.getpid()}
        return {"services": [{"name": "api", "running": True}], "pid": os.getpid()}


def supervise_in_sibling(engine, run_id: str) -> bool:
    """Runs IN THE SIBLING: it now supervises the run's services."""
    with runtime_services._REG_LOCK:
        runtime_services._SUPERVISORS[run_id] = _Services()
    runtime_services._record(run_id, PROJECT)
    return True


def standin_in_sibling(engine, folder: str, port: int) -> dict:
    """Runs IN THE SIBLING: serve the sample's staging stand-in on `port`."""
    standin_gateway.this_host = lambda: "127.0.0.1"
    return standin_gateway.start(SimpleNamespace(artifact_root=folder), PROJECT, "staging", port=port)


SUPERVISE = f"{__name__}:supervise_in_sibling"
STANDIN = f"{__name__}:standin_in_sibling"


@pytest.fixture(autouse=True)
def _loopback(monkeypatch):
    monkeypatch.setattr(standin_gateway, "this_host", lambda: "127.0.0.1")
    monkeypatch.setattr(owner_requests, "POLL_SECONDS", 0.05)
    yield
    standin_gateway.stop_all()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_runtime_tool_here_answers_from_the_process_that_runs_the_services(engine):
    import os

    run_id = f"crun_rt{uuid.uuid4().hex[:8]}"
    assert runtime_services.for_run(run_id) is None
    with api_workers(1) as (sibling,):
        assert ask(sibling, "call", SUPERVISE, run_id) is True
        sup = runtime_services.for_run(run_id)
        assert isinstance(sup, runtime_services.OwnedElsewhere)
        status = sup.act("status")
        assert status["services"][0]["running"] and status["pid"] != os.getpid()
        assert sup.act("stop", "api")["running"] is False
        kill(sibling)
    assert runtime_services.for_run(run_id) is None, "its owner is gone: no services anywhere"


def test_a_stand_in_a_sibling_serves_is_seen_started_and_stopped_from_here(engine, tmp_path):
    settings = SimpleNamespace(artifact_root=str(tmp_path))
    port = _free_port()
    with api_workers(1) as (sibling,):
        served = ask(sibling, "call", STANDIN, str(tmp_path), port)
        assert served["running"] and served["port"] == port
        assert not standin_gateway.port_free(port, "127.0.0.1")
        here = standin_gateway.status(settings, PROJECT, "staging")
        assert here["running"] is True, "this process asks the one that serves it"
        again = standin_gateway.start(settings, PROJECT, "staging")
        assert again["port"] == port and (PROJECT, "staging") not in standin_gateway._RUNNING, \
            "found, never bound a second time"
        assert standin_gateway.stop(PROJECT, "staging") is True
        for _ in range(100):
            if standin_gateway.port_free(port, "127.0.0.1"):
                break
            time.sleep(0.05)
        assert standin_gateway.port_free(port, "127.0.0.1"), "stopped where it was served"
        assert standin_gateway.status(settings, PROJECT, "staging")["running"] is False


def test_a_stand_in_whose_owner_died_is_served_here_on_the_next_start(engine, tmp_path):
    settings = SimpleNamespace(artifact_root=str(tmp_path))
    port = _free_port()
    with api_workers(1) as (sibling,):
        ask(sibling, "call", STANDIN, str(tmp_path), port)
        kill(sibling)
    assert standin_gateway.status(settings, PROJECT, "staging")["running"] is False
    got = standin_gateway.start(settings, PROJECT, "staging")
    assert got["running"] and got["port"] == port
    assert (PROJECT, "staging") in standin_gateway._RUNNING


def test_an_owner_that_is_gone_answers_owner_gone_never_a_hang(engine, monkeypatch):
    from boss_engine.services import api_processes

    monkeypatch.setattr(api_processes, "settled", lambda: True)   # this process beat long enough
    with pytest.raises(owner_requests.OwnerGone):
        owner_requests.ask("nohost:999999:deadbeef", "standin.describe",
                           {"project_id": PROJECT, "environment": "staging"}, timeout=5)


def test_a_release_that_fails_is_retried_until_the_row_is_gone(engine, monkeypatch):
    """Review round 3: giving an owner row up is never fire-and-forget."""
    from sqlalchemy import text

    run_id = f"crun_rt{uuid.uuid4().hex[:8]}"
    runtime_services._record(run_id, PROJECT)
    monkeypatch.setattr(owner_requests, "RELEASE_RETRY_SECONDS", 0.05)
    real_db = owner_requests._db
    calls = {"n": 0}

    def blip():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("database blip")
        return real_db()

    monkeypatch.setattr(owner_requests, "_db", blip)
    runtime_services._forget(run_id)
    end = time.monotonic() + 10
    while True:
        with engine.connect() as c:
            left = c.execute(text("SELECT count(*) FROM runtime_supervisors WHERE run_id = :r"),
                             {"r": run_id}).scalar()
        if not left:
            break
        assert time.monotonic() < end, "the release was never retried"
        time.sleep(0.05)
    assert calls["n"] >= 2


# ── review round 4 ──────────────────────────────────────────────────────────────────────────────

def test_a_bind_lost_to_a_sibling_answers_it_and_a_silent_one_is_port_busy(engine, tmp_path,
                                                                            monkeypatch):
    settings = SimpleNamespace(artifact_root=str(tmp_path))
    port = _free_port()
    with api_workers(1) as (sibling,):
        ask(sibling, "call", STANDIN, str(tmp_path), port)
        real = standin_gateway._start

        def lose(*_a, **_k):     # the bind race: the sibling won the port a moment ago
            raise standin_gateway._BindLost(port)

        monkeypatch.setattr(standin_gateway, "_start", lose)
        got = standin_gateway.start(settings, PROJECT, "staging", port=port)
        assert got["port"] == port and got["running"], "the sibling's stand-in, asked outside _GUARD"
        monkeypatch.setattr(standin_gateway, "_ask", lambda *_a, **_k: None)
        with pytest.raises(standin_gateway.PortBusy):
            standin_gateway.start(settings, PROJECT, "staging", port=port)
        monkeypatch.setattr(standin_gateway, "_start", real)


def test_requests_nobody_answered_are_swept(engine, monkeypatch):
    from sqlalchemy import text

    from boss_engine.services import api_processes

    with engine.begin() as c:
        c.execute(text("INSERT INTO owner_requests (target_process, kind, created_at) VALUES "
                       "('gone:1:x', 'standin.describe', now() - interval '2 days')"))
    monkeypatch.setattr(owner_requests, "SWEEP_PROBABILITY", 1.0)
    monkeypatch.setattr(api_processes, "settled", lambda: True)
    with pytest.raises(owner_requests.OwnerGone):
        owner_requests.ask("nohost:999999:deadbeef", "standin.describe", {}, timeout=5)
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM owner_requests WHERE target_process = 'gone:1:x'"
                              )).scalar() == 0
