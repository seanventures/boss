"""The disputes pack app, built for a test: the pack's own manifest, an overlay the test picks,
an in-process store (or a Postgres one), fresh connector mocks, and an HTTP client on the real
routes. Nothing here is a fake of the app: tests drive the same service and API a bank would."""
from __future__ import annotations

import itertools
import sys
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[4]
PACK_ROOT = REPO_ROOT / "packs" / "customer-ops-disputes"
APP_ROOT = PACK_ROOT / "app"
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from disputes_app.config import load_manifest, settings_from  # noqa: E402
from disputes_app.main import build_service, create_app  # noqa: E402
from disputes_app.network import reset_connectors  # noqa: E402
from disputes_app.store import MemoryStore  # noqa: E402

# Cardholder cus_00070000 (seed 7) and two of their card debits, posted 2025-01-10 and
# 2025-03-xx: inside the 120-day windows on the sandbox's first business day (2025-04-07).
CUSTOMER = "cus_00070000"
CUSTOMER_USER = f"usr_{CUSTOMER}"


class Desk:
    """One bank's disputes desk: the service, its HTTP client and helpers for the journeys."""

    def __init__(self, overlay: Optional[dict[str, Any]] = None, store: Any = None):
        from fastapi.testclient import TestClient

        reset_connectors()
        codes = (f"CODE{n:04d}" for n in itertools.count(1))
        self.settings = settings_from(load_manifest(), overlay or {})
        self.store = store or MemoryStore()
        self.service = build_service(self.settings, self.store, seed=False)
        self.service.code_factory = lambda: next(codes)
        self.client = TestClient(create_app(self.service))

    # ---- HTTP, as a named user ---------------------------------------------------------------
    def call(self, method: str, path: str, user: Optional[str], body: Any = None):
        headers = {"X-Disputes-User": user} if user else {}
        return self.client.request(method, "/api/v1" + path, headers=headers, json=body)

    def ok(self, method: str, path: str, user: Optional[str], body: Any = None) -> Any:
        res = self.call(method, path, user, body)
        assert res.status_code < 300, (res.status_code, res.text)
        return res.json()

    # ---- the data -----------------------------------------------------------------------------
    def card_debits(self, customer: str = CUSTOMER) -> list[dict[str, Any]]:
        return self.ok("GET", f"/customers/{customer}/transactions", "usr_rep1")

    def open_txn(self, code: str = "13.1", customer: str = CUSTOMER) -> dict[str, Any]:
        for txn in self.card_debits(customer):
            if code in txn["open_reason_codes"] and not txn["already_disputed"]:
                return txn
        raise AssertionError("no disputable card debit left for this customer")

    def intake(self, user: str = "usr_rep1", code: str = "13.1", txn: Optional[dict] = None,
               **extra: Any) -> dict[str, Any]:
        txn = txn or self.open_txn(code)
        return self.ok("POST", "/disputes", user, {
            "customer_id": txn["customer_id"], "transaction_id": txn["id"],
            "reason_code": code, "description": "The goods never arrived (synthetic).",
            **extra})

    def dispute(self, dispute_id: str, user: str = "usr_super1") -> dict[str, Any]:
        return self.ok("GET", f"/disputes/{dispute_id}", user)

    def approvals(self, user: str = "usr_super1", status: str = "pending") -> list[dict]:
        return self.ok("GET", f"/approvals?status={status}", user)

    def approval_for(self, dispute_id: str, kind: str) -> dict[str, Any]:
        found = [a for a in self.approvals("usr_manager1", "all")
                 if a["dispute_id"] == dispute_id and a["kind"] == kind]
        assert found, f"no {kind} approval on {dispute_id}"
        return found[-1]

    def checker_for(self, approval: dict[str, Any]) -> str:
        return {"analyst": "usr_analyst2", "supervisor": "usr_super1",
                "manager": "usr_manager1"}[approval["required_role"]]

    def advance(self, to: str) -> None:
        self.ok("POST", "/sandbox/clock", "usr_admin1", {"now": to})

    def file(self, dispute_id: str, analyst: str = "usr_analyst1") -> dict[str, Any]:
        self.ok("POST", f"/disputes/{dispute_id}/claim", analyst)
        self.ok("POST", f"/disputes/{dispute_id}/evidence", analyst, {
            "kind": "cardholder_letter", "title": "Cardholder statement",
            "description": "What happened, in the cardholder's words."})
        return self.ok("POST", f"/disputes/{dispute_id}/chargeback", analyst)
