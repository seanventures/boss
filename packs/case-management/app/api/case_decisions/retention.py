"""Retention rules and the daily purge (SPEC §7.3, AT-22; overlay `rules.retention` and
`rules.retention_override_reason`, the shape case-core's config.py declares).

Defaults: alerts closed as FP, cases, decisions, evidence packs and the audit log are kept 5 years
after closure (or after the end of the customer relationship, if later, with
`retention.anchor: relationship_end_if_later`); SARs 5 years after filing. The floor is 5 years:
an overlay may go lower only with `retention.override_reason`, and the reason is recorded.

The purge is a pure plan (`plan_purge`) plus its audit event: it never touches a record under
legal hold (a case's hold covers its decisions, SAR, evidence packs and audit rows), it leaves a
tombstone for every purged record (id, kind, content hash, purge date), and an audit record ABOUT a
purge is never itself purged. Deleting the rows is case-core's storage job, in the same
transaction as the `retention.purge_run` event.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Optional

from .audit import AuditSink, make_event
from .model import Actor

FLOOR_YEARS = 5
KINDS = ("alert", "case", "decision", "evidence_pack", "audit", "sar")
#: Decisions, evidence packs and the case's audit rows follow `case_years` unless set.
DEFAULTS: dict[str, Any] = {
    "alert_closed_fp_years": 5, "case_years": 5, "sar_years": 5,
    "anchor": "relationship_end_if_later",
}
_FOLLOW_CASE = ("decision_years", "evidence_pack_years", "audit_years")
_YEAR_KEY = {"alert": "alert_closed_fp_years", "case": "case_years", "decision": "decision_years",
             "evidence_pack": "evidence_pack_years", "audit": "audit_years", "sar": "sar_years"}
#: Audit actions that are never purged: the record of a purge outlives what it purged.
NEVER_PURGED_ACTIONS = frozenset({"retention.purge_run"})


def validate_retention_overlay(retention: Mapping[str, Any],
                               override_reason: Optional[str] = None) -> list[str]:
    problems = []
    for key in retention:
        if key not in DEFAULTS and key not in _FOLLOW_CASE and key != "purge_on_legal_hold":
            problems.append(f"retention.{key}: unknown key")
    if "purge_on_legal_hold" in retention:
        problems.append("retention.purge_on_legal_hold: a legal hold always blocks a purge")
    reason = (override_reason or "").strip()
    for kind, key in _YEAR_KEY.items():
        if key in retention:
            value = retention[key]
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                problems.append(f"retention.{key}: must be a whole number of years >= 1")
            elif value < FLOOR_YEARS and not reason:
                problems.append(f"retention.{key}: {value} years is below the {FLOOR_YEARS}-year "
                                "floor; set rules.retention_override_reason to go lower")
    if retention.get("anchor", "relationship_end_if_later") not in ("closure",
                                                                     "relationship_end_if_later"):
        problems.append("retention.anchor: closure or relationship_end_if_later")
    return problems


@dataclass(frozen=True)
class RetentionPolicy:
    years: Mapping[str, int]
    anchor: str
    override_reason: Optional[str]

    @classmethod
    def from_overlay(cls, retention: Optional[Mapping[str, Any]] = None,
                     override_reason: Optional[str] = None) -> "RetentionPolicy":
        retention = dict(retention or {})
        problems = validate_retention_overlay(retention, override_reason)
        if problems:
            raise ValueError("; ".join(problems))
        merged = {**DEFAULTS, **retention}
        for key in _FOLLOW_CASE:
            merged.setdefault(key, merged["case_years"])
        return cls(years={k: int(merged[v]) for k, v in _YEAR_KEY.items()},
                   anchor=merged["anchor"], override_reason=(override_reason or "").strip() or None)


@dataclass(frozen=True)
class RetentionItem:
    kind: str                           # one of KINDS
    object_id: str
    content_hash: str
    case_id: Optional[str] = None       # the case it belongs to (its legal hold covers this)
    closed_at: Optional[datetime] = None
    filed_at: Optional[datetime] = None  # SARs
    relationship_ended_at: Optional[datetime] = None
    legal_hold: bool = False
    action: Optional[str] = None        # audit rows: the event's action


@dataclass(frozen=True)
class Tombstone:
    kind: str
    object_id: str
    content_hash: str
    purged_at: datetime
    case_id: Optional[str] = None


def _add_years(when: datetime, years: int) -> datetime:
    try:
        return when.replace(year=when.year + years)
    except ValueError:  # 29 February
        return when.replace(year=when.year + years, day=28)


def due_at(item: RetentionItem, policy: RetentionPolicy) -> Optional[datetime]:
    """When the item may be purged, or None (not closed yet / never purged)."""
    if item.kind == "audit" and item.action in NEVER_PURGED_ACTIONS:
        return None
    start = item.filed_at if item.kind == "sar" else item.closed_at
    if start is None:
        return None
    if policy.anchor == "relationship_end_if_later" and item.relationship_ended_at is not None \
            and item.relationship_ended_at > start:
        start = item.relationship_ended_at
    return _add_years(start, policy.years[item.kind])


def plan_purge(items: Iterable[RetentionItem], *, now: datetime, policy: RetentionPolicy
               ) -> tuple[list[Tombstone], dict[str, Any]]:
    """(tombstones of what to purge, counts). Legal hold on a case covers all its records."""
    items = list(items)
    held_cases = {i.case_id or i.object_id for i in items if i.legal_hold
                  and (i.kind == "case" or i.case_id)}
    purge: list[Tombstone] = []
    skipped_hold = not_due = 0
    for item in items:
        when = due_at(item, policy)
        if when is None or when > now:
            not_due += 1
            continue
        owner = item.object_id if item.kind == "case" else item.case_id
        if item.legal_hold or (owner is not None and owner in held_cases):
            skipped_hold += 1
            continue
        purge.append(Tombstone(kind=item.kind, object_id=item.object_id,
                               content_hash=item.content_hash, purged_at=now, case_id=item.case_id))
    by_kind = {k: sum(1 for t in purge if t.kind == k) for k in KINDS}
    return purge, {"count": len(purge), "by_kind": by_kind, "skipped_legal_hold": skipped_hold,
                   "not_due": not_due}


def run_purge(items: Iterable[RetentionItem], *, now: datetime, policy: RetentionPolicy,
              tenant: str, actor: Actor, sink: AuditSink) -> list[Tombstone]:
    """The daily job: plan, then write `retention.purge_run` with the counts (always, even when
    nothing was due: a purge that ran is evidence the control operates)."""
    tombstones, counts = plan_purge(items, now=now, policy=policy)
    sink.emit(make_event("retention.purge_run", actor=actor, role="system", tenant=tenant,
                         object_type="retention", object_id=f"purge-{now.date().isoformat()}",
                         at=now, after={**counts, "override_reason": policy.override_reason,
                                        "purged": [t.object_id for t in tombstones]}))
    return tombstones


def years_ago(now: datetime, years: int, *, days: int = 0) -> datetime:
    """A test and seed helper: `years` calendar years and `days` days before `now`."""
    return _add_years(now, -years) - timedelta(days=days)


__all__ = ["RetentionPolicy", "RetentionItem", "Tombstone", "plan_purge", "run_purge",
           "validate_retention_overlay", "due_at", "years_ago", "FLOOR_YEARS"]
