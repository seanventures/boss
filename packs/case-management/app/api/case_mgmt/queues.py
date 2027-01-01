"""Queues, routing and SLA timers (SPEC §5.1–5.2; controls IT-01/IT-02; AT-04, AT-07, AT-08).

Timers are DB timestamps plus a scheduler tick (`sla_tick`), never in-process timers: the API
is stateless, so any worker (or the scheduler) can evaluate them, and a test moves a clock.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from .config import UNROUTED_QUEUE, PackConfig
from .model import Alert, Case


def route(config: PackConfig, alert: Alert, segment: Optional[str] = None) -> dict[str, Any]:
    """The first configured queue whose types and rule match; else Unrouted."""
    for q in config.queues:
        if alert.type not in (q.get("alert_types") or []):
            continue
        rule = q.get("rule") or {}
        if "band_in" in rule and alert.risk_band not in rule["band_in"]:
            continue
        if "segment_in" in rule and segment not in rule["segment_in"]:
            continue
        if "type_in" in rule and alert.type not in rule["type_in"]:
            continue
        if (q.get("sla_hours") or {}).get(alert.risk_band) is None:
            continue            # a queue without an SLA for this band does not take it
        return q
    return UNROUTED_QUEUE


def sla_due(queue: dict[str, Any], band: str, ingested_at: datetime) -> datetime:
    hours = (queue.get("sla_hours") or {}).get(band) or UNROUTED_QUEUE["sla_hours"][band]
    return ingested_at + timedelta(hours=float(hours))


def sla_status(alert: Alert, now: datetime, warn_at_pct: int) -> str:
    """ok | amber | red. A paused timer (pending_fp_approval with pause_on_approval) is judged
    at the moment it paused."""
    if alert.sla_due_at is None or alert.ingested_at is None:
        return "ok"
    at = alert.sla_paused_at or now
    total = (alert.sla_due_at - alert.ingested_at).total_seconds()
    used = (at - alert.ingested_at).total_seconds()
    if alert.breached or at > alert.sla_due_at:
        return "red"
    if total > 0 and used / total * 100 >= warn_at_pct:
        return "amber"
    return "ok"


def case_sla_due(config: PackConfig, priority: str, opened_at: datetime) -> datetime:
    return opened_at + timedelta(days=int(config.get("rules", "case_sla_days")[priority]))


def case_clocks(config: PackConfig, case: Case, now: datetime) -> dict[str, Any]:
    """The case SLA and the regulatory SAR deadline clock (AT-09)."""
    out: dict[str, Any] = {"sla_due_at": case.sla_due_at, "sla_overdue": False,
                           "sla_days": int(config.get("rules", "case_sla_days")[case.priority])}
    if case.sla_due_at is not None:
        out["sla_overdue"] = now > case.sla_due_at
    if case.detected_at is not None and (case.proposed_outcome or case.outcome) in \
            ("sar_filed", "str_filed") and case.state not in ("sar_filed", "closed"):
        deadline = case.detected_at + timedelta(days=int(config.get("rules",
                                                                    "sar_deadline_days")))
        days_left = (deadline.date() - now.date()).days
        warn = int(config.get("rules", "vigil").get("sar_deadline_warn_days", 5))
        out["sar_deadline"] = {"due_at": deadline, "days_left": days_left,
                               "label": f"{days_left} days left" if days_left >= 0
                               else f"{-days_left} days overdue",
                               "red": days_left <= warn}
    return out


def queue_stats(alerts: Iterable[Alert], now: datetime, *, horizon_hours: float = 4
                ) -> dict[str, Any]:
    """The queue view's numbers: count, oldest age, breaching within the horizon, and the
    clearance rate (alerts closed or promoted per hour over the last 24 h)."""
    items = list(alerts)
    open_ = [a for a in items if a.state in ("new", "queued", "in_triage",
                                              "pending_fp_approval")]
    cleared = [a for a in items if a.closed_at is not None
               and now - timedelta(hours=24) <= a.closed_at <= now]
    horizon = now + timedelta(hours=horizon_hours)
    soon = [a for a in open_ if a.sla_due_at is not None and a.sla_due_at <= horizon]
    oldest = min((a.ingested_at for a in open_ if a.ingested_at), default=None)
    return {"open": len(open_),
            "oldest_age_hours": round((now - oldest).total_seconds() / 3600, 1) if oldest
            else None,
            "breaching_within_horizon": len(soon),
            "breached": sum(1 for a in open_ if a.breached),
            "clearance_rate_per_hour": round(len(cleared) / 24, 3)}


def breach_risk(alerts: Iterable[Alert], now: datetime, *, horizon_hours: float,
                clearance_rate_per_hour: float) -> dict[str, Any]:
    """Projected breaches (SPEC §8.3): of the open alerts due within the horizon, those whose
    due time is earlier than the projected time to clear them all at the current rate
    (now + n / rate). AT-08: 12 due within 4 h at 1 per hour -> 12 h to clear -> 12 at risk."""
    horizon = now + timedelta(hours=horizon_hours)
    due = sorted((a for a in alerts if a.state in ("new", "queued", "in_triage")
                  and a.sla_due_at is not None and a.sla_due_at <= horizon),
                 key=lambda a: a.sla_due_at)
    clear_by = (now + timedelta(hours=len(due) / clearance_rate_per_hour)
                if clearance_rate_per_hour > 0 else None)
    at_risk = [a for a in due if clear_by is None or a.sla_due_at < clear_by]
    return {"count": len(at_risk), "alert_ids": [a.alert_id for a in at_risk],
            "first_breach_at": at_risk[0].sla_due_at if at_risk else None,
            "projected_clear_at": clear_by}


__all__ = ["breach_risk", "case_clocks", "case_sla_due", "queue_stats", "route", "sla_due",
           "sla_status"]
