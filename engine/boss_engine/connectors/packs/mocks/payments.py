"""Mock: a sandbox payments rail (G12). Credits and refunds to a synthetic account, and their
reversals, with the guarantees a real payment rail gives a pack:

  * IDEMPOTENT: every money movement carries an `idempotency_key`. The same key with the same
    request answers the payment it already made; the same key with a different request is a
    `conflict`, never a second movement.
  * NOTHING MOVES TWICE: a payment is reversed at most once, and only a settled payment can be.
  * SANDBOX ONLY: nothing leaves the process; every payment says `"sandbox": true`.
  * No wall clock: the value date is a parameter (`on`, ISO date).

Two families share this one rail contract:
  * credits, refunds and reversals to an account (the disputes pack): `credit`, `reverse`;
  * payouts to a payee (the claims pack): `create_payout`, `settle_payout`, `return_payout`,
    idempotent on the key too, with deterministic declines (a payee account ending `0002` is
    `account_closed`, `0003` is `payee_verification_failed`, an amount above
    `max_single_payout_minor` is `over_rail_limit`).

Kinds: `provisional_credit` (a temporary credit while a dispute is worked), `final_credit`
(a provisional credit made permanent, or a goodwill credit) and `refund`. Packs that pay out
(disputes, claims) call this connector and nothing else for money — approval limits and
maker-checker stay the pack's job, before the call.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date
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
from ..synthetic import SyntheticDataset

KINDS = ("provisional_credit", "final_credit", "refund")
CURRENCIES = ("USD", "EUR", "GBP")
DEFAULT_MAX_SINGLE_PAYOUT_MINOR = 250_000_000
#: payee account suffix -> the sandbox's decline reason.
DECLINE_SUFFIXES = {"0002": "account_closed", "0003": "payee_verification_failed"}


def _iso_date(value: Any, connector: str) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise OperationFailed("on must be an ISO date (YYYY-MM-DD)", code="bad_request",
                              connector=connector) from None


def _amount(value: Any, connector: str) -> int:
    try:
        amount = int(value)
    except (TypeError, ValueError):
        raise OperationFailed("amount_minor must be a whole number of minor units",
                              code="bad_request", connector=connector) from None
    if amount <= 0:
        raise OperationFailed("amount_minor must be above zero", code="bad_request",
                              connector=connector)
    return amount


@REGISTRY.register
class PaymentsSandboxMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_payments_sandbox",
        label="Payments sandbox (mock)",
        description="Idempotent credits, refunds and reversals to synthetic accounts; nothing "
                    "leaves the process and nothing moves twice.",
        kind="mock",
        capabilities=("read", "write"),
        operations=(
            OperationSpec("credit", "write",
                          "Credit an account (provisional_credit, final_credit or refund).",
                          params=("account_id", "amount_minor", "currency", "kind",
                                  "idempotency_key", "on"),
                          optional=("reference",)),
            OperationSpec("reverse", "write",
                          "Reverse a settled payment once (a provisional credit taken back).",
                          params=("payment_id", "idempotency_key", "on"),
                          optional=("reason",)),
            OperationSpec("get_payment", "read", "One payment.", params=("payment_id",)),
            OperationSpec("list_payments", "read", "Every payment, optionally for one account.",
                          optional=("account_id",)),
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
            ConfigField("api_token_ref", "Vault reference of the rail's API token (unused by "
                        "the sandbox; a real rail needs one).", secret=True),
            ConfigField("max_single_payout_minor",
                        "The rail's own single-payment ceiling for payouts, in minor units.",
                        default=DEFAULT_MAX_SINGLE_PAYOUT_MINOR),
            ConfigField("api_key_ref", "Vault ref of the rail's API key (unused by the mock).",
                        secret=True),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)
        self._payments: dict[str, dict[str, Any]] = {}
        self._by_key: dict[str, tuple[tuple, str]] = {}
        self._sequence = 0
        self._payouts: dict[str, dict[str, Any]] = {}
        self._payout_by_key: dict[str, tuple[str, str]] = {}   # idempotency key -> (hash, id)
        self._payout_sequence = 0

    def _fail(self, message: str, code: str) -> OperationFailed:
        return OperationFailed(message, code=code, connector=self.spec.key)

    def _idempotent(self, key: str, request: tuple) -> Optional[dict[str, Any]]:
        if not str(key or "").strip():
            raise self._fail("idempotency_key is required", "bad_request")
        seen = self._by_key.get(key)
        if seen is None:
            return None
        if seen[0] != request:
            raise self._fail("idempotency_key was already used for a different request",
                             "conflict")
        return dict(self._payments[seen[1]])

    def _record(self, key: str, request: tuple, payment: dict[str, Any]) -> dict[str, Any]:
        self._payments[payment["id"]] = payment
        self._by_key[key] = (request, payment["id"])
        return dict(payment)

    def _next_id(self) -> str:
        self._sequence += 1
        return f"pay_{self.seed:04d}{self._sequence:05d}"

    def op_credit(self, account_id: str, amount_minor: Any, currency: str, kind: str,
                  idempotency_key: str, on: str,
                  reference: Optional[str] = None) -> dict[str, Any]:
        amount = _amount(amount_minor, self.spec.key)
        when = _iso_date(on, self.spec.key)
        if kind not in KINDS:
            raise self._fail(f"kind is one of {', '.join(KINDS)}", "bad_request")
        request = ("credit", account_id, amount, currency, kind, when, reference or "")
        again = self._idempotent(idempotency_key, request)
        if again is not None:
            return again
        account = self.dataset.account(account_id)
        if account is None:
            raise self._fail(f"no account {account_id}", "not_found")
        if account["currency"] != currency:
            raise self._fail(f"account {account_id} holds {account['currency']}, not {currency}",
                             "bad_request")
        return self._record(idempotency_key, request, {
            "id": self._next_id(), "kind": kind, "direction": "credit",
            "account_id": account_id, "amount_minor": amount, "currency": currency,
            "value_date": when, "reference": reference or "", "status": "settled",
            "reverses": None, "reversed_by": None, "sandbox": True, "synthetic": True,
        })

    def op_reverse(self, payment_id: str, idempotency_key: str, on: str,
                   reason: Optional[str] = None) -> dict[str, Any]:
        when = _iso_date(on, self.spec.key)
        request = ("reverse", payment_id, when)
        again = self._idempotent(idempotency_key, request)
        if again is not None:
            return again
        original = self._payments.get(payment_id)
        if original is None:
            raise self._fail(f"no payment {payment_id}", "not_found")
        if original["direction"] != "credit" or original["status"] != "settled":
            raise self._fail(f"payment {payment_id} is {original['status']}: only a settled "
                             "credit can be reversed", "invalid_transition")
        reversal = {
            "id": self._next_id(), "kind": original["kind"], "direction": "debit",
            "account_id": original["account_id"], "amount_minor": original["amount_minor"],
            "currency": original["currency"], "value_date": when,
            "reference": str(reason or "reversal"), "status": "settled",
            "reverses": payment_id, "reversed_by": None, "sandbox": True, "synthetic": True,
        }
        original["status"] = "reversed"
        original["reversed_by"] = reversal["id"]
        return self._record(idempotency_key, request, reversal)

    def op_get_payment(self, payment_id: str) -> dict[str, Any]:
        found = self._payments.get(payment_id)
        if found is None:
            raise self._fail(f"no payment {payment_id}", "not_found")
        return dict(found)

    def op_list_payments(self, account_id: Optional[str] = None) -> list[dict[str, Any]]:
        return [dict(p) for p in self._payments.values()
                if account_id is None or p["account_id"] == account_id]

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
        seen = self._payout_by_key.get(key)
        if seen is not None:
            if seen[0] != digest:
                raise self._fail("idempotency_key was already used for a different payout",
                                 "conflict")
            return copy.deepcopy(self._payouts[seen[1]])
        self._payout_sequence += 1
        payout_id = f"po_{self.seed:04d}{self._payout_sequence:05d}"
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
        self._payout_by_key[key] = (digest, payout_id)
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
                      checks={"payments": len(self._payments),
                                      "payouts": len(self._payouts)})


__all__ = ["DECLINE_SUFFIXES", "KINDS", "PaymentsSandboxMock"]
