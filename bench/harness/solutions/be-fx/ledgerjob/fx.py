"""Amounts in other currencies, in EUR: the bank's rates file (rates.csv in the input folder).

rates.csv has the header `date,currency,rate`: one unit of `currency` is worth `rate` EUR from that
date. Not every day has a rate (weekends, holidays), so an amount takes the most recent rate on or
before its own date. Converted amounts are rounded to the cent, halves away from zero.
"""
from __future__ import annotations

import csv
from bisect import bisect_right
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

CENT = Decimal("0.01")


class NoRate(LookupError):
    """No rate for that currency on or before that date."""


def load_rates(path: Path) -> dict[str, list[tuple[str, Decimal]]]:
    """{currency: [(date, rate), ...] by date}. A missing file is no rates; a bad line is skipped."""
    rates: dict[str, list[tuple[str, Decimal]]] = {}
    if not Path(path).is_file():
        return rates
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            try:
                rate = Decimal((row.get("rate") or "").strip())
            except InvalidOperation:
                continue
            day = (row.get("date") or "").strip()
            currency = (row.get("currency") or "").strip().upper()
            if day and currency and rate > 0:
                rates.setdefault(currency, []).append((day, rate))
    for table in rates.values():
        table.sort()
    return rates


def to_eur(amount: Decimal, currency: str, date: str, rates: dict) -> Decimal:
    """`amount` of `currency` on `date`, in EUR to the cent. Raises NoRate."""
    if currency == "EUR":
        return amount.quantize(CENT, rounding=ROUND_HALF_UP)
    table = rates.get(currency) or []
    i = bisect_right([day for day, _ in table], date)
    if i == 0:
        raise NoRate(f"no {currency} rate on or before {date}")
    return (amount * table[i - 1][1]).quantize(CENT, rounding=ROUND_HALF_UP)
