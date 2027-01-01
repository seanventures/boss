"""SLA tracking: every clock a dispute runs against, in one place.

  acknowledge        a person picks the dispute up          rules.acknowledge_hours
  provisional_credit the cardholder is credited while we work rules.provisional_credit_business_days
  file_chargeback    filed with the network before its window closes (the reason code's
                     chargeback window from the transaction date; at risk inside
                     rules.chargeback_filing_buffer_days)
  representment      the merchant's window to answer (the network's deadline, read from it)
  resolution         the dispute is closed                   rules.resolution_days

Each clock is `met`, `on_track`, `at_risk` (less than rules.at_risk_fraction of its time
left), `breached`, or `n/a`. Time is always passed in (the business clock), never read here.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from .config import Settings

SEVERITY = {"n/a": 0, "met": 0, "on_track": 1, "at_risk": 2, "breached": 3}


def parse_ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_business_days(start: date, days: int) -> date:
    current, left = start, days
    while left > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            left -= 1
    return current


def end_of(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc)


def clocks_for(dispute: dict[str, Any], settings: Settings,
               chargeback_days: int) -> dict[str, dict[str, Any]]:
    """The due times, computed once at intake (they never move when the overlay changes
    later: a dispute keeps the promises it was opened under)."""
    opened = parse_ts(dispute["submitted_at"])
    posted = parse_ts(dispute["transaction"]["posted_at"]).date()
    clocks = {
        "acknowledge": {"label": "Acknowledged", "start": iso(opened),
                        "due": iso(opened + timedelta(hours=settings.acknowledge_hours))},
        "provisional_credit": {
            "label": "Provisional credit", "start": iso(opened),
            "due": iso(end_of(add_business_days(opened.date(),
                                                settings.provisional_credit_business_days)))},
        "file_chargeback": {"label": "Filed with the network", "start": iso(opened),
                            "due": iso(end_of(posted + timedelta(days=chargeback_days))),
                            "buffer_days": settings.chargeback_filing_buffer_days},
        "representment": {"label": "Merchant response window", "start": None, "due": None},
        "resolution": {"label": "Resolved", "start": iso(opened),
                       "due": iso(opened + timedelta(days=settings.resolution_days))},
    }
    for clock in clocks.values():
        clock.setdefault("met_at", None)
        clock.setdefault("not_applicable", False)
    return clocks


def _status(clock: dict[str, Any], now: datetime, at_risk_fraction: float) -> str:
    if clock.get("not_applicable"):
        return "n/a"
    if clock.get("met_at"):
        return "met" if parse_ts(clock["met_at"]) <= parse_ts(clock["due"]) else "breached"
    if not clock.get("due"):
        return "n/a"
    due = parse_ts(clock["due"])
    if now > due:
        return "breached"
    if clock.get("buffer_days") is not None:
        if due - now <= timedelta(days=int(clock["buffer_days"])):
            return "at_risk"
        return "on_track"
    start = parse_ts(clock["start"]) if clock.get("start") else now
    total = (due - start).total_seconds() or 1.0
    left = (due - now).total_seconds()
    return "at_risk" if left / total < at_risk_fraction else "on_track"


def evaluate(dispute: dict[str, Any], now: datetime, settings: Settings) -> dict[str, Any]:
    """Each clock's status now, and the dispute's worst open one."""
    items = []
    for key, clock in (dispute.get("sla") or {}).items():
        status = _status(clock, now, settings.at_risk_fraction)
        items.append({"key": key, "label": clock["label"], "due": clock.get("due"),
                      "met_at": clock.get("met_at"), "status": status})
    worst = max((i["status"] for i in items), key=lambda s: SEVERITY[s], default="n/a")
    return {"status": worst if SEVERITY[worst] > 0 else "met", "clocks": items}


def mark_met(dispute: dict[str, Any], key: str, at: datetime) -> None:
    clock = (dispute.get("sla") or {}).get(key)
    if clock and not clock.get("met_at") and not clock.get("not_applicable"):
        clock["met_at"] = iso(at)


def mark_not_applicable(dispute: dict[str, Any], key: str) -> None:
    clock = (dispute.get("sla") or {}).get(key)
    if clock and not clock.get("met_at"):
        clock["not_applicable"] = True


def start_clock(dispute: dict[str, Any], key: str, start: datetime,
                due: Optional[datetime]) -> None:
    clock = dispute["sla"][key]
    clock["start"] = iso(start)
    clock["due"] = iso(due) if due else None
