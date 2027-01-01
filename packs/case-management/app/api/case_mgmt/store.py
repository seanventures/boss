"""Persistence behind one small interface, two implementations:

  * `MemoryStore` -- in-process, FOR TESTS ONLY. Nothing picks it automatically: a running app
    needs DATABASE_URL and fails at start without it (serve.py);
  * `PgStore` — the pack app's own Postgres (`DATABASE_URL`, the app runtime contract), one
    table per entity (`migrations/0001_case_core.sql`), one column per dataclass field.

Both keep the same rules: a write names the version it read (optimistic concurrency, so N
stateless workers never lose an update), sequences are per tenant, and the audit chain is
appended under a per-tenant lock.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, Iterator, Optional, Sequence, TypeVar

from . import audit
from .model import ENTITIES, Record

R = TypeVar("R", bound=Record)


class VersionConflict(Exception):
    """Someone else wrote the record since it was read: re-read and retry."""


class Store:
    def get(self, cls: type[R], key: str, tenant: str = "default") -> Optional[R]: ...

    def put(self, record: Record) -> Record: ...

    def list(self, cls: type[R], tenant: str = "default", *, order_by: Sequence[str] = (),
             limit: Optional[int] = None, **eq: Any) -> list[R]: ...

    def delete(self, cls: type[Record], key: str, tenant: str = "default") -> None: ...

    def next_seq(self, name: str, tenant: str = "default") -> int: ...

    def append_audit(self, event: dict[str, Any]) -> dict[str, Any]: ...

    def audit_events(self, tenant: str = "default", *, object_id: Optional[str] = None
                     ) -> list[dict[str, Any]]: ...

    def transaction(self): ...

    # idempotency for REST batches: key -> stored response
    def remember(self, scope: str, key: str, value: dict[str, Any],
                 tenant: str = "default") -> None: ...

    def recall(self, scope: str, key: str, tenant: str = "default"
               ) -> Optional[dict[str, Any]]: ...

    # attachment bytes: content-addressed (sha256) and immutable, shared by every worker
    def put_blob(self, data: bytes, tenant: str = "default") -> str: ...

    def get_blob(self, uri: str, tenant: str = "default") -> bytes: ...


def blob_uri(data: bytes) -> tuple[str, str]:
    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    return digest, f"blob:sha256:{digest}"


class BlobNotFound(KeyError):
    """No stored content for that attachment URI."""


def _sort_key(order_by: Sequence[str]):
    def key(rec: Record):
        out = []
        for name in order_by:
            desc = name.startswith("-")
            v = getattr(rec, name.lstrip("-"))
            # None sorts last either way
            out.append((v is None, _neg(v) if desc and v is not None else v))
        return out
    return key


def _neg(v: Any) -> Any:
    if isinstance(v, (int, float, Decimal)):
        return -v
    if isinstance(v, datetime):
        return -v.timestamp()
    return v


_MISSING = object()


class MemoryStore(Store):
    """In-process store. A transaction keeps an undo journal (the first prior value of every
    key it touches), so a raised block rolls rows, sequences, the audit chain and memos back
    together, at the cost of what it touched rather than a copy of everything."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, str], Record] = {}
        self._seq: dict[tuple[str, str], int] = {}
        self._audit: dict[str, list[dict[str, Any]]] = {}
        self._memo: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._blobs: dict[tuple[str, str], bytes] = {}
        self._lock = threading.RLock()
        self._journal: Optional[list[tuple[str, Any, Any]]] = None

    def _note(self, table: str, key: Any, old: Any) -> None:
        if self._journal is not None:
            self._journal.append((table, key, old))

    def get(self, cls, key, tenant="default"):
        with self._lock:
            row = self._rows.get((cls.TABLE, tenant, key))
            return copy.deepcopy(row) if row is not None else None

    def put(self, record):
        with self._lock:
            k = (record.TABLE, record.tenant_id, record.key)
            current = self._rows.get(k)
            if (current.version if current else 0) != record.version:
                raise VersionConflict(f"{record.TABLE} {record.key} changed since it was read")
            self._note("rows", k, current if current is not None else _MISSING)
            record.version += 1
            self._rows[k] = copy.deepcopy(record)
            return record

    def list(self, cls, tenant="default", *, order_by=(), limit=None, **eq):
        with self._lock:
            rows = [r for (t, ten, _), r in self._rows.items()
                    if t == cls.TABLE and ten == tenant
                    and all(_match(getattr(r, f), v) for f, v in eq.items())]
            rows.sort(key=_sort_key(order_by or (cls.KEY,)))
            rows = rows[:limit] if limit else rows
            return [copy.deepcopy(r) for r in rows]

    def delete(self, cls, key, tenant="default"):
        with self._lock:
            k = (cls.TABLE, tenant, key)
            old = self._rows.pop(k, _MISSING)
            if old is not _MISSING:
                self._note("rows", k, old)

    def next_seq(self, name, tenant="default"):
        with self._lock:
            k = (tenant, name)
            self._note("seq", k, self._seq.get(k, _MISSING))
            n = self._seq.get(k, 0) + 1
            self._seq[k] = n
            return n

    def append_audit(self, event):
        with self._lock:
            chain = self._audit.setdefault(event["tenant"], [])
            sealed = audit.seal(event, chain[-1]["hash"] if chain else None, len(chain) + 1)
            self._note("audit", event["tenant"], len(chain))
            chain.append(sealed)
            return copy.deepcopy(sealed)

    def audit_events(self, tenant="default", *, object_id=None):
        with self._lock:
            return [copy.deepcopy(e) for e in self._audit.get(tenant, [])
                    if object_id is None or e["object_id"] == object_id]

    def tamper_audit(self, tenant: str, seq: int, **changes: Any) -> None:
        """Tests only: change a stored row in place, as a direct DB edit would (AT-21)."""
        with self._lock:
            self._audit[tenant][seq - 1].update(changes)

    @contextmanager
    def transaction(self) -> Iterator["MemoryStore"]:
        with self._lock:
            if self._journal is not None:          # nested: the outer block owns the undo
                yield self
                return
            self._journal = []
            try:
                yield self
            except BaseException:
                for table, key, old in reversed(self._journal):
                    target = {"rows": self._rows, "seq": self._seq,
                              "memo": self._memo, "blobs": self._blobs}.get(table)
                    if table == "audit":
                        del self._audit[key][old:]
                    elif old is _MISSING:
                        target.pop(key, None)
                    else:
                        target[key] = old
                raise
            finally:
                self._journal = None

    def remember(self, scope, key, value, tenant="default"):
        with self._lock:
            k = (tenant, scope, key)
            self._note("memo", k, self._memo.get(k, _MISSING))
            self._memo[k] = copy.deepcopy(value)

    def recall(self, scope, key, tenant="default"):
        with self._lock:
            v = self._memo.get((tenant, scope, key))
            return copy.deepcopy(v) if v is not None else None

    def put_blob(self, data, tenant="default"):
        digest, uri = blob_uri(data)
        with self._lock:
            k = (tenant, digest)
            if k not in self._blobs:
                self._note("blobs", k, _MISSING)
                self._blobs[k] = bytes(data)
        return uri

    def get_blob(self, uri, tenant="default"):
        with self._lock:
            data = self._blobs.get((tenant, uri.rsplit(":", 1)[-1]))
        if data is None:
            raise BlobNotFound(uri)
        return data


def _match(actual: Any, wanted: Any) -> bool:
    if isinstance(wanted, (list, tuple, set, frozenset)):
        return actual in wanted
    return actual == wanted


# ---- Postgres ---------------------------------------------------------------------------------

def _jsonb(value: Any) -> Any:
    from psycopg.types.json import Jsonb

    return Jsonb(audit._plain(value))


def _to_db(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return _jsonb(value)
    return value


def _from_db(ftype: Any, value: Any) -> Any:
    if value is None:
        return None
    t = str(ftype)
    if "Decimal" in t and not isinstance(value, Decimal):
        return Decimal(str(value))
    if ("dict" in t or "list" in t) and isinstance(value, str):
        return json.loads(value)
    return value


class PgStore(Store):
    """The pack app's Postgres. `conninfo` is DATABASE_URL (psycopg 3). The schema is
    migrations/*.sql, applied by `migrate()` (idempotent)."""

    def __init__(self, conninfo: str):
        import psycopg

        self._psycopg = psycopg
        self.conninfo = conninfo
        self._local = threading.local()

    # one connection per thread; a transaction() block shares it
    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.closed:
            conn = self._psycopg.connect(self.conninfo, autocommit=True)
            self._local.conn = conn
        return conn

    @contextmanager
    def transaction(self) -> Iterator["PgStore"]:
        conn = self._conn()
        if getattr(self._local, "depth", 0):
            self._local.depth += 1
            try:
                yield self
            finally:
                self._local.depth -= 1
            return
        self._local.depth = 1
        try:
            with conn.transaction():
                yield self
        finally:
            self._local.depth = 0

    def migrate(self) -> None:
        from pathlib import Path

        migrations = sorted((Path(__file__).resolve().parents[2] / "migrations").glob("*.sql"))
        with self.transaction():
            for path in migrations:
                self._conn().execute(path.read_text(encoding="utf-8"))

    def _exec(self, sql: str, params: Sequence[Any] = ()):
        return self._conn().execute(sql, params)

    def _cols(self, cls: type[Record]) -> list[dataclasses.Field]:
        return list(dataclasses.fields(cls))

    def _row(self, cls, names, row):
        types = {f.name: f.type for f in dataclasses.fields(cls)}
        return cls(**{n: _from_db(types[n], v) for n, v in zip(names, row)})

    def get(self, cls, key, tenant="default"):
        names = [f.name for f in self._cols(cls)]
        cur = self._exec(f"SELECT {', '.join(names)} FROM {cls.TABLE} "
                         f"WHERE tenant_id = %s AND {cls.KEY} = %s", (tenant, key))
        row = cur.fetchone()
        return self._row(cls, names, row) if row else None

    def put(self, record):
        cls = type(record)
        names = [f.name for f in self._cols(cls)]
        expected = record.version
        values = {n: _to_db(getattr(record, n)) for n in names}
        values["version"] = expected + 1
        cols = ", ".join(names)
        marks = ", ".join(["%s"] * len(names))
        updates = ", ".join(f"{n} = EXCLUDED.{n}" for n in names
                            if n not in ("tenant_id", cls.KEY, "created_at", "created_by"))
        sql = (f"INSERT INTO {cls.TABLE} ({cols}) VALUES ({marks}) "
               f"ON CONFLICT (tenant_id, {cls.KEY}) DO UPDATE SET {updates} "
               f"WHERE {cls.TABLE}.version = %s RETURNING version")
        cur = self._exec(sql, [values[n] for n in names] + [expected])
        if cur.fetchone() is None:
            raise VersionConflict(f"{cls.TABLE} {record.key} changed since it was read")
        record.version = expected + 1
        return record

    def list(self, cls, tenant="default", *, order_by=(), limit=None, **eq):
        names = [f.name for f in self._cols(cls)]
        where, params = ["tenant_id = %s"], [tenant]
        for f, v in eq.items():
            if f not in names:
                raise KeyError(f)
            if isinstance(v, (list, tuple, set, frozenset)):
                where.append(f"{f} = ANY(%s)")
                params.append(list(v))
            elif v is None:
                where.append(f"{f} IS NULL")
            else:
                where.append(f"{f} = %s")
                params.append(v)
        order = []
        for o in order_by or (cls.KEY,):
            name = o.lstrip("-")
            if name not in names:
                raise KeyError(name)
            order.append(f"{name} {'DESC' if o.startswith('-') else 'ASC'} NULLS LAST")
        sql = (f"SELECT {', '.join(names)} FROM {cls.TABLE} WHERE {' AND '.join(where)} "
               f"ORDER BY {', '.join(order)}" + (f" LIMIT {int(limit)}" if limit else ""))
        return [self._row(cls, names, r) for r in self._exec(sql, params).fetchall()]

    def delete(self, cls, key, tenant="default"):
        self._exec(f"DELETE FROM {cls.TABLE} WHERE tenant_id = %s AND {cls.KEY} = %s",
                   (tenant, key))

    def next_seq(self, name, tenant="default"):
        cur = self._exec(
            "INSERT INTO cm_sequences (tenant_id, name, value) VALUES (%s, %s, 1) "
            "ON CONFLICT (tenant_id, name) DO UPDATE SET value = cm_sequences.value + 1 "
            "RETURNING value", (tenant, name))
        return int(cur.fetchone()[0])

    def append_audit(self, event):
        with self.transaction():
            self._exec("SELECT pg_advisory_xact_lock(hashtext(%s))",
                       ("cm_audit:" + event["tenant"],))
            last = self._exec("SELECT hash, seq FROM cm_audit_events WHERE tenant = %s "
                              "ORDER BY seq DESC LIMIT 1", (event["tenant"],)).fetchone()
            sealed = audit.seal(event, last[0] if last else None, (last[1] if last else 0) + 1)
            cols = [*audit.HASHED_FIELDS, "hash"]
            self._exec(f"INSERT INTO cm_audit_events ({', '.join(cols)}) VALUES "
                       f"({', '.join(['%s'] * len(cols))})",
                       [_jsonb(sealed[c]) if c in ("before", "after") else sealed[c]
                        for c in cols])
            return sealed

    def audit_events(self, tenant="default", *, object_id=None):
        cols = [*audit.HASHED_FIELDS, "hash"]
        sql = f"SELECT {', '.join(cols)} FROM cm_audit_events WHERE tenant = %s"
        params: list[Any] = [tenant]
        if object_id is not None:
            sql += " AND object_id = %s"
            params.append(object_id)
        out = []
        for row in self._exec(sql + " ORDER BY seq", params).fetchall():
            ev = dict(zip(cols, row))
            for c in ("before", "after"):
                if isinstance(ev[c], str):
                    ev[c] = json.loads(ev[c])
            out.append(ev)
        return out

    def remember(self, scope, key, value, tenant="default"):
        self._exec("INSERT INTO cm_idempotency (tenant_id, scope, key, response) "
                   "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                   (tenant, scope, key, _jsonb(value)))

    def recall(self, scope, key, tenant="default"):
        row = self._exec("SELECT response FROM cm_idempotency WHERE tenant_id = %s AND "
                         "scope = %s AND key = %s", (tenant, scope, key)).fetchone()
        if not row:
            return None
        return row[0] if isinstance(row[0], dict) else json.loads(row[0])

    def put_blob(self, data, tenant="default"):
        digest, uri = blob_uri(data)
        self._exec("INSERT INTO cm_blobs (tenant_id, sha256, size, content) "
                   "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, sha256) DO NOTHING",
                   (tenant, digest, len(data), bytes(data)))
        return uri

    def get_blob(self, uri, tenant="default"):
        row = self._exec("SELECT content FROM cm_blobs WHERE tenant_id = %s AND sha256 = %s",
                         (tenant, uri.rsplit(":", 1)[-1])).fetchone()
        if row is None:
            raise BlobNotFound(uri)
        return bytes(row[0])


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


__all__ = ["BlobNotFound", "ENTITIES", "MemoryStore", "blob_uri", "PgStore", "Store", "VersionConflict", "new_id"]
