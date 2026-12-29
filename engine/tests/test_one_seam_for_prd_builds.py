"""The one seam (G9): every path from an approved PRD decision into a build —
single code task, decomposed build, or the new staged run — goes through
`DecisionService._start_code_task_after_prd`. Found by parsing the AST of
`decisions.py`, not by grepping text, so a future caller added anywhere in the
module is caught even if it is spelled differently or wrapped in a helper.

Criterion: #4 / #6 ("the one seam" — no second routing path from a PRD decision).
"""
from __future__ import annotations

import ast
import inspect

from boss_engine.services import decisions as decisions_module

_ROUTERS = {"start_web_app_build", "start_decomposed_build", "start_code_task",
           "launch_prd_build", "staged_plan_for_decision"}


def _calls_in(node, names: set) -> list:
    """Every call to one of `names` anywhere under `node`, including inside nested
    (closure) functions — a helper defined inside a method is still that method's code."""
    calls = []
    for inner in ast.walk(node):
        if isinstance(inner, ast.Call):
            fn = inner.func
            called = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else None)
            if called in names:
                calls.append(called)
    return calls


def _top_level_functions_calling(tree: ast.Module, names: set) -> dict:
    """{qualname: [called names]} for every MODULE-LEVEL function or CLASS METHOD (not a
    function nested inside one of those — its calls are attributed to the enclosing
    function/method, since that is the code path that reaches them) that calls one of `names`."""
    found: dict = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls = _calls_in(node, names)
            if calls:
                found[node.name] = calls
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    calls = _calls_in(member, names)
                    if calls:
                        found[f"{node.name}.{member.name}"] = calls
    return found


class TestEveryPrdBuildRouterIsReachedOnlyThroughTheApprovalSeam:
    def test_start_web_app_build_and_start_decomposed_build_are_only_called_from_launch_prd_build(self):
        source = inspect.getsource(decisions_module)
        tree = ast.parse(source)
        callers = _top_level_functions_calling(tree, {"start_web_app_build", "start_decomposed_build"})
        assert callers, "expected launch_prd_build to call these routers"
        assert set(callers) == {"launch_prd_build"}, (
            f"start_web_app_build/start_decomposed_build must be called only from "
            f"launch_prd_build, not from {sorted(callers)}")

    def test_launch_prd_build_is_only_called_from_the_approval_seam(self):
        source = inspect.getsource(decisions_module)
        tree = ast.parse(source)
        callers = _top_level_functions_calling(tree, {"launch_prd_build"})
        assert callers, "expected _start_code_task_after_prd to call launch_prd_build"
        assert set(callers) == {"DecisionService._start_code_task_after_prd"}, (
            f"launch_prd_build must be called only from the approval seam, not from "
            f"{sorted(callers)}")

    def test_staged_plan_for_decision_is_called_from_the_same_seam_before_the_legacy_routers(self):
        source = inspect.getsource(decisions_module)
        tree = ast.parse(source)
        callers = _top_level_functions_calling(tree, {"staged_plan_for_decision"})
        assert set(callers) == {"DecisionService._start_code_task_after_prd"}, (
            f"staged_plan_for_decision must be called only from the approval seam, not from "
            f"{sorted(callers)}")

        seam_source = inspect.getsource(decisions_module.DecisionService._start_code_task_after_prd)
        staged_pos = seam_source.index("staged_plan_for_decision")
        launch_pos = seam_source.index("launch_prd_build(")
        assert staged_pos < launch_pos, (
            "staged_plan_for_decision must run before launch_prd_build is reached, so a "
            "2+-stage plan never also falls through to the single/decomposed build")
