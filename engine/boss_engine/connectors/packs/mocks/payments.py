"""Mock: a sandbox payments rail (G12). Credits and refunds to a synthetic account, and their
reversals, with the guarantees a real payment rail gives a pack:

  * IDEMPOTENT: every money movement carries an `idempotency_key`. The same key with the same
    request answers the payment it already made; the same key with a different request is a
    `conflict`, never a second movement.
  * NOTHING MOVES TWICE: a payment is reversed at most once, and only a settled payment can be.
  * SANDBOX ONLY: nothing leaves the process; every payment says `"sandbox": true`.
  * No wall clock: the value date is a parameter (`on`, ISO date).

Kinds: `provisional_credit` (a temporary credit while a dispute is worked), `final_credit`
(a provisional credit made permanent, or a goodwill credit) and `refund`. Packs that pay out
(disputes, claims) call this connector and nothing else for money — approval limits and
maker-checker stay the pack's job, before the call.
"""
from __future__ import annotations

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
        ),
        config_fields=(
            ConfigField("api_token_ref", "Vault reference of the rail's API token (unused by "
                        "the sandbox; a real rail needs one).", secret=True),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)
        self._payments: dict[str, dict[str, Any]] = {}
        self._by_key: dict[str, tuple[tuple, str]] = {}
        self._sequence = 0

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

    def health(self) -> Health:
        return Health(ok=True, detail="payments sandbox ready",
                      checks={"payments": len(self._payments)})


__all__ = ["KINDS", "PaymentsSandboxMock"]
