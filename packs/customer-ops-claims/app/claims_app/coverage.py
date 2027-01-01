"""Policy and coverage lookup against the policy-admin connector (the insurance mock by default;
a real policy-admin system is one connector behind the same contract).

Coverage is a FACT sheet, not a decision: whether the policy was in force on the loss date,
whether the cause is one the product covers, the sum insured and the excess. A claim whose
coverage is not clean goes to the coverage-review queue, and a person confirms or declines."""
from __future__ import annotations

from datetime import date
from typing import Any, Optional

from boss_engine.connectors.packs import OperationFailed, create_connector

#: product -> the causes of loss it covers (the pack's default wording; synthetic).
COVERED_CAUSES: dict[str, tuple[str, ...]] = {
    "home": ("water_damage", "storm", "theft", "fire"),
    "motor": ("collision", "theft", "storm", "glass", "fire"),
    "travel": ("lost_luggage", "theft", "medical_expenses", "trip_cancellation"),
    "term_life": ("death",),
}
CAUSES = tuple(sorted({c for causes in COVERED_CAUSES.values() for c in causes}))


class PolicyNotFound(LookupError):
    pass


class PolicyAdmin:
    """The pack's door to the policy-admin connector (boss_engine.connectors.packs)."""

    def __init__(self, connector_key: str = "mock_insurance_policy_admin", seed: int = 42,
                 config: Optional[dict[str, Any]] = None):
        self.connector = create_connector(connector_key, config, seed=seed)

    def policy(self, policy_id: str) -> dict[str, Any]:
        try:
            return self.connector.call("get_policy", policy_id=str(policy_id).strip())
        except OperationFailed as error:
            if error.code == "not_found":
                raise PolicyNotFound(str(policy_id)) from None
            raise

    def search(self, query: str) -> list[dict[str, Any]]:
        return self.connector.call("search_policies", query=query)

    def policies(self) -> list[dict[str, Any]]:
        return self.connector.call("list_policies")

    def prior_claims(self, policy_id: str) -> list[dict[str, Any]]:
        return self.connector.call("list_claims", policy_id=policy_id)


def _day(value: str) -> date:
    return date.fromisoformat(str(value)[:10])


def assess_coverage(policy: dict[str, Any], *, loss_date: str, cause: str,
                    excess_by_product: dict[str, float]) -> dict[str, Any]:
    loss = _day(loss_date)
    start, end = _day(policy["start_at"]), _day(policy["end_at"])
    in_period = start <= loss <= end
    active = policy["status"] == "active"
    covered = cause in COVERED_CAUSES.get(policy["product"], ())
    notes = []
    if not active:
        notes.append(f"policy status is {policy['status']}")
    if not in_period:
        notes.append(f"loss date {loss.isoformat()} is outside the policy period "
                     f"{start.isoformat()} to {end.isoformat()}")
    if not covered:
        notes.append(f"{cause.replace('_', ' ')} is not a cause the {policy['product']} "
                     "product covers")
    return {
        "policy_id": policy["id"],
        "product": policy["product"],
        "policy_status": policy["status"],
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "in_force": active and in_period,
        "cause_covered": covered,
        "clean": active and in_period and covered,
        "sum_insured_minor": int(policy["sum_insured_minor"]),
        "excess_minor": int(round(float(excess_by_product.get(policy["product"], 0)) * 100)),
        "notes": notes,
        "confirmed_by": None,
    }
