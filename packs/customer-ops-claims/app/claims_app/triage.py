"""Triage and SLA timers.

TRIAGE routes a new claim to one queue, with the reasons a person can read:
  coverage_review  the coverage sheet is not clean (not in force, cause not covered)
  siu_review       the rule-based fraud score reached `rules.siu_score_threshold`
  complex          injury, or an amount above the senior adjuster's payout authority
  fast_track       clean coverage, no flags, amount at most `limits.fast_track_max`
  standard         everything else
Severity (low / medium / high) follows the amount against the sum insured, and injury.

SLA timers are computed from stored timestamps and an explicit `now`, never an in-process
timer, so any worker answers the same (stateless API). Each queue has a first-contact target
(hours) and a decision target (days) in `rules.sla_targets`. A timer is `at_risk` once
`rules.sla_at_risk_ratio` of its window has gone, and `breached` past its due time."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional


def parse_ts(value: str) -> datetime:
    text = str(value).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def triage(claim: dict[str, Any], coverage: dict[str, Any], fraud_score: dict[str, Any],
           config) -> dict[str, Any]:
    amount = int(claim["loss"]["amount_claimed_minor"])
    injury = bool(claim["loss"].get("injury"))
    reasons: list[str] = []
    sum_insured = max(1, int(coverage["sum_insured_minor"]))
    share = amount / sum_insured
    severity = "high" if injury or share >= 0.5 else "medium" if share >= 0.1 else "low"

    if not coverage["clean"]:
        queue = "coverage_review"
        reasons.extend(coverage["notes"])
    elif fraud_score["score"] >= int(config.rule("siu_score_threshold")):
        queue = "siu_review"
        reasons.append(f"fraud rule score {fraud_score['score']} is at or above the "
                       f"{config.rule('siu_score_threshold')} threshold")
    elif injury or amount > config.payout_limit_minor("senior_adjuster"):
        queue = "complex"
        if injury:
            reasons.append("someone was injured")
        if amount > config.payout_limit_minor("senior_adjuster"):
            reasons.append("the amount is above a senior adjuster's payout authority")
    elif amount <= config.fast_track_max_minor and fraud_score["raised"] == 0:
        queue = "fast_track"
        reasons.append("clean coverage, no fraud flags, and a small amount")
    else:
        queue = "standard"
        reasons.append("clean coverage" + (" with flags to review" if fraud_score["raised"]
                                           else ""))
    return {"queue": queue, "severity": severity, "reasons": reasons}


def sla_due(reported_at: str, queue: str, config) -> dict[str, str]:
    target = config.sla_target(queue)
    start = parse_ts(reported_at)
    return {"first_contact_due_at": iso(start + timedelta(hours=float(target["first_contact_hours"]))),
            "decision_due_at": iso(start + timedelta(days=float(target["decision_days"])))}


def _timer(start: datetime, due: datetime, done: Optional[str], now: datetime,
           at_risk_ratio: float) -> dict[str, Any]:
    if done:
        finished = parse_ts(done)
        return {"status": "met" if finished <= due else "missed", "due_at": iso(due),
                "done_at": done}
    window = max(1.0, (due - start).total_seconds())
    used = (now - start).total_seconds() / window
    status = "breached" if now > due else "at_risk" if used >= at_risk_ratio else "on_track"
    return {"status": status, "due_at": iso(due), "done_at": None,
            "remaining_hours": round((due - now).total_seconds() / 3600, 1)}


def sla_status(claim: dict[str, Any], now: datetime, config) -> dict[str, Any]:
    start = parse_ts(claim["reported_at"])
    ratio = float(config.rule("sla_at_risk_ratio"))
    sla = claim["sla"]
    timers = {
        "first_contact": _timer(start, parse_ts(sla["first_contact_due_at"]),
                                sla.get("first_contact_at"), now, ratio),
        "decision": _timer(start, parse_ts(sla["decision_due_at"]), sla.get("decided_at"),
                           now, ratio),
    }
    order = ["on_track", "met", "at_risk", "missed", "breached"]
    worst = max((t["status"] for t in timers.values()), key=order.index)
    return {"overall": worst, **timers}
