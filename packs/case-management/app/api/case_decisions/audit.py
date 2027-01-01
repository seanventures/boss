"""Audit events for every decision, SAR, evidence-pack, retention and export action (SPEC §7.1).

One door: every action in this package builds a `CaseAuditEvent` and hands it to an `AuditSink`
in the same call that makes the change, so there is no action without its event. The pack's own
log (append-only, hash-chained, in the pack DB) is case-core's; until it lands, `ChainedLog` is the
reference sink with the same chain recipe, and the tests run against it.

THE MIRROR INTO BOSS (reusing the Phase 1 audit export, PR #667): `to_security_event` turns a case
event into one BOSS security-log event of the generic type `pack.audit_event`, so the org's signed
evidence bundle (`boss-audit-evidence/1`, identity/audit_export.py) carries every case event with no
second export path. The mirror carries ids, the action, the role and the pack event's own hash --
never `before`/`after` diffs or reasons, which can hold PII or tipping-off-sensitive text. The pack
log stays the system of record; the mirrored hash ties the two chains together.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Mapping, Optional, Protocol

from .model import Actor

GENESIS = "0" * 64
PACK_ID = "case-mgmt-aml"

#: The events this stream writes (a subset of SPEC §7.1; ingest/alert/case-view events are
#: case-core's). `emit` refuses any other action, so a typo cannot create an unmapped event.
EVENTS = frozenset({
    "alert.fp_proposed", "alert.fp_approved", "alert.fp_returned", "alert.closed",
    "alert.reopened", "case.escalated", "case.state_changed", "case.reopened",
    "decision.proposed", "decision.approved", "decision.returned", "decision.rejected",
    "decision.routed_next_tier",
    "sar.drafted", "sar.edited", "sar.marked_ready", "sar.exported", "sar.filing_recorded",
    "sar.withdrawn",
    "evidence_pack.built", "evidence_pack.downloaded", "evidence_pack.verified",
    "retention.purge_run", "export.audit_bundle",
    "auth.denied",
})


def _norm(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(_norm(v) for v in value)
    if isinstance(value, Mapping):
        return {str(k): _norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    return value


def canonical(obj: Any) -> bytes:
    """Sorted keys, compact separators, UTF-8: the bytes every hash in this package is over."""
    return json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class CaseAuditEvent:
    action: str
    object_type: str                  # alert | case | decision | sar | evidence_pack | retention | export
    object_id: str
    actor: str
    actor_kind: str
    actor_role: Optional[str]
    tenant: str
    at: datetime
    before: Mapping[str, Any] = field(default_factory=dict)
    after: Mapping[str, Any] = field(default_factory=dict)
    reason: Optional[str] = None
    request_id: Optional[str] = None
    ip: Optional[str] = None
    prev_hash: str = GENESIS
    hash: str = ""

    def body(self) -> dict[str, Any]:
        """Everything hashed: all fields but `hash`."""
        data = asdict(self)
        data.pop("hash")
        return data


def chain_hash(event: CaseAuditEvent) -> str:
    return sha256_hex(bytes.fromhex(event.prev_hash) + canonical(event.body()))


class AuditSink(Protocol):
    def emit(self, event: CaseAuditEvent) -> CaseAuditEvent: ...


class ChainedLog:
    """Append-only, hash-chained, in memory: the reference sink (case-core's DB log replaces it
    with the same recipe). `mirror` is called with every chained event (the BOSS bridge)."""

    def __init__(self, mirror: Optional[Callable[[CaseAuditEvent], Any]] = None):
        self._events: list[CaseAuditEvent] = []
        self._mirror = mirror

    def emit(self, event: CaseAuditEvent) -> CaseAuditEvent:
        if event.action not in EVENTS:
            raise ValueError(f"unknown case audit event {event.action!r}")
        prev = self._events[-1].hash if self._events else GENESIS
        chained = replace(event, prev_hash=prev, hash="")
        chained = replace(chained, hash=chain_hash(chained))
        self._events.append(chained)
        if self._mirror is not None:
            self._mirror(chained)
        return chained

    @property
    def events(self) -> tuple[CaseAuditEvent, ...]:
        return tuple(self._events)

    def for_object(self, object_id: str) -> list[CaseAuditEvent]:
        return [e for e in self._events if e.object_id == object_id
                or e.after.get("case_id") == object_id or e.before.get("case_id") == object_id]


def verify_chain(events: list[CaseAuditEvent] | tuple[CaseAuditEvent, ...]) -> Optional[int]:
    """None when unbroken, else the index of the first event whose link or hash is wrong."""
    prev = GENESIS
    for i, event in enumerate(events):
        if event.prev_hash != prev or chain_hash(event) != event.hash:
            return i
        prev = event.hash
    return None


def make_event(action: str, *, actor: Actor, role: Optional[str], tenant: str, object_type: str,
               object_id: str, at: datetime, before: Optional[Mapping[str, Any]] = None,
               after: Optional[Mapping[str, Any]] = None, reason: Optional[str] = None,
               request_id: Optional[str] = None) -> CaseAuditEvent:
    return CaseAuditEvent(action=action, object_type=object_type, object_id=object_id,
                          actor=actor.id, actor_kind=actor.kind.value, actor_role=role,
                          tenant=tenant, at=at, before=dict(before or {}),
                          after=dict(after or {}), reason=reason, request_id=request_id)


# ---- the mirror into the BOSS security log (the Phase 1 audit export, #667) -----------------------

#: The generic BOSS event type every pack app's audit event is mirrored as
#: (engine/boss_engine/identity/audit.py EVENT_TYPES).
BOSS_EVENT_TYPE = "pack.audit_event"
#: `after` keys that are ids or enums, safe to mirror (no PII, no free text, no SAR content).
_MIRRORED_KEYS = ("case_id", "alert_id", "decision_id", "sar_id", "pack_id", "kind", "tier",
                  "required_tier", "verdict", "version", "state", "from_state", "to_state",
                  "count", "manifest_sha256")


def _fields(event: CaseAuditEvent | Mapping[str, Any]) -> Mapping[str, Any]:
    """A chained event as a mapping: this package's CaseAuditEvent, or a sealed event dict of
    case-core's log (case_mgmt/audit.py, same field names)."""
    return event if isinstance(event, Mapping) else asdict(event)


def mirror_details(event: CaseAuditEvent | Mapping[str, Any]) -> dict[str, Any]:
    """The `details` of the mirrored BOSS event: ids, enums and the pack event's chain hash."""
    e = _fields(event)
    after = e.get("after") or {}
    safe = {k: _norm(after[k]) for k in _MIRRORED_KEYS if k in after}
    return {"pack_id": PACK_ID, "action": e["action"], "object_type": e["object_type"],
            "object_id": e["object_id"], "actor_role": e.get("actor_role"),
            "pack_event_hash": e["hash"], "pack_event_at": _norm(e["at"]), "fields": safe}


def to_security_event(event: CaseAuditEvent | Mapping[str, Any], *, org_id: str) -> Any:
    """The BOSS `SecurityEvent` for one case event (written with identity.audit.record in the
    caller's transaction, so the case change and its BOSS record commit together)."""
    from boss_engine.identity.audit import Outcome, SecurityEvent

    e = _fields(event)
    outcome = Outcome.DENIED if e["action"] == "auth.denied" else Outcome.SUCCESS
    return SecurityEvent(
        org_id=org_id, event_type=BOSS_EVENT_TYPE, outcome=outcome,
        actor_principal_id=e["actor"] if e.get("actor_kind") != "system" else None,
        actor_kind=e.get("actor_kind"), target_type=f"case_mgmt.{e['object_type']}",
        target_id=e["object_id"], request_id=e.get("request_id"), ip=e.get("ip"),
        details=mirror_details(e))


def boss_mirror(*, org_id: str, db: Any) -> Callable[[Any], Any]:
    """A mirror callable (for `ChainedLog(mirror=...)` or `integration.DecisionsStream`) that
    records each chained case event in the BOSS log, in the caller's transaction."""
    from boss_engine.identity import audit as boss_audit

    def _mirror(event: Any) -> Any:
        return boss_audit.record(to_security_event(event, org_id=org_id), db=db)

    return _mirror
