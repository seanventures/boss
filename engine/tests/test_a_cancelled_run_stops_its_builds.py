"""A CANCELLED RUN STOPS ITS BUILDS, BLOCKED ONES TOO, AND TAKES THEIR CARDS (video 2, run 5).

wfr_abb045de was cancelled from the console at 04:16:48; its build crun_5fbab0e0, held at its plan
gate (`blocked`, phase awaiting_plan_approval), stayed `blocked`: the run's cancel counted
`blocked` as finished and left it. These hold, on a real database:

  * the build a step waits on is stopped through the build's own stop, blocked or live;
  * every other unfinished build the run started (a repair, a follow-up) is stopped too;
  * their open cards (plan, merge) are withdrawn;
  * a build blocked and DONE (a template hold) is over and is left as it is.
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
    assert status[over] == "blocked", "a build that is over is left as it is"
    assert cards == {plan_card: "withdrawn", merge_card: "withdrawn"}
