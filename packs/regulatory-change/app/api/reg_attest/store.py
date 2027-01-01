"""Where attestation state lives. The pack API is stateless (a standing BOSS rule): several workers
serve it and restarts happen, so all truth is in the database and no worker keeps state or timers.

One contract, two stores, one contract test against both
(engine/tests/packs_reg_change/test_attestation_store_contract.py):

    MemoryStore   for unit tests and the demo; a process-wide lock stands in for transactions
    PgStore       the pack's Postgres (app/db/001_attestation.sql), what a deployment runs

Every service operation runs in one `store.tx()`: the state change, its audit event, the
escalation step and its outbox notifications commit together or not at all. Exactly-once across
workers and restarts comes from the database:
  * an attestation per (control, period) is a UNIQUE key: `insert_attestation` answers False when
    another worker opened it first;
  * `get(..., for_update=True)` row-locks the attestation, so two sweeps serialize on it;
  * an escalation step is a (attestation, level) PRIMARY KEY: `claim_escalation` answers False when
    the step was already taken, so a step can never fire twice;
  * the audit chain appends under a transaction-scoped advisory lock, so N writers keep one chain.
Escalation has no timers: each sweep computes the due level from the stored due date and the
stored level (schedule.escalation_level), so a sweep after a restart does exactly what is missing.
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Protocol, Sequence

from .audit import GENESIS, AuditEvent, AuditLog, build_event

MIGRATIONS = Path(__file__).resolve().parents[2] / "db"


class Tx(Protocol):
    def owner(self, control_id: str) -> Optional[str]: ...
    def owners(self) -> dict[str, str]: ...
    def set_owner(self, control_id: str, owner_id: str, *, by: str, at: datetime) -> None: ...
    def get(self, attestation_id: str, *, for_update: bool = False) -> Any: ...
    def find(self, control_id: str, period: str) -> Any: ...
    def all(self) -> list[Any]: ...
    def insert_attestation(self, item: Any, *, at: datetime) -> bool: ...
    def save(self, item: Any, *, at: datetime) -> None: ...
    def claim_escalation(self, attestation_id: str, level: int, *, at: datetime,
                         recipients: Sequence[str]) -> bool: ...
    def link_escalation_audit(self, attestation_id: str, level: int, seq: int) -> None: ...
    def outbox(self, note: Any, *, at: datetime) -> None: ...
    def touch_schedule(self, control_id: str, *, cadence: str, period: str, due: Any,
                       at: datetime) -> None: ...
    def append_audit(self, action: str, *, actor_id: str, object_type: str, object_id: str,
                     at: datetime, details: Optional[dict[str, Any]] = None) -> AuditEvent: ...
    def audit_events(self, *, object_id: Optional[str] = None) -> list[AuditEvent]: ...


class Store(Protocol):
    def tx(self) -> Any: ...


def _from_record(record: dict[str, Any]) -> Any:
    from .attestation import Attestation
    return Attestation.from_dict(record)


# ---- memory ---------------------------------------------------------------------------------------

class MemoryStore:
    """In-process state behind one re-entrant lock. Writes apply at once (a raised refusal happens
    before any write in the service), so there is nothing to roll back."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owners: dict[str, str] = {}
        self._items: dict[str, Any] = {}
        self._escalations: dict[tuple[str, int], dict[str, Any]] = {}
        self._schedules: dict[str, dict[str, Any]] = {}
        self.notifications: list[Any] = []
        self._audit = AuditLog()

    @contextmanager
    def tx(self) -> Iterator["MemoryStore"]:
        with self._lock:
            yield self

    def owner(self, control_id: str) -> Optional[str]:
        return self._owners.get(control_id)

    def owners(self) -> dict[str, str]:
        return dict(self._owners)

    def set_owner(self, control_id: str, owner_id: str, *, by: str, at: datetime) -> None:
        self._owners[control_id] = owner_id

    def get(self, attestation_id: str, *, for_update: bool = False) -> Any:
        return self._items.get(attestation_id)

    def find(self, control_id: str, period: str) -> Any:
        return next((a for a in self._items.values()
                     if a.control_id == control_id and a.period == period), None)

    def all(self) -> list[Any]:
        return list(self._items.values())

    def insert_attestation(self, item: Any, *, at: datetime) -> bool:
        if self.find(item.control_id, item.period) is not None or item.id in self._items:
            return False
        self._items[item.id] = item
        return True

    def save(self, item: Any, *, at: datetime) -> None:
        if item.id not in self._items:
            raise KeyError(item.id)
        self._items[item.id] = item

    def claim_escalation(self, attestation_id: str, level: int, *, at: datetime,
                         recipients: Sequence[str]) -> bool:
        key = (attestation_id, level)
        if key in self._escalations:
            return False
        self._escalations[key] = {"at": at.isoformat(), "recipients": list(recipients), "audit_seq": None}
        return True

    def link_escalation_audit(self, attestation_id: str, level: int, seq: int) -> None:
        self._escalations[(attestation_id, level)]["audit_seq"] = seq

    def outbox(self, note: Any, *, at: datetime) -> None:
        self.notifications.append(note)

    def touch_schedule(self, control_id: str, *, cadence: str, period: str, due: Any,
                       at: datetime) -> None:
        self._schedules[control_id] = {"cadence": cadence, "last_period": period, "last_due": due}

    def append_audit(self, action: str, *, actor_id: str, object_type: str, object_id: str,
                     at: datetime, details: Optional[dict[str, Any]] = None) -> AuditEvent:
        return self._audit.emit(action, actor_id=actor_id, object_type=object_type,
                                object_id=object_id, at=at, details=details)

    def audit_events(self, *, object_id: Optional[str] = None) -> list[AuditEvent]:
        return self._audit.events(object_id=object_id)


# ---- Postgres -------------------------------------------------------------------------------------

def apply_migrations(engine: Any) -> None:
    """Apply app/db/*.sql in name order (each is idempotent)."""
    from sqlalchemy import text

    for path in sorted(MIGRATIONS.glob("*.sql")):
        sql = path.read_text(encoding="utf-8")
        statements = [s.strip() for s in _strip_comments(sql).split(";") if s.strip()]
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))


def _strip_comments(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


class PgStore:
    """The pack's Postgres. Every `tx()` is one database transaction on its own connection."""

    def __init__(self, engine: Any):
        self.engine = engine

    @contextmanager
    def tx(self) -> Iterator["_PgTx"]:
        with self.engine.begin() as conn:
            yield _PgTx(conn)


class _PgTx:
    def __init__(self, conn: Any):
        self.c = conn

    def _x(self, sql: str, params: Optional[dict[str, Any]] = None):
        from sqlalchemy import text
        return self.c.execute(text(sql), params or {})

    def owner(self, control_id: str) -> Optional[str]:
        return self._x("SELECT owner_id FROM reg_attest_owners WHERE control_id = :c",
                       {"c": control_id}).scalar()

    def owners(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self._x("SELECT control_id, owner_id FROM reg_attest_owners")}

    def set_owner(self, control_id: str, owner_id: str, *, by: str, at: datetime) -> None:
        self._x("INSERT INTO reg_attest_owners (control_id, owner_id, assigned_by, assigned_at) "
                "VALUES (:c, :o, :b, :t) ON CONFLICT (control_id) DO UPDATE SET owner_id = :o, "
                "assigned_by = :b, assigned_at = :t", {"c": control_id, "o": owner_id, "b": by, "t": at})

    def _one(self, where: str, params: dict[str, Any], lock: bool = False) -> Any:
        row = self._x(f"SELECT record FROM reg_attest_attestations WHERE {where}"
                      + (" FOR UPDATE" if lock else ""), params).scalar()
        return _from_record(row) if row is not None else None

    def get(self, attestation_id: str, *, for_update: bool = False) -> Any:
        return self._one("id = :i", {"i": attestation_id}, lock=for_update)

    def find(self, control_id: str, period: str) -> Any:
        return self._one("control_id = :c AND period = :p", {"c": control_id, "p": period})

    def all(self) -> list[Any]:
        return [_from_record(r[0]) for r in
                self._x("SELECT record FROM reg_attest_attestations ORDER BY control_id, period")]

    def _params(self, item: Any, at: datetime) -> dict[str, Any]:
        return {"i": item.id, "c": item.control_id, "p": item.period, "d": item.due,
                "o": item.owner_id, "s": item.status, "l": item.escalation_level,
                "r": json.dumps(item.as_dict(), sort_keys=True), "t": at}

    def insert_attestation(self, item: Any, *, at: datetime) -> bool:
        res = self._x(
            "INSERT INTO reg_attest_attestations (id, control_id, period, due, owner_id, status, "
            "escalation_level, record, updated_at) VALUES (:i, :c, :p, :d, :o, :s, :l, "
            "CAST(:r AS JSONB), :t) ON CONFLICT DO NOTHING", self._params(item, at))
        return res.rowcount == 1

    def save(self, item: Any, *, at: datetime) -> None:
        res = self._x(
            "UPDATE reg_attest_attestations SET owner_id = :o, status = :s, escalation_level = :l, "
            "record = CAST(:r AS JSONB), updated_at = :t WHERE id = :i", self._params(item, at))
        if res.rowcount != 1:
            raise KeyError(item.id)

    def claim_escalation(self, attestation_id: str, level: int, *, at: datetime,
                         recipients: Sequence[str]) -> bool:
        res = self._x(
            "INSERT INTO reg_attest_escalations (attestation_id, level, escalated_at, recipients) "
            "VALUES (:a, :l, :t, CAST(:r AS JSONB)) ON CONFLICT DO NOTHING",
            {"a": attestation_id, "l": level, "t": at, "r": json.dumps(list(recipients))})
        return res.rowcount == 1

    def link_escalation_audit(self, attestation_id: str, level: int, seq: int) -> None:
        self._x("UPDATE reg_attest_escalations SET audit_seq = :s WHERE attestation_id = :a AND "
                "level = :l", {"s": seq, "a": attestation_id, "l": level})

    def outbox(self, note: Any, *, at: datetime) -> None:
        self._x("INSERT INTO reg_attest_notifications (attestation_id, level, recipient_id, subject, "
                "body, created_at) VALUES (:a, :l, :r, :s, :b, :t)",
                {"a": note.attestation_id, "l": note.level, "r": note.recipient_id,
                 "s": note.subject, "b": note.body, "t": at})

    def touch_schedule(self, control_id: str, *, cadence: str, period: str, due: Any,
                       at: datetime) -> None:
        self._x("INSERT INTO reg_attest_schedules (control_id, cadence, last_period, last_due, "
                "updated_at) VALUES (:c, :k, :p, :d, :t) ON CONFLICT (control_id) DO UPDATE SET "
                "cadence = :k, last_period = :p, last_due = :d, updated_at = :t",
                {"c": control_id, "k": cadence, "p": period, "d": due, "t": at})

    def append_audit(self, action: str, *, actor_id: str, object_type: str, object_id: str,
                     at: datetime, details: Optional[dict[str, Any]] = None) -> AuditEvent:
        # One chain for N writers: the advisory lock is held to the end of this transaction.
        self._x("SELECT pg_advisory_xact_lock(hashtext('reg_attest_audit'))")
        last = self._x("SELECT seq, hash FROM reg_attest_audit ORDER BY seq DESC LIMIT 1").first()
        seq, prev = (int(last[0]) + 1, last[1]) if last else (1, GENESIS)
        event = build_event(seq, prev, action, actor_id=actor_id, object_type=object_type,
                            object_id=object_id, at=at, details=details)
        self._x("INSERT INTO reg_attest_audit (seq, ts, action, actor_id, object_type, object_id, "
                "details, prev_hash, hash) VALUES (:seq, :ts, :action, :actor_id, :object_type, "
                ":object_id, CAST(:details AS JSONB), :prev_hash, :hash)",
                dict(asdict(event), details=json.dumps(event.details, sort_keys=True)))
        return event

    def audit_events(self, *, object_id: Optional[str] = None) -> list[AuditEvent]:
        where, params = ("WHERE object_id = :o", {"o": object_id}) if object_id else ("", {})
        rows = self._x("SELECT seq, ts, action, actor_id, object_type, object_id, details, "
                       f"prev_hash, hash FROM reg_attest_audit {where} ORDER BY seq", params)
        return [AuditEvent(seq=int(r[0]), ts=r[1], action=r[2], actor_id=r[3], object_type=r[4],
                           object_id=r[5], details=r[6] if isinstance(r[6], dict) else json.loads(r[6]),
                           prev_hash=r[7], hash=r[8]) for r in rows]
