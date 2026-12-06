"""Every way a workflow step is leased goes through the gate guard (no database needed).

The guard (`workflow_capability_runner.gate_holds_claim`) lives in ONE place, `workflows.claim_step`,
which every claimant calls: the advancer's pass, the tick, and a worker's claim API. These tests
hold that shape — a second door that leases a step without the check is the bug coming back —
and pin the guard's rule to the gate scan's own.
"""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows

ROOT = Path(__file__).resolve().parents[2]
SOURCES = [ROOT / "engine" / "boss_engine", ROOT / "apps" / "api" / "app"]

#: Writes of `status='leased'` to a workflow step outside claim_step, each one leasing a step only
#: to FAIL it in the same breath (never executed). Anything else that leases a step is a new door.
LEASE_ONLY_TO_FAIL = {("workflow_capability_runner.py", "_count_lost_transaction")}

_LEASE_WRITE = re.compile(
    r"UPDATE\s+workflow_step_runs\s+SET\s+status\s*=\s*'leased'", re.IGNORECASE)


def _python_files():
    for base in SOURCES:
        for path in base.rglob("*.py"):
            if "node_modules" not in path.parts and "tests" not in path.parts:
                yield path


def _enclosing_functions(tree):
    spans = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spans.append((node.lineno, node.end_lineno, node.name))
    return spans


def _function_at(spans, line):
    inside = [s for s in spans if s[0] <= line <= s[1]]
    return min(inside, key=lambda s: s[1] - s[0])[2] if inside else None


def test_only_claim_step_leases_a_step_to_run_it():
    doors = []
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        if not _LEASE_WRITE.search(source):
            continue
        spans = _enclosing_functions(ast.parse(source))
        for match in _LEASE_WRITE.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            fn = _function_at(spans, line)
            if (path.name, fn) == ("workflows.py", "claim_step"):
                continue
            if (path.name, fn) in LEASE_ONLY_TO_FAIL:
                continue
            doors.append(f"{path.relative_to(ROOT)}:{line} in {fn}")
    assert not doors, (
        "a workflow step is leased outside workflows.claim_step, past the gate guard: "
        + ", ".join(doors))


def test_the_lease_only_to_fail_exception_still_fails_the_step():
    for module_name, fn in LEASE_ONLY_TO_FAIL:
        assert module_name == "workflow_capability_runner.py"
        body = inspect.getsource(getattr(runner, fn))
        assert body.index("status = 'leased'") < body.index("workflows.fail_step"), (
            f"{fn} leases a step without failing it; it now needs the gate guard")


def test_claim_step_checks_the_gate_before_it_leases():
    body = inspect.getsource(workflows.claim_step)
    guard = body.index("_runner.gate_holds_claim(")
    assert body.index("_run_row(connection, run_id, lock=True)") < guard, (
        "the guard must run with the run's row held")
    assert guard < body.index("SET status='leased'"), (
        "the guard must run before the step is leased")


def test_every_claim_step_caller_is_the_guarded_one():
    """No second `claim_step` that could skip the guard: callers name workflows' own."""
    callers = []
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"([\w.]+)\.claim_step\(", source):
            callers.append((path.name, match.group(1)))
        assert not re.search(r"^def claim_step\(", source, re.M) or path.name == "workflows.py", (
            f"{path} defines a claim_step of its own")
    assert callers, "no claim_step callers found; the scan is looking in the wrong place"
    assert {owner for _p, owner in callers} <= {"workflows", "workflow_runtime"}, callers


def test_the_runner_hands_its_gate_owner_to_every_claim():
    """The guard must decide with the owner the gate scan used, or the two could disagree and a
    step the scan let through would be held for ever."""
    for fn in (runner._advance_one_run, runner._claim_ready_steps):
        body = inspect.getsource(fn)
        for call in re.finditer(r"claim_step\((.*?)\)\n", body, re.S):
            assert "gate_owner" in call.group(1), f"{fn.__name__} claims without its gate owner"
    assert "gate_owner=_github_owner(ctx)" in inspect.getsource(runner._advance_one_run)


def test_the_pass_holds_the_run_row_from_before_the_gate_scan():
    body = inspect.getsource(runner._advance_one_run)
    lock = body.index("workflows._run_row(connection, run_id, lock=True)")
    scan = body.index("AND decision_id IS NULL")
    claim = body.index("_claim_ready_steps(connection")
    assert lock < scan < claim, "the run's row must be held from before the gate scan"


# ── the guard's rule is the gate scan's rule ──────────────────────────────────────────────────

class _Point:
    def commit(self):
        pass


class _Conn:
    def __init__(self):
        self.writes = []

    def begin_nested(self):
        return _Point()

    def execute(self, statement, params=None):
        self.writes.append((str(statement), params))


def _ready(**over):
    return {"id": "s1", "step_id": "stage", "status": "ready", "step_kind": "capability",
            "decision_id": None, **over}


def _guard(monkeypatch, subject, unfed=(), raises=None, row=None, spec_step=None, conn=None,
           waive=None):
    monkeypatch.setattr(runner, "_run_context", lambda c, r: {"run_id": r})

    def gate_subject(*_a, waived=None, **_k):
        if raises:
            raise raises
        if waive and waived is not None:
            waived.update(waive)
        return subject

    monkeypatch.setattr(runner, "_gate_subject", gate_subject)
    monkeypatch.setattr(runner, "unfed_required_inputs", lambda *a, **k: list(unfed))
    monkeypatch.setattr(runner, "release_failed_savepoint", lambda *a, **k: None)
    return runner.gate_holds_claim(conn or _Conn(), project_id="p", run_id="r",
                                   step_row=row or _ready(), spec_step=spec_step or {},
                                   default_owner="o")


def test_a_ready_step_that_needs_a_gate_is_held(monkeypatch):
    held = _guard(monkeypatch, {"key": "meeting"})
    assert held and held["decided"] and "meeting" in held["reason"]


def test_a_step_with_no_gate_is_not_held(monkeypatch):
    assert _guard(monkeypatch, None) is None


def test_a_step_whose_inputs_came_through_empty_is_left_for_the_run_to_fail(monkeypatch):
    assert _guard(monkeypatch, {"key": "meeting"}, unfed=["title"]) is None


def test_a_gate_rule_that_fails_holds_the_step(monkeypatch):
    held = _guard(monkeypatch, None, raises=RuntimeError("boom"))
    assert held and held["decided"] is False


def test_a_step_with_a_decision_or_not_ready_or_not_a_capability_is_not_rechecked(monkeypatch):
    for row in (_ready(decision_id="dec_1"), _ready(status="leased"),
                _ready(step_kind="deterministic")):
        assert _guard(monkeypatch, {"key": "meeting"}, row=row) is None


def test_a_deploy_let_through_by_the_guard_carries_the_scans_waiver_pin(monkeypatch):
    """A deploy that turned ready after the scan never got the stack-target pin the scan writes;
    without it, a target gone by execution fell through to a per-app deploy nobody approved."""
    conn = _Conn()
    deploy = {"binding": {"capability": "deploy"}}
    assert _guard(monkeypatch, None, spec_step=deploy, conn=conn,
                  waive={runner.STACK_GATE_TARGET: "stk_1"}) is None
    assert any(runner.STACK_GATE_TARGET == (p or {}).get("k") and "stk_1" in (p or {})["patch"]
               for _s, p in conn.writes), conn.writes


def test_the_pass_tells_the_claim_which_steps_its_scan_decided():
    """A held step the scan already tried is said on the run, never re-asked at once: both
    claims in the pass carry the scan's steps, and the pass clears last pass's sentence first."""
    body = inspect.getsource(runner._advance_one_run)
    calls = list(re.finditer(r"claim_ready_steps\((.*?)\)\n|claim_step\((.*?)\)\n", body, re.S))
    assert len(calls) == 2, [c.group(0) for c in calls]
    for call in calls:
        assert "gate_scanned=scanned" in (call.group(1) or call.group(2)), call.group(0)
    lock = body.index("workflows._run_row(connection, run_id, lock=True)")
    clear = body.index("workflows.GATE_HELD_PREFIX")
    scan = body.index("AND decision_id IS NULL")
    assert lock < clear < scan
    assert "gate_scanned=gate_scanned" in inspect.getsource(runner._claim_ready_steps)
    claim = inspect.getsource(workflows.claim_step)
    assert "not in scanned" in claim and "GATE_HELD_PREFIX" in claim
