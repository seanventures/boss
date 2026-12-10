"""A build parked on a person in one API process stops its stage clock in another (BOSSAPP-1642).

`stage_clock._PARKS` kept the MCP gateway's parks in the memory of the process whose gateway held
the call. With N API workers the session that meters the stage (its deadline, its idle killer)
may run in another process: it saw no park, and killed a build that was waiting on a person.

Parks are rows now (run_parks). Real separate processes (api_process_child):

  * a call parked in a sibling makes the run parked here, and its time moves the deadline out;
  * a park the sibling closed is counted once, merged with an overlapping park of this process;
  * a park left open by a sibling that died is no park (its call died with it);
  * `forget` takes the run's parks away for every process.

Real Postgres; no model, no network beyond loopback.
"""
from __future__ import annotations

import time
import uuid

import pytest

from apps.api.tests.test_background_jobs_run_once_across_api_processes import (
    api_workers,
    kill,
)
from boss_engine.services import stage_clock


def park_in_sibling(engine, run_id: str, folder: str) -> bool:
    """Runs IN THE SIBLING (api_process_child "call"): hold a park of the run until
    <folder>/release exists."""
    from pathlib import Path

    with stage_clock.parked(run_id):
        while not (Path(folder) / "release").exists():
            time.sleep(0.05)
    return True


PARK = f"{__name__}:park_in_sibling"


def _wait(predicate, seconds: float = 60.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_a_siblings_park_stops_this_processes_clock(engine, tmp_path):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    since = time.time()
    deadline = since + 600
    with api_workers(1) as (sibling,):
        sibling[1].put(("call", PARK, run, str(tmp_path)))
        _wait(lambda: stage_clock.is_parked(run))
        time.sleep(1.0)
        with stage_clock.parked(run):                     # a parallel ask here: one pause
            time.sleep(0.5)
        assert stage_clock.is_parked(run), "the sibling's call still waits"
        (tmp_path / "release").write_text("go")
        assert sibling[2].get(timeout=60) is True
    assert not stage_clock.is_parked(run)
    paused = stage_clock.paused_between(run, since)
    assert 1.0 <= paused < time.time() - since, "the overlapping parks counted once"
    assert stage_clock.extended(run, deadline, since=since) == pytest.approx(deadline + paused, abs=0.5)
    stage_clock.forget(run)
    assert stage_clock.paused_between(run, since) == 0.0, "forgotten for every process"


def test_a_park_left_open_by_a_dead_process_is_no_park(engine, tmp_path):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    with api_workers(1) as (sibling,):
        sibling[1].put(("call", PARK, run, str(tmp_path)))
        _wait(lambda: stage_clock.is_parked(run))
        kill(sibling)
    assert not stage_clock.is_parked(run), "its call died with its process"
    assert stage_clock.paused_between(run, time.time() - 3600) == 0.0
    stage_clock.forget(run)


def test_no_park_is_kept_in_memory():
    import inspect

    src = inspect.getsource(stage_clock)
    assert "_PARKS" not in src
    assert "run_parks" in inspect.getsource(stage_clock._open_park)
    assert "run_parks" in inspect.getsource(stage_clock._parks)


# ── review of #526 ──────────────────────────────────────────────────────────────────────────────

def test_a_failed_park_read_never_kills_a_session(engine, monkeypatch):
    """One database blip during the deadline check must not end a run parked on a person: an
    unreadable park is parked, and the session's deadline tick ends nothing."""
    import subprocess
    import sys

    from boss_engine.services import code_agent, mcp_gateway
    from boss_engine.services.llm_telemetry import set_llm_context

    run = f"crun_park{uuid.uuid4().hex[:8]}"

    def broken():
        raise OSError("database blip")

    monkeypatch.setattr(stage_clock, "_db", broken)
    assert stage_clock.is_parked(run) is True, "not known is parked"
    with pytest.raises(stage_clock.ParksUnknown):
        stage_clock.paused_between(run, time.time() - 60)

    monkeypatch.setenv(mcp_gateway.FLAG, "on")
    monkeypatch.setattr(code_agent, "_idle_timeout_seconds", lambda: 0.3)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2.0); print('ok')"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    set_llm_context(run_id=run)
    try:
        orig_wait = child.wait
        monkeypatch.setattr(child, "wait", lambda timeout=None: orig_wait(
            timeout=min(timeout or 0.2, 0.2)))
        # 0.3 s idle limit and a 1 s timeout: with parks unreadable neither ends it.
        out, _ = code_agent._drain(child, timeout=1.0)
        assert "ok" in out
    finally:
        set_llm_context(run_id=None)


def test_forget_keeps_another_grants_open_park(engine):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    with stage_clock.parked(run):
        pass                                              # a closed park
    gate = stage_clock.parked(run)
    gate.__enter__()                                      # another grant's call, still waiting
    try:
        stage_clock.forget(run)                           # one grant of the run revoked
        assert stage_clock.is_parked(run), "the waiting call's park survives"
    finally:
        gate.__exit__(None, None, None)
    stage_clock.forget(run)
    assert stage_clock.paused_between(run, time.time() - 3600) == 0.0


def test_revoking_a_grant_with_no_run_clears_its_own_parks(engine):
    from boss_engine.services import mcp_gateway

    gateway = mcp_gateway.McpGateway()
    try:
        token, _ = gateway.issue("p", {})
        key = gateway.grant_for(token).run_key            # no run bound: keyed by the grant
        with stage_clock.parked(key):
            pass
        assert stage_clock.paused_between(key, time.time() - 60) >= 0.0
        with engine.connect() as c:
            from sqlalchemy import text

            assert c.execute(text("SELECT count(*) FROM run_parks WHERE run_id = :r"),
                             {"r": key}).scalar() == 1
        gateway.revoke(token)
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM run_parks WHERE run_id = :r"),
                             {"r": key}).scalar() == 0
    finally:
        gateway.stop()


def test_a_park_the_database_could_not_take_is_recorded_when_it_can(engine, monkeypatch):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    real = stage_clock._open_park
    calls = {"n": 0}

    def flaky(run_id):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(run_id)

    monkeypatch.setattr(stage_clock, "_open_park", flaky)
    monkeypatch.setattr(stage_clock, "PARK_RETRY_SECONDS", 0.05)
    with stage_clock.parked(run):
        _wait(lambda: stage_clock.is_parked(run), 10)
    assert not stage_clock.is_parked(run)
    stage_clock.forget(run)


# ── #526 re-review ──────────────────────────────────────────────────────────────────────────────

def _broken_db():
    raise OSError("database blip")


def test_a_failing_read_at_session_start_never_caps_the_session(engine, monkeypatch):
    """The stage deadline is read once when a session starts; with the parks unreadable then, the
    unextended deadline would cut short a run owed park time. No cap: its own timeout bounds it."""
    from boss_engine.services import code_agent
    from boss_engine.services.llm_telemetry import set_llm_context

    run = f"crun_park{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(stage_clock, "_FAILING_SINCE", None)
    monkeypatch.setattr(stage_clock, "_db", _broken_db)
    set_llm_context(run_id=run, stage_deadline=time.time() + 1, stage_deadline_since=time.time() - 3600)
    try:
        assert code_agent._stage_deadline() is None
    finally:
        set_llm_context(run_id=None, stage_deadline=None, stage_deadline_since=None)


def test_reads_that_keep_failing_do_enforce_the_deadline_after_the_grace(engine, monkeypatch):
    import subprocess
    import sys

    from boss_engine.services import code_agent, mcp_gateway
    from boss_engine.services.llm_telemetry import set_llm_context

    run = f"crun_park{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(stage_clock, "_FAILING_SINCE", None)
    monkeypatch.setattr(stage_clock, "UNKNOWN_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(stage_clock, "_db", _broken_db)
    monkeypatch.setenv(mcp_gateway.FLAG, "on")
    monkeypatch.setattr(code_agent, "_idle_timeout_seconds", lambda: 100.0)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    set_llm_context(run_id=run)
    began = time.monotonic()
    try:
        orig_wait = child.wait
        monkeypatch.setattr(child, "wait", lambda timeout=None: orig_wait(
            timeout=min(timeout or 0.2, 0.2)))
        with pytest.raises(subprocess.TimeoutExpired):
            code_agent._drain(child, timeout=1.0)
        assert time.monotonic() - began < 10, "an unreadable database bounds the run again"
        assert child.poll() is not None
    finally:
        set_llm_context(run_id=None)
        if child.poll() is None:
            child.kill()


def test_a_late_retry_insert_is_closed(engine, monkeypatch):
    import threading as _th

    from sqlalchemy import text

    run = f"crun_park{uuid.uuid4().hex[:8]}"
    real = stage_clock._open_park
    calls = {"n": 0}
    exited = _th.Event()

    def late(run_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return None                      # the database refuses the park at first
        exited.wait(10)                      # the retry lands only after the call has ended
        return real(run_id)

    monkeypatch.setattr(stage_clock, "_open_park", late)
    monkeypatch.setattr(stage_clock, "PARK_RETRY_SECONDS", 0.05)
    with stage_clock.parked(run):
        time.sleep(0.2)                      # the retry thread is now inside its insert
    exited.set()

    def closed() -> bool:
        with engine.connect() as c:
            rows = c.execute(text("SELECT ended_at IS NOT NULL FROM run_parks WHERE run_id = :r"),
                             {"r": run}).scalars().all()
        return bool(rows) and all(rows)

    _wait(closed, 15)
    assert not stage_clock.is_parked(run), "a late insert never leaves an open park"
    stage_clock.forget(run)


# ── review round 3: a close that failed, a park past its bound ──────────────────────────────────

def test_a_failed_close_is_retried(engine, monkeypatch):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    real = stage_clock._close_park_once
    calls = {"n": 0}

    def blip(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("database blip as the person answers")
        return real(*args)

    monkeypatch.setattr(stage_clock, "_close_park_once", blip)
    monkeypatch.setattr(stage_clock, "CLOSE_RETRY_SECONDS", 0.05)
    with stage_clock.parked(run):
        time.sleep(0.2)
    _wait(lambda: not stage_clock.is_parked(run), 15)
    paused = stage_clock.paused_between(run, time.time() - 60)
    time.sleep(0.5)
    assert stage_clock.paused_between(run, time.time() - 60) == pytest.approx(paused, abs=0.05), \
        "the retried close kept the time the call really ended"
    stage_clock.forget(run)


def test_a_park_past_its_bound_stops_counting(engine, monkeypatch):
    from sqlalchemy import text

    from boss_engine.services.api_processes import current_id

    run = f"crun_park{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(stage_clock, "max_park_seconds", lambda: 3600.0)
    with engine.begin() as c:    # a close that never landed, ten hours ago, by this live process
        c.execute(text("INSERT INTO run_parks (run_id, owner_process, started_at) VALUES "
                       "(:r, :p, now() - interval '10 hours')"), {"r": run, "p": current_id()})
    assert not stage_clock.is_parked(run), "past its bound it is no park"
    paused = stage_clock.paused_between(run, time.time() - 24 * 3600)
    assert paused == pytest.approx(3600.0, abs=5), "it counts its bound, never more"
    with engine.begin() as c:
        c.execute(text("DELETE FROM run_parks WHERE run_id = :r"), {"r": run})
