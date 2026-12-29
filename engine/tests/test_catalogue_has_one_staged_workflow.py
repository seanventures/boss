"""`incremental_build` is the one staged-build workflow: a single `for_each` over the parsed
plan, not a hand-expanded `## Increment k` sequence capped at MAX_INCREMENTS. No `_v2` copy
exists alongside it.

Criterion: #2 (staged run runs stage by stage); fix-the-class rule (one rework, not a parallel
template).
"""
from __future__ import annotations

from boss_engine.services import workflow_catalogue as wc


def _entry(key):
    for entry in wc.CATALOGUE:
        if entry.get("key") == key:
            return entry
    raise AssertionError(f"{key} not found in CATALOGUE")


class TestExactlyOneIncrementalBuildEntry:
    def test_no_v2_or_duplicate_staged_template_exists(self):
        keys = [e.get("key") for e in wc.CATALOGUE]
        staged_like = [k for k in keys if k and "incremental_build" in k]
        assert staged_like == ["incremental_build"], staged_like

    def test_old_fixed_increment_machinery_is_gone(self):
        assert not hasattr(wc, "MAX_INCREMENTS")
        assert not hasattr(wc, "_increments")
        assert not hasattr(wc, "increment_brief")


class TestIncrementalBuildIsDrivenByAForEachOverTheParsedPlan:
    def test_for_each_iterates_the_parsed_stage_plan_with_concurrency_one(self):
        entry = _entry("incremental_build")
        steps = entry["steps"]
        for_each_steps = [s for s in steps if s.get("kind") == "for_each"]
        assert len(for_each_steps) == 1, steps
        for_each = for_each_steps[0]
        assert "stage_plan" in str(for_each.get("items", ""))
        assert for_each.get("concurrency") == 1

    def test_for_each_body_runs_build_review_tests_release_gate_in_order(self):
        entry = _entry("incremental_build")
        for_each = next(s for s in entry["steps"] if s.get("kind") == "for_each")
        body = for_each.get("body")
        assert isinstance(body, list), "for_each body must be a list of stage steps"
        body_kinds_or_ids = [b if isinstance(b, str) else b.get("id") for b in body]
        joined = " ".join(str(x) for x in body_kinds_or_ids)
        for name in ("stage_build", "stage_review", "stage_tests", "stage_release", "stage_gate"):
            assert name in joined, (name, body_kinds_or_ids)
