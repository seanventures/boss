"""Re-staffing after commit is a WORKER JOB, not a thread (BOSSAPP-1586, T4 follow-up).

The after-commit re-staff of a run that started plain, and the judgment of a schedule's prompt on
save, ran on a short-lived thread. A restart or a crash lost the judged pick, and a failure was
never retried. Now each is one governed job kind (`workflow.staffing.judge`): queued in the same
transaction as the run or the schedule (a rollback queues nothing), deduplicated per run and per
saved prompt, leased by a worker, run in the API, and retried by the queue.

The static tests run anywhere; the Postgres ones only through testdb.sh (skipped without it).
"""
# ruff: noqa: F811 — the Postgres fixtures are imported from the T4 tests and requested by name
from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from boss_engine.services import step_staffing as ss

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "engine" / "boss_engine" / "services" / "step_staffing.py"


def test_no_staffing_judgment_rides_a_commit_hook_or_a_thread_it_starts_after_commit():
    """The class fix: nothing in step_staffing listens for a commit, and the one place it spawns
    a thread is the start door's bounded wait (settle_for_start), never the after-commit work."""
    tree = ast.parse(SOURCE.read_text())
    listens = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
               and getattr(n.func, "attr", "") == "listen"]
    assert not listens, "a commit hook is back: queue a workflow.staffing.judge job instead"
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
               and n.name in ("after_start", "judge_schedule_after_commit")):
        calls = {getattr(c.func, "attr", getattr(c.func, "id", "")) for c in ast.walk(fn)
                 if isinstance(c, ast.Call)}
        assert "_queue_judgment" in calls, fn.name
        assert not calls & {"spawn_thread", "Thread", "start"}, fn.name


def test_the_kind_is_leased_dispatched_and_permissioned():
    from apps.worker.boss_worker.runner import capabilities
    from boss_engine.identity.job_permissions import permission_for

    assert ss.JOB_KIND in capabilities()
    assert permission_for(ss.JOB_KIND) == "workflow_run:start"


def test_the_worker_hands_the_lease_to_the_api_and_a_retryable_failure_raises():
    from types import SimpleNamespace

    from apps.worker.boss_worker import runner

    seen = {}

    class Client:
        worker_id = "w1"

        def run_staffing_judgment(self, payload):
            seen.update(payload)
            return seen.get("answer") or {"status": "succeeded"}

    job = SimpleNamespace(id="job_1", kind=ss.JOB_KIND, lease_token="tok", payload={"run_id": "r"},
                          project_id="p", task_id=None)
    assert runner.execute_job(job, Client())["status"] == "succeeded"
    assert {k: seen[k] for k in ("job_id", "worker_id", "lease_token")} == \
        {"job_id": "job_1", "worker_id": "w1", "lease_token": "tok"}
    seen["answer"] = {"status": "failed", "retry": True, "error": "model route down"}
    with pytest.raises(RuntimeError, match="model route down"):
        runner.execute_job(job, Client())


# ── Postgres ─────────────────────────────────────────────────────────────────────────────────

from tests.test_a_step_agent_fits_the_projects_stack_and_domain import (  # noqa: E402,F401
    BRIEF, _real, _staffing, _start, _ui_b, run_staffing_job)
from tests.test_step_agents_are_staffed_from_the_prompt import (  # noqa: E402,F401
    committed, pg_engine)


def _jobs(pg_engine, pid, run_id):
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT id, status, max_attempts FROM jobs WHERE project_id = :p "
                                 "AND kind = :k AND payload->>'run_id' = :r"),
                            {"p": pid, "k": ss.JOB_KIND, "r": run_id}).mappings().all()


def test_a_plain_start_queues_one_job_with_the_run_and_the_job_restaffs_it(pg_engine, committed,
                                                                          monkeypatch):
    pid, version_id = committed
    monkeypatch.setattr(ss, "_covered", lambda *a: True)  # the person's grant covers them
    run_id = _start(pg_engine, pid, version_id, {**BRIEF, "title": f"t {uuid.uuid4().hex[:6]}"})
    assert _staffing(pg_engine, run_id)["restaff"] == "pending"
    queued = _jobs(pg_engine, pid, run_id)
    assert len(queued) == 1 and queued[0]["status"] == "queued"
    assert queued[0]["max_attempts"] == ss.JOB_ATTEMPTS
    # Queued again for the same run (a retry of the start's after-hook): still one job.
    with pg_engine.begin() as conn:
        ss.after_start(conn, _real(), pid, run_id, {ss.RUN_STAFFING: {"restaff": "pending"}})
    assert len(_jobs(pg_engine, pid, run_id)) == 1
    # A restart between the commit and the judgment loses nothing: the job is in the table, and
    # a worker running it later re-staffs the run.
    got = run_staffing_job(pg_engine, pid, run_id, decide=_ui_b)
    assert got["status"] == "succeeded" and "build" in got["moved"]
    landed = _staffing(pg_engine, run_id)
    assert landed["restaff"] == "done" and landed["steps"]["build"]["agent"] == "ui_engineer_b"


def test_a_rolled_back_start_queues_nothing(pg_engine, committed):
    pid, _ = committed
    run_id = f"wfr_{uuid.uuid4().hex[:12]}"
    conn = pg_engine.connect()
    try:
        tx = conn.begin()
        ss.after_start(conn, _real(), pid, run_id, {ss.RUN_STAFFING: {"restaff": "pending"}})
        tx.rollback()
    finally:
        conn.close()
    assert _jobs(pg_engine, pid, run_id) == []


def test_a_job_with_a_lost_lease_does_nothing(pg_engine, committed):
    pid, version_id = committed
    run_id = _start(pg_engine, pid, version_id, {**BRIEF, "title": f"t {uuid.uuid4().hex[:6]}"})
    job_id = _jobs(pg_engine, pid, run_id)[0]["id"]
    got = ss.execute_job(pg_engine, _real(), job_id=job_id, worker_id="w", lease_token="stolen",
                         decide=_ui_b)
    assert got["status"] == "failed" and got["retry"] is False
    assert _staffing(pg_engine, run_id)["restaff"] == "pending"
