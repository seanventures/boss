"""Mock: an insurance policy administration system (G12). Policies with endorsements and
claims basics, from the shared :class:`SyntheticDataset`. Reads answer the seeded book of
business; `add_endorsement` and `open_claim` write into this instance only (the dataset itself
stays untouched, so a fresh instance from the same seed starts from the same book)."""
from __future__ import annotations

import copy
from typing import Any, Mapping, Optional

from ..contract import (
    ConnectorSpec,
    Health,
    OperationFailed,
    OperationSpec,
    PackConnectorBase,
)
from ..registry import REGISTRY
from ..synthetic import SyntheticDataset

ENDORSEMENT_CHANGES = ("sum_insured_increase", "address_change", "add_named_driver",
                       "excess_change")


@REGISTRY.register
class InsurancePolicyAdminMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_insurance_policy_admin",
        label="Insurance policy admin (mock)",
        description="Policies, endorsements and claims basics over a seeded synthetic book of "
                    "business; writes stay inside the instance.",
        kind="mock",
        capabilities=("read", "write", "search"),
        operations=(
            OperationSpec("list_policies", "read", "The book of business.",
                          optional=("status",)),
            OperationSpec("get_policy", "read", "One policy, endorsements included.",
                          params=("policy_id",)),
            OperationSpec("search_policies", "search",
                          "Policies whose holder name contains `query` (case-insensitive).",
                          params=("query",)),
            OperationSpec("add_endorsement", "write",
                          "Endorse a policy: a change, effective on a date, with a premium delta.",
                          params=("policy_id", "change", "effective_at"),
                          optional=("premium_delta_minor",)),
            OperationSpec("open_claim", "write", "Open a claim on an active policy.",
                          params=("policy_id", "cause", "amount_claimed_minor", "opened_at")),
            OperationSpec("get_claim", "read", "One claim.", params=("claim_id",)),
            OperationSpec("list_claims", "read", "Claims, optionally for one policy.",
                          optional=("policy_id",)),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)
        # This instance's own book: the dataset deep-copied so writes never leak between
        # instances (two mocks on one seed must start equal and stay independent).
        self._policies = {p["id"]: copy.deepcopy(p) for p in self.dataset.policies}
        self._claims = {c["id"]: copy.deepcopy(c) for c in self.dataset.claims}
        self._sequence = 0

    def _policy(self, policy_id: str) -> dict[str, Any]:
        found = self._policies.get(policy_id)
        if found is None:
            raise OperationFailed(f"no policy {policy_id}", code="not_found",
                                  connector=self.spec.key)
        return found

    def op_list_policies(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        rows = sorted(self._policies.values(), key=lambda p: p["id"])
        if status:
            rows = [p for p in rows if p["status"] == status]
        return [dict(p) for p in rows]

    def op_get_policy(self, policy_id: str) -> dict[str, Any]:
        return copy.deepcopy(self._policy(policy_id))

    def op_search_policies(self, query: str) -> list[dict[str, Any]]:
        needle = str(query).strip().lower()
        if not needle:
            return []
        return [dict(p) for p in sorted(self._policies.values(), key=lambda p: p["id"])
                if needle in p["holder_name"].lower()]

    def op_add_endorsement(self, policy_id: str, change: str, effective_at: str,
                           premium_delta_minor: int = 0) -> dict[str, Any]:
        policy = self._policy(policy_id)
        if change not in ENDORSEMENT_CHANGES:
            raise OperationFailed(
                f"unknown endorsement change {change} (one of {', '.join(ENDORSEMENT_CHANGES)})",
                code="bad_request", connector=self.spec.key)
        if policy["status"] != "active":
            raise OperationFailed(f"policy {policy_id} is {policy['status']}: only an active "
                                  "policy takes an endorsement", code="invalid_transition",
                                  connector=self.spec.key)
        self._sequence += 1
        endorsement = {"id": f"{policy_id}_new{self._sequence}", "effective_at": str(effective_at),
                       "change": change, "premium_delta_minor": int(premium_delta_minor),
                       "synthetic": True}
        policy["endorsements"].append(endorsement)
        policy["annual_premium_minor"] += int(premium_delta_minor)
        return dict(endorsement)

    def op_open_claim(self, policy_id: str, cause: str, amount_claimed_minor: int,
                      opened_at: str) -> dict[str, Any]:
        policy = self._policy(policy_id)
        if policy["status"] != "active":
            raise OperationFailed(f"policy {policy_id} is {policy['status']}: a claim opens "
                                  "only on an active policy", code="invalid_transition",
                                  connector=self.spec.key)
        if int(amount_claimed_minor) <= 0:
            raise OperationFailed("amount_claimed_minor must be positive", code="bad_request",
                                  connector=self.spec.key)
        self._sequence += 1
        claim = {"id": f"clm_new_{self.seed:04d}{self._sequence:05d}", "policy_id": policy_id,
                 "opened_at": str(opened_at), "cause": str(cause),
                 "amount_claimed_minor": int(amount_claimed_minor), "status": "open",
                 "synthetic": True}
        self._claims[claim["id"]] = claim
        return dict(claim)

    def op_get_claim(self, claim_id: str) -> dict[str, Any]:
        found = self._claims.get(claim_id)
        if found is None:
            raise OperationFailed(f"no claim {claim_id}", code="not_found",
                                  connector=self.spec.key)
        return dict(found)

    def op_list_claims(self, policy_id: Optional[str] = None) -> list[dict[str, Any]]:
        rows = sorted(self._claims.values(), key=lambda c: c["id"])
        if policy_id:
            rows = [c for c in rows if c["policy_id"] == policy_id]
        return [dict(c) for c in rows]

    def health(self) -> Health:
        return Health(ok=True, detail="policy admin ready",
                      checks={"policies": len(self._policies), "claims": len(self._claims)})


__all__ = ["ENDORSEMENT_CHANGES", "InsurancePolicyAdminMock"]
