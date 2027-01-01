"""Wiring the investigator into case-core's state machine, as guards only.

case-core owns every state change (``CaseCore``: "the one place a state changes"); the other
streams refuse a move by registering a guard — ``fn(record, ctx) -> Optional[str]``, a reason
to refuse or None (``case_mgmt.statemachine.StateMachine.add_guard``). The investigator adds:

  * on ``propose``: every screening hit dispositioned ("2 screening hits need a disposition",
    AT-13); with a sanctions true match, only a SAR/STR or exit outcome (AT-14); and, unless
    turned off, an accepted narrative with no unsupported sentence (SPEC §4.2 guard);
  * on ``approve``: anyone who edited or accepted the narrative is a maker and cannot approve
    (AT-11) — read from the narrative versions, so it holds even if nobody copied the editor
    onto the case row.

The guards only READ; they never write the case. Duck-typed on ``record.case_id``,
``ctx.payload`` and ``ctx.actor.id`` so this module needs no import of case-core.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

Guard = Callable[[Any, Any], Optional[str]]


def propose_guard(investigator: Any, *, require_narrative: bool = True) -> Guard:
    def guard(case: Any, ctx: Any) -> Optional[str]:
        screening = investigator.screening.proposal_guard(case.case_id)
        if screening["blockers"]:
            return "; ".join(screening["blockers"])
        allowed = screening["allowed_outcomes"]
        outcome = (getattr(ctx, "payload", None) or {}).get("outcome")
        if allowed is not None and outcome not in allowed:
            return ("a sanctions true match is on this case: the outcome can only be "
                    + ", ".join(allowed) + " (or escalate the case to the MLRO)")
        if require_narrative and not investigator.narrative.attachable(case.case_id):
            return ("the narrative must be accepted, with no unsupported sentence, before a "
                    "decision is proposed")
        return None
    return guard


def approve_guard(investigator: Any) -> Guard:
    def guard(case: Any, ctx: Any) -> Optional[str]:
        uid = str(getattr(ctx.actor, "id", ""))
        editors = {e.partition(":")[2] or e for e in investigator.narrative.editors(case.case_id)}
        if uid in editors:
            return "You are the maker: a narrative editor counts as a maker"
        return None
    return guard


def attach(case_machine: Any, investigator: Any, *, require_narrative: bool = True) -> None:
    """Register the investigator's guards on case-core's case machine."""
    case_machine.add_guard("propose", propose_guard(investigator,
                                                    require_narrative=require_narrative))
    case_machine.add_guard("approve", approve_guard(investigator))


__all__ = ["approve_guard", "attach", "propose_guard"]
