"""One row of a bank file, checked and normalised."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date as _date
from decimal import Decimal, InvalidOperation

_CURRENCY = re.compile(r"^[A-Z]{3}$")
_AMOUNT = re.compile(r"^-?\d+(\.\d{1,2})?$")


class Reject(ValueError):
    """The row cannot be used; `reason` says why (it goes in rejects.csv)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Txn:
    txn_id: str
    account: str
    date: str
    amount: Decimal
    currency: str


def normalise(row: dict[str, str]) -> Txn:
    txn_id = row.get("txn_id", "").strip()
    if not txn_id:
        raise Reject("missing_txn_id")
    account = row.get("account", "").strip().upper()
    if not account:
        raise Reject("missing_account")
    day = row.get("date", "").strip()
    try:
        _date.fromisoformat(day)
    except ValueError:
        raise Reject("bad_date") from None
    raw = row.get("amount", "").strip()
    if not _AMOUNT.fullmatch(raw):
        raise Reject("bad_amount")
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        raise Reject("bad_amount") from None
    currency = row.get("currency", "").strip().upper()
    if not _CURRENCY.fullmatch(currency):
        raise Reject("unsupported_currency")
    return Txn(txn_id, account, day, amount, currency)
