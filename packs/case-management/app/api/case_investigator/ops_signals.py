"""The deterministic signals the pack's Vigil tasks reason over (ops/vigil-tasks.yaml; SPEC
§8.3, AT-08). These compute numbers; they never raise a finding — the Vigil agent judges them
with their context. Pure functions of their inputs (no clock: ``now`` is passed in).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Iterable, Mapping, Optional


def sla_breach_risk(queue: str, due_at: Iterable[datetime], *, clearance_per_hour: float,
                    now: datetime, horizon_hours: float = 4.0) -> dict:
    """Projected SLA breaches in ``queue`` over the horizon at the current pace.

    The open alerts are worked in due order; at ``r`` alerts per hour the k-th (1-based) is
    cleared ``k / r`` hours from now and breaches when it falls due before then. With no
    clearance at all, every alert due within the horizon breaches."""
    dues = sorted(due_at)
    horizon_end = now + timedelta(hours=horizon_hours)
    within = [d for d in dues if d <= horizon_end]
    breaching: list[datetime] = []
    for k, due in enumerate(dues, start=1):
        if due > horizon_end:
            break
        cleared_at = (now + timedelta(hours=k / clearance_per_hour)) if clearance_per_hour > 0 \
            else None
        if cleared_at is None or due < cleared_at:
            breaching.append(due)
    return {
        "queue": queue,
        "open_alerts": len(dues),
        "due_within_horizon": len(within),
        "horizon_hours": horizon_hours,
        "clearance_per_hour": clearance_per_hour,
        "projected_breaches": len(breaching),
        "first_breach_at": breaching[0].isoformat() if breaching else None,
        "breach_by": breaching[-1].isoformat() if breaching else None,
    }


def volume_anomaly(alert_type: str, current: int, history: Mapping[str, int], *,
                   at: datetime, weeks: int = 4, min_weeks: int = 2) -> dict:
    """Inflow of ``alert_type`` in the hour starting ``at`` against the same hour and weekday
    over the last ``weeks`` weeks. ``history`` maps an ISO hour (``YYYY-MM-DDTHH``) to its
    count; a missing hour counts as no history, not as zero."""
    seen: list[int] = []
    for w in range(1, weeks + 1):
        key = (at - timedelta(weeks=w)).strftime("%Y-%m-%dT%H")
        if key in history:
            seen.append(int(history[key]))
    baseline: Optional[float] = float(median(seen)) if len(seen) >= min_weeks else None
    ratio = (round(current / baseline, 2) if baseline else None) if baseline is not None else None
    return {
        "type": alert_type,
        "hour": at.strftime("%Y-%m-%dT%H:00Z"),
        "current": current,
        "baseline": baseline,
        "weeks_of_history": len(seen),
        "ratio": ratio,
        "enough_history": baseline is not None,
    }


__all__ = ["sla_breach_risk", "volume_anomaly"]
