"""ONE STATUS PER RUN, ON REAL RECORDS (UI walk 2026-12-07 P-6; review of #489).

  - A step whose worker LEASE EXPIRED is a lost worker: the run reads Stalled on Runs and on the
    Work view alike, never Running for ever because its step still says `leased`.
  - A TIMER STEP (a 7-day grace period) waits by design: its run keeps its own words ("Timer")
    past the stall horizon, on both views.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text


def _run(c, project_id: str, step: dict) -> str:
    from boss_engine.services import workflows

    definition = workflows.create_definition(
        c, project_id=project_id, workflow_key=f"wf_{uuid.uuid4().hex[:6]}", name="One status",
        description=None, actor="test", namespace="product")
    version = workflows.publish_version(c, project_id=project_id, definition_id=definition["id"],
                                        actor="test", spec={"entry_step": step["id"], "steps": [step]})
    run = workflows.start_run(c, project_id=project_id, actor="ceo", input_data={"title": "One status"},
                              dedupe_key=f"dk_{uuid.uuid4().hex[:8]}", workflow_version_id=version["id"])
    return str(run["id"])


def _both(c, project_id: str, run_id: str) -> tuple[dict, dict]:
    from boss_engine.services.project_experience import runs, work

    row = next(r for r in runs.view(c, project_id, limit=50)["items"] if r["id"] == run_id)
    item = next(w for w in work.everything(c, project_id) if w["id"] == run_id)
    return row, item


def test_an_expired_lease_is_stalled_and_a_timer_keeps_its_words(engine):
    long_ago = datetime.now(timezone.utc) - timedelta(days=8)
    with engine.begin() as c:
        project_id = c.execute(text("SELECT id FROM projects ORDER BY created_at LIMIT 1")).scalar()
        lost = _run(c, project_id, {"id": "build", "kind": "task", "title": "Build", "binding": {}, "next": []})
        c.execute(text("UPDATE workflow_step_runs SET status = 'leased', started_at = :t, updated_at = :t, "
                       "lease_expires_at = :lease WHERE workflow_run_id = :w"),
                  {"w": lost, "t": long_ago, "lease": long_ago + timedelta(minutes=30)})
        c.execute(text("UPDATE workflow_runs SET status = 'running', updated_at = :t WHERE id = :w"),
                  {"w": lost, "t": long_ago})

        timer = _run(c, project_id, {"id": "grace", "kind": "timer", "wait_seconds": 604800,
                                     "binding": {}, "next": []})
        c.execute(text("UPDATE workflow_step_runs SET status = 'waiting', step_kind = 'timer', "
                       "lease_expires_at = NULL, started_at = :t, updated_at = :t, run_after = :wake "
                       "WHERE workflow_run_id = :w"),
                  {"w": timer, "t": long_ago, "wake": datetime.now(timezone.utc) + timedelta(days=2)})
        c.execute(text("UPDATE workflow_runs SET status = 'waiting', updated_at = :t WHERE id = :w"),
                  {"w": timer, "t": long_ago})

        row, item = _both(c, project_id, lost)
        assert row["bucket"] == "stalled" and item["state"] == "stalled"
        assert row["shown"] == item["shown"] and item["shown"]["word"] == "Stalled"

        row, item = _both(c, project_id, timer)
        assert item["why"]["code"] == "timer"
        assert row["bucket"] == "running" and item["state"] == "running"
        assert row["shown"] == item["shown"] and item["shown"]["word"] == "Timer"
