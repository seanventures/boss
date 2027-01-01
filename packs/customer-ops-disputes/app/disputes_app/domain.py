"""The dispute: its states, the moves between them, and who may make each move.

The bank is the card ISSUER. A cardholder (or a service rep for them) raises a dispute on a
card transaction; an analyst collects evidence and files a chargeback with the card network;
the merchant may answer with a representment before the network's deadline; the network
decides. Money (provisional credit, refund, reversal) only ever moves through an approval
(approvals/) and the payments connector (payments/).

    submitted --claim--> in_review --file_chargeback*--> chargeback_filed
        |                   |                               |  \\--record_representment--> represented
        |                   |                               |                                  |
        +--reject*/withdraw-+                               +--network_decision*--+------------+
                                                                                  v
                                                               closed_won | closed_lost

A move marked * is a decision: only a PERSON may make it, never an agent identity (the API
enforces this, not a prompt). An invalid move answers 409 with the moves that are allowed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

STATES = ("submitted", "in_review", "chargeback_filed", "represented",
          "closed_won", "closed_lost", "rejected", "withdrawn")
OPEN_STATES = ("submitted", "in_review", "chargeback_filed", "represented")
CLOSED_STATES = ("closed_won", "closed_lost", "rejected", "withdrawn")

#: action -> (from states, to state or None when the state does not change)
TRANSITIONS: dict[str, tuple[tuple[str, ...], Optional[str]]] = {
    "claim": (("submitted", "in_review"), "in_review"),
    "add_evidence": (("submitted", "in_review", "chargeback_filed", "represented"), None),
    "add_note": (OPEN_STATES + CLOSED_STATES, None),
    "file_chargeback": (("in_review",), "chargeback_filed"),
    "record_representment": (("chargeback_filed",), "represented"),
    "network_decision": (("chargeback_filed", "represented"), None),   # -> closed_won/lost
    "reject": (("submitted", "in_review"), "rejected"),
    "withdraw": (("submitted", "in_review", "chargeback_filed", "represented"), "withdrawn"),
    "propose_payment": (OPEN_STATES + ("closed_won", "closed_lost", "withdrawn", "rejected"),
                        None),
}

#: The moves only a person may make (never an agent identity).
DECISIONS = frozenset({"file_chargeback", "network_decision", "reject", "propose_payment",
                       "approve", "reject_approval"})

#: Which roles may make each move. `customer` acts only on their own dispute.
PERMISSIONS: dict[str, frozenset[str]] = {
    "intake": frozenset({"customer", "service_rep", "analyst", "supervisor", "manager"}),
    "claim": frozenset({"analyst", "supervisor", "manager"}),
    "add_evidence": frozenset({"customer", "service_rep", "analyst", "supervisor", "manager"}),
    "add_note": frozenset({"service_rep", "analyst", "supervisor", "manager", "assistant"}),
    "file_chargeback": frozenset({"analyst", "supervisor", "manager"}),
    "record_representment": frozenset({"analyst", "supervisor", "manager"}),
    "network_decision": frozenset({"analyst", "supervisor", "manager"}),
    "reject": frozenset({"analyst", "supervisor", "manager"}),
    "withdraw": frozenset({"customer", "service_rep", "analyst", "supervisor", "manager"}),
    "propose_payment": frozenset({"analyst", "supervisor", "manager"}),
    "approve": frozenset({"analyst", "supervisor", "manager"}),
    "read": frozenset({"service_rep", "analyst", "supervisor", "manager", "auditor", "admin",
                       "assistant"}),
    "sandbox_clock": frozenset({"admin"}),
}

EVIDENCE_KINDS = ("receipt", "statement", "correspondence", "cardholder_letter",
                  "proof_of_return", "merchant_response", "other")
PAYMENT_KINDS = ("provisional_credit", "refund", "reverse_credit")
CHANNELS = ("customer", "agent")


class DisputeError(Exception):
    """A refusal with a stable code and the HTTP status the API answers with."""

    def __init__(self, message: str, *, code: str, status: int = 400,
                 allowed: Optional[list[str]] = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.allowed = allowed

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.allowed is not None:
            out["allowed"] = self.allowed
        return out


@dataclass(frozen=True)
class Actor:
    id: str
    name: str
    kind: str                      # person | agent
    roles: tuple[str, ...]
    customer_id: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_person(self) -> bool:
        return self.kind == "person"

    def has(self, action: str) -> bool:
        return bool(set(self.roles) & PERMISSIONS.get(action, frozenset()))


def allowed_actions(state: str) -> list[str]:
    return sorted(a for a, (sources, _) in TRANSITIONS.items() if state in sources)


def check_move(dispute: dict[str, Any], action: str) -> Optional[str]:
    """The target state of `action` from the dispute's state, or a 409 DisputeError."""
    sources, target = TRANSITIONS[action]
    if dispute["state"] not in sources:
        raise DisputeError(
            f"a dispute that is {dispute['state']} cannot {action.replace('_', ' ')}",
            code="invalid_transition", status=409, allowed=allowed_actions(dispute["state"]))
    return target


def authorize(actor: Actor, action: str, dispute: Optional[dict[str, Any]] = None) -> None:
    """Role, person-only and own-dispute checks: one place, every route."""
    if action in DECISIONS and not actor.is_person:
        raise DisputeError(f"{action.replace('_', ' ')} is a decision a person makes; an agent "
                           "identity may draft and suggest, never decide",
                           code="agent_cannot_decide", status=403)
    if not actor.has(action):
        raise DisputeError(f"{', '.join(actor.roles) or 'no role'} may not "
                           f"{action.replace('_', ' ')}", code="forbidden", status=403)
    if ("customer" in actor.roles and dispute is not None
            and dispute.get("customer_id") != actor.customer_id):
        raise DisputeError("not found", code="not_found", status=404)
