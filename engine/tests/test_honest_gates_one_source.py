"""G22: a build with red checks is never said to have "passed its gates", on any surface.

crun_831826f9 (marquee-retail, 2026-12-27) finished with 19 tests refused and its PR opened with
its checks failing; its retry was refused with "This build already completed and passed its
gates". The refusal read two of the four keys a gate verdict is written under. gate_truth now
reads all of them, and every surface that says "passed" asks it.
"""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

from boss_engine.services import factory_view, gate_truth, work_items
from boss_engine.services.code_task_service import RetryRefused, refuse_finished_retry

ROOT = Path(__file__).resolve().parents[2]

#: Every way a red verdict is recorded on a completed run (the four writers).
RED_RUNS = {
    "checks_failing PR (crun_831826f9)": {
        "status": "completed",
        "finalize_ctx": {"checks_failing": {"gates": [{"gate": "written_tests_pass"}],
                                            "hard": True}},
        "state": {"tests_passed": False}},
    "shipped with dissent": {
        "status": "completed",
        "finalize_ctx": {"unresolved_dissent": {"unresolved_gates": ["written_tests_pass"]}}},
    "dissent on the evidence only": {
        "status": "completed", "finalize_ctx": {},
        "state": {"unresolved_dissent": {"unresolved_gates": ["app_serves"]}}},
    "checks_failing on the evidence only": {
        "status": "completed", "finalize_ctx": {},
        "state": {"checks_failing": {"gates": [{"gate": "nothing_broke"}]}}},
    "advisory": {"status": "completed",
                 "finalize_ctx": {"advisory_failing_gates": ["tests_strong_enough"]}},
    "parked gate": {"status": "completed", "finalize_ctx": {"failing_gates": ["consistent"]}},
    "json-encoded columns": {
        "status": "completed",
        "finalize_ctx": '{"checks_failing": {"gates": [{"gate": "written_tests_pass"}]}}'},
}
CLEAN = {"status": "completed", "finalize_ctx": {}, "state": {"tests_passed": True}}


@pytest.mark.parametrize("name", sorted(RED_RUNS))
def test_every_red_record_is_a_failure_in_the_one_source(name):
    run = RED_RUNS[name]
    assert gate_truth.failing_gates(run), name
    assert gate_truth.passed(run) is False
    assert gate_truth.passed_words(run) is None


def test_a_clean_completed_build_passed_and_only_it():
    assert gate_truth.passed(CLEAN) is True
    assert gate_truth.passed_words(CLEAN) == "passed its gates"
    # A build that did not complete never "passed", whatever its record holds.
    assert gate_truth.passed({**CLEAN, "status": "failed"}) is False


@pytest.mark.parametrize("name", sorted(RED_RUNS))
def test_a_red_build_is_never_refused_as_passed_its_gates(name):
    # The retry goes through (it is a repair): no "passed its gates" refusal.
    refuse_finished_retry(RED_RUNS[name])


def test_the_clean_build_refusal_still_says_what_to_do():
    with pytest.raises(RetryRefused) as refused:
        refuse_finished_retry(CLEAN)
    assert "passed its gates" in str(refused.value)


@pytest.mark.parametrize("name", sorted(RED_RUNS))
def test_the_card_offers_retry_on_a_red_build(name):
    ok, why = factory_view._retry_offer(RED_RUNS[name])
    assert ok is True and why is None


def test_the_card_does_not_offer_retry_on_a_clean_one():
    assert factory_view._retry_offer(CLEAN) == (False, "Already passed its checks")


def test_a_red_build_does_not_close_its_work_item():
    src = inspect.getsource(work_items.on_run_completed)
    assert "_checks_red(connection, run_id)" in src
    assert src.index("_checks_red") < src.index("complete_item(")
    assert "gate_truth.failing_gates" in inspect.getsource(work_items._checks_red)


# ── the enforcing scan: nothing else may say it ──────────────────────────────────────────────

_CLAIM = re.compile(r"passed (?:its|all its|every|all) (?:gates|checks)", re.I)
#: The one producer, and the one guarded card label (its function asks gate_truth.passed).
_ALLOWED = {"engine/boss_engine/services/gate_truth.py",
            "engine/boss_engine/services/factory_view.py"}


def _string_literals(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(
                    getattr(body[0], "value", None), ast.Constant):
                docstrings.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings:
            yield node.lineno, node.value


def test_no_surface_but_gate_truth_writes_the_passed_claim():
    offenders = []
    for base in ("engine/boss_engine", "apps/api/app", "apps/worker"):
        for path in sorted((ROOT / base).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or rel in _ALLOWED:
                continue
            try:
                for line, text in _string_literals(path):
                    if _CLAIM.search(text):
                        offenders.append(f"{rel}:{line}: {text[:80]!r}")
            except SyntaxError:
                continue
    assert not offenders, (
        "a 'passed its gates' claim outside gate_truth (ask gate_truth.passed_words): "
        + "; ".join(offenders))


def test_the_console_never_hardcodes_the_claim():
    offenders = []
    for base in ("apps/web/app", "apps/web/lib", "packages/api-client/src"):
        for path in sorted((ROOT / base).rglob("*.ts*")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or ".test." in rel or "node_modules" in rel:
                continue
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith(("*", "/*")):
                    continue        # a block comment is not a surface
                code = line.split("//", 1)[0]
                if _CLAIM.search(code):
                    offenders.append(f"{rel}:{i}")
    assert not offenders, offenders


def test_the_guarded_card_label_asks_the_one_source():
    src = inspect.getsource(factory_view._retry_offer)
    assert "gate_truth.passed(" in src
    assert "advisory_failing_gates" not in src, "the card must not keep its own subset"


def test_the_retry_refusal_asks_the_one_source():
    src = inspect.getsource(refuse_finished_retry)
    assert "gate_truth.passed_words(" in src
    assert 'fctx.get("advisory_failing_gates") or fctx.get("failing_gates")' not in src
