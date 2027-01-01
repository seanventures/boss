"""Attestation periods, due dates and escalation levels. Pure functions, time passed in (no clock).

Periods are calendar-aligned (UTC dates): a quarterly control attests for 2026-Q4 (Oct 1 - Dec 31),
due `due_days` after the period ends. Escalation levels count whole days past the due date:

    0  not yet due
    1  due or overdue: notify the owner
    2  >= escalation_manager_days overdue: the owner's manager (or the fallback role)
    3  >= escalation_lead_days overdue: the compliance lead
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .config import CADENCES, AttestationConfig

LEVEL_NONE, LEVEL_OWNER, LEVEL_MANAGER, LEVEL_LEAD = 0, 1, 2, 3
LEVEL_NAMES = {LEVEL_NONE: "not_due", LEVEL_OWNER: "owner", LEVEL_MANAGER: "manager",
               LEVEL_LEAD: "compliance_lead"}


@dataclass(frozen=True)
class Period:
    cadence: str
    start: date
    end: date  # inclusive

    @property
    def label(self) -> str:
        months = CADENCES[self.cadence]
        y, m = self.start.year, self.start.month
        if months == 12:
            return f"{y}"
        if months == 6:
            return f"{y}-H{1 + (m - 1) // 6}"
        if months == 3:
            return f"{y}-Q{1 + (m - 1) // 3}"
        return f"{y}-{m:02d}"


def _add_months(y: int, m: int, n: int) -> tuple[int, int]:
    total = y * 12 + (m - 1) + n
    return total // 12, total % 12 + 1


def period_of(day: date, cadence: str) -> Period:
    """The period `day` falls in."""
    if cadence not in CADENCES:
        raise ValueError(f"unknown cadence {cadence!r}")
    months = CADENCES[cadence]
    first_month = ((day.month - 1) // months) * months + 1
    start = date(day.year, first_month, 1)
    ny, nm = _add_months(day.year, first_month, months)
    return Period(cadence, start, date(ny, nm, 1) - timedelta(days=1))


def next_period(period: Period) -> Period:
    return period_of(period.end + timedelta(days=1), period.cadence)


def previous_period(period: Period) -> Period:
    return period_of(period.start - timedelta(days=1), period.cadence)


def due_date(period: Period, cfg: AttestationConfig) -> date:
    return period.end + timedelta(days=cfg.due_days)


def attestable_period(today: date, cadence: str) -> Period:
    """The period an owner attests for today: the most recent period that has ENDED (you attest to
    what happened), so on 2027-01-05 a quarterly control attests for 2026-Q4."""
    return previous_period(period_of(today, cadence))


def escalation_level(due: date, today: date, cfg: AttestationConfig) -> int:
    late = (today - due).days
    if late < 0:
        return LEVEL_NONE
    if late >= cfg.escalation_lead_days:
        return LEVEL_LEAD
    if late >= cfg.escalation_manager_days:
        return LEVEL_MANAGER
    return LEVEL_OWNER


def days_overdue(due: date, today: date) -> int:
    return max(0, (today - due).days)
