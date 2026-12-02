"""A STEP WAITS ON THE ENVIRONMENT, NEVER FAILS FOR IT, AND RESUMES THE MOMENT IT CLEARS
(BOSSAPP-1561).

"internet disconnection and model limit exceeding / login expiry etc.. ==> these are going to be
very typical, we should be able to fail fast and with proper reasoning whenever we encounter
these.. also have constant retrying when the customer updates it" — the operator, 2026-12-02.

Driven the way the API drives it: the advancer woken by Postgres NOTIFY, the blocker watcher
ticking. Nothing reaches a real network, model or disk: each probe is a switch the test flips.
"""
from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import text

from boss_engine.services import environment_blockers as eb
from boss_engine.services import model_failures, work_hold, workflow_advancer
from boss_engine.services import workflow_capability_runner as runner

from .test_a_workflow_advances_on_the_event import _noop, _status, _until
from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    Ctx,
    RecordingRegistry,
    _publish,
    _start,
    eng,
    project,
)


class Flaky:
    """`cost_check`'s tool: raises `errors` in turn, then succeeds."""

    def __init__(self, *errors):
        self.name, self.kind, self.description, self.parameters = "get_costs", "read", "x", {}
        self.errors = list(errors)
        self.calls = 0

    def handler(self, ctx, *, project_id, actor, args):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"spend_usd": 0}


class World:
    """The probes, as switches."""

    def __init__(self):
        self.up = {c: False for c in eb.CAUSES}

    def probes(self):
        return {c: (lambda e, c=c: self.up[c]) for c in eb.CAUSES}


@pytest.fixture()
def world(eng, monkeypatch):  # noqa: F811
    w = World()
    # The step's own classification confirms network/disk causes with these probes.
    monkeypatch.setattr(eb, "PROBES", w.probes())

    def clear():
        with eng.begin() as c:
            c.execute(text("DELETE FROM system_state WHERE key IN (:a, :b)"),
                      {"a": eb.KEY, "b": work_hold.KEY})
        work_hold.invalidate_cache()
    clear()
    stop = threading.Event()

    def watch():                       # the watcher, at its real cadence
        while not stop.is_set():
            eb._WAKE.wait(0.2)
            eb._WAKE.clear()
            try:
                eb.tick(eng)
            except Exception:  # noqa: BLE001
                pass
    t = threading.Thread(target=watch, daemon=True)
    t.start()
    yield w
    stop.set()
    t.join(2)
    clear()


@pytest.fixture()
def advancer(eng):  # noqa: F811
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng)).start()
    yield a
    a.stop()


def _step(eng, run_id):  # noqa: F811
    with eng.connect() as c:
        return c.execute(text("SELECT status, attempt, output, last_error FROM workflow_step_runs "
                              "WHERE workflow_run_id = :r"), {"r": run_id}).mappings().one()


def _run(eng, run_id):  # noqa: F811
    with eng.connect() as c:
        return c.execute(text("SELECT status, blocked_reason FROM workflow_runs WHERE id = :r"),
                         {"r": run_id}).mappings().one()


def _go(eng, project, monkeypatch, tool):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        _, version = _publish(c, project, f"env_{time.monotonic_ns()}", [_noop("only", [])], "only")
        return _start(c, project, version["id"], {})["id"]


def _parked(eng, run_id):  # noqa: F811
    s = _step(eng, run_id)
    return s["status"] == "ready" and bool((s["output"] or {}).get("env_blocker"))


def test_network_down_parks_in_seconds_not_failed_and_resumes_when_it_returns(
        eng, project, monkeypatch, world, advancer):  # noqa: F811
    tool = Flaky(RuntimeError("anthropic API Error: Connection error. [Errno 51] Network is "
                              "unreachable (api.anthropic.com)"))
    started = time.monotonic()
    with eng.connect() as c:
        t0 = c.execute(text("SELECT now()")).scalar()
    run_id = _go(eng, project, monkeypatch, tool)
    assert _until(lambda: _parked(eng, run_id), 10), _step(eng, run_id)
    assert time.monotonic() - started < 10
    step, run = _step(eng, run_id), _run(eng, run_id)
    assert run["status"] == "waiting" and step["attempt"] == 0, "no attempt is spent"
    assert run["blocked_reason"].startswith("Waiting on the network · since ")
    assert "No internet on this host" in run["blocked_reason"]
    assert step["output"]["env_blocker"]["detail"], "the raw words, for Details only"

    time.sleep(1.0)
    assert _status(eng, run_id) == "waiting" and tool.calls == 1, "no retry storm while down"

    world.up[eb.NETWORK_DOWN] = True
    back = time.monotonic()
    assert _until(lambda: _status(eng, run_id) == "completed", 10), _step(eng, run_id)
    assert time.monotonic() - back < 5
    with eng.connect() as c:
        said = dict(c.execute(text(
            "SELECT event_type, count(*) FROM events WHERE event_type LIKE 'environment.%' "
            "AND created_at >= :t0 AND data->>'key' = 'network_down:network' "
            "GROUP BY event_type"), {"t0": t0}).all())
    # One notification for the blocker, and its "Resumed at".
    assert said.get("environment.blocker_raised") == 1
    assert said.get("environment.blocker_resolved") == 1


def test_a_429_with_a_reset_waits_until_the_reset_then_resumes(
        eng, project, monkeypatch, world, advancer):  # noqa: F811
    tool = Flaky(RuntimeError("openai Error code: 429 - Rate limit reached for gpt-4o. "
                              "Please try again in 3s."))
    run_id = _go(eng, project, monkeypatch, tool)
    assert _until(lambda: _parked(eng, run_id), 10)
    parked = time.monotonic()
    blocker = _step(eng, run_id)["output"]["env_blocker"]
    assert blocker["cause"] == eb.MODEL_RATE_LIMITED and "resets at" in blocker["headline"]
    world.up[eb.MODEL_RATE_LIMITED] = True     # the reset is the clock's: the real probe decides
    monkeypatch.setitem(eb.PROBES, eb.MODEL_RATE_LIMITED, eb._probe_rate)
    assert _until(lambda: _status(eng, run_id) == "completed", 15), _step(eng, run_id)
    assert time.monotonic() - parked >= 1.5, "not before the provider's reset"
    assert tool.calls == 2


def test_not_logged_in_says_the_fix_and_resumes_on_boss_connect(
        eng, project, monkeypatch, world, advancer):  # noqa: F811
    tool = Flaky(RuntimeError("claude CLI exited 1: Not logged in · Please run /login"))
    run_id = _go(eng, project, monkeypatch, tool)
    assert _until(lambda: _parked(eng, run_id), 10)
    said = _run(eng, run_id)["blocked_reason"]
    assert "Claude Code isn't signed in." in said
    assert "Run `boss connect claude` or Setup › Models › Sign in." in said
    assert "Please run /login" not in said, "the CLI's raw words stay in Details"
    time.sleep(0.5)
    assert _status(eng, run_id) == "waiting"

    # `boss connect claude` stores the login (setup_service) → clear_login_state.
    with eng.begin() as c:
        model_failures.clear_login_state(c, project, "anthropic_claude_code")
    assert _until(lambda: _status(eng, run_id) == "completed", 5), _step(eng, run_id)


def test_a_disk_hold_says_why_and_resumes_on_release(
        eng, project, monkeypatch, world, advancer):  # noqa: F811
    with eng.begin() as c:
        work_hold.set_hold(c, incident_id="si_env_test", host_id="h_test", actor="test")
    tool = Flaky()
    run_id = _go(eng, project, monkeypatch, tool)
    assert _until(lambda: (_run(eng, run_id)["blocked_reason"] or "").startswith(
        "Waiting on disk space · since"), 5), _run(eng, run_id)
    assert "out of disk space" in _run(eng, run_id)["blocked_reason"]
    with eng.begin() as c:
        work_hold.release(c, actor="test", reason="disk is back")
    assert _until(lambda: _status(eng, run_id) == "completed", 5)
    assert _run(eng, run_id)["blocked_reason"] is None


def test_a_real_test_failure_stays_a_test_failure(
        eng, project, monkeypatch, world, advancer):  # noqa: F811
    tool = Flaky(*[RuntimeError("FAILED tests/test_api.py::test_fetch - AssertionError: "
                                "Could not resolve host: api.example.com")] * 5)
    run_id = _go(eng, project, monkeypatch, tool)
    assert _until(lambda: "AssertionError" in (_step(eng, run_id)["last_error"] or ""), 15), \
        _step(eng, run_id)
    step = _step(eng, run_id)
    assert not (step["output"] or {}).get("env_blocker")
    assert not (_run(eng, run_id)["blocked_reason"] or "").startswith("Waiting on")


def test_a_job_that_met_the_environment_is_parked_not_dead_lettered_and_woken(
        eng, project, world):  # noqa: F811
    import json
    import uuid

    from boss_engine.config import Settings
    from boss_engine.services.jobs import JobLeaseService

    svc, kind = JobLeaseService(Settings()), f"env.test_{uuid.uuid4().hex[:6]}"
    job_id = f"job_env_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO jobs (id, project_id, kind, payload, status, run_after, "
                       "max_attempts, created_at) VALUES (:id, :p, :k, '{}'::jsonb, 'queued', "
                       "now(), 1, clock_timestamp())"), {"id": job_id, "p": project, "k": kind})
        lease = svc.claim_job(c, "w_env", [kind], 60)
        assert lease is not None
        out = svc.fail(c, "w_env", job_id, lease["lease_token"],
                       {"message": "claude CLI exited 1: Not logged in · Please run /login"},
                       retryable=False, retry_delay_seconds=0)
        assert out["status"] == "queued" and out["waiting_on"] == eb.NOT_LOGGED_IN
        row = c.execute(text("SELECT status, attempt, run_after > now() + interval '1 minute' "
                             "AS later, last_error FROM jobs WHERE id = :i"),
                        {"i": job_id}).mappings().one()
        assert row["status"] == "queued" and row["attempt"] == 0 and row["later"]
        assert row["last_error"]["code"] == eb.JOB_CODE, json.dumps(row["last_error"])
        model_failures.clear_login_state(c, project, "anthropic_claude_code")
        assert c.execute(text("SELECT run_after <= now() FROM jobs WHERE id = :i"),
                         {"i": job_id}).scalar(), "a new login wakes it at once"
        c.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job_id})
