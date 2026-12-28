"""THE ONE ANSWER TO "DID THIS BUILD PASS ITS GATES?" (G22, marquee-retail 2026-12-27).

crun_831826f9 finished with its final verify red (tests_passed=false, 19 tests refused) and a
pull request opened with its checks failing. A retry of it was then refused with "This build
already completed and passed its gates" — because the refusal read only `failing_gates` and
`advisory_failing_gates`, while the checks-failing terminal records its gates under
`checks_failing` and `unresolved_dissent`. Three paths wrote the verdict under four keys, and
every reader picked its own subset (code_task_service._prior_failing_gates knew three of them,
refuse_finished_retry two, factory_view._retry_offer two).

So every surface that says a build passed — the retry refusal, the Retry offer on the card, the
delivery-only retry, the work item's "done", the PR body's checks — asks THIS module, which
reads every key a gate verdict is ever written under:

  * finalize_ctx.failing_gates           — a run parked at awaiting_gate_override / repairing;
  * finalize_ctx.advisory_failing_gates  — an advisory pass that shipped with failing checks;
  * finalize_ctx.checks_failing.gates    — the PR opened with its checks failing;
  * finalize_ctx/state.unresolved_dissent.unresolved_gates — shipped with dissent;
  * state.checks_failing                 — the same record on the evidence;
  * the run's quality_gates row (gates_failed / status) when a connection is given.

`passed_words()` is the only place the sentence "passed its gates" may be produced; a test
(test_gate_truth_one_source) fails any other module that writes it.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Mapping, Optional

#: The sentence, said only when it is true (see passed_words).
PASSED = "passed its gates"


def _j(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value or "null")
        except ValueError:
            return None
    return value


def _names(value: Any) -> list[str]:
    value = _j(value)
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for g in value:
        if isinstance(g, Mapping):
            g = g.get("gate")
        g = str(g or "").strip()
        if g:
            out.append(g)
    return out


def _checks_gates(record: Any) -> list[str]:
    record = _j(record)
    if not isinstance(record, Mapping):
        return []
    return _names(record.get("gates"))


def _quality_gate_failed(connection: Any, run_id: str) -> list[str]:
    if (connection is None or not run_id or not hasattr(connection, "execute")
            or hasattr(connection, "get_run")):
        return []
    try:
        from sqlalchemy import text

        with connection.begin_nested():
            row = connection.execute(text(
                "SELECT status, gates_failed FROM quality_gates WHERE code_task_run_id = :r "
                "ORDER BY created_at DESC LIMIT 1"), {"r": run_id}).mappings().first()
    except Exception:  # noqa: BLE001 — an unreadable row never invents a pass or a failure
        return []
    if not row:
        return []
    failed = _names(row.get("gates_failed"))
    if not failed and str(row.get("status") or "") == "fail":
        failed = ["quality_gate"]
    return failed


def failing_gates(run: Optional[Mapping[str, Any]], connection: Any = None) -> list[str]:
    """Every gate any path recorded as failing for `run` (a code_task_runs row, or a mapping
    with `finalize_ctx` / `state`), in first-seen order. [] means no record of a failure."""
    if not isinstance(run, Mapping):
        return []
    fctx = _j(run.get("finalize_ctx")) or {}
    state = _j(run.get("state")) or {}
    if not isinstance(fctx, Mapping):
        fctx = {}
    if not isinstance(state, Mapping):
        state = {}
    found: list[str] = []

    def add(names: Iterable[str]) -> None:
        for n in names:
            if n not in found:
                found.append(n)

    add(_names(fctx.get("failing_gates")))
    add(_names(fctx.get("advisory_failing_gates")))
    add(_checks_gates(fctx.get("checks_failing")))
    add(_checks_gates(state.get("checks_failing")))
    for src in (fctx.get("unresolved_dissent"), state.get("unresolved_dissent")):
        src = _j(src)
        if isinstance(src, Mapping):
            add(_names(src.get("unresolved_gates")))
    if connection is not None and run.get("id"):
        add(_quality_gate_failed(connection, str(run["id"])))
    return found


def passed(run: Optional[Mapping[str, Any]], connection: Any = None) -> bool:
    """True only for a COMPLETED run with no recorded failing gate anywhere."""
    if not isinstance(run, Mapping) or str(run.get("status") or "") != "completed":
        return False
    return not failing_gates(run, connection)


def passed_words(run: Optional[Mapping[str, Any]], connection: Any = None) -> Optional[str]:
    """"passed its gates" when that is true of `run`, else None. The ONLY producer of it."""
    return PASSED if passed(run, connection) else None


def failing_words(gates: Iterable[str]) -> str:
    """"its checks failed: written_tests_pass, app_serves" — what a surface says instead."""
    gates = [str(g) for g in gates if g]
    try:
        from .plain_words import gate_words  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        gate_words = None
    said = []
    for g in gates[:6]:
        try:
            said.append(gate_words(g) if gate_words else g)
        except Exception:  # noqa: BLE001
            said.append(g)
    return "its checks failed: " + (", ".join(said) or "see the run")


__all__ = ["PASSED", "failing_gates", "failing_words", "passed", "passed_words"]
