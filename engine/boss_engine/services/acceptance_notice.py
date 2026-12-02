"""THE ACCEPTANCE VERDICT ON THE PRODUCTION CARD (PR #439 review).

The live proof of "Onboard a config file" (video 2, round 3) ended Acceptance "not met" and the
production card asked "Production — <run>" with nothing about it: a person approved production
without being told the run's own acceptance check had gaps.

So every approval card a workflow run raises after its Acceptance step carries that check's
verdict (`recommendation["acceptance"]`): Met, or Not met · N gaps, and the run whose report
says which. When it is not met, approving is a person's stated decision — the same rule as a
merge with checks failing or a release with unreviewed commits: the approval must be sent
forced, with the person's words (decisions.transition refuses anything else), and the card
draws the acknowledgement before its Approve.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional

KEY = "acceptance"
#: Item states that are a gap on the card: not shown to be met.
_GAP_STATES = ("missing", "partial", "unjudged", "human")


class AcceptanceNotMetRefused(Exception):
    """An approval of a card whose run's Acceptance check is not met, without the person's
    acknowledgement."""


def _counts(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {}
    return dict(value) if isinstance(value, Mapping) else {}


def gaps_of(counts: Mapping[str, Any]) -> int:
    return sum(int(counts.get(k) or 0) for k in _GAP_STATES)


def notice(verdict: Any, counts: Mapping[str, Any], *, workflow_run_id: str,
           check_id: Optional[str] = None) -> dict:
    """The card's acceptance fact: {verdict, met, gaps, words, workflow_run_id, check_id}."""
    v = str(verdict or "not_run")
    met = v == "met"
    gaps = 0 if met else gaps_of(counts)
    if met:
        words = "Met"
    elif v in ("not_run", "no_items"):
        words = "Not checked"
    else:
        words = f"Not met · {gaps} gap{'s' if gaps != 1 else ''}"
    return {"verdict": v, "met": met, "gaps": gaps, "words": words,
            "needs_ack": v == "not_met", "workflow_run_id": workflow_run_id,
            **({"check_id": check_id} if check_id else {})}


def for_run(connection: Any, workflow_run_id: Optional[str]) -> Optional[dict]:
    """The run's latest Acceptance check as a card fact, or None when it has none. Never
    raises."""
    if not workflow_run_id:
        return None
    try:
        from sqlalchemy import text

        with connection.begin_nested():
            row = connection.execute(text(
                "SELECT id, verdict, counts FROM acceptance_checks WHERE workflow_run_id = :r "
                "ORDER BY created_at DESC, id DESC LIMIT 1"),
                {"r": str(workflow_run_id)}).mappings().first()
    except Exception:  # noqa: BLE001 — no check readable: the card says nothing about it
        return None
    if row is None:
        return None
    return notice(row["verdict"], _counts(row["counts"]), workflow_run_id=str(workflow_run_id),
                  check_id=str(row["id"]))


def of_recommendation(recommendation: Any) -> Optional[dict]:
    rec = recommendation
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            return None
    found = (rec or {}).get(KEY) if isinstance(rec, Mapping) else None
    return dict(found) if isinstance(found, Mapping) else None


def needs_ack(recommendation: Any) -> bool:
    found = of_recommendation(recommendation)
    return bool(found and found.get("needs_ack"))


def refuse_approval(recommendation: Any, *, force: bool, note: Optional[str]) -> None:
    """Raise AcceptanceNotMetRefused unless a not-met card is approved with the person's
    acknowledgement (forced, with their words)."""
    found = of_recommendation(recommendation)
    if not found or not found.get("needs_ack"):
        return
    if force and str(note or "").strip():
        return
    raise AcceptanceNotMetRefused(
        f"This run's Acceptance check is not met ({found.get('words')}). Read the gaps in the "
        "run report, then approve with your acknowledgement on this card, or reject it.")
