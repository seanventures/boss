"""A FILE ITS CHECKS NEVER JUDGED, SAID ON EVERY LATER CARD (BOSSAPP-1593, gap 6).

A run whose repository checker could not run here (a missing module, a download the sandbox
cannot make) has `checks_passed = None`: by design that is not a rejection, and "Checks pass?"
lets the run go on to the person's merge. But nothing after the build said so: the merge, the
staging card and the production card read as if the file had been checked. A broken
`.boss/validators.yaml` was worse: only logged.

So the build step's output carries `checks_state` / `checks_problem` (validators.checks_state,
set by workflow_capability_runner._remediation_record), and every approval card a run raises
after it carries `recommendation["validation_notice"]`: `{state, words, reason,
workflow_run_id}`. The console draws it on the card ("Not validated here: …") and on the run
page. Never raises.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

_log = logging.getLogger(__name__)

KEY = "validation_notice"

#: The card's words per state (validators.NOT_JUDGED).
WORDS = {
    "config_error": "Checker settings broken",
    "unvalidated": "Not validated here",
    "error": "Not validated",
    "unavailable": "Validation notice unavailable",
}


def _as_object(output: Any) -> dict:
    if isinstance(output, str):
        try:
            output = json.loads(output or "{}")
        except ValueError:
            return {}
    return output if isinstance(output, dict) else {}


def of_output(output: Any) -> Optional[dict]:
    """The notice for one step's output, or None when its checks judged the file (or it has
    none)."""
    if isinstance(output, str):
        try:
            output = json.loads(output or "{}")
        except ValueError:
            return None
    if not isinstance(output, dict):
        return None
    state = str(output.get("checks_state") or "")
    if state not in WORDS:
        return None
    return {"state": state, "words": WORDS[state],
            "reason": str(output.get("checks_problem") or "")[:500]}


def for_run(connection: Any, workflow_run_id: Optional[str]) -> Optional[dict]:
    """The run's latest build whose checks did not judge its file, as a card fact; None when
    every check ran (or the run has none). Never raises. FAILS CLOSED: when the run's steps
    cannot be read, the card says "Validation notice unavailable" (a production approver is
    never shown silence that only means BOSS could not look)."""
    if not workflow_run_id:
        return None
    try:
        from sqlalchemy import text

        with connection.begin_nested():
            rows = connection.execute(text(
                # Read whole, `checks_state` found in Python: run data encryption seals the
                # step output, so an in-SQL key test would read ciphertext (design §5).
                "SELECT output FROM workflow_step_runs WHERE workflow_run_id = :r "
                "ORDER BY COALESCE(completed_at, updated_at, created_at) DESC"),
                {"r": workflow_run_id}).scalars().all()
    except Exception:  # noqa: BLE001 — a card that says it could not look, never one that fails
        _log.warning("validation_notice: the checks of run %s could not be read",
                     workflow_run_id, exc_info=True)
        return {"state": "unavailable", "words": WORDS["unavailable"],
                "reason": "BOSS could not read this run's checks; open the run before approving",
                "workflow_run_id": workflow_run_id}
    latest = [o for o in (_as_object(r) for r in rows) if "checks_state" in o][:1]
    for output in latest:
        notice = of_output(output)
        if notice:
            return {**notice, "workflow_run_id": workflow_run_id}
    return None
