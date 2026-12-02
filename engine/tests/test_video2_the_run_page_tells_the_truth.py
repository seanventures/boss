"""Video 2 on the laptop (Onboard a config file, 2026-12-01): the run page said what was not so.

8. COST, ONE SOURCE. The run report read "$0.69 ($0.69 included)" beside the step's "$0.69
   included": Review only observed the build, yet its step was credited with the build's $0.69
   again, as money (agent_acts._recorded_spend read the build's own usage, whose billing did not
   say "included"). One step owns one build, and a build's split is its llm_calls'.
8. THE STEP'S MODEL is the model that did its work — claude-sonnet-5 for the build — never the
   reviewer's gpt-6-sol that answered last.
10. A HALTED RUN asks for no merge: three runs paused on an expired permission read "Your move:
   Merge change #25".
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from boss_engine.services import agent_acts, run_retrospective
from boss_engine.services.activity_log import REVIEW_STAGES
from boss_engine.services.project_experience.common import halted_run

from .test_every_build_gets_a_more_tests_pass import _run
from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures by name


def _build(c, project, run_id, *, usage=None, pr=27, decision=None):
    rid = f"crun_{uuid.uuid4().hex[:20]}"
    c.execute(text(
        "INSERT INTO code_task_runs (id, project_id, status, phase, title, finalize_ctx, usage, "
        "pull_request_url, pull_request_number, decision_id) VALUES (:i, :p, 'completed', 'done', "
        "'Lumen Pay tenant onboarding', CAST(:f AS JSONB), CAST(:u AS JSONB), :url, :n, :d)"),
        {"i": rid, "p": project, "f": json.dumps({"workflow_run_id": run_id}),
         "u": json.dumps(usage or {}), "n": pr, "d": decision,
         "url": f"http://boss-local/local_ng/gateway/pull/{pr}"})
    return rid


def _call(c, project, crun, *, stage, role, model, micros, included=True, ok=True):
    c.execute(text("INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, role, model, "
                   "cost_usd_micros, included_in_subscription, ok) VALUES "
                   "(:i, :p, :r, :s, :ro, :m, :c, :inc, :ok)"),
              {"i": f"llm_{uuid.uuid4().hex[:16]}", "p": project, "r": crun, "s": stage,
               "ro": role, "m": model, "c": micros, "inc": included, "ok": ok})


def test_an_observing_step_is_never_credited_with_the_build_again(eng, project):  # noqa: F811
    with eng.begin() as c:
        run = _run(c, project)
        # The build's own usage says nothing of "included": only its calls know.
        crun = _build(c, project, run["id"], usage={"cost_usd_micros": 687270})
        _call(c, project, crun, stage="solo", role="engineering_captain",
              model="claude-sonnet-5", micros=436789)
        _call(c, project, crun, stage="review_panel", role="adversarial_reviewer",
              model="gpt-6-sol", micros=250481)
        rows = [{"act_id": "act_01", "kind": "step", "step_id": "fix", "code_task_run_id": crun,
                 "parent_act_id": None},
                {"act_id": "act_02", "kind": "step", "step_id": "review", "code_task_run_id": crun,
                 "parent_act_id": None}]
        recorded = agent_acts._recorded_spend(c, rows)  # noqa: SLF001
    # The step that started the build owns it, split by its calls: all included, no money.
    assert recorded == {"act_01": (0.0, 0.68727)}
    spend = agent_acts.step_spend(rows, {}, recorded)
    assert spend["fix"]["cost_usd"] == 0.0 and spend["fix"]["included_usd"] == 0.68727
    assert spend["review"]["cost_usd"] == 0.0 and spend["review"]["included_usd"] == 0.0


def test_the_report_says_spend_one_way():
    assert run_retrospective.spend_label(0, 0.68727) == "$0.69 included"
    assert run_retrospective.spend_label(0.1, 0.44) == "$0.10 + $0.44 included"
    assert run_retrospective.spend_label(0.1, 0) == "$0.10"
    assert "(" not in run_retrospective.spend_label(0.69, 0.69)


def test_a_steps_model_is_the_one_that_did_its_work(eng, project):  # noqa: F811
    from boss_engine.services.activity_log import ActivityLogService

    with eng.begin() as c:
        run = _run(c, project)
        crun = _build(c, project, run["id"])
        _call(c, project, crun, stage="solo", role="engineering_captain",
              model="claude-sonnet-5", micros=436789)
        _call(c, project, crun, stage="review_panel", role="adversarial_reviewer",
              model="gpt-6-sol", micros=250481)
        # The review packet's failed call is newest of all: never the step's model.
        _call(c, project, crun, stage="model_call", role="engineering_captain", model="",
              micros=0, ok=False)
        c.execute(text("UPDATE workflow_step_runs SET status = 'succeeded', started_at = now(), "
                       "completed_at = now(), output = CAST(:o AS JSONB) WHERE workflow_run_id = :r "
                       "AND step_id = 'build'"),
                  {"r": run["id"], "o": json.dumps({"await": {"kind": "code_task", "id": crun}})})
    assert "review_panel" in REVIEW_STAGES and "solo" not in REVIEW_STAGES
    with eng.begin() as c:
        got = ActivityLogService().query(c, project, workflow_run_id=run["id"], step_id="build",
                                         summary=True, limit=12)
    assert got["calls"]["count"] >= 2
    assert got["calls"]["model"] == "claude-sonnet-5"


def test_a_halted_run_asks_for_no_merge(eng, project):  # noqa: F811
    from boss_engine.services.project_experience import work

    assert halted_run("paused") and halted_run("blocked", "authority revoked: expired")
    assert not halted_run("waiting") and not halted_run("blocked", "")
    with eng.begin() as c:
        run = _run(c, project)
        did = f"dec_{uuid.uuid4().hex[:16]}"
        c.execute(text("INSERT INTO decisions (id, project_id, question, recommendation) "
                       "VALUES (:i, :p, 'Merge change #25?', '{}'::jsonb)"), {"i": did, "p": project})
        _build(c, project, run["id"], pr=25, decision=did)
        c.execute(text("UPDATE workflow_definitions SET namespace = 'product' WHERE id = "
                       "(SELECT workflow_definition_id FROM workflow_runs WHERE id = :r)"),
                  {"r": run["id"]})
        c.execute(text("UPDATE workflow_runs SET status = 'waiting' WHERE id = :r"), {"r": run["id"]})
        live = next(w for w in work.items(c, project) if w["id"] == run["id"])
        assert live["links"]["merge_pr"]["number"] == 25     # waiting: the merge is the move
        c.execute(text("UPDATE workflow_runs SET status = 'paused', "
                       "blocked_reason = 'authority revoked: expired' WHERE id = :r"),
                  {"r": run["id"]})
        halted = next(w for w in work.items(c, project) if w["id"] == run["id"])
    assert halted["links"]["merge_pr"] is None
    assert "Merge" not in str(halted.get("action_label") or "")
