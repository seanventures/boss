"""Mock: a sandbox payment rail (G12, added for the Phase 4 customer-operations packs). Any pack
that moves money to a person — an insurance claim payout, a dispute's provisional credit or
refund — goes through this one contract, so a real rail later is one connector behind it.

    create_payout --> submitted --settle_payout--> settled
                  \\-> declined                (sandbox rules below, decided at creation)
                  submitted --return_payout--> returned

Sandbox rules (deterministic, the way card-scheme sandboxes use magic test numbers):
  * a payee account ending ``0002`` is declined (``account_closed``);
  * a payee account ending ``0003`` is declined (``payee_verification_failed``);
  * an amount above the instance's ``max_single_payout_minor`` (default 250,000,000) is declined
    (``over_rail_limit``).
Idempotency: the same ``idempotency_key`` with the same request answers the first payout; with
a different request it is a ``conflict``, never a second payment. No wall clock: every date is
a parameter. Nothing leaves the process; payouts live in this instance only."""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Mapping, Optional

from ..contract import (
    ConfigField,
    ConnectorSpec,
    Health,
    OperationFailed,
    OperationSpec,
    PackConnectorBase,
)
from ..registry import REGISTRY

CURRENCIES = ("USD", "EUR", "GBP")
DEFAULT_MAX_SINGLE_PAYOUT_MINOR = 250_000_000
#: payee account suffix -> the sandbox's decline reason.
DECLINE_SUFFIXES = {"0002": "account_closed", "0003": "payee_verification_failed"}


@REGISTRY.register
class PaymentsSandboxMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_payments_sandbox",
        label="Payments sandbox (mock)",
        description="Payouts and credits to a payee on a sandbox rail: idempotent submission, "
                    "deterministic declines, settle and return, explicit dates.",
        kind="mock",
        capabilities=("read", "write"),
        operations=(
            OperationSpec("create_payout", "write",
                          "Submit a payout; idempotent on idempotency_key.",
                          params=("idempotency_key", "payee_name", "payee_account",
                                  "amount_minor", "currency", "reference", "requested_at")),
            OperationSpec("get_payout", "read", "One payout.", params=("payout_id",)),
            OperationSpec("list_payouts", "read", "Payouts, optionally for one reference.",
                          optional=("reference",)),
            OperationSpec("settle_payout", "write", "The rail confirms a submitted payout.",
                          params=("payout_id", "settled_at")),
            OperationSpec("return_payout", "write",
                          "The payee's bank returns a submitted payout.",
                          params=("payout_id", "returned_at"), optional=("reason",)),
        ),
        config_fields=(
            ConfigField("max_single_payout_minor",
                        "The rail's own single-payment ceiling, in minor units.",
                        default=DEFAULT_MAX_SINGLE_PAYOUT_MINOR),
            ConfigField("api_key_ref", "Vault ref of the rail's API key (unused by the mock).",
                        secret=True),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self._payouts: dict[str, dict[str, Any]] = {}
        self._by_key: dict[str, tuple[str, str]] = {}      # idempotency key -> (hash, id)
        self._sequence = 0

    def _fail(self, message: str, code: str) -> OperationFailed:
        return OperationFailed(message, code=code, connector=self.spec.key)

    def _payout(self, payout_id: str) -> dict[str, Any]:
        found = self._payouts.get(payout_id)
        if found is None:
            raise self._fail(f"no payout {payout_id}", "not_found")
        return found

    def op_create_payout(self, idempotency_key: str, payee_name: str, payee_account: str,
                         amount_minor: int, currency: str, reference: str,
                         requested_at: str) -> dict[str, Any]:
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
            raise self._fail("amount_minor must be a positive whole number of minor units",
                             "bad_request")
        if currency not in CURRENCIES:
            raise self._fail(f"currency must be one of {', '.join(CURRENCIES)}", "bad_request")
        key = str(idempotency_key).strip()
        if not key:
            raise self._fail("idempotency_key is required", "bad_request")
        request = {"payee_name": str(payee_name), "payee_account": str(payee_account),
                   "amount_minor": amount_minor, "currency": currency,
                   "reference": str(reference)}
        digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        seen = self._by_key.get(key)
        if seen is not None:
            if seen[0] != digest:
                raise self._fail("idempotency_key was already used for a different payout",
                                 "conflict")
            return copy.deepcopy(self._payouts[seen[1]])
        self._sequence += 1
        payout_id = f"po_{self.seed:04d}{self._sequence:05d}"
        limit = int(self.config.get("max_single_payout_minor")
                    or DEFAULT_MAX_SINGLE_PAYOUT_MINOR)
        decline = DECLINE_SUFFIXES.get(str(payee_account)[-4:])
        if decline is None and amount_minor > limit:
            decline = "over_rail_limit"
        payout = {"id": payout_id, **request, "idempotency_key": key,
                  "requested_at": str(requested_at),
                  "status": "declined" if decline else "submitted",
                  "decline_reason": decline, "settled_at": None, "returned_at": None,
                  "synthetic": True}
        self._payouts[payout_id] = payout
        self._by_key[key] = (digest, payout_id)
        return copy.deepcopy(payout)

    def op_get_payout(self, payout_id: str) -> dict[str, Any]:
        return copy.deepcopy(self._payout(payout_id))

    def op_list_payouts(self, reference: Optional[str] = None) -> list[dict[str, Any]]:
        rows = sorted(self._payouts.values(), key=lambda p: p["id"])
        if reference:
            rows = [p for p in rows if p["reference"] == reference]
        return copy.deepcopy(rows)

    def _transition(self, payout_id: str, to: str) -> dict[str, Any]:
        payout = self._payout(payout_id)
        if payout["status"] != "submitted":
            raise self._fail(f"payout {payout_id} is {payout['status']}: only a submitted "
                             f"payout can be {to}", "invalid_transition")
        payout["status"] = to
        return payout

    def op_settle_payout(self, payout_id: str, settled_at: str) -> dict[str, Any]:
        payout = self._transition(payout_id, "settled")
        payout["settled_at"] = str(settled_at)
        return copy.deepcopy(payout)

    def op_return_payout(self, payout_id: str, returned_at: str,
                         reason: str = "returned_by_payee_bank") -> dict[str, Any]:
        payout = self._transition(payout_id, "returned")
        payout["returned_at"] = str(returned_at)
        payout["decline_reason"] = str(reason)
        return copy.deepcopy(payout)

    def health(self) -> Health:
        return Health(ok=True, detail="payments sandbox ready",
                      checks={"payouts": len(self._payouts)})


__all__ = ["DECLINE_SUFFIXES", "PaymentsSandboxMock"]
