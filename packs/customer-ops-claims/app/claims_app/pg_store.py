"""The Postgres store (DATABASE_URL, app runtime contract). Same semantics as MemoryStore.

A connection per transaction from a small pool; a dropped connection is simply replaced on the
next transaction (never a crash). The audit chain is serialized with a transaction-scoped
advisory lock, so two workers appending at once still build one chain."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import psycopg
from psycopg.types.json import Jsonb

from .store import GENESIS, KINDS, chain_hash

MIGRATIONS = Path(__file__).resolve().parents[1] / "db"
_AUDIT_LOCK = 0x636C61696D73  # "claims"


def _plain_url(url: str) -> str:
    # SQLAlchemy-style URLs (postgresql+psycopg://) are accepted for convenience.
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def migrate(url: str) -> None:
    with psycopg.connect(_plain_url(url), autocommit=True) as conn:
        for sql in sorted(MIGRATIONS.glob("*.sql")):
            conn.execute(sql.read_text(encoding="utf-8"))


class PostgresStore:
    def __init__(self, url: str) -> None:
        self.url = _plain_url(url)
        self._local = threading.local()

    @contextmanager
    def transaction(self) -> Iterator["PostgresStore"]:
        outer = getattr(self._local, "conn", None)
        if outer is not None:                    # nested: join the open transaction
            yield self
            return
        conn = psycopg.connect(self.url)
        self._local.conn = conn
        try:
            with conn.transaction():
                yield self
        finally:
            self._local.conn = None
            conn.close()

    def _conn(self) -> psycopg.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            raise RuntimeError("PostgresStore is used inside store.transaction() only")
        return conn

    def _run(self, sql: str, params: tuple = ()) -> list[tuple]:
        if getattr(self._local, "conn", None) is None:
            with self.transaction():
                return self._run(sql, params)
        cur = self._conn().execute(sql, params)
        return cur.fetchall() if cur.description else []

    @staticmethod
    def _table(kind: str) -> str:
        assert kind in KINDS, kind
        return f"claims_{kind}"

    def put(self, kind: str, record: dict[str, Any]) -> dict[str, Any]:
        self._run(f"INSERT INTO {self._table(kind)} (id, claim_id, data) VALUES (%s, %s, %s) "
                  "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, "
                  "claim_id = EXCLUDED.claim_id",
                  (record["id"], record.get("claim_id"), Jsonb(record)))
        return json.loads(json.dumps(record, default=str))

    def get(self, kind: str, record_id: str) -> Optional[dict[str, Any]]:
        rows = self._run(f"SELECT data FROM {self._table(kind)} WHERE id = %s", (record_id,))
        return rows[0][0] if rows else None

    def list(self, kind: str, claim_id: Optional[str] = None, **equals: Any) -> list[dict]:
        sql = f"SELECT data FROM {self._table(kind)} WHERE TRUE"
        params: list[Any] = []
        if claim_id is not None:
            sql += " AND claim_id = %s"
            params.append(claim_id)
        if equals:
            sql += " AND data @> %s"
            params.append(Jsonb(equals))
        sql += " ORDER BY coalesce(data->>'created_at', ''), id"
        return [r[0] for r in self._run(sql, tuple(params))]

    def put_blob(self, blob_id: str, content: bytes) -> None:
        self._run("INSERT INTO claims_blob (id, content) VALUES (%s, %s) "
                  "ON CONFLICT (id) DO NOTHING", (blob_id, content))

    def get_blob(self, blob_id: str) -> Optional[bytes]:
        rows = self._run("SELECT content FROM claims_blob WHERE id = %s", (blob_id,))
        return bytes(rows[0][0]) if rows else None

    def next_value(self, sequence: str) -> int:
        rows = self._run("INSERT INTO claims_sequence (name, value) VALUES (%s, 1) "
                         "ON CONFLICT (name) DO UPDATE SET value = claims_sequence.value + 1 "
                         "RETURNING value", (sequence,))
        return int(rows[0][0])

    def append_audit(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.transaction():
            self._run("SELECT pg_advisory_xact_lock(%s)", (_AUDIT_LOCK,))
            last = self._run("SELECT hash FROM claims_audit ORDER BY seq DESC LIMIT 1")
            prev = last[0][0] if last else GENESIS
            clean = json.loads(json.dumps(body, default=str))
            digest = chain_hash(prev, clean)
            seq = self._run("INSERT INTO claims_audit (claim_id, body, prev_hash, hash) "
                            "VALUES (%s, %s, %s, %s) RETURNING seq",
                            (clean.get("claim_id"), Jsonb(clean), prev, digest))[0][0]
            return {**clean, "seq": int(seq), "prev_hash": prev, "hash": digest}

    def audit(self, claim_id: Optional[str] = None) -> list[dict[str, Any]]:
        sql = "SELECT seq, body, prev_hash, hash FROM claims_audit"
        params: tuple = ()
        if claim_id is not None:
            sql += " WHERE claim_id = %s"
            params = (claim_id,)
        rows = self._run(sql + " ORDER BY seq", params)
        return [{**body, "seq": int(seq), "prev_hash": prev, "hash": digest}
                for seq, body, prev, digest in rows]
