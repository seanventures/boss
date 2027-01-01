"""Mock: a card network's dispute desk (G12). Reason codes with their windows, dispute
deadlines computed from the reason code, and the representment flow:

    open --submit_representment (on or before the deadline)--> represented --decide--> closed_*
    open --decide after the deadline--------------------------------------> closed_lost

Time is explicit: every operation that depends on a date takes it as a parameter (ISO date),
never the wall clock, so the same calls always answer the same way. The reason codes are the
public scheme-style codes (10.4, 13.1, ...) with synthetic windows — a mock, not a rulebook.
"""
from __future__ import annotations

from datetime import date, timedelta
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

#: code -> (label, category, chargeback window for the issuer, representment window for the
#: merchant, both in days from their trigger).
REASON_CODES: dict[str, dict[str, Any]] = {
    "10.4": {"label": "Fraud — card-absent environment", "category": "fraud",
             "chargeback_days": 120, "representment_days": 30},
    "11.3": {"label": "No authorization", "category": "authorization",
             "chargeback_days": 75, "representment_days": 30},
    "12.6": {"label": "Duplicate processing", "category": "processing_error",
             "chargeback_days": 120, "representment_days": 45},
    "13.1": {"label": "Merchandise/services not received", "category": "consumer_dispute",
             "chargeback_days": 120, "representment_days": 20},
    "13.3": {"label": "Not as described or defective", "category": "consumer_dispute",
             "chargeback_days": 120, "representment_days": 30},
}

OUTCOMES = ("merchant_won", "issuer_won")


def _date(value: str, *, field_name: str, connector: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise OperationFailed(f"{field_name} must be an ISO date (YYYY-MM-DD)",
                              code="bad_request", connector=connector) from None


def representment_deadline(reason_code: str, opened_on: date) -> date:
    """THE deadline rule: the merchant may represent until `opened_on` plus the reason code's
    representment window, inclusive."""
    return opened_on + timedelta(days=REASON_CODES[reason_code]["representment_days"])


@REGISTRY.register
class CardNetworkMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_card_network",
        label="Card network disputes (mock)",
        description="Dispute reason codes, deadline arithmetic and the representment flow "
                    "(open -> represented -> closed), with explicit dates and no wall clock.",
        kind="mock",
        capabilities=("read", "dispute"),
        operations=(
            OperationSpec("list_reason_codes", "read",
                          "Every reason code with its windows (days)."),
            OperationSpec("open_dispute", "dispute",
                          "Open a dispute on a transaction; computes the representment deadline.",
                          params=("transaction_id", "reason_code", "opened_on")),
            OperationSpec("get_dispute", "read", "One dispute.", params=("dispute_id",)),
            OperationSpec("submit_representment", "dispute",
                          "The merchant answers with evidence, on a date. Past the deadline it "
                          "is refused (deadline_passed).",
                          params=("dispute_id", "on"), optional=("evidence",)),
            OperationSpec("decide", "dispute",
                          "Close a represented dispute with an outcome; or close an open one "
                          "past its deadline (issuer wins by default).",
                          params=("dispute_id", "on"), optional=("outcome",)),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)
        self._disputes: dict[str, dict[str, Any]] = {}
        self._sequence = 0

    def _dispute(self, dispute_id: str) -> dict[str, Any]:
        found = self._disputes.get(dispute_id)
        if found is None:
            raise OperationFailed(f"no dispute {dispute_id}", code="not_found",
                                  connector=self.spec.key)
        return found

    def op_list_reason_codes(self) -> list[dict[str, Any]]:
        return [{"code": code, **meta} for code, meta in sorted(REASON_CODES.items())]

    def op_open_dispute(self, transaction_id: str, reason_code: str,
                        opened_on: str) -> dict[str, Any]:
        if reason_code not in REASON_CODES:
            raise OperationFailed(
                f"unknown reason code {reason_code} (one of {', '.join(sorted(REASON_CODES))})",
                code="bad_request", connector=self.spec.key)
        txn = self.dataset.transaction(transaction_id)
        if txn is None:
            raise OperationFailed(f"no transaction {transaction_id}", code="not_found",
                                  connector=self.spec.key)
        opened = _date(opened_on, field_name="opened_on", connector=self.spec.key)
        self._sequence += 1
        dispute = {
            "id": f"dsp_{self.seed:04d}{self._sequence:05d}",
            "transaction_id": transaction_id,
            "amount_minor": txn["amount_minor"],
            "currency": txn["currency"],
            "reason_code": reason_code,
            "status": "open",
            "opened_on": opened.isoformat(),
            "representment_due": representment_deadline(reason_code, opened).isoformat(),
            "representment": None,
            "outcome": None,
            "synthetic": True,
        }
        self._disputes[dispute["id"]] = dispute
        return dict(dispute)

    def op_get_dispute(self, dispute_id: str) -> dict[str, Any]:
        return dict(self._dispute(dispute_id))

    def op_submit_representment(self, dispute_id: str, on: str,
                                evidence: Optional[str] = None) -> dict[str, Any]:
        dispute = self._dispute(dispute_id)
        when = _date(on, field_name="on", connector=self.spec.key)
        if dispute["status"] != "open":
            raise OperationFailed(
                f"dispute {dispute_id} is {dispute['status']}: only an open dispute takes a "
                "representment", code="invalid_transition", connector=self.spec.key)
        if when > date.fromisoformat(dispute["representment_due"]):
            raise OperationFailed(
                f"representment window closed {dispute['representment_due']}",
                code="deadline_passed", connector=self.spec.key)
        dispute["status"] = "represented"
        dispute["representment"] = {"on": when.isoformat(),
                                    "evidence": str(evidence or "none provided")}
        return dict(dispute)

    def op_decide(self, dispute_id: str, on: str,
                  outcome: Optional[str] = None) -> dict[str, Any]:
        dispute = self._dispute(dispute_id)
        when = _date(on, field_name="on", connector=self.spec.key)
        if dispute["status"] == "represented":
            chosen = outcome or "merchant_won"
            if chosen not in OUTCOMES:
                raise OperationFailed(f"outcome is one of {', '.join(OUTCOMES)}",
                                      code="bad_request", connector=self.spec.key)
        elif dispute["status"] == "open":
            if when <= date.fromisoformat(dispute["representment_due"]):
                raise OperationFailed(
                    "an open dispute inside its representment window is not decidable yet",
                    code="invalid_transition", connector=self.spec.key)
            chosen = "issuer_won"      # no representment arrived: the issuer wins by default
        else:
            raise OperationFailed(f"dispute {dispute_id} is already {dispute['status']}",
                                  code="invalid_transition", connector=self.spec.key)
        dispute["status"] = "closed_won" if chosen == "merchant_won" else "closed_lost"
        dispute["outcome"] = chosen
        dispute["decided_on"] = when.isoformat()
        return dict(dispute)

    def health(self) -> Health:
        return Health(ok=True, detail="dispute desk ready",
                      checks={"reason_codes": len(REASON_CODES),
                              "open_disputes": sum(1 for d in self._disputes.values()
                                                   if d["status"] == "open")})


__all__ = ["CardNetworkMock", "OUTCOMES", "REASON_CODES", "representment_deadline"]
