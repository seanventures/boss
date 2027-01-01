"""The customer status projection (`customer-status/v1`, docs/packs/CUSTOMER-STATUS.md): what
the shared customer status portal shows a cardholder about their dispute.

It is a PROJECTION, never the dispute itself: no internal notes, no staff names, no evidence
content, no approval internals, no network ids. A cardholder reaches it with the dispute's
reference plus the access code they were given at intake (only its hash is stored). A wrong
code and an unknown reference answer the same 404, so the API is no oracle for references.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Any, Optional

FORMAT = "customer-status/v1"

#: state -> (status label, what the customer is told, which step is current)
_STATE_COPY: dict[str, tuple[str, str, str]] = {
    "submitted": ("Received", "We have your dispute and will start reviewing it shortly.",
                  "received"),
    "in_review": ("Under review", "We are reviewing your dispute and the evidence you sent.",
                  "review"),
    "chargeback_filed": ("With the card network", "We have raised your dispute with the card "
                         "network. The merchant has a fixed time to respond.", "network"),
    "represented": ("Merchant responded", "The merchant has responded. The card network is "
                    "reviewing both sides.", "merchant_response"),
    "closed_won": ("Resolved in your favour", "Your dispute is resolved in your favour. The "
                   "credit on your account is final.", "resolved"),
    "closed_lost": ("Resolved", "Your dispute was resolved in the merchant's favour. We have "
                    "written to you with the reasons.", "resolved"),
    "rejected": ("Closed", "We could not raise this dispute. We have written to you with the "
                 "reasons.", "resolved"),
    "withdrawn": ("Withdrawn", "This dispute was withdrawn.", "resolved"),
}

STEPS = (("received", "Received"), ("review", "Under review"),
         ("network", "With the card network"), ("merchant_response", "Merchant response"),
         ("resolved", "Resolved"))

_OUTCOME = {"closed_won": "in_your_favour", "closed_lost": "not_in_your_favour",
            "rejected": "not_eligible", "withdrawn": "withdrawn"}


def hash_code(code: str) -> str:
    return hashlib.sha256(("disputes-status:" + code.strip().upper()).encode()).hexdigest()


def code_matches(dispute: dict[str, Any], code: Optional[str]) -> bool:
    stored = (dispute.get("portal") or {}).get("code_hash") or ""
    return bool(code) and bool(stored) and hmac.compare_digest(stored, hash_code(code or ""))


def _step_times(dispute: dict[str, Any]) -> dict[str, Optional[str]]:
    times: dict[str, Optional[str]] = {"received": dispute["submitted_at"]}
    for entry in dispute.get("history") or []:
        step = _STATE_COPY.get(entry["to"], (None, None, None))[2]
        if step and step not in times:
            times[step] = entry["at"]
    return times


def project(dispute: dict[str, Any]) -> dict[str, Any]:
    label, message, current = _STATE_COPY[dispute["state"]]
    order = [k for k, _ in STEPS]
    times = _step_times(dispute)
    steps = []
    for key, step_label in STEPS:
        if dispute["state"] in ("rejected", "withdrawn") and key in ("network",
                                                                     "merchant_response"):
            continue
        idx, cur = order.index(key), order.index(current)
        state = "done" if idx < cur or (key == current and key == "resolved") else (
            "current" if key == current else "upcoming")
        steps.append({"key": key, "label": step_label, "state": state,
                      "at": times.get(key) if state != "upcoming" else None})
    credit = dispute.get("provisional_credit") or {}
    txn = dispute["transaction"]
    return {
        "format": FORMAT,
        "pack": "customer-ops-disputes",
        "kind": "card_dispute",
        "reference": dispute["id"],
        "title": f"Card payment to {txn['counterparty']}",
        "opened_at": dispute["submitted_at"],
        "updated_at": dispute["updated_at"],
        "status": {"code": dispute["state"], "label": label, "message": message,
                   "closed": dispute["state"] in _OUTCOME},
        "outcome": _OUTCOME.get(dispute["state"]),
        "steps": steps,
        "expected_by": (dispute.get("sla") or {}).get("resolution", {}).get("due"),
        "amounts": {
            "disputed": {"minor": txn["amount_minor"], "currency": txn["currency"]},
            "provisional_credit": ({"minor": credit["amount_minor"],
                                    "currency": credit["currency"],
                                    "status": credit["status"]}
                                   if credit.get("status") in ("credited", "final", "reversed")
                                   else None),
        },
        "next_step": _next_step(dispute),
    }


def _next_step(dispute: dict[str, Any]) -> Optional[str]:
    state = dispute["state"]
    if state in ("submitted", "in_review"):
        return "You can add receipts or messages with the merchant to support your dispute."
    if state in ("chargeback_filed", "represented"):
        return "Nothing to do now. We will tell you when the card network decides."
    return None
