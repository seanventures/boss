"""The pack's synthetic data generator: a directory of role users and a worked set of disputes.

Everything is synthetic. Staff are named by role ("Analyst 1"); cardholders come from the
framework's one seeded generator (`SyntheticDataset`, test-data surnames, example.com emails);
the AI assistant is an agent identity. Disputes are created THROUGH the service — the same
rules, approvals and audit trail as real work — so a seeded sandbox is a faithful one.

    python -m disputes_app.synthetic --count 12      # seed the configured store
"""
from __future__ import annotations

import argparse
import random
from typing import Any

from .domain import DisputeError
from .network import CoreBanking

STAFF = (
    ("usr_rep1", "Service Rep 1", ["service_rep"]),
    ("usr_analyst1", "Analyst 1", ["analyst"]),
    ("usr_analyst2", "Analyst 2", ["analyst"]),
    ("usr_super1", "Supervisor 1", ["supervisor"]),
    ("usr_manager1", "Manager 1", ["manager"]),
    ("usr_auditor1", "Auditor 1", ["auditor"]),
    ("usr_admin1", "Admin 1", ["admin"]),
)
ASSISTANT = ("agt_assistant", "Disputes Assistant", ["assistant"])


def customer_user_id(customer_id: str) -> str:
    return f"usr_{customer_id}"


def seed_directory(store: Any, settings: Any) -> list[dict[str, Any]]:
    users = [{"id": i, "name": n, "kind": "person", "roles": r, "synthetic": True}
             for i, n, r in STAFF]
    users.append({"id": ASSISTANT[0], "name": ASSISTANT[1], "kind": "agent",
                  "roles": ASSISTANT[2], "synthetic": True})
    for customer in CoreBanking(settings).customers():
        users.append({"id": customer_user_id(customer["id"]), "name": customer["name"],
                      "kind": "person", "roles": ["customer"],
                      "customer_id": customer["id"], "synthetic": True})
    with store.unit() as tx:
        for user in users:
            existing = tx.get("user", user["id"])
            tx.put("user", dict(user, version=existing["version"]) if existing else user)
    return users


#: The journeys the seeded disputes are walked through (how far each one gets).
STAGES = ("submitted", "in_review", "filed", "represented", "won", "lost", "credited")


def seed_disputes(service: Any, *, count: int = 12, seed: int = 7) -> list[str]:
    """`count` disputes across the stages, deterministic for a seed. Returns their ids."""
    rng = random.Random(f"disputes-{seed}")
    core = CoreBanking(service.settings)
    candidates = []
    for customer in core.customers():
        for txn in core.disputable_transactions(customer["id"]):
            candidates.append((customer["id"], txn))
    rng.shuffle(candidates)
    codes = ["13.1", "13.3", "12.6", "10.4"]
    made: list[str] = []
    for i, (customer_id, txn) in enumerate(candidates):
        if len(made) >= count:
            break
        stage = STAGES[i % len(STAGES)]
        try:
            result = service.intake("usr_rep1", {
                "customer_id": customer_id, "transaction_id": txn["id"],
                "reason_code": codes[i % len(codes)],
                "description": "Cardholder reports a problem with this payment (synthetic).",
                "provisional_credit": stage == "credited"})
        except DisputeError:
            continue                          # outside its window, or already disputed
        dispute_id = result["dispute"]["id"]
        made.append(dispute_id)
        _walk(service, dispute_id, stage, rng)
    return made


def _walk(service: Any, dispute_id: str, stage: str, rng: random.Random) -> None:
    if stage == "submitted":
        return
    if stage == "credited":
        pending = [a for a in service.list_approvals("usr_super1")
                   if a["dispute_id"] == dispute_id]
        for approval in pending:
            approver = "usr_manager1" if approval["required_role"] == "manager" else (
                "usr_super1")
            service.approve(approver, approval["id"], "seeded")
        return
    analyst = rng.choice(["usr_analyst1", "usr_analyst2"])
    service.claim(analyst, dispute_id)
    if stage == "in_review":
        return
    service.add_evidence(analyst, dispute_id, {
        "kind": "cardholder_letter", "title": "Cardholder statement",
        "description": "Synthetic statement of what happened."})
    service.file_chargeback(analyst, dispute_id)
    if stage == "filed":
        return
    service.record_representment(analyst, dispute_id, {
        "evidence": "Merchant sent a synthetic proof of delivery."})
    if stage == "represented":
        return
    service.network_decision(analyst, dispute_id, {
        "outcome": "issuer_won" if stage == "won" else "merchant_won"})


def main() -> None:
    from .main import build_service

    parser = argparse.ArgumentParser(description="Seed the disputes app with synthetic data.")
    parser.add_argument("--count", type=int, default=12)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    service = build_service()
    made = seed_disputes(service, count=args.count, seed=args.seed)
    print(f"seeded {len(made)} synthetic disputes")


if __name__ == "__main__":
    main()
