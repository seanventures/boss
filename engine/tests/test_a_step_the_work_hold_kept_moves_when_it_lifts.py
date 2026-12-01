"""A step the install-wide work hold kept moves the moment the hold lifts. While the hold is on,
the step counts as held, not as a missed event.

Seen 2026-12-01 on the "Onboard a config file" chain with the console attached. The console
API's storage watch read 6 % free disk and set the Infra Agent's hold (work_hold). claim_step
refuses every claim under that hold. A person approved production, and its step went `ready`
and stayed there. Nothing claimed it, and nothing would have woken the run once the hold lifted:
releasing the hold changes no step or run row, so no trigger fires. Only the worker's 60 s sweep
would find the step, and it would report "an event path is broken" for every run the hold
kept.

The advancer is driven here as the API drives it: woken by Postgres NOTIFY, with no tick and
no sweep. Without `wake_runs_with_ready_steps` in `work_hold.release`, the run never
completes.
"""
from __future__ import annotations

import time

import pytest
from sqlalchemy import text

from boss_engine.services import work_hold, workflow_advancer
from boss_engine.services import workflow_capability_runner as runner

from .test_a_workflow_advances_on_the_event import Costs, _noop, _status, _until
from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    Ctx,
    RecordingRegistry,
    _publish,
    _start,
    eng,
    project,
)


@pytest.fixture()
def no_hold(eng):  # noqa: F811
    def clear():
        with eng.begin() as c:
            work_hold.release(c, actor="test", reason="reset")
            c.execute(text("DELETE FROM system_state WHERE key = :k"), {"k": work_hold.KEY})
        work_hold.invalidate_cache()
    clear()
    yield
    clear()


def _step(eng, run_id):  # noqa: F811
    with eng.connect() as c:
        return c.execute(text("SELECT status FROM workflow_step_runs WHERE workflow_run_id = :r"),
                         {"r": run_id}).scalar()


def test_a_held_step_runs_within_two_seconds_of_the_hold_lifting(
        eng, project, monkeypatch, no_hold):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        work_hold.set_hold(c, incident_id="si_test_hold", host_id="h_test", actor="test")
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng)).start()
    try:
        with eng.begin() as c:
            _, version = _publish(c, project, "held", [_noop("only", [])], "only")
            run_id = _start(c, project, version["id"], {})["id"]
        time.sleep(1.5)
        assert _step(eng, run_id) == "ready" and tool.calls == [], "the hold must keep the step"

        # Held, not missed: the sweep does not call a held step a broken event path.
        with eng.begin() as c:
            c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 minute',"
                           " updated_at = now() - interval '1 minute' WHERE workflow_run_id = :r"),
                      {"r": run_id})
        assert a.sweep([project])["found_work"] == 0
        time.sleep(1.0)       # the sweep's own pass is over before the hold lifts: no head start
        assert _step(eng, run_id) == "ready"

        with eng.begin() as c:
            out = work_hold.release(c, actor="test", reason="disk is back")
        released = time.monotonic()
        assert out["woken_runs"] >= 1
        assert _until(lambda: _status(eng, run_id) == "completed", 5), _step(eng, run_id)
        assert time.monotonic() - released < 2.0
        assert tool.calls == [""]
    finally:
        a.stop()
    with eng.connect() as c:
        assert c.execute(text("SELECT count(*) FROM events WHERE event_type = :e "
                              "AND entity_id = :r"),
                         {"e": workflow_advancer.SWEEP_FOUND_WORK, "r": run_id}).scalar() == 0


def test_lifting_a_hold_that_was_not_on_wakes_nothing(eng, no_hold):  # noqa: F811
    with eng.begin() as c:
        assert work_hold.release(c, actor="test", reason="nothing held")["woken_runs"] == 0
