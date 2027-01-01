"""The card network and the core banking system, through the pack-connector framework's one
door (`boss_engine.connectors.packs.create_connector`). Which connector is configured is the
overlay's `integrations` section; the sandbox default is the built-in mocks.

The app's database is the system of record for each dispute. A mock keeps its state in the
process, so after a restart (or on another API worker) the adapter REPLAYS what the app
already recorded — the same open date, the same representment — before acting. A real
network connector keeps its own state and the replay finds the dispute already there.
"""
from __future__ import annotations

import threading
from typing import Any, Optional

from .config import Settings
from .domain import DisputeError

_LOCK = threading.Lock()
_INSTANCES: dict[tuple[str, int], Any] = {}


def connector(provider: str, seed: int) -> Any:
    from boss_engine.connectors.packs import create_connector

    with _LOCK:
        key = (provider, seed)
        if key not in _INSTANCES:
            _INSTANCES[key] = create_connector(provider, None, seed=seed)
        return _INSTANCES[key]


def reset_connectors() -> None:
    """Tests: drop every in-process instance (a restart, as far as the mocks know)."""
    with _LOCK:
        _INSTANCES.clear()


def _failed(error: Exception) -> DisputeError:
    code = getattr(error, "code", "bad_request")
    status = {"not_found": 404, "deadline_passed": 409, "invalid_transition": 409,
              "conflict": 409}.get(code, 400)
    return DisputeError(f"card network: {error}", code=f"network_{code}", status=status)


class CardNetwork:
    def __init__(self, settings: Settings):
        self.c = connector(settings.provider("card_network"), settings.connector_seed)

    def reason_codes(self) -> list[dict[str, Any]]:
        return self.c.call("list_reason_codes")

    def reason(self, code: str) -> dict[str, Any]:
        for item in self.reason_codes():
            if item["code"] == code:
                return item
        raise DisputeError(f"unknown reason code {code}", code="unknown_reason_code")

    def open(self, dispute: dict[str, Any], opened_on: str) -> dict[str, Any]:
        from boss_engine.connectors.packs import OperationFailed

        try:
            return self.c.call("open_dispute", transaction_id=dispute["transaction"]["id"],
                               reason_code=dispute["reason_code"], opened_on=opened_on)
        except OperationFailed as error:
            raise _failed(error) from None

    def _ensure(self, dispute: dict[str, Any]) -> str:
        """The network's id for this dispute, replaying the recorded history if the network
        (a restarted mock) no longer knows it."""
        from boss_engine.connectors.packs import OperationFailed

        net = dispute["network"]
        try:
            self.c.call("get_dispute", dispute_id=net["id"])
            return net["id"]
        except OperationFailed as error:
            if getattr(error, "code", "") != "not_found":
                raise _failed(error) from None
        replayed = self.open(dispute, net["opened_on"])
        if net.get("representment"):
            self.c.call("submit_representment", dispute_id=replayed["id"],
                        on=net["representment"]["on"],
                        evidence=net["representment"].get("evidence"))
        net["id"] = replayed["id"]
        return replayed["id"]

    def represent(self, dispute: dict[str, Any], on: str, evidence: str) -> dict[str, Any]:
        from boss_engine.connectors.packs import OperationFailed

        try:
            return self.c.call("submit_representment", dispute_id=self._ensure(dispute),
                               on=on, evidence=evidence)
        except OperationFailed as error:
            raise _failed(error) from None

    def decide(self, dispute: dict[str, Any], on: str,
               outcome: Optional[str]) -> dict[str, Any]:
        from boss_engine.connectors.packs import OperationFailed

        try:
            return self.c.call("decide", dispute_id=self._ensure(dispute), on=on,
                               outcome=outcome)
        except OperationFailed as error:
            raise _failed(error) from None


class CoreBanking:
    def __init__(self, settings: Settings):
        self.c = connector(settings.provider("core_banking"), settings.connector_seed)

    def customer(self, customer_id: str) -> dict[str, Any]:
        from boss_engine.connectors.packs import OperationFailed

        try:
            return self.c.call("get_customer", customer_id=customer_id)
        except OperationFailed:
            raise DisputeError(f"no customer {customer_id}", code="not_found",
                               status=404) from None

    def customers(self) -> list[dict[str, Any]]:
        return self.c.call("list_customers", limit=100)

    def accounts(self, customer_id: str) -> list[dict[str, Any]]:
        return self.c.call("list_accounts", customer_id=customer_id)

    def transaction(self, transaction_id: str) -> dict[str, Any]:
        from boss_engine.connectors.packs import OperationFailed

        try:
            return self.c.call("get_transaction", transaction_id=transaction_id)
        except OperationFailed:
            raise DisputeError(f"no transaction {transaction_id}", code="not_found",
                               status=404) from None

    def disputable_transactions(self, customer_id: str) -> list[dict[str, Any]]:
        """Card debits on the customer's accounts: what a cardholder can dispute."""
        out = []
        for account in self.accounts(customer_id):
            for txn in self.c.call("list_transactions", account_id=account["id"]):
                if txn["direction"] == "debit" and txn["channel"] == "card":
                    out.append(dict(txn, customer_id=customer_id))
        return out
