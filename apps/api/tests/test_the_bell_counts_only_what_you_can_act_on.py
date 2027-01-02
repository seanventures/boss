"""THE BELL COUNTS ONLY WHAT SOMEONE CAN STILL ACT ON.

A laptop install's bell said 72 and Approvals +72 (2027-01-01): most were November questions whose
builds had completed or whose runs had closed, still `pending`, so every surface counted them.
DecisionService.retire_unwaited (run by every sweep, expire_overdue) expires, with a recorded
`decision.retired`, an open question nothing waits on any more:

  * one a workflow step asked, once every run that asked it has closed;
  * one a build asked, once that build completed or was cancelled;
  * one nothing asked (a merge to decide, a job's failure), once older than UNWAITED_AFTER_DAYS.

Nothing is applied and it stays answerable under Expired. A question a live run or an unfinished
build still waits on, and a recent one, keep counting.
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import text

from apps.api.app.config import get_settings
from boss_engine.services import decision_actions
from boss_engine.services.decisions import DecisionService


def _pid(client) -> str:
    """A fresh project, seeded with the standard workflows (a run needs a definition)."""
    r = client.post("/v1/projects", json={"name": f"Bell {uuid4().hex[:6]}"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _decision(db, pid: str, *, days_old: int) -> str:
    did = f"dec_bell_{uuid4().hex[:10]}"
    db.execute(text(
        "INSERT INTO decisions (id, project_id, question, recommendation, risk_tier, default_action, "
        "status, created_at) VALUES (:i, :p, 'Decide the merge?', '{}'::jsonb, 2, 'hold', 'pending', "
        "now() - make_interval(days => :d))"), {"i": did, "p": pid, "d": days_old})
    return did


def _run_asking(db, pid: str, did: str, *, run_status: str) -> None:
    d = db.execute(text("SELECT id, active_version_id FROM workflow_definitions WHERE project_id = :p "
                        "AND active_version_id IS NOT NULL LIMIT 1"), {"p": pid}).mappings().one()
    run_id = f"wfr_{uuid4().hex[:12]}"
    db.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, workflow_version_id, "
                    "actor, status) VALUES (:i, :p, :d, :v, 'test', :s)"),
               {"i": run_id, "p": pid, "d": d["id"], "v": d["active_version_id"], "s": run_status})
    db.execute(text("INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, step_kind, "
                    "status, decision_id) VALUES (:i, :p, :r, 'approve', 'approval', :st, :d)"),
               {"i": f"wsr_{uuid4().hex[:12]}", "p": pid, "r": run_id, "d": did,
                "st": "waiting" if run_status == "waiting" else "succeeded"})


def test_only_questions_someone_still_waits_on_count(client, engine):
    pid = _pid(client)
    with engine.begin() as db:
        old_alone = _decision(db, pid, days_old=decision_actions.UNWAITED_AFTER_DAYS + 30)
        recent_alone = _decision(db, pid, days_old=1)
        ended_run = _decision(db, pid, days_old=1)
        _run_asking(db, pid, ended_run, run_status="completed")
        live_run = _decision(db, pid, days_old=decision_actions.UNWAITED_AFTER_DAYS + 30)
        _run_asking(db, pid, live_run, run_status="waiting")

    with engine.begin() as db:
        DecisionService(get_settings()).expire_overdue(db, pid)

    with engine.begin() as db:
        counted = {str(r["id"]) for r in decision_actions.waiting_on_operator(db, pid)}
        with_expired = {str(r["id"]) for r in decision_actions.waiting_on_operator(
            db, pid, include_expired=True)}
        by_project = {str(r["id"]) for r in decision_actions.waiting_on_operator_by_project(db, [pid])[pid]}
        statuses = dict(db.execute(text("SELECT id, status FROM decisions WHERE id = ANY(:i)"), {
            "i": [old_alone, recent_alone, ended_run, live_run]}).all())
        retired = {str(r[0]) for r in db.execute(text(
            "SELECT entity_id FROM events WHERE event_type = 'decision.retired' AND entity_id = ANY(:i)"),
            {"i": [old_alone, recent_alone, ended_run, live_run]}).all()}

    assert recent_alone in counted and live_run in counted              # still waited on
    assert old_alone not in counted and ended_run not in counted        # nothing waits on these
    assert counted & {old_alone, recent_alone, ended_run, live_run} == \
        by_project & {old_alone, recent_alone, ended_run, live_run}     # the bell = Approvals
    assert statuses[old_alone] == statuses[ended_run] == "expired"      # recorded, never silent
    assert retired == {old_alone, ended_run}
    assert {old_alone, ended_run} <= with_expired                       # still answerable

    # Idempotent: a second sweep retires nothing more and records nothing twice.
    with engine.begin() as db:
        assert DecisionService(get_settings()).retire_unwaited(db, pid) == []
