"""Calendar periods per control frequency, and when an attestation for one is due."""
from __future__ import annotations

from datetime import date, timedelta

from .models import FREQUENCIES, Period


def _month_end(y: int, m: int) -> date:
    nxt = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    return nxt - timedelta(days=1)


def period_for(frequency: str, on: date) -> Period:
    """The calendar period of `frequency` that contains `on` (weeks are ISO weeks)."""
    if frequency not in FREQUENCIES:
        raise ValueError(f"unknown frequency {frequency!r}")
    if frequency == "daily":
        return Period(on.isoformat(), on, on, frequency)
    if frequency == "weekly":
        start = on - timedelta(days=on.weekday())
        iso = start.isocalendar()
        return Period(f"{iso[0]}-W{iso[1]:02d}", start, start + timedelta(days=6), frequency)
    if frequency == "monthly":
        return Period(f"{on.year}-{on.month:02d}", date(on.year, on.month, 1),
                      _month_end(on.year, on.month), frequency)
    if frequency == "quarterly":
        q = (on.month - 1) // 3
        return Period(f"{on.year}-Q{q + 1}", date(on.year, q * 3 + 1, 1),
                      _month_end(on.year, q * 3 + 3), frequency)
    if frequency == "semiannual":
        h = (on.month - 1) // 6
        return Period(f"{on.year}-H{h + 1}", date(on.year, h * 6 + 1, 1),
                      _month_end(on.year, h * 6 + 6), frequency)
    return Period(str(on.year), date(on.year, 1, 1), date(on.year, 12, 31), frequency)


def due_at(period: Period, grace_days: int = 10) -> date:
    """An attestation covers a finished period: due `grace_days` after its last day."""
    return period.end + timedelta(days=grace_days)


def periods_between(frequency: str, first: date, last: date) -> list[Period]:
    """Every period of `frequency` that starts in [first, last], oldest first."""
    out: list[Period] = []
    cur = period_for(frequency, first)
    while cur.start <= last:
        out.append(cur)
        cur = period_for(frequency, cur.end + timedelta(days=1))
    return out
