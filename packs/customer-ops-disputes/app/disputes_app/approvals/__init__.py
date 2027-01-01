"""Approval limits and maker-checker for every money movement. HIGH RISK (governance).

  * Every payment (provisional credit, refund, reversal) is PROPOSED by a maker and executed
    only when a checker approves it. This is not configurable: turning it off is a code change,
    which a governed build rates tier 3.
  * The checker must be a person, must not be the maker, and must hold a role whose approval
    limit (the overlay's `limits.approval_limit_<role>_usd`) covers the amount, converted with
    `limits.fx_to_usd`. The REQUIRED role is the lowest one whose limit covers it.
  * An amount above every limit is refused at proposal: nobody in the app can approve it.
"""
from __future__ import annotations

from typing import Any, Optional

from ..config import APPROVER_ROLES, Settings
from ..domain import Actor, DisputeError


def amount_usd(amount_minor: int, currency: str, settings: Settings) -> float:
    return round(amount_minor / 100.0 * settings.fx_to_usd(currency), 2)


def required_role(usd: float, settings: Settings) -> Optional[str]:
    for role in APPROVER_ROLES:
        if usd <= settings.approval_limit_usd(role):
            return role
    return None


def actor_limit_usd(actor: Actor, settings: Settings) -> float:
    return max((settings.approval_limit_usd(r) for r in actor.roles), default=0.0)


def require_approvable(usd: float, settings: Settings) -> str:
    role = required_role(usd, settings)
    if role is None:
        top = settings.approval_limit_usd(APPROVER_ROLES[-1])
        raise DisputeError(f"{usd:,.2f} USD is above every approval limit (the highest, "
                           f"{APPROVER_ROLES[-1]}, is {top:,.2f} USD); raise the limit through "
                           "the onboarding agent or split the case", code="above_every_limit",
                           status=422)
    return role


def check_checker(actor: Actor, approval: dict[str, Any], settings: Settings) -> None:
    if not actor.is_person:
        raise DisputeError("an approval is a person's decision; an agent identity never "
                           "approves", code="agent_cannot_decide", status=403)
    if actor.id == approval["maker_id"]:
        raise DisputeError("four eyes: the maker of a payment cannot approve it",
                           code="maker_cannot_check", status=403)
    limit = actor_limit_usd(actor, settings)
    if approval["amount_usd"] > limit:
        raise DisputeError(f"{approval['amount_usd']:,.2f} USD is above your approval limit "
                           f"({limit:,.2f} USD); it needs a {approval['required_role']} or "
                           "above", code="above_your_limit", status=403)
