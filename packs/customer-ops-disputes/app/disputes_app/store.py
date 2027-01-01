"""Persistence: one small interface, two implementations.

  PostgresStore  the app's own Postgres (DATABASE_URL, the app runtime contract); every unit of
                 work is one transaction, documents carry a version (optimistic concurrency, so
                 N API workers never overwrite each other), and the audit chain is appended
                 under a transaction-scoped advisory lock.
  MemoryStore    the same semantics in-process, for TESTS ONLY: the app never picks it (with
                 no DATABASE_URL it refuses to start); a test passes it explicitly.

All truth lives here: the API process keeps no state between requests.
"""
from __future__ import annotations

import copy
import json
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from . import audit
from .domain import DisputeError

KINDS = ("dispute", "approval", "user", "setting")
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def _conflict(kind: str, doc_id: str) -> DisputeError:
    return DisputeError(f"the {kind} {doc_id} changed while you worked on it; reload and retry",
                        code="conflict", status=409)


class MemoryTx:
    def __init__(self, store: "MemoryStore"):
        self.s = store

    def get(self, kind: str, doc_id: str) -> Optional[dict[str, Any]]:
        found = self.s.docs[kind].get(doc_id)
        return copy.deepcopy(found) if found else None

    def put(self, kind: str, doc: dict[str, Any]) -> dict[str, Any]:
        current = self.s.docs[kind].get(doc["id"])
        version = doc.get("version")
        if current is None:
            if version not in (None, 0):
                raise _conflict(kind, doc["id"])
        elif current.get("version") != version:
            raise _conflict(kind, doc["id"])
        saved = copy.deepcopy(dict(doc, version=(version or 0) + 1))
        self.s.docs[kind][doc["id"]] = saved
        return copy.deepcopy(saved)

    def list(self, kind: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(d) for _, d in sorted(self.s.docs[kind].items())]

    def next_number(self, name: str) -> int:
        self.s.counters[name] = self.s.counters.get(name, 0) + 1
        return self.s.counters[name]

    def append_audit(self, event: dict[str, Any]) -> dict[str, Any]:
        prev = self.s.audit[-1]["hash"] if self.s.audit else None
        sealed = audit.seal(event, seq=len(self.s.audit) + 1, prev_hash=prev)
        self.s.audit.append(sealed)
        return copy.deepcopy(sealed)

    def audit_events(self, dispute_id: Optional[str] = None) -> list[dict[str, Any]]:
        return [copy.deepcopy(e) for e in self.s.audit
                if dispute_id is None or e["dispute_id"] == dispute_id]

    def put_blob(self, blob_id: str, dispute_id: str, sha256: str, content: bytes) -> None:
        self.s.blobs[blob_id] = {"dispute_id": dispute_id, "sha256": sha256,
                                 "content": bytes(content)}

    def get_blob(self, blob_id: str) -> Optional[dict[str, Any]]:
        found = self.s.blobs.get(blob_id)
        return dict(found) if found else None


class MemoryStore:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in KINDS}
        self.audit: list[dict[str, Any]] = []
        self.counters: dict[str, int] = {}
        self.blobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def migrate(self) -> None:
        return None

    def ready(self) -> bool:
        return True

    @contextmanager
    def unit(self) -> Iterator[MemoryTx]:
        """All or nothing, like a database transaction: a refusal part-way leaves no trace."""
        with self._lock:
            snapshot = (copy.deepcopy(self.docs), list(self.audit), dict(self.counters),
                        dict(self.blobs))
            try:
                yield MemoryTx(self)
            except BaseException:
                self.docs, self.audit, self.counters, self.blobs = snapshot
                raise


class PostgresTx:
    def __init__(self, conn: Any):
        self.c = conn

    def _one(self, sql: str, params: tuple) -> Optional[tuple]:
        with self.c.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()

    def get(self, kind: str, doc_id: str) -> Optional[dict[str, Any]]:
        row = self._one("SELECT doc, version FROM disputes_docs WHERE kind = %s AND id = %s",
                        (kind, doc_id))
        return dict(row[0], version=row[1]) if row else None

    def put(self, kind: str, doc: dict[str, Any]) -> dict[str, Any]:
        version = doc.get("version") or 0
        body = json.dumps({k: v for k, v in doc.items() if k != "version"})
        with self.c.cursor() as cur:
            if version == 0:
                cur.execute("INSERT INTO disputes_docs (kind, id, version, doc) "
                            "VALUES (%s, %s, 1, %s::jsonb) ON CONFLICT DO NOTHING",
                            (kind, doc["id"], body))
            else:
                cur.execute("UPDATE disputes_docs SET doc = %s::jsonb, version = version + 1, "
                            "updated_at = now() WHERE kind = %s AND id = %s AND version = %s",
                            (body, kind, doc["id"], version))
            if cur.rowcount != 1:
                raise _conflict(kind, doc["id"])
        return dict(doc, version=version + 1)

    def list(self, kind: str) -> list[dict[str, Any]]:
        with self.c.cursor() as cur:
            cur.execute("SELECT doc, version FROM disputes_docs WHERE kind = %s ORDER BY id",
                        (kind,))
            return [dict(doc, version=version) for doc, version in cur.fetchall()]

    def next_number(self, name: str) -> int:
        row = self._one("INSERT INTO disputes_counters (name, value) VALUES (%s, 1) "
                        "ON CONFLICT (name) DO UPDATE SET value = disputes_counters.value + 1 "
                        "RETURNING value", (name,))
        return int(row[0])

    def append_audit(self, event: dict[str, Any]) -> dict[str, Any]:
        with self.c.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('disputes_audit'))")
            cur.execute("SELECT seq, event->>'hash' FROM disputes_audit "
                        "ORDER BY seq DESC LIMIT 1")
            last = cur.fetchone()
            sealed = audit.seal(event, seq=(last[0] + 1) if last else 1,
                                prev_hash=last[1] if last else None)
            cur.execute("INSERT INTO disputes_audit (seq, dispute_id, event) "
                        "VALUES (%s, %s, %s::jsonb)",
                        (sealed["seq"], sealed.get("dispute_id"), json.dumps(sealed)))
        return sealed

    def audit_events(self, dispute_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self.c.cursor() as cur:
            if dispute_id is None:
                cur.execute("SELECT event FROM disputes_audit ORDER BY seq")
            else:
                cur.execute("SELECT event FROM disputes_audit WHERE dispute_id = %s "
                            "ORDER BY seq", (dispute_id,))
            return [row[0] for row in cur.fetchall()]

    def put_blob(self, blob_id: str, dispute_id: str, sha256: str, content: bytes) -> None:
        with self.c.cursor() as cur:
            cur.execute("INSERT INTO disputes_blobs (id, dispute_id, sha256, content) "
                        "VALUES (%s, %s, %s, %s)", (blob_id, dispute_id, sha256, content))

    def get_blob(self, blob_id: str) -> Optional[dict[str, Any]]:
        row = self._one("SELECT dispute_id, sha256, content FROM disputes_blobs WHERE id = %s",
                        (blob_id,))
        return ({"dispute_id": row[0], "sha256": row[1], "content": bytes(row[2])}
                if row else None)


class PostgresStore:
    def __init__(self, url: str, *, schema: Optional[str] = None):
        # A SQLAlchemy-style driver suffix (postgresql+psycopg://) is the same server.
        self.url = re.sub(r"^postgres(?:ql)?\+\w+://", "postgresql://", url)
        if schema is not None and not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("schema is a lowercase SQL identifier")
        self.schema = schema

    def _connect(self) -> Any:
        import psycopg

        conn = psycopg.connect(self.url, connect_timeout=5)
        if self.schema:
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
            conn.execute(f"SET search_path TO {self.schema}")
            conn.commit()
        return conn

    def migrate(self) -> None:
        """Apply every migration in order, once (the runtime contract's fresh database)."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE IF NOT EXISTS disputes_migrations "
                            "(name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('disputes_migrate'))")
                cur.execute("SELECT name FROM disputes_migrations")
                done = {r[0] for r in cur.fetchall()}
                for path in sorted(MIGRATIONS.glob("*.sql")):
                    if path.name in done:
                        continue
                    cur.execute(path.read_text(encoding="utf-8"))
                    cur.execute("INSERT INTO disputes_migrations (name) VALUES (%s)",
                                (path.name,))

    def ready(self) -> bool:
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT 1 FROM disputes_migrations LIMIT 1")
            return True
        except Exception:  # noqa: BLE001 — readiness answers, it never raises
            return False

    @contextmanager
    def unit(self) -> Iterator[PostgresTx]:
        with self._connect() as conn:
            with conn.transaction():
                yield PostgresTx(conn)
