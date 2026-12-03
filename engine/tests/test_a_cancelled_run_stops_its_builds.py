"""A CANCELLED RUN STOPS ITS BUILDS, BLOCKED ONES TOO, AND TAKES THEIR CARDS (video 2, run 5).

wfr_abb045de was cancelled from the console at 04:16:48; its build crun_5fbab0e0, held at its plan
gate (`blocked`, phase awaiting_plan_approval), stayed `blocked`: the run's cancel counted
`blocked` as finished and left it. These hold, on a real database:

  * the build a step waits on is stopped through the build's own stop, blocked or live;
  * every other unfinished build the run started (a repair, a follow-up) is stopped too;
  * their open cards (plan, merge) are withdrawn;
  * a build blocked and DONE (a template hold, a gate override, a PR not created) under the
    cancelled run ends cancelled too (video 2 run 8: crun_c988a283 sat blocked/done, listed
    as Stopped where nobody could stop it), and the upgrade repairs the ones left before.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from boss_engine.services import workflows

from .test_workflow_capability_runner import eng, project  # noqa: F401


def _build(c, project_id, run_id, *, status, phase, card_action=None):
    crun = f"crun_{uuid.uuid4().hex[:12]}"
    dec = None
    if card_action:
        dec = f"dec_{uuid.uuid4().hex[:12]}"
        c.execute(text("INSERT INTO decisions (id, project_id, question, recommendation, options, "
                       "risk_tier, status) VALUES (:i, :p, 'q?', CAST(:r AS JSONB), '[]'::jsonb, "
                       "3, 'pending')"),
                  {"i": dec, "p": project_id,
                   "r": json.dumps({"action": card_action, "run_id": crun})})
    c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, phase, spec, state, "
                   "finalize_ctx, decision_id) VALUES (:i, :p, 't', :s, :ph, '{}'::jsonb, "
                   "'{}'::jsonb, CAST(:f AS JSONB), :d)"),
              {"i": crun, "p": project_id, "s": status, "ph": phase, "d": dec,
               "f": json.dumps({"workflow_run_id": run_id})})
    return crun, dec


def test_cancelling_a_run_stops_its_blocked_and_live_builds_and_withdraws_their_cards(
        eng, project):  # noqa: F811
    with eng.begin() as c:
        d = workflows.create_definition(c, project_id=project, workflow_key=f"c_{uuid.uuid4().hex[:6]}",
                                        name="Cancel", description=None, actor="test",
                                        namespace="product")
        v = workflows.publish_version(c, project_id=project, definition_id=d["id"], actor="test",
                                      spec={"entry_step": "fix", "steps": [
                                          {"id": "fix", "kind": "task", "next": []}]})
        run = workflows.start_run(c, project_id=project, actor="executive_console", input_data={},
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                  workflow_version_id=v["id"])
        held, plan_card = _build(c, project, run["id"], status="blocked",
                                 phase="awaiting_plan_approval", card_action="resume_code_task")
        repair, merge_card = _build(c, project, run["id"], status="running", phase="implement",
                                    card_action="review_pull_request")
        over, _ = _build(c, project, run["id"], status="blocked", phase="done")
        c.execute(text("UPDATE workflow_step_runs SET status = 'waiting', output = CAST(:o AS JSONB) "
                       "WHERE workflow_run_id = :r AND step_id = 'fix'"),
                  {"r": run["id"], "o": json.dumps({"await": {"kind": "code_task", "id": held}})})
    with eng.begin() as c:
        workflows.cancel_run(c, project, run["id"], "usr_owner", reason="stopped from the console")
    with eng.begin() as c:
        status = dict(c.execute(text("SELECT id, status FROM code_task_runs WHERE id = ANY(:i)"),
                                {"i": [held, repair, over]}).all())
        cards = dict(c.execute(text("SELECT id, status FROM decisions WHERE id = ANY(:i)"),
                               {"i": [plan_card, merge_card]}).all())
    assert status[held] == "cancelled", "the build held at its plan gate stops with its run"
    assert status[repair] in ("cancelled", "running"), status
    if status[repair] == "running":   # the worker holds it: the stop is recorded, honoured next
        with eng.begin() as c:
            assert c.execute(text("SELECT 1 FROM code_task_stop_requests WHERE run_id = :i"),
                             {"i": repair}).scalar()
    assert status[over] == "cancelled", "a held build never outlives its cancelled run"
    assert cards == {plan_card: "withdrawn", merge_card: "withdrawn"}


def _repair_sql() -> list[str]:
    """The repair's statements as the schema applies them: the cards, then the builds."""
    from pathlib import Path

    schema = (Path(__file__).resolve().parents[2] / "db" / "schema.sql").read_text()
    head = schema.index("-- A CANCELLED RUN'S HELD BUILDS END CANCELLED")
    out = []
    for word in ("UPDATE decisions", "UPDATE code_task_runs"):
        start = schema.index(word, head)
        out.append(schema[start:schema.index(";", start)])
    return out


def test_the_upgrade_repairs_held_builds_left_under_cancelled_runs(eng, project):  # noqa: F811
    with eng.begin() as c:
        d = workflows.create_definition(c, project_id=project, workflow_key=f"r_{uuid.uuid4().hex[:6]}",
                                        name="Repair", description=None, actor="test",
                                        namespace="product")
        v = workflows.publish_version(c, project_id=project, definition_id=d["id"], actor="test",
                                      spec={"entry_step": "fix", "steps": [
                                          {"id": "fix", "kind": "task", "next": []}]})
        runs = [workflows.start_run(c, project_id=project, actor="executive_console",
                                    input_data={}, dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                    workflow_version_id=v["id"])["id"] for _ in range(2)]
        c.execute(text("UPDATE workflow_runs SET status = 'cancelled' WHERE id = :r"),
                  {"r": runs[0]})
        orphan, orphan_card = _build(c, project, runs[0], status="blocked", phase="done",
                                     card_action="review_pull_request")
        done, _ = _build(c, project, runs[0], status="completed", phase="done")
        live_run_hold, live_card = _build(c, project, runs[1], status="blocked", phase="done",
                                          card_action="review_pull_request")
    for _ in range(2):           # idempotent: the second apply changes nothing
        with eng.begin() as c:
            for stmt in _repair_sql():
                c.execute(text(stmt))
    with eng.begin() as c:
        rows = {r["id"]: r for r in c.execute(text(
            "SELECT id, status, finalize_ctx FROM code_task_runs WHERE id = ANY(:i)"),
            {"i": [orphan, done, live_run_hold]}).mappings()}
    assert rows[orphan]["status"] == "cancelled"
    assert rows[orphan]["finalize_ctx"]["cancelled_why"] == "its workflow run was cancelled"
    assert rows[done]["status"] == "completed", "a finished build keeps its ending"
    assert rows[live_run_hold]["status"] == "blocked", "a run still going keeps its hold"
    with eng.begin() as c:
        cards = dict(c.execute(text("SELECT id, status FROM decisions WHERE id = ANY(:i)"),
                               {"i": [orphan_card, live_card]}).all())
    assert cards == {orphan_card: "withdrawn", live_card: "pending"}, cards
