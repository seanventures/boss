"""The attestation audit trail: append-only, hash-chained, one event per action.

One door: every state change in attestation.py calls `AuditLog.emit` in the same call that makes
the change, so there is no action without its event, and `emit` refuses an action outside
`EVENTS` (a typo cannot create an unmapped event). Each event's hash covers the previous hash and
the event's canonical JSON, so a changed, dropped or reordered event breaks `verify()`.

The log rides in the org's signed evidence bundle (PR #667, `boss-audit-evidence/1`) as the
attachment `attachments/regulatory-change/attestation-audit.json` (report.bundle_attachments), so
a recipient re-verifies the chain offline with `verify_events` and the bundle signature covers it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

GENESIS = "0" * 64
FORMAT = "boss-regchange-attestation-audit/1"

EVENTS = frozenset({
    "owner.assigned", "owner.unassigned",
    "attestation.opened", "attestation.submitted", "attestation.approved",
    "attestation.returned", "attestation.escalated", "attestation.notified",
    "attestation.refused", "attestation.exception_raised", "attestation.exception_closed",
    "report.generated", "report.exported",
})


@dataclass(frozen=True)
class AuditEvent:
    seq: int
    ts: str
    action: str
    actor_id: str
    object_type: str
    object_id: str
    details: Mapping[str, Any] = field(default_factory=dict)
    prev_hash: str = GENESIS
    hash: str = ""


def _canonical(event: Mapping[str, Any]) -> bytes:
    body = {k: event[k] for k in ("seq", "ts", "action", "actor_id", "object_type", "object_id",
                                  "details", "prev_hash")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str).encode("utf-8")


def chain_hash(event: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(event)).hexdigest()


def build_event(seq: int, prev_hash: str, action: str, *, actor_id: str, object_type: str,
                object_id: str, at: datetime, details: Optional[Mapping[str, Any]] = None) -> AuditEvent:
    """The next event of a chain whose last event is (seq - 1, prev_hash). Every store appends
    through this, so the memory and Postgres chains hash identically."""
    if action not in EVENTS:
        raise ValueError(f"unknown audit action {action!r}")
    if not actor_id:
        raise ValueError("an audit event needs an actor")
    draft = {"seq": seq, "ts": at.isoformat(), "action": action,
             "actor_id": actor_id, "object_type": object_type, "object_id": object_id,
             "details": json.loads(json.dumps(dict(details or {}), default=str)),
             "prev_hash": prev_hash}
    return AuditEvent(**draft, hash=chain_hash(draft))


def export_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    return {"format": FORMAT, "events": events, "head": events[-1]["hash"] if events else GENESIS,
            "verification": verify_events(events)}


class AuditLog:
    """A chain held in a list (the memory store's log)."""

    def __init__(self) -> None:
        self._events: list[AuditEvent] = []

    def emit(self, action: str, *, actor_id: str, object_type: str, object_id: str,
             at: datetime, details: Optional[Mapping[str, Any]] = None) -> AuditEvent:
        prev = self._events[-1].hash if self._events else GENESIS
        event = build_event(len(self._events) + 1, prev, action, actor_id=actor_id,
                            object_type=object_type, object_id=object_id, at=at, details=details)
        self._events.append(event)
        return event

    def events(self, *, object_id: Optional[str] = None) -> list[AuditEvent]:
        return [e for e in self._events if object_id is None or e.object_id == object_id]

    def as_dicts(self) -> list[dict[str, Any]]:
        return [asdict(e) for e in self._events]

    def export(self) -> dict[str, Any]:
        return export_events(self.as_dicts())


def verify_events(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Re-compute the chain. Never raises: {ok, events, errors}."""
    errors: list[str] = []
    prev, n = GENESIS, 0
    for n, event in enumerate(events, start=1):
        if event.get("seq") != n:
            errors.append(f"event {n}: seq {event.get('seq')!r} out of order")
            break
        if event.get("prev_hash") != prev:
            errors.append(f"seq {n}: prev_hash does not name the event before it")
            break
        try:
            digest = chain_hash(event)
        except (KeyError, TypeError):
            errors.append(f"seq {n}: the event cannot be hashed")
            break
        if digest != event.get("hash"):
            errors.append(f"seq {n}: the hash does not re-compute")
            break
        prev = digest
    return {"ok": not errors, "events": n, "errors": errors}
