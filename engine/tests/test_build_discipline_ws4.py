"""Build discipline (marquee-retail GAPS/INTERVENTIONS): G20 planned packages, G27 removals,
long fix lists, G28 carried guidance, test-gate streaks and the retry ceiling's next step."""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from boss_engine.services import (build_coverage, code_task_service, fix_rounds, guidance_carry,
                                  governed_code_task_service as gcts, input_fidelity, quality_bar,
                                  test_streak)
from boss_engine.services.factory_view import GATE_LABELS
from boss_engine.services.plain_words import FAILED_WORDS

STAGE_A_PLAN = """Work packages:
- apps/api — Express API with Postgres store (new package)
- apps/web — Next.js storefront, new package
- packages/shared-types — shared TypeScript types package
Do not touch packages/legacy-tools.
"""


# ── G20: the approved plan's packages are built, or the PR says what is missing ─────────────

def test_the_plan_names_its_packages():
    assert build_coverage.components_in_text(STAGE_A_PLAN) == [
        "apps/api", "apps/web", "packages/shared-types"]


def test_work_packages_name_their_components():
    pk = ('```json\n{"packages": [{"name": "scaffold", "owns": ["package.json"]},'
          ' {"name": "web", "owns": ["apps/web/**"], "tests": ["apps/web/tests/**"]},'
          ' {"name": "api", "owns": ["apps/api/src/**"]}]}\n```')
    assert build_coverage.components_in_packages(pk) == ["apps/web", "apps/api"]


def test_a_list_form_work_packages_section_names_its_packages():
    """G20, the complex-app gate: WORK PACKAGES written as a list, not a JSON partition. Each
    package it names is planned; a line that leaves one alone is not."""
    pk = ("- packages/shared: the price helper both apps use\n"
          "- apps/api: the catalogue API on PostgreSQL, its migrations and seed\n"
          "- apps/web: the Next.js storefront\n"
          "- apps/admin: existing, untouched\n")
    assert build_coverage.components_in_packages(pk) == ["packages/shared", "apps/api", "apps/web"]
    fixture = (Path(__file__).resolve().parents[2] / "tests" / "e2e" / "fixtures"
               / "complex-retail" / "design.txt").read_text()
    section = fixture.split("=== WORK PACKAGES ===", 1)[1]
    assert "apps/web" in build_coverage.planned_components({"packages": section})


def test_a_missing_planned_package_fails_with_its_name(tmp_path: Path):
    (tmp_path / "apps/api/src").mkdir(parents=True)
    (tmp_path / "apps/api/src/index.ts").write_text("x")
    (tmp_path / "apps/web/node_modules/x").mkdir(parents=True)   # installs are not the package
    (tmp_path / "apps/web/node_modules/x/i.js").write_text("x")
    rec = build_coverage.check(tmp_path, ["apps/api", "apps/web", "packages/shared-types"])
    assert rec["ok"] is False
    assert rec["missing"] == ["apps/web", "packages/shared-types"]
    assert rec["words"] == "missing: apps/web, packages/shared-types"
    brief = build_coverage.repair_brief(rec)
    assert "apps/web" in brief and "IS in scope" in brief


def test_the_gate_blocks_at_every_bar_and_is_labelled():
    g = build_coverage.GATE
    for bar in quality_bar.PRESETS:
        assert quality_bar.gate_blocks(g, bar)
    assert g in GATE_LABELS and g in FAILED_WORDS
    assert g in gcts._CONVERGEABLE, "the fix round must get the missing packages as its brief"


def test_the_pipeline_judges_it_every_round_and_says_it_on_the_draft_pr():
    src = inspect.getsource(gcts)
    assert src.count("_judge_plan_complete()") >= 2, "judged at first and after each fix round"
    assert "_details[_build_coverage.GATE]" in src, "the checks-failing PR names what is missing"
    assert "finding_bits.insert(0, _build_coverage.repair_brief(_coverage_record))" in src
    assert "_build_coverage.repair_brief(_coverage_record)" in src.split(
        "_repair_note = (")[1][:4000], "the repair round's note names the missing packages"


def test_the_plan_follows_every_continuation_of_the_lineage():
    src = inspect.getsource(code_task_service.start_code_task)
    assert "_carry_plan_scope(connection, run_finalize, instructions)" in src


class _Conn:
    def __init__(self, parent):
        self.parent = parent

    def begin_nested(self):
        import contextlib
        return contextlib.nullcontext()

    def execute(self, *_a, **_k):
        parent = self.parent

        class _R:
            def mappings(self):
                return self

            def first(self):
                return parent
        return _R()


def test_a_follow_up_scoped_to_findings_still_carries_the_planned_packages():
    parent = {"finalize_ctx": json.dumps({}),
              "state": json.dumps({"design": {"plan": STAGE_A_PLAN}})}
    fin = {"parent_run_id": "crun_parent", "instructions_are_findings": True}
    code_task_service._carry_plan_scope(_Conn(parent), fin, "Fix these findings: R-3, R-5")
    assert fin[build_coverage.KEY] == ["apps/api", "apps/web", "packages/shared-types"]



#: The complex_app tier's brief, word for word (tests/e2e/gate/complex_app.py).
COMPLEX_APP_BRIEF = (
    "Build Lumen Market, an npm-workspaces monorepo with three packages: apps/api (a Node "
    "API on PostgreSQL with numbered migrations in db/migrations and seed data in "
    "db/seed), apps/web (a Next.js storefront that renders the catalogue at /) and "
    "packages/shared (formatPrice, used by both). Unit tests under node --test against "
    "the build's PostgreSQL; browser tests under Playwright in e2e/. A root "
    "boss.preview.command migrates, seeds, starts the API and then the storefront on $PORT.")


def test_a_brief_with_no_design_stage_is_the_plan(tmp_path: Path):
    """G20, the complex-app gate: a risk-tier-1 build has no design stage and, on a one-stream
    host, no light plan, so the brief's own package list is the only plan. Built without
    apps/web, plan_complete fails with "missing: apps/web"."""
    fin: dict = {}
    code_task_service._carry_plan_scope(None, fin, COMPLEX_APP_BRIEF)
    assert fin[build_coverage.KEY] == ["apps/api", "apps/web", "packages/shared"]
    for pkg in ("apps/api/src", "packages/shared/src"):
        (tmp_path / pkg).mkdir(parents=True)
        (tmp_path / pkg / "index.mjs").write_text("x")
    rec = build_coverage.check(tmp_path, fin[build_coverage.KEY], [])
    assert rec["ok"] is False and rec["missing"] == ["apps/web"]
    assert "missing: apps/web" in json.dumps(rec)


def test_a_brief_that_removes_or_leaves_a_package_does_not_plan_it():
    fin: dict = {}
    code_task_service._carry_plan_scope(
        None, fin, "Remove apps/legacy.\nAdd a route to apps/api.\nLeave apps/admin alone.")
    assert fin[build_coverage.KEY] == ["apps/api"]


def test_findings_are_not_a_brief_that_plans_packages():
    fin = {"instructions_are_findings": True}
    code_task_service._carry_plan_scope(None, fin, "Create apps/web/page.tsx (R-3)")
    assert build_coverage.KEY not in fin


def test_the_light_plan_keeps_a_list_form_partition_as_the_plan_scope():
    """The scripted engine answers the light-plan stage with the fixture's design, whose WORK
    PACKAGES are a list: parse_packages reads nothing from it, and the light plan used to drop
    it, so plan_complete had no plan."""
    from boss_engine.services import governed_code_task_service as g

    fixture = (Path(__file__).resolve().parents[2] / "tests" / "e2e" / "fixtures"
               / "complex-retail" / "design.txt").read_text()
    parts = g._split_design(fixture)
    assert "apps/web" in build_coverage.components_in_packages(parts["packages"])
    src = inspect.getsource(g)
    assert "_build_coverage.components_in_packages(\n" in src

# ── G27: a removal is executed as stated, never read as a dependency fix ────────────────────

@pytest.mark.parametrize("text,want", [
    ("Remove package-lock.json (no template commits one).", ["package-lock.json"]),
    ("remove the stray package-lock.json and boss-template-junit.xml files",
     ["package-lock.json", "boss-template-junit.xml"]),
    ("Untrack boss.preview.app, plus package-lock.json", ["boss.preview.app", "package-lock.json"]),
    ("delete `.env.local` from the repo", [".env.local"]),
    ("Remove the debug log in server.ts", []),
    ("remove the dependency on lodash in package.json", []),
])
def test_removal_targets_are_the_verbs_direct_objects(text, want):
    assert build_coverage.removal_targets(text) == want


def test_a_lockfile_told_to_be_removed_is_not_a_remediation_input(tmp_path: Path):
    (tmp_path / "package-lock.json").write_text("{}")
    brief = ("Fix the stray files: remove package-lock.json, then write the result to "
             "out/report.json")
    assert input_fidelity.infer(brief, tmp_path) is None


def test_a_removal_still_present_fails_the_gate(tmp_path: Path):
    (tmp_path / "package-lock.json").write_text("{}")
    rec = build_coverage.check(tmp_path, [], ["package-lock.json"])
    assert rec["ok"] is False and rec["still_present"] == ["package-lock.json"]
    assert "NOT a dependency or lockfile fix" in build_coverage.repair_brief(rec)


def test_a_retry_note_that_says_remove_gets_the_removal_rule():
    src = inspect.getsource(code_task_service.retry_code_task)
    assert "_build_coverage.removal_targets(fix_note)" in src
    assert "_build_coverage.removal_rule(_removals)" in src


# ── long fix lists are split into rounds and tracked per item ───────────────────────────────

NOTE = "Priority order, push after each:\n" + "\n".join(f"{i}. item {i}" for i in range(1, 13))


def test_a_long_note_is_split_to_fit_the_stage_budget():
    q = fix_rounds.plan(NOTE, 25)
    assert q is not None and q["size"] == 5 and q["rounds"] == 3
    assert [i["round"] for i in q["items"]] == [1] * 5 + [2] * 5 + [3] * 2
    note = fix_rounds.note_for(q)
    assert "FIX ROUND 1 OF 3" in note and "5. item 5" in note and "6. item 6" not in note
    assert "Priority order" in note and "Do NOT start them" in note
    assert fix_rounds.plan("1. a\n2. b", 25) is None, "a short list is one round"


def test_a_bigger_budget_carries_more_items():
    assert fix_rounds.round_size(45) > fix_rounds.round_size(25)


def test_each_item_is_tracked_and_a_red_round_carries_its_items_first():
    q = fix_rounds.plan(NOTE, 25)
    q2 = fix_rounds.advance(q, passed=False)
    assert q2["round"] == 2 and not q2.get("finished")
    r2 = fix_rounds.round_items(q2)
    assert [i["n"] for i in r2][:5] == [1, 2, 3, 4, 5], "the not-done items go first"
    q3 = fix_rounds.advance(q2, passed=True)
    q4 = fix_rounds.advance(q3, passed=True)
    assert q4["finished"] is True
    assert fix_rounds.summary(q4)["done"] == 12


def test_the_pipeline_starts_the_next_round_after_the_pr():
    src = inspect.getsource(gcts)
    assert "_fix_rounds.start_next_round(" in src
    src = inspect.getsource(code_task_service.retry_code_task)
    assert "_fix_rounds.plan(fix_note" in src and "_fix_rounds.KEY: _queue" in src


# ── G28: the operator's guidance is carried by every automatic attempt ──────────────────────

def test_guidance_in_force_holds_fix_notes_and_steers():
    fctx = {guidance_carry.KEY: [guidance_carry.entry("build apps/web first", source="fix_note")],
            "applied_guidance": [{"text": "not a remediation", "actor": "owner"}]}
    got = guidance_carry.in_force(fctx, parent_run_id="crun_x")
    assert [e["text"] for e in got] == ["build apps/web first", "not a remediation"]
    block = guidance_carry.block(got)
    assert block.startswith(guidance_carry.HEADER)
    assert "build apps/web first" in block and "not a remediation" in block


def test_an_automatic_retry_carries_the_guidance_into_its_brief():
    src = inspect.getsource(code_task_service.retry_code_task)
    assert "_guidance.in_force(fctx_prev" in src
    assert "_guidance.block(_in_force" in src and "automatic or _queue is not None" in src
    assert "fb.append(_carried_block)" in src
    assert "_guidance.KEY: _in_force" in src
    assert '"by": "boss" if automatic else "operator"' in src


# ── a test gate red N rounds in a row gets a diagnosis ──────────────────────────────────────

def _chain(n: int, gate: str = "written_tests_pass") -> dict:
    runs = {}
    for i in range(n):
        runs[f"r{i}"] = {"id": f"r{i}", "status": "blocked",
                         "finalize_ctx": {"failing_gates": [gate],
                                          **({"parent_run_id": f"r{i + 1}"} if i + 1 < n else {})}}
    return runs


def test_the_streak_counts_consecutive_red_attempts():
    runs = _chain(9)
    assert test_streak.streak(runs.get, "r0") == ("written_tests_pass", 9)
    runs["r3"]["finalize_ctx"]["failing_gates"] = ["code_review_passed"]
    assert test_streak.streak(runs.get, "r0") == ("written_tests_pass", 3)
    assert test_streak.streak({"a": {"finalize_ctx": {}}}.get, "a") == (None, 0)


def test_the_diagnosis_asks_which_side_is_wrong():
    brief = test_streak.diagnosis_brief("written_tests_pass", 9)
    for word in ("TEST WRONG", "CODE WRONG", "ENVIRONMENT", "DIAGNOSIS:"):
        assert word in brief


def test_retry_runs_a_diagnosis_then_stops_blind_automatic_retries():
    src = inspect.getsource(code_task_service.retry_code_task)
    assert "_test_streak.streak(" in src
    assert "_streak_n >= _test_streak.DIAGNOSE_AT" in src
    assert "_streak_n >= _test_streak.STOP_AT" in src and "raise RetryNeedsPerson" in src
    assert test_streak.DIAGNOSE_AT < test_streak.STOP_AT


# ── the retry ceiling is a next step, not a dead end ────────────────────────────────────────

def test_the_ceiling_offers_continue_as_a_new_build_on_the_branch():
    exc = code_task_service.RetryCeilingReached("retry ceiling reached", run_id="crun_1",
                                                root="crun_0", attempts=10)
    assert isinstance(exc, code_task_service.RetryRefused)
    offer = exc.offer
    assert offer["action"] == "continue_as_new" and offer["body"]["continue_as_new"] is True
    assert offer["branch"] == "boss/code/crun_0"


def test_only_a_caller_that_is_not_boss_can_continue():
    src = inspect.getsource(code_task_service.retry_code_task)
    assert "(continue_as_new and not automatic)" in src
    assert "attempt - _ceiling_base > attempt_ceiling" in src
    assert "CEILING_BASE_KEY: _ceiling_base" in src
