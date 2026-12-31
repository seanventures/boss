from __future__ import annotations

import contextvars
import os
import re
import threading
import time as _time
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import QueuePool

from .config import Settings, get_settings

# Column definitions in schema.sql whose leading token is one of these are table-level
# constraints, not columns — skip them during column reconciliation.
_CONSTRAINT_KEYWORDS = {
    "PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT", "EXCLUDE", "LIKE",
}


def _iter_create_tables(sql: str):
    """Yield (table_name, body) for each CREATE TABLE block, balancing parentheses so
    nested types (NUMERIC(10,2)) and DEFAULT '[...]'::jsonb don't truncate the body."""
    pat = re.compile(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?("?\w+"?)\s*\(', re.I)
    for m in pat.finditer(sql):
        name = m.group(1).strip('"')
        depth, start = 0, m.end() - 1
        j = start
        while j < len(sql):
            ch = sql[j]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    yield name, sql[start + 1 : j]
                    break
            j += 1


def _split_top_level_commas(body: str) -> list[str]:
    parts, cur, depth, instr, strch = [], [], 0, False, ""
    for ch in body:
        if instr:
            cur.append(ch)
            if ch == strch:
                instr = False
            continue
        if ch in ("'", '"'):
            instr, strch = True, ch
            cur.append(ch)
        elif ch in "([":
            # Brackets too: ARRAY['work', 'chat'] is ONE default, and splitting at its commas
            # sent `DEFAULT ARRAY['work'` to Postgres (agent_instructions.modes never added).
            depth += 1
            cur.append(ch)
        elif ch in ")]":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _safe_add_column_def(definition: str) -> str:
    """Reduce a column definition to a form safe to ADD to an already-populated table:
    keep the type (+ DEFAULT), drop constraints that can't be added retroactively
    (NOT NULL without a default, PRIMARY KEY, UNIQUE, REFERENCES, GENERATED)."""
    d = definition
    d = re.sub(r"\bGENERATED\b.*$", "", d, flags=re.I | re.S)
    d = re.sub(r"\bREFERENCES\b.*$", "", d, flags=re.I | re.S)
    d = re.sub(r"\bPRIMARY\s+KEY\b", "", d, flags=re.I)
    d = re.sub(r"\bUNIQUE\b", "", d, flags=re.I)
    # NOT NULL is only safe with a DEFAULT (Postgres backfills); otherwise add nullable.
    if not re.search(r"\bDEFAULT\b", d, flags=re.I):
        d = re.sub(r"\bNOT\s+NULL\b", "", d, flags=re.I)
    return " ".join(d.split())


def _live_columns(cursor) -> set[tuple[str, str]]:
    """(table, column) for every column the live schema already has, lower-cased. Empty when it
    cannot be read — the reconcile then ALTERs every declared column, as it always did, and
    `IF NOT EXISTS` keeps that correct, only slower."""
    try:
        cursor.execute("SAVEPOINT _cols")
        cursor.execute("SELECT table_name, column_name FROM information_schema.columns "
                       "WHERE table_schema = current_schema()")
        rows = cursor.fetchall()
        cursor.execute("RELEASE SAVEPOINT _cols")
    except Exception:  # noqa: BLE001 — cannot tell what exists; fall back to altering all
        cursor.execute("ROLLBACK TO SAVEPOINT _cols")
        return set()
    return {(str(table).lower(), str(column).lower()) for table, column in rows}


def _reconcile_columns(cursor, sql: str) -> tuple[int, list[str]]:
    """Make every column declared in schema.sql's CREATE TABLE blocks exist on the live
    table — `ALTER TABLE … ADD COLUMN IF NOT EXISTS …`, each in its own savepoint so one
    bad statement can't abort the rest. Additive only: never drops or retypes a column.

    ONLY A COLUMN THAT IS MISSING IS ALTERED. `ADD COLUMN IF NOT EXISTS` takes an ACCESS
    EXCLUSIVE lock on the table even when the column is already there, and this whole pass is one
    transaction — so issuing it for every declared column locked every table at once on every
    boot, and a concurrent writer holding one of them deadlocked it once per remaining column
    (seen: an engine suite run stalled for an hour behind exactly that)."""
    attempted, skipped = 0, []
    present = _live_columns(cursor)
    # Strip SQL comments first — inline `-- …` comments often contain parens/apostrophes
    # that would corrupt the paren/string depth tracking used to split columns.
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.S)
    sql = re.sub(r"--[^\n]*", "", sql)
    for table, body in _iter_create_tables(sql):
        for item in _split_top_level_commas(body):
            item = item.strip()
            if not item:
                continue
            m = re.match(r'"?(\w+)"?\s*(.*)', item, re.S)
            if not m:
                continue
            col, rest = m.group(1), m.group(2).strip()
            # Skip table-level constraints, incl. forms with no space (UNIQUE(a,b)).
            if col.upper() in _CONSTRAINT_KEYWORDS:
                continue
            safe = _safe_add_column_def(rest)
            if not safe:
                continue
            stmt = f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "{col}" {safe}'
            attempted += 1
            if (table.lower(), col.lower()) in present:
                continue
            try:
                cursor.execute("SAVEPOINT _col")
                cursor.execute(stmt)
                cursor.execute("RELEASE SAVEPOINT _col")
            except Exception as exc:  # noqa: BLE001 — isolate + skip a bad column def
                cursor.execute("ROLLBACK TO SAVEPOINT _col")
                skipped.append(f"{table}.{col}: {str(exc)[:80]}")
    return attempted, skipped


#: `CREATE [UNIQUE] INDEX [IF NOT EXISTS] <name> ON [ONLY] <table> <rest>` — every index
#: schema.sql declares has this shape (test_every_declared_index_converges pins it).
_DECLARED_INDEX = re.compile(
    r'^\s*CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?'
    r'"?(?P<name>\w+)"?\s+ON\s+(?:ONLY\s+)?"?(?P<table>\w+)"?\s*(?P<rest>.*)$',
    re.I | re.S,
)
#: What Postgres says an index IS (pg_get_indexdef), minus its own name and table — the part two
#: indexes on different tables can share: uniqueness, method, columns, opclasses, predicate.
_INDEXDEF_SHAPE = re.compile(
    r'^CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+\S+\s+ON\s+(?:ONLY\s+)?\S+\s+(?P<shape>USING\s.*)$',
    re.S,
)
#: Above this many pages (8 KiB each: ~1 GiB) a drifted index is NOT rebuilt during a boot.
#: CREATE INDEX inside a transaction blocks writes to the table for as long as the build takes,
#: and CONCURRENTLY cannot run inside one; on a table this size the repair is reported (with the
#: exact statements to run CONCURRENTLY by hand) instead of stalling every writer at startup.
INDEX_REBUILD_MAX_PAGES = 131072
#: How long a rebuild waits for its table lock before giving up and reporting instead.
INDEX_REBUILD_LOCK_TIMEOUT = "5s"


def declared_indexes(sql: str) -> list[dict[str, str]]:
    """Every `CREATE [UNIQUE] INDEX` statement schema.sql declares, as {name, table, statement}."""
    out = []
    for stmt in split_statements(sql):
        body = re.sub(r"--[^\n]*", "", stmt).strip()
        m = _DECLARED_INDEX.match(body)
        if m:
            out.append({"name": m.group("name").lower(), "table": m.group("table").lower(),
                        "unique": bool(m.group("unique")), "rest": m.group("rest").strip(),
                        "statement": body})
    return out


def _index_shape(indexdef: str) -> Optional[tuple[bool, str]]:
    m = _INDEXDEF_SHAPE.match(" ".join(str(indexdef or "").split()))
    return (bool(m.group("unique")), m.group("shape")) if m else None


def _converge_indexes(raw_connection, sql: str) -> tuple[list[str], list[str]]:
    """INDEX DRIFT. `CREATE INDEX IF NOT EXISTS` never redefines an index that exists, so an
    install whose database predates a change to an index keeps the OLD definition forever.

    Seen on an existing install: schema.sql widened `idx_agent_threads_surface_external` from
    (project_id, surface, external_ref) to (…, agent_role) so each agent keeps its own thread on
    a shared subject; that install kept the 3-column index, and the second agent asked about a
    subject hit a unique violation on every turn.

    For each index schema.sql declares that exists under that name: build the DECLARED index on
    an empty probe copy of its table (CREATE TEMP TABLE … (LIKE table) — no rows, no lock beyond
    a read of the catalogue), ask Postgres for its definition, and compare it with the live
    index's. Comparing Postgres's own rendering of both sides means casts, parentheses and
    whitespace in the predicate can never read as drift. A different definition is dropped and
    recreated in its own savepoint and committed at once (so its lock is held for that index
    only), with a lock timeout; on a table over INDEX_REBUILD_MAX_PAGES it is reported, not
    rebuilt. Indexes schema.sql does not declare are never looked at.

    Returns (repairs, failures) — both recorded in schema_apply_runs.
    """
    repairs: list[str] = []
    failures: list[str] = []
    declared = declared_indexes(sql)
    if not declared:
        return repairs, failures
    try:
        with raw_connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname, tablename, indexdef, pg_relation_size("
                "(quote_ident(schemaname) || '.' || quote_ident(tablename))::regclass) / 8192 "
                "FROM pg_indexes WHERE schemaname = current_schema()")
            live = {str(r[0]).lower(): (str(r[1]).lower(), str(r[2]), int(r[3] or 0))
                    for r in cursor.fetchall()}
        raw_connection.commit()
    except Exception as exc:  # noqa: BLE001 — a convergence that cannot look never blocks a boot
        try:
            raw_connection.rollback()
        except Exception:
            pass
        failures.append(f"index convergence could not read the catalogue -> {str(exc)[:160]}")
        return repairs, failures

    for index in declared:
        name, table = index["name"], index["table"]
        if name not in live:
            continue  # absent: the CREATE … IF NOT EXISTS above already made it (or said why not)
        live_table, live_def, pages = live[name]
        unique = "UNIQUE " if index["unique"] else ""
        try:
            with raw_connection.cursor() as cursor:
                cursor.execute("SAVEPOINT _idx_probe")
                try:
                    cursor.execute(
                        f'CREATE TEMP TABLE "_boss_idx_probe" (LIKE "{table}") ON COMMIT DROP')
                    cursor.execute(f'CREATE {unique}INDEX "_boss_idx_probe_ix" '
                                   f'ON "_boss_idx_probe" {index["rest"]}')
                    cursor.execute("SELECT pg_get_indexdef('_boss_idx_probe_ix'::regclass)")
                    declared_def = str(cursor.fetchone()[0])
                finally:
                    cursor.execute("ROLLBACK TO SAVEPOINT _idx_probe")
                    cursor.execute("RELEASE SAVEPOINT _idx_probe")
        except Exception as exc:  # noqa: BLE001 — cannot judge this index; leave it and say so
            try:
                raw_connection.rollback()
            except Exception:
                pass
            failures.append(f"index {name}: could not compare with schema.sql -> "
                            f"{str(exc).strip()[:160]}")
            continue
        if live_table == table and _index_shape(live_def) == _index_shape(declared_def):
            continue
        was = " ".join(live_def.split())
        if pages > INDEX_REBUILD_MAX_PAGES:
            concurrently = index["statement"].replace("INDEX", "INDEX CONCURRENTLY", 1)
            failures.append(
                f"index {name} differs from schema.sql (live: {was[:160]}) but {table} is too "
                f"large to rebuild during a boot; run outside a transaction: DROP INDEX "
                f"CONCURRENTLY {name}; {concurrently}")
            continue
        try:
            with raw_connection.cursor() as cursor:
                cursor.execute("SAVEPOINT _idx_fix")
                try:
                    cursor.execute(f"SET LOCAL lock_timeout = '{INDEX_REBUILD_LOCK_TIMEOUT}'")
                    cursor.execute(f'DROP INDEX IF EXISTS "{name}"')
                    cursor.execute(index["statement"])
                    cursor.execute("RELEASE SAVEPOINT _idx_fix")
                except Exception:
                    cursor.execute("ROLLBACK TO SAVEPOINT _idx_fix")
                    raise
            raw_connection.commit()
            repairs.append(f"index {name} redefined to match schema.sql (was: {was[:200]})")
        except Exception as exc:  # noqa: BLE001 — the old index stays; name why
            try:
                raw_connection.rollback()
            except Exception:
                pass
            failures.append(f"index {name} differs from schema.sql and could not be rebuilt "
                            f"(kept as is) -> {str(exc).strip()[:160]}")
    try:
        raw_connection.commit()   # close the probes' transaction; they left nothing behind
    except Exception:  # noqa: BLE001
        pass
    return repairs, failures


def get_engine(settings: Optional[Settings] = None, *,
               idle_in_transaction_seconds: Optional[int] = None) -> Engine:
    """The SQLAlchemy engine. `idle_in_transaction_seconds` (the API passes its setting) has
    Postgres end a session that sits inside an open transaction doing nothing for that long:
    an API request must never hold row locks for hours because something between two
    statements hung."""
    resolved = settings or get_settings()
    url = str(resolved.database_url)
    # ONE POOL PER PROCESS (stability spec §4a.10). This built a fresh engine — a fresh pool —
    # on every call, and it is called at 127 sites, `begin(None)` among them: each call left a
    # pool holding a connection until the garbage collector found it. Postgres-backed engines
    # are cached per (url, idle-transaction limit); an in-memory SQLite URL is not, because
    # each of those IS a separate database and tests rely on that.
    # STATEMENT TIME LIMIT (storage hygiene layer 1, BOSSAPP-1149). A process-wide setting: the
    # community compose gives it to the worker (BOSS_WORKER_DB_STATEMENT_TIMEOUT_SECONDS, 30 min)
    # and not to the API, whose startup runs the schema migrations and index rebuilds that may
    # legitimately take long. A backstop against a runaway background query, which the
    # temp_file_limit on the server alone cannot stop; 0 (the default) sets no limit.
    statement_timeout_seconds = _env_int("BOSS_DB_STATEMENT_TIMEOUT_SECONDS", 0)
    key = (url, int(idle_in_transaction_seconds or 0), statement_timeout_seconds)
    cacheable = url.startswith("postgres")
    if cacheable:
        with _ENGINES_LOCK:
            cached = _ENGINES.get(key)
        if cached is not None:
            return cached
    kwargs = {"future": True, "pool_pre_ping": True}
    if cacheable:
        kwargs.update(pool_shape(_env_int("BOSS_DB_POOL_SIZE", 5),
                                 _env_int("BOSS_DB_MAX_OVERFLOW", 10)))
    engine = create_engine(url, **kwargs)
    session_limits = connection_limits_sql(idle_in_transaction_seconds,
                                           statement_timeout_seconds if cacheable else 0)
    if session_limits:
        from sqlalchemy import event

        @event.listens_for(engine, "connect")
        def _limit_sessions(dbapi_connection, _record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            try:
                for statement in session_limits:
                    cursor.execute(statement)
            finally:
                cursor.close()
            dbapi_connection.commit()

    if cacheable:
        with _ENGINES_LOCK:
            engine = _ENGINES.setdefault(key, engine)
    return engine


def connection_limits_sql(idle_in_transaction_seconds: Optional[int],
                          statement_timeout_seconds: Optional[int]) -> list[str]:
    """Pure: the `SET` statements a new Postgres session gets. Empty when neither limit is on."""
    out: list[str] = []
    if idle_in_transaction_seconds and int(idle_in_transaction_seconds) > 0:
        out.append(f"SET idle_in_transaction_session_timeout = {int(idle_in_transaction_seconds) * 1000}")
    if statement_timeout_seconds and int(statement_timeout_seconds) > 0:
        out.append(f"SET statement_timeout = {int(statement_timeout_seconds) * 1000}")
    return out


_ENGINES: dict = {}
_ENGINES_LOCK = __import__("threading").Lock()


def _env_int(name: str, default: int) -> int:
    import os

    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


#: How many connections a pool KEEPS open while idle (BOSS_DB_POOL_KEEP). Its peak is unchanged:
#: the rest of its size becomes overflow, opened for a burst and closed when handed back.
POOL_KEEP = 4
#: A pooled connection older than this is replaced at its next checkout
#: (BOSS_DB_POOL_RECYCLE_SECONDS; 0 turns recycling off).
POOL_RECYCLE_SECONDS = 900
#: A connection handed back and not checked out again for this long is CLOSED by its pool
#: (BOSS_DB_POOL_IDLE_SECONDS; 0 turns it off). Below memory_pressure.IDLE_SESSION_SECONDS (30 min).
POOL_IDLE_SECONDS = 1200


class IdleClosingPool(QueuePool):
    """A QueuePool that closes the connections sitting in it unused for POOL_IDLE_SECONDS.

    `pool_recycle` alone never closed one: it acts at CHECKOUT, so a kept connection nobody
    checks out again stays open for good. The first live soak (2026-12-30) found sessions of
    egress's pool idle 48 min and of kg-mcp's idle 139 min. Only connections IN the pool are
    closed, never one checked out, so a session advisory lock (a stack deploy, the repo index)
    or a LISTEN held on a checked-out connection is never cut, however long it waits. A
    process-wide thread sweeps every live pool once a minute; the next checkout opens a fresh
    connection as an overflow one would."""

    def __init__(self, *args: Any, **kw: Any):
        super().__init__(*args, **kw)
        self._idle_limit = float(_env_int("BOSS_DB_POOL_IDLE_SECONDS", POOL_IDLE_SECONDS))
        if self._idle_limit > 0:
            _IDLE_POOLS.add(self)
            _start_idle_sweeper()

    def _do_return_conn(self, record: Any) -> None:
        record.info["boss_idle_since"] = _time.monotonic()
        super()._do_return_conn(record)

    def close_idle(self, now: Optional[float] = None) -> int:
        """Close every connection in the pool unused for longer than its limit; how many."""
        if self._idle_limit <= 0:
            return 0
        now = _time.monotonic() if now is None else now
        closed = 0
        for _ in range(self._pool.qsize()):
            try:
                record = self._pool.get(False)
            except Exception:  # noqa: BLE001 — queue.Empty: checked out meanwhile
                break
            if now - float(record.info.get("boss_idle_since", now)) > self._idle_limit:
                try:
                    record.close()
                finally:
                    self._dec_overflow()        # as QueuePool does for one it cannot keep
                closed += 1
            else:
                self._do_return_conn_keep(record)
        return closed

    def _do_return_conn_keep(self, record: Any) -> None:
        """Back into the queue with its idle time unchanged."""
        try:
            self._pool.put(record, False)
        except Exception:  # noqa: BLE001 — sqla_queue.Full: a checkin filled it meanwhile
            try:
                record.close()
            finally:
                self._dec_overflow()


_IDLE_POOLS: "weakref.WeakSet[IdleClosingPool]" = weakref.WeakSet()
_IDLE_SWEEPER: dict[str, Any] = {"pid": None}
_IDLE_SWEEP_SECONDS = 60.0


def sweep_idle_pools(now: Optional[float] = None) -> int:
    """One pass over every live IdleClosingPool of this process; connections closed."""
    closed = 0
    for pool in list(_IDLE_POOLS):
        try:
            closed += pool.close_idle(now)
        except Exception:  # noqa: BLE001 — one pool's failure never stops the sweep
            pass
    return closed


def _start_idle_sweeper() -> None:
    with _ENGINES_LOCK:
        if _IDLE_SWEEPER["pid"] == os.getpid():
            return
        _IDLE_SWEEPER["pid"] = os.getpid()      # a forked worker starts its own

    def _loop() -> None:
        while True:
            _time.sleep(_IDLE_SWEEP_SECONDS)
            sweep_idle_pools()

    threading.Thread(target=_loop, name="boss-db-idle-sweeper", daemon=True).start()


def pool_shape(size: int, overflow: int = 0) -> dict[str, int]:
    """create_engine kwargs for a Postgres pool that may hold `size + overflow` connections at its
    busiest but keeps at most POOL_KEEP of them open while idle, each for at most
    POOL_RECYCLE_SECONDS (WS1 memory, 2026-12-28), and closes one left unused in it for
    POOL_IDLE_SECONDS (IdleClosingPool).

    Measured on the laptop install (8 GB Docker VM, swap exhausted): 90 idle `boss_app` sessions
    held 950 MB resident plus 462 MB in swap, ~15.7 MB each. A Postgres backend keeps the catalog
    and plan caches of every relation it has touched (BOSS's schema has thousands), so a session
    idle for hours costs as much as a busy one. The API's sessions had been idle 80 minutes on
    average, mostly the workflow advancer's pool, sized for its busiest pass and kept whole.
    Peak capacity (and so db_sizing's budget) is unchanged; idle sessions beyond the kept few are
    closed, and a long-lived one is renewed with fresh, small caches."""
    size = max(1, int(size))
    peak = size + max(0, int(overflow))
    keep = max(1, min(size, _env_int("BOSS_DB_POOL_KEEP", POOL_KEEP) or POOL_KEEP))
    recycle = _env_int("BOSS_DB_POOL_RECYCLE_SECONDS", POOL_RECYCLE_SECONDS)
    return {"poolclass": IdleClosingPool, "pool_size": keep, "max_overflow": peak - keep,
            "pool_recycle": recycle if recycle > 0 else -1}


def database_is_reachable(engine: Engine) -> bool:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError:
        return False


def split_statements(sql: str) -> list[str]:
    """Split a schema script into statements, respecting strings and $$ bodies.

    A naive split on ';' cuts `DO $$ BEGIN ... END $$;` in half and turns a working script into
    a pile of syntax errors, so quoting state is tracked: single quotes, double quotes, line
    and block comments, and dollar-quoted bodies with their tags ($$ and $tag$).
    """
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    quote = ""          # "'", '"', or the active dollar tag like "$$" / "$body$"
    while i < n:
        ch = sql[i]
        if quote:
            if quote in ("'", '"'):
                if ch == quote:
                    quote = ""
                buf.append(ch)
                i += 1
                continue
            if sql.startswith(quote, i):     # closing dollar tag
                buf.append(quote)
                i += len(quote)
                quote = ""
                continue
            buf.append(ch)
            i += 1
            continue
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            end = n if end == -1 else end
            buf.append(sql[i:end])
            i = end
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i)
            end = n if end == -1 else end + 2
            buf.append(sql[i:end])
            i = end
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "$":
            m = re.match(r"\$[A-Za-z_]\w*\$|\$\$", sql[i:])
            if m:
                quote = m.group(0)
                buf.append(quote)
                i += len(quote)
                continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _record_schema_apply(raw_connection, total: int, failures: list[str],
                         repairs: Optional[list[str]] = None) -> None:
    """Leave the result of this apply where a person can read it.

    "Did the schema actually migrate?" was answerable only by opening the API container's
    stdout, which nobody on this project can do — so a silent partial apply and a clean one
    looked exactly alike from outside, and a missing table would present as a feature returning
    nothing. One row per boot, queryable through the same console as everything else.

    Created here rather than in schema.sql: the whole point is to survive the script failing.
    """
    try:
        with raw_connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS schema_apply_runs ("
                " id BIGSERIAL PRIMARY KEY,"
                " applied_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
                " statements INT NOT NULL,"
                " failed INT NOT NULL,"
                " failures TEXT[] NOT NULL DEFAULT '{}')"
            )
            # WHAT THE APPLY CHANGED BESIDES RUNNING THE SCRIPT — an index redefined to match
            # schema.sql (_converge_indexes). A repair nobody can see is a change nobody made.
            cursor.execute("ALTER TABLE schema_apply_runs "
                           "ADD COLUMN IF NOT EXISTS repairs TEXT[] NOT NULL DEFAULT '{}'")
            cursor.execute(
                "INSERT INTO schema_apply_runs (statements, failed, failures, repairs) "
                "VALUES (%s, %s, %s, %s)",
                (total, len(failures), failures[:50], (repairs or [])[:50]),
            )
            # Keep the last 50 boots: enough to see when a failure first appeared, not enough
            # to become a table anyone has to think about.
            cursor.execute(
                "DELETE FROM schema_apply_runs WHERE id < "
                "(SELECT COALESCE(MIN(id), 0) FROM (SELECT id FROM schema_apply_runs "
                " ORDER BY id DESC LIMIT 50) recent)"
            )
        raw_connection.commit()
    except Exception as exc:  # noqa: BLE001 — a bookkeeping row must never block a boot
        try:
            raw_connection.rollback()
        except Exception:
            pass
        print(f"[ensure_schema] could not record this apply: {exc}")


#: Tables a service module defines in its own SQL (module:attribute). ensure_schema applies them
#: at every boot, with the rest of the schema, so a READ never runs DDL (R5: a Viewer's first
#: GET /v1/factory/flow or /v1/work-plane/board ran CREATE TABLE). The module's own lazy ensure
#: stays only as a fallback that runs when a table is actually missing (`ensure_service_schema`).
SERVICE_SCHEMAS: tuple[str, ...] = (
    "boss_engine.services.factory_flow:SCHEMA_SQL",
    "boss_engine.services.work_plane:_SCHEMA_SQL",
    # The knowledge store's columns, tables and indexes (BOSSAPP KG freeze, 2026-11-01): its
    # lazy ensure ran ALTER TABLE kg_nodes on the request path, took ACCESS EXCLUSIVE, and one
    # long transaction behind it froze every graph read for 14 minutes. Applied here, at boot.
    "boss_engine.services.knowledge.store:_SCHEMA_SQL",
    "boss_engine.services.knowledge.document_upload:_SCHEMA_SQL",
    "boss_engine.services.knowledge_graph:_SCHEMA_EXTRAS_SQL",
    # Tables only a service's own lazy ensure created (BOSSAPP-1535): the app role cannot run
    # that DDL, so the owner's migration applies it (test_every_lazy_ddl_is_applied_by_the_migration).
    "boss_engine.services.captain_playbook:SCHEMA_SQL",
    "boss_engine.services.captain_coordination:SCHEMA_SQL",
    "boss_engine.services.sre_runbooks:_DDL",
    "boss_engine.services.knowledge.age:_SCHEMA",
    "boss_engine.services.governed_code_task_service:CODE_TASK_CACHE_SCHEMA_SQL",
    # The HA scheduler's fencing leases (BOSSAPP-1524): only its lazy ensure created the table,
    # which the app role may not run (BOSSAPP-1622).
    "boss_engine.services.ha_control_plane:_SCHEDULER_LEASES_DDL",
)

#: How long a boot DDL statement waits for its table lock. A boot statement that queues for an
#: ACCESS EXCLUSIVE lock makes every read of that table queue behind IT; past this it gives up,
#: is recorded as a failure in schema_apply_runs, and the next boot tries again.
BOOT_DDL_LOCK_TIMEOUT = "5s"

_ADD_COLUMN = re.compile(
    r"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?\"?(\w+)\"?\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+\"?(\w+)\"?",
    re.I)
_CREATE_INDEX_IF = re.compile(
    r"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?IF\s+NOT\s+EXISTS\s+\"?(\w+)\"?", re.I)
#: Whitespace, `-- line` and `/* block */` comments at the head of a statement.
_LEADING_COMMENTS = re.compile(r"^(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.S)
#: How many more times a statement that lost its lock wait is tried, after the rest ran.
BOOT_DDL_LOCK_RETRIES = 2


def _is_lock_timeout(exc: BaseException) -> bool:
    """True when ``exc`` is Postgres giving up on a lock wait (SQLSTATE 55P03, lock_not_available)."""
    code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return code == "55P03" or "lock timeout" in str(exc).lower()


def ddl_already_applied(cursor, stmt: str, columns: set[tuple[str, str]]) -> bool:
    """True when ``stmt`` is an `ADD COLUMN IF NOT EXISTS` whose column exists, or a
    `CREATE INDEX IF NOT EXISTS` whose index exists. Both take a table lock even when they do
    nothing (ACCESS EXCLUSIVE and SHARE), so a booted install skips them instead of locking
    every table it declares on every start. Read from the catalog only: no lock taken.

    The statement's LEADING COMMENTS are skipped first: split_statements keeps the comment that
    precedes a statement with it, so "-- Additive migration: ...\nALTER TABLE budget_policies ADD
    COLUMN IF NOT EXISTS ..." never matched, ran on every boot, queued for ACCESS EXCLUSIVE behind
    a running stack's readers and failed on its lock timeout (core-smoke, 2026-12-18)."""
    head = _LEADING_COMMENTS.sub("", stmt)
    m = _ADD_COLUMN.match(head)
    if m:
        return (m.group(1).lower(), m.group(2).lower()) in columns
    m = _CREATE_INDEX_IF.match(head)
    if m:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (m.group(1),))
        row = cursor.fetchone()
        return bool(row and row[0])
    return False


#: How long DDL that reaches a request (a database the boot never migrated) waits for its lock.
REQUEST_DDL_LOCK_TIMEOUT = "3s"
#: Which declared schemas this PROCESS has already found in place (keyed by the caller's name).
_DECLARED_READY: set[str] = set()
_DECL_TABLE = re.compile(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+\"?(\w+)\"?", re.I)
_DECL_COLUMN = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?\"?(\w+)\"?\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+\"?(\w+)\"?",
    re.I)
_DECL_INDEX = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?IF\s+NOT\s+EXISTS\s+\"?(\w+)\"?", re.I)


def declared_missing(connection, schema_sql: str) -> list[str]:
    """The tables, columns and indexes ``schema_sql`` declares that the database lacks, read
    from the catalog only: no DDL runs and no table lock is taken."""
    tables = list(dict.fromkeys(t.lower() for t in _DECL_TABLE.findall(schema_sql)))
    columns = list(dict.fromkeys((t.lower(), c.lower()) for t, c in _DECL_COLUMN.findall(schema_sql)))
    indexes = list(dict.fromkeys(i.lower() for i in _DECL_INDEX.findall(schema_sql)))
    missing = [t for t in tables
               if not connection.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": t}).scalar()]
    if columns:
        live = {(str(t), str(c)) for t, c in connection.execute(text(
            "SELECT lower(table_name), lower(column_name) FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND lower(table_name) = ANY(:t)"),
            {"t": sorted({t for t, _c in columns})}).all()}
        missing += [f"{t}.{c}" for t, c in columns if (t, c) not in live]
    missing += [i for i in indexes
                if not connection.execute(text("SELECT to_regclass(:i) IS NOT NULL"), {"i": i}).scalar()]
    return missing


def ensure_declared_schema(connection, schema_sql: str, *, key: str) -> bool:
    """A SERVICE'S LAZY ENSURE, SAFE ON A REQUEST PATH. Boot applies the service's DDL
    (SERVICE_SCHEMAS); here the catalog is read once per process, and the DDL runs only when
    something it declares is missing — under a lock timeout, so it can never sit in the lock
    queue holding every reader of the table behind it. True when DDL ran.

    `ALTER TABLE … ADD COLUMN IF NOT EXISTS` takes ACCESS EXCLUSIVE even when the column exists:
    re-running it per request froze the knowledge graph for 14 minutes (2026-11-01)."""
    if key in _DECLARED_READY:
        return False
    ran = False
    missing = declared_missing(connection, schema_sql)
    if missing:
        print(f"[schema] {key}: not applied at boot (missing {missing[:6]}); applying it now")
        connection.execute(text(f"SET LOCAL lock_timeout = '{REQUEST_DDL_LOCK_TIMEOUT}'"))
        for statement in (chunk.strip() for chunk in schema_sql.split(";")):
            if statement:
                connection.execute(text(statement))
        # Not remembered: this transaction may still roll back. The next call reads the
        # catalog again (no lock) and remembers it once it is committed.
        return True
    _DECLARED_READY.add(key)
    return ran


def reset_declared_schemas() -> None:
    """Forget what this process found in place (tests that rebuild the schema)."""
    _DECLARED_READY.clear()


def wait_for_database(engine: Engine, *, timeout_s: float = 120.0, interval_s: float = 2.0,
                      sleep=None) -> bool:
    """Block until the database answers ``SELECT 1`` or ``timeout_s`` passes (False then).

    The API container starts with the database ("the database system is starting up"): every
    boot step — the schema apply, the vault, the warm-up — was skipped on that first refusal and
    never retried, so the knowledge store fell back to running its DDL on the request path."""
    import time as _time

    sleep = sleep or _time.sleep
    deadline = _time.monotonic() + max(0.0, timeout_s)
    while True:
        if database_is_reachable(engine):
            return True
        if _time.monotonic() >= deadline:
            return False
        sleep(interval_s)

_CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", re.I)


def _service_schema_sql() -> list[str]:
    import importlib

    out: list[str] = []
    for ref in SERVICE_SCHEMAS:
        module, _, attr = ref.partition(":")
        out.append(getattr(importlib.import_module(module), attr))
    return out


def ensure_service_schema(connection, schema_sql: str) -> bool:
    """Run a service module's DDL only when one of its tables is missing (False: nothing to do,
    and nothing was executed — a read path that calls this on a booted install runs no DDL)."""
    tables = _CREATE_TABLE.findall(schema_sql)
    if tables and all(connection.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": t}).scalar()
                      for t in tables):
        return False
    for statement in (chunk.strip() for chunk in schema_sql.split(";")):
        if statement:
            connection.exec_driver_sql(statement)
    return True


#: The session advisory lock one schema apply holds (any fixed 64-bit number; "BOSSSCHM").
SCHEMA_APPLY_LOCK_KEY = 0x424F53535343484D


def ensure_schema(engine: Engine, settings: Optional[Settings] = None) -> Optional[bool]:
    """Converge the database to schema.sql. Every deploy runs this; nothing else migrates.

    STATEMENT BY STATEMENT, EACH IN ITS OWN SAVEPOINT — not one `cursor.execute(script)`.
    Sending the whole file as a single multi-statement makes it a single transaction, so ONE
    statement failing against live drift discards every statement after it. New tables are
    appended, so the newest work is precisely what would be thrown away — and the caller's
    `except Exception: print(...)` put the reason in a container log nobody on this project can
    open, with the deploy still reporting success.

    That combination is why "did the schema migrate?" was unanswerable without asking an agent
    to query the database. A failing statement is now isolated and NAMED, the ones after it
    still run, and the outcome of every apply is recorded in `schema_apply_runs`.

    Returns False, having done nothing, when the engine is the application role (BOSSAPP-1535).
    """
    import time as _time

    resolved = settings or get_settings()
    # THE APP ROLE DOES NOT MIGRATE (BOSSAPP-1535). A compose install's API, worker and seed step
    # connect as boss_app, which may not change the schema; the owner's migration ran before the
    # API started (scripts/sandbox/entrypoint.sh → boss_engine.db_roles migrate). Run as that role,
    # every statement here would fail and be recorded as a broken apply.
    from .db_roles import engine_ddl_capability

    if getattr(getattr(engine, "dialect", None), "name", "") == "postgresql" \
            and engine_ddl_capability(engine) is False:
        print("[ensure_schema] connected as the application role: the database owner's migration "
              "applies the schema (python -m boss_engine.db_roles migrate)")
        return False
    sql = resolved.schema_path.read_text(encoding="utf-8")
    raw_connection = engine.raw_connection()
    locked = False
    try:
        # ONE APPLY AT A TIME (BOSSAPP-1643): several processes that apply the schema themselves
        # (a source install, tests; a compose API connects as the app role and returned above)
        # must not race each other's DDL and index repairs. A session advisory lock on this
        # connection serialises them: the second waits for the first to finish, then runs its own
        # apply, where every statement already in place is skipped or a no-op.
        if getattr(getattr(engine, "dialect", None), "name", "") == "postgresql":
            with raw_connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_APPLY_LOCK_KEY,))
            raw_connection.commit()
            locked = True
        # Column reconcile MUST run before the full schema script.
        # CREATE TABLE IF NOT EXISTS will not add new columns to an existing
        # table; a later CREATE INDEX on those columns (e.g. kg_nodes.valid_from)
        # would abort the entire apply and skip new tables — live dogfood then
        # 500s on token_budget_policies / worker_instances / autoscaling.
        with raw_connection.cursor() as cursor:
            attempted, skipped = _reconcile_columns(cursor, sql)
        raw_connection.commit()

        failures: list[str] = []
        # The identity catalogue seed (db/identity_seed.sql, GENERATED from
        # packages/identity/catalogue.yaml) runs right after the schema that defines its tables.
        seed_path = resolved.schema_path.with_name("identity_seed.sql")
        seed_sql = seed_path.read_text(encoding="utf-8") if seed_path.exists() else ""
        statements = split_statements(sql) + split_statements(seed_sql)
        for service_sql in _service_schema_sql():
            statements += [chunk.strip() for chunk in service_sql.split(";") if chunk.strip()]
        skipped_noop = 0
        with raw_connection.cursor() as cursor:
            cursor.execute(f"SET lock_timeout = '{BOOT_DDL_LOCK_TIMEOUT}'")
            live = _live_columns(cursor)
            raw_connection.commit()
            pending = list(statements)
            # A LOST LOCK WAIT IS RETRIED, NOT RECORDED AT ONCE. A statement that gives up on
            # its lock_timeout (a running stack's reader held the table) is tried again after
            # the rest of the script, with a short pause, up to BOOT_DDL_LOCK_RETRIES more
            # times; only then is it a failure. Every statement in the script is idempotent, so
            # running one again is safe (test_schema_applies_clean applies it twice).
            for attempt in range(BOOT_DDL_LOCK_RETRIES + 1):
                lock_lost: list[str] = []
                for stmt in pending:
                    try:
                        if ddl_already_applied(cursor, stmt, live):
                            skipped_noop += 1
                            raw_connection.commit()
                            continue
                    except Exception:  # noqa: BLE001 — cannot tell: run it, IF NOT EXISTS keeps it right
                        raw_connection.rollback()
                    try:
                        cursor.execute("SAVEPOINT _stmt")
                        cursor.execute(stmt)
                        cursor.execute("RELEASE SAVEPOINT _stmt")
                    except Exception as exc:  # noqa: BLE001 — isolate, name it, keep going
                        cursor.execute("ROLLBACK TO SAVEPOINT _stmt")
                        if _is_lock_timeout(exc) and attempt < BOOT_DDL_LOCK_RETRIES:
                            lock_lost.append(stmt)
                        else:
                            head = " ".join(stmt.split())[:120]
                            failures.append(f"{head} -> {str(exc).strip()[:160]}")
                    # COMMIT EACH ONE. A released savepoint hands its locks to the transaction, so
                    # one transaction for the whole script held a lock on every table it touched
                    # (CREATE INDEX IF NOT EXISTS takes SHARE even when the index exists) until the
                    # last statement — and deadlocked any writer that reached two of them.
                    raw_connection.commit()
                if not lock_lost:
                    break
                print(f"[ensure_schema] {len(lock_lost)} statement(s) lost their lock wait; "
                      f"trying again (retry {attempt + 1} of {BOOT_DDL_LOCK_RETRIES})")
                _time.sleep(1.0 + attempt)
                pending = lock_lost
        raw_connection.commit()
        with raw_connection.cursor() as cursor:
            cursor.execute("RESET lock_timeout")
        raw_connection.commit()

        # AFTER the script: the tables and columns an index names exist by now.
        repairs, index_failures = _converge_indexes(raw_connection, sql)

        # Index repairs first: the row keeps 50 failures, and a partial test schema can fail
        # dozens of service statements ahead of the one repair a person needs to see.
        _record_schema_apply(raw_connection, len(statements), index_failures + failures,
                             repairs)

        print(f"[ensure_schema] applied {len(statements) - len(failures)}/{len(statements)} "
              f"statements ({skipped_noop} already in place, skipped without a lock)")
        if skipped:
            print(f"[ensure_schema] column reconcile: {attempted} checked, "
                  f"{len(skipped)} skipped (non-fatal): {skipped[:8]}")
        for repair in repairs:
            print(f"[ensure_schema] REPAIRED: {repair}")
        for failure in failures + index_failures:
            # Loud, one per line, with the statement AND the database's own message. The
            # previous version could not tell you which statement broke because it never knew.
            print(f"[ensure_schema] FAILED: {failure}")
    finally:
        if locked:
            try:
                raw_connection.rollback()
                with raw_connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_APPLY_LOCK_KEY,))
                raw_connection.commit()
            except Exception:  # noqa: BLE001 — closing the session below releases it too
                pass
        raw_connection.close()
    # The context kinds the ontology packs declare, stored in the context layer (kg_kind_layers)
    # and the existing nodes backfilled — committed with the deploy, idempotent.
    try:
        from .services.knowledge.ontology_packs import sync_kind_layers

        with engine.begin() as connection:
            done = sync_kind_layers(connection, force=True)
        if done.get("nodes"):
            print(f"[ensure_schema] context layer: {done['nodes']} node(s) moved to 'context'")
    except Exception as exc:  # noqa: BLE001 - never fails the deploy; the store retries lazily
        print(f"[ensure_schema] context layer sync skipped: {str(exc).strip()[:160]}")
    # Stored Context Graph edges for decisions written before they existed (context_graph
    # .backfill_decision_edges): only decisions not linked yet, so a second boot does nothing.
    try:
        from .services.knowledge.context_graph import backfill_decision_edges

        with engine.begin() as connection:
            linked = backfill_decision_edges(connection)
        if linked.get("edges_added"):
            print(f"[ensure_schema] context graph: {linked['edges_added']} decision edge(s) backfilled")
    except Exception as exc:  # noqa: BLE001 - never fails the deploy
        print(f"[ensure_schema] context graph backfill skipped: {str(exc).strip()[:160]}")


#: The connections of the transactions THIS thread (context) has open through `begin`, newest
#: last. A component that opens a second connection of its own (local_repo_host) reads it to
#: tell whether its caller still holds a transaction: a second connection that waits on a row
#: the caller already wrote waits on our own lock, forever (crun_ce0f6332, 2026-11-15).
_OPEN_TRANSACTIONS: ContextVar[tuple] = ContextVar("boss_open_transactions", default=())


@dataclass
class _TxFrame:
    connection: Any
    written: bool = False


_OPEN_TX_STACK: ContextVar[tuple[_TxFrame, ...]] = ContextVar("boss_open_tx_stack", default=())

STRICT_TX_GUARD_ENV = "BOSS_STRICT_TX_GUARD"

_SQL_COMMENT_OR_LITERAL = re.compile(
    r"--[^\n]*"
    r"|/\*.*?\*/"
    r"|'(?:''|[^'])*'",
    re.S,
)
_LEADING_MUTATING_SQL = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|REPLACE|MERGE|TRUNCATE)\b",
    re.I,
)
_CTE_MUTATING_SQL = re.compile(
    r"^\s*WITH\b[\s\S]*?\b(?:INSERT|UPDATE|DELETE|MERGE)\b",
    re.I,
)
_LOCKING_SELECT_SQL = re.compile(
    r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b",
    re.I,
)


#: APPEND-ONLY AUDIT ROWS ARE NOT A HELD WRITE. Resolving a stored key appends one
#: `secret_access_events` row (secret_access_log.record_access, BOSSAPP-865) on the caller's
#: connection, and that alone marked the transaction "written": every governed embedding call
#: (the org's Azure embedding key is resolved as the embedder is built) logged
#: "model_routing.create_embeddings cannot run inside a written database transaction" (laptop,
#: 2026-12-01). An append to an insert-only log with a fresh id takes no lock another
#: transaction waits on, so it is not what the guard protects against: a row lock or a table
#: change held across a slow external call. Any other write still marks the transaction.
_APPEND_ONLY_AUDIT_SQL = re.compile(
    r"^\s*INSERT\s+INTO\s+(?:secret_access_events)\b",
    re.I,
)


def _is_mutating_sql(statement: str) -> bool:
    """True for DML/DDL, CTE writes (`WITH ... INSERT/UPDATE/DELETE/MERGE`), or row-locking reads."""
    cleaned = _SQL_COMMENT_OR_LITERAL.sub(" ", statement or "")
    return bool(
        _LEADING_MUTATING_SQL.match(cleaned)
        or _CTE_MUTATING_SQL.match(cleaned)
        or _LOCKING_SELECT_SQL.search(cleaned)
    )


class WaitInWrittenTransactionError(RuntimeError):
    """A slow external/model/sandbox/CI operation was invoked inside a written DB transaction."""


def in_written_transaction() -> bool:
    """True when any active `begin(engine)` transaction in this context has run mutating SQL."""
    return any(frame.written for frame in _OPEN_TX_STACK.get())


#: Frames a violation is never blamed on: the guard itself and the GitHub token plumbing every
#: caller goes through.
_GUARD_PLUMBING = ("boss_engine/db.py", "boss_engine/identity/github_app.py",
                   "boss_engine/identity/github_setup.py")


def _callers_outside_the_guard(depth: int = 4) -> str:
    """WHO held the transaction: the nearest BOSS frames past the plumbing, innermost first.
    The bare warning named only the operation, so the laptop's "github_app.POST cannot run
    inside a written database transaction" could not say which path still did it (2026-12-10).
    File, line and function only — never arguments or locals."""
    import traceback

    found: list[str] = []
    for frame in reversed(traceback.extract_stack()[:-2]):
        path = frame.filename.replace("\\", "/")
        marker = next((m for m in ("boss_engine/", "/apps/") if m in path), None)
        if marker is None or path.endswith(_GUARD_PLUMBING):
            continue
        found.append(f"{path.split(marker, 1)[1]}:{frame.lineno} {frame.name}")
        if len(found) >= depth:
            break
    return " < ".join(found)


def assert_not_in_written_tx(op_name: str) -> None:
    """Guard external/slow operations against running inside an open written transaction."""
    if not in_written_transaction():
        return
    message = f"{op_name} cannot run inside a written database transaction"
    where = _callers_outside_the_guard()
    if where:
        message += f" (from {where})"
    if os.environ.get(STRICT_TX_GUARD_ENV, "") not in ("", "0"):
        raise WaitInWrittenTransactionError(message)
    import logging

    logging.getLogger("boss.db").warning(message)


def open_transaction() -> Optional[object]:
    """The connection of the innermost transaction this context opened through `begin`, or None."""
    stack = _OPEN_TRANSACTIONS.get()
    return stack[-1] if stack else None


def open_transactions() -> tuple:
    """Every transaction this context has open through `begin`, outermost first: an outer one
    that wrote holds its locks while an inner one runs."""
    return _OPEN_TRANSACTIONS.get()


@contextmanager
def begin(engine: Optional[Engine] = None):
    active_engine = engine or get_engine()
    with active_engine.begin() as connection:
        _OPEN_TRANSACTIONS.set(_OPEN_TRANSACTIONS.get() + (connection,))
        stack = _OPEN_TX_STACK.get()
        if not any(f.connection is connection for f in stack):
            _OPEN_TX_STACK.set(stack + (_TxFrame(connection=connection),))
        try:
            yield connection
        finally:
            # Pop THIS connection from the stack the closing context sees; never reset(token).
            # A `begin` held inside a generator can close in another Context than it opened in:
            # Starlette iterates a sync StreamingResponse body one step per thread-pool call, each
            # step in a fresh copy of the request's context, and ContextVar.reset refuses a token
            # "created in a different Context" - the activity log's CSV and NDJSON exports died
            # mid-stream. In the ordinary nested case this is what reset did (it is the last one).
            # Limit: across such steps the stack holds only within one step; a later step's copy
            # never saw the push, so open_transactions() does not list the streamed transaction.
            _OPEN_TRANSACTIONS.set(tuple(c for c in _OPEN_TRANSACTIONS.get() if c is not connection))
            _OPEN_TX_STACK.set(tuple(f for f in _OPEN_TX_STACK.get() if f.connection is not connection))


# ── BACKGROUND WORK NEVER STRANDS A TRANSACTION OR HOLDS UP A SIGN-IN (BOSSAPP-1456) ───────────
#
# 2026-11-24, the laptop: a capability-runner tick's connection sat `idle in transaction` for
# minutes holding row locks on identity_delegation_grants. A second session waited on them while
# holding the org's audit-chain lock (audit.record's pg_advisory_xact_lock), the first sign-in
# waited on that lock while holding its rate-limit row, and every later sign-in queued on the row:
# POST /v1/auth/mfa/totp never answered until the backend was killed by hand. The tick's next
# statement then raised PendingRollbackError, which the runner logged as "skipped run (non-fatal)".
#
# Three mechanisms, in one place:
#   * `release_failed_savepoint` / `TransactionLost`: a handler that rolls a savepoint back and
#     carries on first asks whether the transaction CAN carry on. When it cannot (the session was
#     ended, the connection invalidated, the savepoint itself would not roll back) it raises, so
#     the OUTER transaction is rolled back whole and its connection given back to the pool —
#     never kept, poisoned, for the rest of a tick;
#   * `background()`: every transaction opened inside it, on any engine and any connection, waits
#     at most BACKGROUND_LOCK_TIMEOUT_SECONDS for a lock and is ended by Postgres after
#     BACKGROUND_IDLE_IN_TRANSACTION_SECONDS idle. A background wait is bounded; a request's
#     connections are not changed;
#   * `at_commit`: work registered on a transaction runs right before it commits (dropped when the
#     transaction, or the savepoint it was registered in, rolls back). audit.record uses it in
#     background work, so a tick never holds the org's audit-chain lock — which every sign-in
#     takes — while it thinks, waits or idles: only for the instant of its commit.


#: How long a background transaction waits for a lock before its statement fails (the tick then
#: rolls back that run's step and runs it again on the next tick).
BACKGROUND_LOCK_TIMEOUT_SECONDS = _env_int("BOSS_BACKGROUND_LOCK_TIMEOUT_SECONDS", 30)
#: How long a background transaction may sit idle before Postgres ends its session. Unset: the
#: API's own limit (BOSS_API_DB_IDLE_IN_TRANSACTION_SECONDS, 300) — a step that asks a model thinks
#: for minutes between two statements — applied on EVERY engine background work opens, so an
#: abandoned transaction never outlives the tick that opened it by more than that.
BACKGROUND_IDLE_IN_TRANSACTION_SECONDS: Optional[int] = (
    _env_int("BOSS_BACKGROUND_IDLE_IN_TRANSACTION_SECONDS", 0)
    if __import__("os").environ.get("BOSS_BACKGROUND_IDLE_IN_TRANSACTION_SECONDS") else None)

_BACKGROUND: ContextVar[bool] = ContextVar("boss_background_work", default=False)


class TransactionLost(RuntimeError):
    """The transaction a piece of work ran in cannot continue: roll it back whole, never carry on."""

    WHAT = ("The database connection this work ran on was lost in the middle of its transaction, "
            "so BOSS rolled back everything that transaction had done.")
    #: What to do, by who is doing the work: a tick retries by itself, a request is sent again.
    ACTION = "Nothing to do — it runs again by itself on the next tick."
    REQUEST_ACTION = ("Press the same button again on this card or page — nothing from the first "
                      "attempt was saved.")

    def __init__(self, error: BaseException):
        self.cause = error
        action = self.ACTION if in_background() else self.REQUEST_ACTION
        super().__init__(f"{self.WHAT} {action} (`{type(error).__name__}`)")


def _aborted(connection: object) -> bool:
    """True when the database transaction under `connection` is in the failed state (every
    statement until a rollback raises InFailedSqlTransaction)."""
    try:
        raw = connection.connection.dbapi_connection   # type: ignore[attr-defined]
        status = raw.info.transaction_status
        import psycopg

        return status == psycopg.pq.TransactionStatus.INERROR
    except Exception:  # noqa: BLE001 — not psycopg, or no connection to ask: not known aborted
        return False


def transaction_lost(connection: object, error: Optional[BaseException] = None) -> bool:
    """True when `connection`'s transaction cannot carry on after `error`: SQLAlchemy is waiting
    for a full rollback (PendingRollbackError), or the connection was invalidated (its session was
    ended, a disconnect) or closed."""
    from sqlalchemy.exc import PendingRollbackError

    if isinstance(error, (PendingRollbackError, TransactionLost)):
        return True
    if getattr(error, "connection_invalidated", False):
        return True
    try:
        return bool(getattr(connection, "invalidated", False) or getattr(connection, "closed", False))
    except Exception:  # noqa: BLE001 — a connection that cannot even say is gone
        return True


def release_failed_savepoint(savepoint: object, error: BaseException, *, connection: object) -> None:
    """Roll back a failed piece of work's savepoint so its transaction can carry on — or raise
    TransactionLost when it cannot, so the caller's transaction is rolled back whole and its
    connection given back. Every handler that catches a failure inside a savepoint and goes on
    (one run of a tick, one gate, one ledger write) calls this instead of a bare rollback."""
    if isinstance(error, TransactionLost):
        rollback_quietly(savepoint)
        raise error
    if transaction_lost(connection, error):
        rollback_quietly(savepoint)
        raise TransactionLost(error) from error
    try:
        if getattr(savepoint, "is_active", True):
            savepoint.rollback()   # type: ignore[attr-defined]
        elif _aborted(connection):
            # Its RELEASE failed (`commit()` inside the try): SQLAlchemy marked it inactive and a
            # rollback() sends nothing, while the database transaction stays aborted.
            _rollback_to(connection, savepoint)
    except Exception as failed:  # noqa: BLE001 — the savepoint would not roll back: nor will it
        raise TransactionLost(failed) from error
    if transaction_lost(connection) or _aborted(connection):
        raise TransactionLost(error) from error


def _rollback_to(connection: object, savepoint: object) -> None:
    name = str(getattr(savepoint, "_savepoint", "") or "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise RuntimeError("no savepoint name to roll back to")
    deactivate = getattr(savepoint, "_deactivate_from_connection", None)
    if callable(deactivate):
        deactivate(warn=False)     # until then SQLAlchemy refuses every statement on it
    connection.exec_driver_sql(f"ROLLBACK TO SAVEPOINT {name}")   # type: ignore[attr-defined]
    _drop_registered_in(connection, name)


def rollback_quietly(savepoint: object) -> None:
    """Roll a savepoint back when it is still open, ignoring a failure: for a handler that is about
    to re-raise (its caller rolls the whole transaction back) or a KeyboardInterrupt on its way out."""
    import warnings

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")   # "already deassociated": a lost one, as expected
            if getattr(savepoint, "is_active", True):
                savepoint.rollback()   # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — the outer rollback is the one that matters
        pass


@contextmanager
def background():
    """Mark the work inside as background work (a tick, a sweep): see the block comment above."""
    token = _BACKGROUND.set(True)
    try:
        yield
    finally:
        _BACKGROUND.reset(token)


def in_background() -> bool:
    return _BACKGROUND.get()


def _run_in_child_context(ctx: contextvars.Context, fn: Callable[..., Any],
                          args: tuple[Any, ...], kwargs: dict[str, Any],
                          *, as_background: bool) -> Any:
    def _call() -> Any:
        # Never leak parent open Connection objects into a child thread (`local_repo_host` runs
        # SQL against `open_transactions()`).
        _OPEN_TRANSACTIONS.set(())
        if as_background:
            with background():
                return fn(*args, **kwargs)
        return fn(*args, **kwargs)

    return ctx.run(_call)


def spawn_thread(target: Callable[..., Any], args: tuple[Any, ...] = (),
                 kwargs: Optional[dict[str, Any]] = None, *, name: Optional[str] = None,
                 daemon: bool = True, as_background: bool = False,
                 start: bool = True, ctx: Optional[contextvars.Context] = None) -> threading.Thread:
    """Start a Thread that inherits the caller's ContextVars (including `db.background()`)
    without leaking the caller's open DB connections."""
    captured = ctx if ctx is not None else contextvars.copy_context()
    thread = threading.Thread(
        target=_run_in_child_context,
        args=(captured, target, args, dict(kwargs or {})),
        kwargs={"as_background": as_background},
        name=name,
        daemon=daemon,
    )
    if start:
        thread.start()
    return thread


def submit_in_context(pool: Any, fn: Callable[..., Any], *args: Any,
                      as_background: bool = False, **kwargs: Any) -> Any:
    """Submit `fn(*args, **kwargs)` to a ThreadPoolExecutor with a fresh copy of the caller's
    ContextVars per task and `_OPEN_TRANSACTIONS` reset in the worker thread."""
    captured = contextvars.copy_context()
    return pool.submit(_run_in_child_context, captured, fn, args, kwargs,
                       as_background=as_background)


def map_in_context(pool: Any, fn: Callable[..., Any], items: Iterable[Any], *,
                   as_background: bool = False) -> list[Any]:
    """`pool.map(fn, items)` with a fresh Context copy per item."""
    futures = [submit_in_context(pool, fn, item, as_background=as_background) for item in items]
    return [future.result() for future in futures]


def _idle_seconds() -> int:
    if BACKGROUND_IDLE_IN_TRANSACTION_SECONDS is not None:
        return int(BACKGROUND_IDLE_IN_TRANSACTION_SECONDS)
    try:
        return int(get_settings().api_db_idle_in_transaction_seconds)
    except Exception:  # noqa: BLE001 — settings unreadable: the shipped default
        return 300


def background_limits_sql() -> list[str]:
    """Pure: the statement every background transaction starts with. Transaction-local
    (`set_config(..., true)`), and it only ever TIGHTENS: a session that already has a lower limit
    (one a test or an operator set) keeps it; one with none (0) gets ours."""
    limits = [(name, int(seconds) * 1000) for name, seconds in (
        ("lock_timeout", BACKGROUND_LOCK_TIMEOUT_SECONDS),
        ("idle_in_transaction_session_timeout", _idle_seconds()),
    ) if int(seconds) > 0]
    if not limits:
        return []
    wanted = ", ".join(f"('{name}', {ms})" for name, ms in limits)
    return [
        "SELECT set_config(s.name, (CASE WHEN s.setting::bigint = 0 THEN w.ms "
        "ELSE LEAST(s.setting::bigint, w.ms) END)::text, true) "
        f"FROM pg_settings s JOIN (VALUES {wanted}) AS w(name, ms) ON w.name = s.name"
    ]


#: Per open transaction (keyed by its Connection): the callables `at_commit` registered, each
#: with the names of the savepoints open when it was registered. A savepoint that rolls back
#: drops exactly what was registered inside it, whatever order savepoints close in (savepoint
#: names are unique per Connection, so a name is never reused for another savepoint).
_AT_COMMIT: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _open_savepoints(connection: object) -> frozenset:
    names = []
    nested = getattr(connection, "_nested_transaction", None)
    while nested is not None:
        names.append(getattr(nested, "_savepoint", None))
        nested = getattr(nested, "_previous_nested", None)
    return frozenset(n for n in names if n)


def at_commit(connection: object, fn) -> None:
    """Run `fn(connection)` right before `connection`'s transaction commits, inside it. Dropped
    when the transaction — or a savepoint open now — rolls back. A failure in `fn` fails the
    commit, and the database transaction is rolled back with it."""
    _AT_COMMIT.setdefault(connection, []).append((_open_savepoints(connection), fn))


def _drop_registered_in(conn, name: str) -> None:  # noqa: ANN001
    pending = _AT_COMMIT.get(conn)
    if pending:
        pending[:] = [(names, fn) for names, fn in pending if name not in names]


def _on_begin(conn) -> None:  # noqa: ANN001
    stack = _OPEN_TX_STACK.get()
    if not any(f.connection is conn for f in stack):
        _OPEN_TX_STACK.set(stack + (_TxFrame(connection=conn),))
    if not _BACKGROUND.get() or conn.dialect.name != "postgresql":
        return
    statements = background_limits_sql()
    if not statements:
        return
    raw = None
    try:
        raw = conn.connection.dbapi_connection
        if getattr(raw, "autocommit", False):
            return
        cursor = raw.cursor()
        try:
            for statement in statements:
                cursor.execute(statement)
        finally:
            cursor.close()
    except Exception:  # noqa: BLE001 — the limits are a safety net; the work itself goes on
        try:
            if raw is not None:
                raw.rollback()      # a failed statement must not leave the transaction aborted
        except Exception:  # noqa: BLE001
            pass
        import logging

        logging.getLogger("boss.db").warning(
            "BOSS could not set the background lock and idle limits on a transaction, so it runs "
            "without them. Nothing to do — the next transaction sets them again.", exc_info=True)


def _on_rollback_savepoint(conn, name, _context) -> None:  # noqa: ANN001
    if name:
        _drop_registered_in(conn, name)


def _on_commit(conn) -> None:  # noqa: ANN001
    # Until none is left: a callable may register another (an event its own write records).
    try:
        while _AT_COMMIT.get(conn):
            _names, fn = _AT_COMMIT[conn].pop(0)
            fn(conn)
    except BaseException:
        # The commit fails; SQLAlchemy marks the transaction inactive and sends no ROLLBACK after
        # it, so the database transaction would stay open with this work in it. End it here.
        _AT_COMMIT.pop(conn, None)
        try:
            conn.connection.dbapi_connection.rollback()
        except Exception:  # noqa: BLE001 — a connection that cannot roll back is discarded
            try:
                conn.invalidate()
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        _OPEN_TX_STACK.set(tuple(f for f in _OPEN_TX_STACK.get() if f.connection is not conn))
    _AT_COMMIT.pop(conn, None)


def _on_rollback(conn) -> None:  # noqa: ANN001
    _AT_COMMIT.pop(conn, None)
    _OPEN_TX_STACK.set(tuple(f for f in _OPEN_TX_STACK.get() if f.connection is not conn))


def _on_before_cursor_execute(conn, _cursor, statement, _parameters, _context, _executemany) -> None:  # noqa: ANN001
    stack = _OPEN_TX_STACK.get()
    if not stack:
        return
    statement = str(statement or "")
    if _is_mutating_sql(statement) and not _APPEND_ONLY_AUDIT_SQL.match(
            _SQL_COMMENT_OR_LITERAL.sub(" ", statement)):
        for frame in stack:
            if frame.connection is conn:
                frame.written = True


def _install_transaction_hooks() -> None:
    """On the Engine CLASS, so every engine — the API's, the worker's, one a test builds — has them."""
    from sqlalchemy import event

    for name, fn in (("begin", _on_begin), ("rollback_savepoint", _on_rollback_savepoint),
                     ("commit", _on_commit), ("rollback", _on_rollback),
                     ("before_cursor_execute", _on_before_cursor_execute)):
        if not event.contains(Engine, name, fn):
            event.listen(Engine, name, fn)


_install_transaction_hooks()


def _install_app_role_guard() -> None:
    """Lazy DDL a service still sends is a no-op for the app role once the migration applied it
    (db_roles.install_guard; BOSSAPP-1535)."""
    from .db_roles import install_guard

    install_guard()


_install_app_role_guard()
