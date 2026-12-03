"""A BUILD'S COST HAS ONE SOURCE: ITS MODEL CALLS (video 2, laptop run 6, crun_b3d953cf).

The bad-file build's own record said $0.58 (`state.cost_usd_micros` 576249: its solo build and
its review panel) while every console surface said $0.69 — the sum of its llm_calls, which also
held the fix round after the review ($0.09, `code_task.fix_round_noop`) and the pull request's
summary call ($0.02). The record was written before those calls. The ledger is the one source:
the build's record is set to it when the build ends.
"""
from __future__ import annotations

import inspect
import uuid

from sqlalchemy import text

from boss_engine.services import governed_code_task_service as gov
from boss_engine.services import llm_telemetry

from .test_workflow_capability_runner import eng, project  # noqa: F401

#: The run's four calls (solo, review panel, the post-review fix round, the PR summary).
CALLS = [("solo", "claude_code", 373466), ("review_panel", "codex", 202783),
         ("implement", "claude_code", 92584), ("model_call", "claude_code", 24954)]


def test_the_builds_record_is_the_sum_of_its_calls(eng, project):  # noqa: F811
    run = f"crun_{uuid.uuid4().hex[:12]}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, spec, state, "
                       "finalize_ctx) VALUES (:i, :p, 't', 'completed', '{}'::jsonb, "
                       "'{\"cost_usd_micros\": 576249}'::jsonb, '{}'::jsonb)"),
                  {"i": run, "p": project})
        for stage, engine_name, cost in CALLS:
            c.execute(text("INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, engine, "
                           "cost_usd_micros, ok, included_in_subscription) VALUES "
                           "(:i, :p, :r, :s, :e, :c, true, true)"),
                      {"i": f"llmc_{uuid.uuid4().hex[:16]}", "p": project, "r": run, "s": stage,
                       "e": engine_name, "c": cost})
    with eng.begin() as c:
        assert llm_telemetry.reconcile_run_cost(c, run) == {"before": 576249, "after": 693787}
        assert llm_telemetry.reconcile_run_cost(c, run) is None, "settled once"
        got = c.execute(text("SELECT (state->>'cost_usd_micros')::bigint FROM code_task_runs "
                             "WHERE id = :r"), {"r": run}).scalar()
        c.execute(text("DELETE FROM llm_calls WHERE code_task_run_id = :r"), {"r": run})
    assert got == 693787


def test_every_build_settles_its_cost_after_its_last_call():
    src = inspect.getsource(gov._run_governed_code_task)
    assert src.index("reconcile_run_cost(c, run_id)") < src.index(
        "_record_retrospective(c, project_id, run_id)")
    assert src.index("sf.propose_pull_request(") < src.index("reconcile_run_cost(c, run_id)")
