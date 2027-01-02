"""WHICH STATEMENTS A HOT PATH RUNS, AND WHETHER EACH ONE CAN USE AN INDEX (perf/hot-query-plans).

A test database is tiny, so a missing index never shows as time there: Postgres scans ten rows
in microseconds and the same statement reads 600 MB on an install. What DOES show is the plan's
shape. `plans_of` runs a callable on a connection, records every statement it sends, and asks
Postgres to plan each one again with sequential scans priced out (`enable_seqscan = off`): a
statement that still plans a Seq Scan on a big table has NO index it could use, whatever the
table's size. `seq_scans` names those tables, so a test can say "none on the hot ones".

Only reads and writes that can be planned are explained (SELECT, UPDATE, DELETE, WITH); the
explain runs in a savepoint that is rolled back, so nothing it plans is executed or kept.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Iterable

from sqlalchemy import event

#: Tables big enough on an install that a sequential scan on a request path is a bug.
HOT_TABLES = ("events", "receipts", "cost_receipts", "artifacts", "llm_calls", "kg_nodes",
              "kg_edges", "metric_points", "budget_reservations", "code_task_runs")

_PLANNABLE = re.compile(r"^\s*(SELECT|UPDATE|DELETE|WITH)\b", re.IGNORECASE)


def statements_of(connection: Any, fn: Callable[[Any], Any]) -> list[tuple[str, Any]]:
    """Every statement `fn(connection)` sends, with its parameters, in order."""
    seen: list[tuple[str, Any]] = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        if not executemany:
            seen.append((statement, parameters))

    event.listen(connection, "before_cursor_execute", record)
    try:
        fn(connection)
    finally:
        event.remove(connection, "before_cursor_execute", record)
    return seen


def _nodes(plan: dict[str, Any]) -> Iterable[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans") or []:
        yield from _nodes(child)


def scans_of(connection: Any, statements: list[tuple[str, Any]],
             tables: Iterable[str] = HOT_TABLES) -> list[dict[str, str]]:
    """Every scan of a hot table, as Postgres plans it with sequential scans priced out:
    {table, node, index, cond, statement}. A partition counts as its parent (events_2026_12 is
    events). `cond` is the index (or bitmap recheck) condition: what the index narrows by."""
    hot = tuple(tables)
    out: list[dict[str, str]] = []
    for statement, parameters in statements:
        if not _PLANNABLE.match(statement):
            continue
        with connection.begin_nested() as sp:
            connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
            rows = connection.exec_driver_sql("EXPLAIN (FORMAT JSON) " + statement,
                                              parameters or {}).scalar()
            sp.rollback()
        plan = rows[0]["Plan"] if isinstance(rows, list) else rows
        nodes = list(_nodes(plan))
        for i, node in enumerate(nodes):
            relation = node.get("Relation Name") or ""
            base = re.sub(r"_(\d{4}_\d{2}|legacy|default)$", "", relation)
            if base not in hot:
                continue
            cond = node.get("Index Cond") or node.get("Recheck Cond") or ""
            index = node.get("Index Name") or ""
            if node.get("Node Type") == "Bitmap Heap Scan":
                # The index is on the Bitmap Index Scan beneath it.
                below = [n for n in _nodes(node) if n.get("Node Type") == "Bitmap Index Scan"]
                index = ",".join(str(n.get("Index Name")) for n in below)
                cond = cond or " ".join(str(n.get("Index Cond") or "") for n in below)
            out.append({"table": base, "node": str(node.get("Node Type")), "index": index,
                        "cond": str(cond), "statement": " ".join(statement.split())[:200]})
    return out


def seq_scans(connection: Any, statements: list[tuple[str, Any]],
              tables: Iterable[str] = HOT_TABLES) -> list[tuple[str, str]]:
    """(table, statement) for every hot table a statement can only read by a sequential scan."""
    return [(s["table"], s["statement"]) for s in scans_of(connection, statements, tables)
            if s["node"] == "Seq Scan"]
