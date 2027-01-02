"""The database's slowest statements, read-only, from pg_stat_statements (GET /v1/system/queries).

A console page took 60 s on an install and every gate passed: nothing measured speed, and when the
operator asked why, finding the query meant guessing. Postgres already counts every statement's
calls and time when `pg_stat_statements` is preloaded (compose `db`: shared_preload_libraries,
db/schema.sql creates the extension). This reads those counts for THIS database, top N by total
time (or mean, or calls), so the next slow query is named instead of guessed.

Nothing here writes, resets or changes a setting. What it returns is safe to show an Owner:

* statements are the server's NORMALISED text (constants already replaced by $1, $2 …);
* every quoted literal that is left anyway (a utility statement, a literal in a DDL) is replaced
  by '?', and the rest goes through the shared redaction (identity/redaction.redact_text), so a
  password, verifier or token never leaves in a statement;
* role-management statements (CREATE/ALTER ROLE|USER) are never listed at all.

When the extension is not preloaded (an install on an older compose file that has not been
recreated, a stock test database), the answer says so in a sentence and lists nothing: it never
fails the request.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

ORDERS = {"total": "total_exec_time", "mean": "mean_exec_time", "calls": "calls"}
MAX_LIMIT = 100
#: One statement's text as shown: long enough to recognise, short enough for a table.
QUERY_CHARS = 600

_LITERAL = re.compile(r"'(?:[^']|'')*'")
_DOLLAR_QUOTED = re.compile(r"\$([A-Za-z_]*)\$.*?\$\1\$", re.S)
_ROLE_DDL = re.compile(r"^\s*(?:CREATE|ALTER|DROP)\s+(?:ROLE|USER|GROUP)\b", re.I)


def scrub(query: str) -> Optional[str]:
    """The statement as it may be shown, or None when it must not be listed at all."""
    if not query or _ROLE_DDL.match(query):
        return None
    from ..identity.redaction import redact_text

    out = _DOLLAR_QUOTED.sub("$$?$$", query)
    out = _LITERAL.sub("'?'", out)
    out = redact_text(" ".join(out.split()))
    return out[:QUERY_CHARS] + ("…" if len(out) > QUERY_CHARS else "")


def availability(connection: Connection) -> tuple[bool, str]:
    """(True, "") when pg_stat_statements can be read here; otherwise (False, why, in words)."""
    preload = str(connection.execute(text("SELECT current_setting('shared_preload_libraries', true)"))
                  .scalar() or "")
    if "pg_stat_statements" not in [p.strip() for p in preload.split(",")]:
        return False, ("pg_stat_statements is not loaded by this database server "
                       "(shared_preload_libraries). Recreate the db service from the current compose "
                       "file (the upgrade does this) to turn statement statistics on.")
    if connection.execute(text("SELECT to_regclass('pg_stat_statements')")).scalar() is None:
        return False, ("the pg_stat_statements extension is not created in this database yet; the "
                       "schema step at the next API start creates it.")
    return True, ""


def top_queries(connection: Connection, *, limit: int = 20, order: str = "total") -> dict[str, Any]:
    """The top `limit` statements of the current database by `order` (total | mean | calls)."""
    column = ORDERS.get(order)
    if column is None:
        raise ValueError(f"order must be one of {', '.join(ORDERS)}")
    limit = max(1, min(int(limit), MAX_LIMIT))
    ok, why = availability(connection)
    if not ok:
        return {"available": False, "reason": why, "order": order, "queries": []}
    since = None
    try:
        since = connection.execute(text("SELECT stats_reset FROM pg_stat_statements_info")).scalar()
    except Exception:  # noqa: BLE001 — the info view is PG14+; the list does not need it
        since = None
    total = float(connection.execute(text(
        "SELECT COALESCE(sum(total_exec_time), 0) FROM pg_stat_statements "
        "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())")).scalar() or 0)
    rows = connection.execute(text(
        "SELECT queryid, query, calls, total_exec_time, mean_exec_time, max_exec_time, rows, "
        "shared_blks_hit, shared_blks_read, temp_blks_written "
        "FROM pg_stat_statements "
        "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        f"ORDER BY {column} DESC NULLS LAST LIMIT :n"), {"n": limit * 2}).mappings().all()
    queries: list[dict[str, Any]] = []
    for r in rows:
        shown = scrub(str(r["query"] or ""))
        if shown is None:
            continue
        hit, read = int(r["shared_blks_hit"] or 0), int(r["shared_blks_read"] or 0)
        queries.append({
            "queryid": str(r["queryid"]),
            "query": shown,
            "calls": int(r["calls"] or 0),
            "total_ms": round(float(r["total_exec_time"] or 0), 1),
            "mean_ms": round(float(r["mean_exec_time"] or 0), 2),
            "max_ms": round(float(r["max_exec_time"] or 0), 1),
            "rows": int(r["rows"] or 0),
            "share_pct": round(100.0 * float(r["total_exec_time"] or 0) / total, 1) if total else 0.0,
            "cache_hit_pct": round(100.0 * hit / (hit + read), 1) if hit + read else None,
            "temp_blocks_written": int(r["temp_blks_written"] or 0),
        })
        if len(queries) >= limit:
            break
    return {"available": True, "reason": "", "order": order,
            "since": since.isoformat() if hasattr(since, "isoformat") else since,
            "total_ms": round(total, 1), "queries": queries}
