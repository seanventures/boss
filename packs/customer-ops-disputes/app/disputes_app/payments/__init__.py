"""Money movement: the ONLY module that calls a payment rail. HIGH RISK.

Every call here runs after an approval was granted (approvals/) and carries the approval's id
as its idempotency key, so a retried request never moves money twice. The rail is the overlay's
`integrations.payments_provider` — the sandbox default is the framework's
`mock_payments_sandbox` connector.

A change to this package is a payments change: it sits under `payments/`, a sensitive area by
BOSS's change-risk defaults, so a governed build that touches it is tier 3 (a person signs the
plan; two people approve the merge). The pack's own boss.risk.yaml says the same.
"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..domain import DisputeError
from ..network import connector


def _failed(error: Exception) -> DisputeError:
    code = getattr(error, "code", "bad_request")
    return DisputeError(f"payments: {error}", code=f"payment_{code}",
                        status=409 if code in ("conflict", "invalid_transition") else 400)


class PaymentsRail:
    def __init__(self, settings: Settings):
        self.c = connector(settings.provider("payments"), settings.connector_seed)

    def credit(self, *, account_id: str, amount_minor: int, currency: str, kind: str,
               key: str, on: str, reference: str) -> dict[str, Any]:
        from boss_engine.connectors.packs import OperationFailed

        try:
            return self.c.call("credit", account_id=account_id, amount_minor=amount_minor,
                               currency=currency, kind=kind, idempotency_key=key, on=on,
                               reference=reference)
        except OperationFailed as error:
            raise _failed(error) from None

    def reverse(self, *, original: dict[str, Any], key: str, on: str,
                reason: str) -> dict[str, Any]:
        """Take a credit back. `original` is the payment the app recorded; if the rail (a
        restarted sandbox) no longer knows it, the credit is replayed under its own
        idempotency key first, so the reversal always has its original."""
        from boss_engine.connectors.packs import OperationFailed

        payment_id = original["id"]
        try:
            self.c.call("get_payment", payment_id=payment_id)
        except OperationFailed as error:
            if getattr(error, "code", "") != "not_found":
                raise _failed(error) from None
            payment_id = self.credit(
                account_id=original["account_id"], amount_minor=original["amount_minor"],
                currency=original["currency"], kind=original["kind"],
                key=original["idempotency_key"], on=original["value_date"],
                reference=original.get("reference") or "")["id"]
        try:
            return self.c.call("reverse", payment_id=payment_id, idempotency_key=key, on=on,
                               reason=reason)
        except OperationFailed as error:
            raise _failed(error) from None
