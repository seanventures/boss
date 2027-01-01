"""The customer-facing claim status: the projection the shared status portal (feat/p4-portal)
and notifications read. Contract: contracts/claim-status.v1.json, docs/portal-status-api.md.

What a customer sees is a short list of stages in plain words. What they never see: fraud
flags or scores, a special-investigations referral, reserves, approval limits, internal notes,
staff identities beyond a first name, or the payee account beyond its last four digits."""
from __future__ import annotations

from typing import Any

CONTRACT = "claim-status/v1"

#: customer stage -> what the portal shows, and the next step in the customer's words.
STAGES: dict[str, tuple[str, str]] = {
    "received": ("We have your claim",
                 "We are checking your policy and will contact you soon."),
    "assigned": ("An adjuster is handling your claim",
                 "Your adjuster will contact you to talk through what happened."),
    "in_review": ("We are reviewing your claim",
                  "We will tell you as soon as we have a decision."),
    "awaiting_documents": ("We need something from you",
                           "Please upload the documents listed below."),
    "payment_on_the_way": ("Your payment is on its way",
                           "Payments usually arrive within 3 working days."),
    "paid": ("Your claim is paid", "Nothing more is needed from you."),
    "closed_declined": ("Your claim is closed",
                        "We have written to you with the reasons. You can ask us to review "
                        "the decision."),
    "closed_withdrawn": ("Your claim is withdrawn", "Nothing more is needed from you."),
}


def customer_stage(claim: dict[str, Any]) -> str:
    state = claim["state"]
    if state == "triaged":
        return "received"
    if state == "assigned":
        return "assigned"
    if state in ("in_progress", "referred_siu"):     # a referral is never shown as such
        return "awaiting_documents" if claim.get("documents_requested") else "in_review"
    if state == "payment_pending":
        return "payment_on_the_way"
    if state == "settled":
        return "paid"
    if state == "declined":
        return "closed_declined"
    return "closed_withdrawn"


def _mask(account: str) -> str:
    tail = str(account or "")[-4:]
    return f"•••• {tail}" if tail else ""


def claim_status(claim: dict[str, Any], payouts: list[dict[str, Any]],
                 documents: list[dict[str, Any]], timeline: list[dict[str, Any]]
                 ) -> dict[str, Any]:
    stage = customer_stage(claim)
    label, next_step = STAGES[stage]
    shown_payments = [
        {"amount_minor": p["amount_minor"], "currency": p["currency"],
         "status": {"submitted": "on_the_way", "settled": "paid",
                    "returned": "returned", "declined": "failed"}[p["status"]],
         "to_account": _mask(p["payee_account"]), "at": p.get("settled_at") or p["created_at"]}
        for p in payouts if p["status"] in ("submitted", "settled", "returned", "declined")]
    adjuster = claim.get("assignee_first_name")
    return {
        "contract": CONTRACT,
        "claim_number": claim["number"],
        "policy_number": claim["policy_id"],
        "stage": stage,
        "stage_label": label,
        "next_step": next_step,
        "is_closed": stage in ("paid", "closed_declined", "closed_withdrawn"),
        "reported_at": claim["reported_at"],
        "updated_at": claim["updated_at"],
        "decision_expected_by": claim["sla"]["decision_due_at"],
        "adjuster_first_name": adjuster,
        "loss": {"date": claim["loss"]["date"], "cause": claim["loss"]["cause"]},
        "documents_requested": list(claim.get("documents_requested") or []),
        "documents_received": [{"kind": d["kind"], "filename": d["filename"],
                                "received_at": d["created_at"]} for d in documents],
        "payments": shown_payments,
        "timeline": timeline,
    }
