"""Who is acting, and the audit trail every write lands in.

STUB SEAM (case-core): the Case Management pack's identity, role mapping and hash-chained audit
log belong to the case-core stream. Until its skeleton lands, this module holds the smallest
shape the investigator needs: an :class:`Actor` and an :class:`AuditSink`. The in-memory sink is
hash-chained the way SPEC §7.1 says the real one is, so the tests can assert order and
integrity; case-core's sink replaces it by implementing the same ``emit``.
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Protocol

#: The case roles (SPEC §1). ``admin`` holds none of the case rights (segregation of duties).
CASE_ROLES = ("analyst", "investigator", "checker", "mlro", "qa", "auditor", "admin")
#: Who may screen, disposition hits and draft/edit/accept narratives.
WORKING_ROLES = frozenset({"analyst", "investigator", "mlro"})
#: Who may read a case's screening, graph and narrative.
READING_ROLES = frozenset({"analyst", "investigator", "checker", "mlro", "qa", "auditor"})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Actor:
    """``kind`` is ``user``, ``agent`` or ``system``. An agent identity never determines
    anything: every determination in this package refuses ``kind == "agent"`` in code."""

    id: str
    kind: str = "user"
    roles: frozenset = field(default_factory=frozenset)

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"

    def holds(self, allowed: frozenset) -> bool:
        return bool(set(self.roles) & set(allowed))

    @property
    def label(self) -> str:
        return f"{self.kind}:{self.id}"


class Refused(Exception):
    """An action refused by policy. ``status`` is the HTTP answer: 403 (not allowed), 404 (not
    found or not visible), 409 (not possible in this state), 422 (bad input)."""

    def __init__(self, message: str, status: int = 409, *, code: str = "refused",
                 detail: Optional[Mapping[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.detail = dict(detail or {})


class AuditSink(Protocol):
    def emit(self, *, actor: Actor, action: str, object_type: str, object_id: str,
             before: Optional[Mapping[str, Any]] = None,
             after: Optional[Mapping[str, Any]] = None,
             reason: Optional[str] = None) -> dict[str, Any]: ...


class MemoryAudit:
    """Append-only, hash-chained (``prev_hash`` -> ``hash``), in process. A stand-in for
    case-core's DB-backed audit log; same event fields as SPEC §7.1."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []

    def emit(self, *, actor: Actor, action: str, object_type: str, object_id: str,
             before: Optional[Mapping[str, Any]] = None,
             after: Optional[Mapping[str, Any]] = None,
             reason: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            prev = self.events[-1]["hash"] if self.events else ""
            event = {
                "event_id": f"evt_{len(self.events) + 1:06d}",
                "at": utcnow().isoformat(),
                "actor": actor.label,
                "actor_role": sorted(actor.roles)[0] if actor.roles else actor.kind,
                "object_type": object_type, "object_id": object_id, "action": action,
                "before": dict(before or {}), "after": dict(after or {}),
                "reason": reason, "prev_hash": prev,
            }
            body = json.dumps(event, sort_keys=True, default=str, separators=(",", ":"))
            event["hash"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
            self.events.append(event)
            return event

    def actions(self) -> list[str]:
        return [e["action"] for e in self.events]

    def verify_chain(self) -> Optional[str]:
        """The first broken event id, or None when the chain is whole."""
        prev = ""
        for e in self.events:
            body = {k: v for k, v in e.items() if k != "hash"}
            if body["prev_hash"] != prev:
                return e["event_id"]
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str,
                                               separators=(",", ":")).encode()).hexdigest()
            if digest != e["hash"]:
                return e["event_id"]
            prev = e["hash"]
        return None


def require_human(actor: Actor, audit: AuditSink, *, action: str, object_type: str,
                  object_id: str, allowed: frozenset = WORKING_ROLES) -> None:
    """A determination is a person's (SPEC §6.4): an agent identity is refused with 403 and an
    ``auth.denied`` event naming it, and so is a person without a working case role."""
    # Admin and the case roles are exclusive (SPEC §1): an admin never determines anything.
    if actor.is_agent or actor.kind != "user" or "admin" in actor.roles \
            or not actor.holds(allowed):
        audit.emit(actor=actor, action="auth.denied", object_type=object_type,
                   object_id=object_id, after={"attempted": action}, reason=(
                       "an agent identity never makes a determination" if actor.is_agent
                       else "the actor holds no role that may do this"))
        raise Refused(f"{actor.label} may not {action}", 403, code="forbidden")


def require_reader(actor: Actor, audit: AuditSink, *, object_type: str, object_id: str) -> None:
    """Reads are open to case roles and to the assistant's own agent identity (it must read the
    facts it cites); never to an admin without a case role."""
    if actor.is_agent or actor.kind == "system":
        return
    if not actor.holds(READING_ROLES):
        audit.emit(actor=actor, action="auth.denied", object_type=object_type,
                   object_id=object_id, after={"attempted": "read"},
                   reason="the actor holds no case role")
        raise Refused("not visible", 404, code="not_found")


__all__ = ["Actor", "AuditSink", "CASE_ROLES", "MemoryAudit", "READING_ROLES", "Refused",
           "WORKING_ROLES", "require_human", "require_reader", "utcnow"]
