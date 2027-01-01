"""Mock: a core banking system (G12). Customers, accounts and transactions, answered from the
shared :class:`SyntheticDataset` — the same seed is the same bank. The optional ``api_token_ref``
config field shows how a real connector would carry its credential: as a vault ref ONLY (the
contract refuses a raw value)."""
from __future__ import annotations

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


@REGISTRY.register
class CoreBankingMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_core_banking",
        label="Core banking (mock)",
        description="A core banking system: customers, their accounts, their transactions. "
                    "Seeded and read-only; the same seed answers the same bank.",
        kind="mock",
        capabilities=("read", "search"),
        operations=(
            OperationSpec("list_customers", "read", "Customers, newest-id-first page.",
                          optional=("limit", "offset")),
            OperationSpec("get_customer", "read", "One customer.", params=("customer_id",)),
            OperationSpec("list_accounts", "read", "A customer's accounts.",
                          params=("customer_id",)),
            OperationSpec("get_account", "read", "One account.", params=("account_id",)),
            OperationSpec("get_balance", "read", "An account's balance (minor units).",
                          params=("account_id",)),
            OperationSpec("list_transactions", "read", "An account's transactions, oldest first.",
                          params=("account_id",), optional=("limit",)),
            OperationSpec("get_transaction", "read", "One transaction.",
                          params=("transaction_id",)),
            OperationSpec("search_customers", "search",
                          "Customers whose name or email contains `query` (case-insensitive).",
                          params=("query",)),
        ),
        config_fields=(
            ConfigField("api_token_ref", "Where the (pretend) API token lives: a vault ref.",
                        secret=True),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)

    def _customer(self, customer_id: str) -> dict[str, Any]:
        found = self.dataset.customer(customer_id)
        if found is None:
            raise OperationFailed(f"no customer {customer_id}", code="not_found",
                                  connector=self.spec.key)
        return found

    def op_list_customers(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        return self.dataset.customers[int(offset):int(offset) + int(limit)]

    def op_get_customer(self, customer_id: str) -> dict[str, Any]:
        return self._customer(customer_id)

    def op_list_accounts(self, customer_id: str) -> list[dict[str, Any]]:
        self._customer(customer_id)
        return [a for a in self.dataset.accounts if a["customer_id"] == customer_id]

    def op_get_account(self, account_id: str) -> dict[str, Any]:
        found = self.dataset.account(account_id)
        if found is None:
            raise OperationFailed(f"no account {account_id}", code="not_found",
                                  connector=self.spec.key)
        return found

    def op_get_balance(self, account_id: str) -> dict[str, Any]:
        account = self.op_get_account(account_id)
        return {"account_id": account_id, "balance_minor": account["balance_minor"],
                "currency": account["currency"]}

    def op_list_transactions(self, account_id: str, limit: int = 100) -> list[dict[str, Any]]:
        self.op_get_account(account_id)
        rows = [t for t in self.dataset.transactions if t["account_id"] == account_id]
        return sorted(rows, key=lambda t: t["posted_at"])[:int(limit)]

    def op_get_transaction(self, transaction_id: str) -> dict[str, Any]:
        found = self.dataset.transaction(transaction_id)
        if found is None:
            raise OperationFailed(f"no transaction {transaction_id}", code="not_found",
                                  connector=self.spec.key)
        return found

    def op_search_customers(self, query: str) -> list[dict[str, Any]]:
        needle = str(query).strip().lower()
        if not needle:
            return []
        return [c for c in self.dataset.customers
                if needle in c["name"].lower() or needle in c["email"].lower()]

    def health(self) -> Health:
        return Health(ok=True, detail="seeded bank ready",
                      checks={"customers": len(self.dataset.customers),
                              "accounts": len(self.dataset.accounts)})


__all__ = ["CoreBankingMock"]
