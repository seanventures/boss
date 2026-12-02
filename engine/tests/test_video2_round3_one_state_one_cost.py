"""Video 2, round 3 (change #30): one merge state and one cost on every surface.

- The merge card's heading said "… is ready — 7 follow-ups queued, BOSS is fixing them" while
  its own packet blocked the merge (tests_failed, unexplained hunks). review_packet.merge_state
  is the one state; a blocked packet never gets the "ready" heading.
- The change page said $0.51 (the build's usage counter), the step and report $0.53 (its model
  calls), the benchmark row "Model cost $0.00" (billed only). run_retrospective.build_spend and
  spend_label are the one source and the one wording.
"""
from __future__ import annotations

import inspect
import uuid

from sqlalchemy import text

from boss_engine.services import benchmark, change_review, review_packet, software_factory
from boss_engine.services import run_retrospective as rr

from .test_workflow_capability_runner import eng, project  # noqa: F401


def test_a_blocked_packet_is_never_ready_and_says_why():
    blocked = {"verdict": {"state": "blocked",
                           "reasons": ["tests_failed:T-1", "unexplained_hunk:h-01"]}}
    st = review_packet.merge_state(blocked)
    assert st["state"] == "blocked"
    assert "a failing test suite" in st["words"] and "ready to merge" not in st["words"][:5]
    assert review_packet.merge_state({"verdict": {"state": "ready", "reasons": []}})["state"] \
        == "ready"
    assert review_packet.merge_state(None)["state"] == "unknown"


def test_the_card_heading_reads_the_one_state():
    src = inspect.getsource(software_factory)
    gate = src.index("_merge_state = _review_packet.merge_state(_packet)")
    assert gate < src.index("_quality_bar.ready_words(_work_title, _followups)")
    assert 'if _merge_state["state"] == "blocked":\n                _followups = None' in src


def test_one_cost_source_for_a_build(eng, project):  # noqa: F811
    run = f"crun_{uuid.uuid4().hex[:12]}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, usage, "
                       "finalize_ctx, state, spec) VALUES (:i, :p, 'x', 'completed', "
                       "CAST(:u AS JSONB), '{}'::jsonb, '{}'::jsonb, '{}'::jsonb)"),
                  {"i": run, "p": project, "u": '{"cost_usd_micros": 507829}'})
        for stage, micros in (("solo", 360000), ("review_panel", 170000)):
            c.execute(text("INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, "
                           "engine, model, cost_usd_micros, included_in_subscription, ok) "
                           "VALUES (:id, :p, :r, :s, 'claude_code', 'claude-sonnet-5', :m, true, "
                           "true)"),
                      {"id": f"llm_{uuid.uuid4().hex[:12]}", "p": project, "r": run, "s": stage,
                       "m": micros})
    with eng.begin() as c:
        spend = rr.build_spend(c, run)
        view = change_review._run_view(c, run)
    assert spend["label"] == "$0.53 included" and spend["billed"] == 0
    assert view["cost_label"] == "$0.53 included" and view["cost_usd"] == 0.53


def test_the_benchmark_row_says_included_spend_as_included():
    assert benchmark._spend_label(0.0, 0.53) == "$0.53 included"
    src = inspect.getsource(benchmark.record)
    assert '"model_cost_label": _spend_label(report.get("total_usd"), report.get("included_usd"))' \
        in src
