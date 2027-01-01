"""The append-only, hash-chained audit log (SPEC §7.1, control RK-02, AT-21).

Every event carries the hash of the one before it in the same tenant's chain, and its own
hash over its canonical content (the `hash` field excluded). Changing any stored row breaks
the chain at that row, and `verify_chain` names the first broken event id.

The chain is appended by the store under a per-tenant lock (the in-memory store's mutex; a
Postgres advisory transaction lock in PgStore), so N API workers append one chain.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Optional

GENESIS = "0" * 64

#: Every event name the pack emits (SPEC §7.1); the manifest's evidence.audit_trail.events is
#: held equal to this by a test, and `record()` refuses a name not in it.
EVENTS: tuple[str, ...] = (
    # ingest
    "ingest.file_received", "ingest.file_processed", "ingest.row_rejected", "alert.ingested",
    "alert.deduplicated", "alert.scored", "alert.routed",
    # alert
    "alert.claimed", "alert.assigned", "alert.released", "alert.viewed", "alert.fp_proposed",
    "alert.fp_approved", "alert.fp_returned", "alert.closed", "alert.promoted",
    "alert.reopened", "alert.sla_warned", "alert.sla_breached",
    # case
    "case.created", "case.viewed", "case.state_changed", "case.field_changed",
    "case.alert_linked", "case.escalated", "case.reassigned", "case.legal_hold_set",
    "case.reopened", "case.sla_breached",
    # evidence
    "note.added", "attachment.uploaded", "attachment.downloaded", "screening.requested",
    "screening.hit_dispositioned",
    # ai
    "ai.requested", "ai.draft_produced", "narrative.edited", "narrative.accepted",
    # decision
    "decision.proposed", "decision.approved", "decision.returned", "decision.rejected",
    "decision.routed_next_tier",
    # sar
    "sar.drafted", "sar.edited", "sar.marked_ready", "sar.exported", "sar.filing_recorded",
    "sar.withdrawn",
    # evidence pack
    "evidence_pack.built", "evidence_pack.downloaded", "evidence_pack.verified",
    # admin
    "config.overlay_proposed", "config.overlay_applied", "user.role_mapped",
    "retention.purge_run", "export.audit_bundle",
    # qa
    "qa.sample_drawn", "qa.review_submitted", "qa.finding_raised",
    # security
    "auth.denied", "pii.unmask",
)

HASHED_FIELDS = ("event_id", "seq", "at", "actor", "actor_kind", "actor_role", "tenant",
                 "object_type", "object_id", "action", "before", "after", "reason", "ip",
                 "request_id", "prev_hash")


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_plain(v) for v in value]
        return sorted(items, key=str) if isinstance(value, (set, frozenset)) else items
    return value


def canonical(event: dict[str, Any]) -> bytes:
    body = {k: _plain(event.get(k)) for k in HASHED_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def event_hash(event: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(event)).hexdigest()


def seal(event: dict[str, Any], prev_hash: Optional[str], seq: int) -> dict[str, Any]:
    event = {k: _plain(v) for k, v in event.items()}
    event["prev_hash"] = prev_hash or GENESIS
    event["seq"] = seq
    event["hash"] = event_hash(event)
    return event


def verify_chain(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """{valid, count, first_broken}: walks one tenant's chain in seq order."""
    prev = GENESIS
    count = 0
    for ev in sorted(events, key=lambda e: e["seq"]):
        count += 1
        if ev.get("prev_hash") != prev or event_hash(ev) != ev.get("hash"):
            return {"valid": False, "count": count, "first_broken": ev.get("event_id")}
        prev = ev["hash"]
    return {"valid": True, "count": count, "first_broken": None}


def diff(before: Optional[dict[str, Any]], after: Optional[dict[str, Any]]
         ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Only the fields that changed, on each side."""
    before, after = before or {}, after or {}
    keys = [k for k in sorted(set(before) | set(after))
            if k not in ("updated_at", "version") and before.get(k) != after.get(k)]
    return ({k: _plain(before.get(k)) for k in keys}, {k: _plain(after.get(k)) for k in keys})


__all__ = ["EVENTS", "GENESIS", "canonical", "diff", "event_hash", "seal", "verify_chain"]
