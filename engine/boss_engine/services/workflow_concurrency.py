"""Concurrency limits per workflow and per key (BOSSAPP-1521, ONE_RUN_ENGINE §3.11).

Business concurrency limits declared on a workflow definition or individual step:

    concurrency:
      limit: 2
      key: "customer:{{input.customer_id}}"

When active executions for `(project_id, scope_key, resolved_key)` reach `limit`, excess runs
or steps queue in FIFO order with `waiting_reason = "concurrency_limit"` and structured
`waiting_detail` — they NEVER fail. When a holder finishes, fails, or is cancelled, its slot is
released and the oldest queued waiter(s) are promoted atomically in the same transaction.
Executions on a different key are never blocked.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

log = logging.getLogger("boss.workflow.concurrency")

WAITING_REASON_CONCURRENCY = "concurrency_limit"
MAX_CONCURRENCY_LIMIT = 10_000
MAX_KEY_LENGTH = 256

_DOUBLE_BRACE_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")
_SINGLE_BRACE_RE = re.compile(r"\{\s*([a-zA-Z0-9_.-]+)\s*\}")


@dataclass(frozen=True)
class ConcurrencyConfig:
    """Validated concurrency limit declaration on a workflow or step."""

    limit: int
    key: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"limit": self.limit}
        if self.key:
            out["key"] = self.key
        return out


def parse_concurrency_config(
    raw: Any, *, field_label: str = "concurrency"
) -> tuple[Optional[ConcurrencyConfig], list[str]]:
    """Parse and validate `{limit: int >= 1, key?: str}`.

    Returns `(config, problems)`. When `raw is None`, returns `(None, [])`.
    """
    if raw is None:
        return None, []
    if not isinstance(raw, Mapping):
        return None, [
            f"{field_label} must be an object with 'limit' (integer >= 1) and optional 'key'."
        ]
    problems: list[str] = []
    raw_limit = raw.get("limit")
    limit: Optional[int] = None
    if isinstance(raw_limit, bool) or raw_limit is None:
        problems.append(f"{field_label}.limit must be an integer between 1 and {MAX_CONCURRENCY_LIMIT}.")
    else:
        try:
            as_float = float(raw_limit)
            as_int = int(as_float)
            if as_float != as_int:
                raise ValueError("fractional")
            if as_int < 1 or as_int > MAX_CONCURRENCY_LIMIT:
                problems.append(
                    f"{field_label}.limit must be an integer between 1 and {MAX_CONCURRENCY_LIMIT}."
                )
            else:
                limit = as_int
        except (TypeError, ValueError, OverflowError):
            problems.append(
                f"{field_label}.limit must be an integer between 1 and {MAX_CONCURRENCY_LIMIT}."
            )

    raw_key = raw.get("key")
    key: Optional[str] = None
    if raw_key is not None:
        if not isinstance(raw_key, str):
            problems.append(f"{field_label}.key must be a string template.")
        else:
            cleaned = raw_key.strip()
            if len(cleaned) > MAX_KEY_LENGTH:
                problems.append(
                    f"{field_label}.key must be {MAX_KEY_LENGTH} characters or fewer."
                )
            elif cleaned:
                key = cleaned

    if problems or limit is None:
        return None, problems
    return ConcurrencyConfig(limit=limit, key=key), []


def workflow_concurrency_config(spec: Optional[Mapping[str, Any]]) -> Optional[ConcurrencyConfig]:
    """Return the workflow-level ConcurrencyConfig if declared on `spec`."""
    if not isinstance(spec, Mapping):
        return None
    raw = spec.get("concurrency")
    if not isinstance(raw, Mapping):
        return None
    cfg, problems = parse_concurrency_config(raw)
    return cfg if not problems else None


def step_concurrency_config(step: Optional[Mapping[str, Any]]) -> Optional[ConcurrencyConfig]:
    """Return the step-level ConcurrencyConfig if declared as a mapping on `step`.

    Note: `for_each` steps may carry an integer `concurrency` for intra-run fan-out; only a
    mapping `{limit, key?}` represents a cross-run/cross-step business concurrency limit.
    """
    if not isinstance(step, Mapping):
        return None
    raw = step.get("concurrency")
    if not isinstance(raw, Mapping):
        return None
    cfg, problems = parse_concurrency_config(raw)
    return cfg if not problems else None


def workflow_scope_key(workflow_key: str) -> str:
    return f"workflow:{workflow_key}"


def step_scope_key(workflow_key: str, step_id: str) -> str:
    return f"step:{workflow_key}:{step_id}"


def _walk_path(data: Optional[Mapping[str, Any]], parts: list[str]) -> Any:
    current: Any = data
    for part in parts:
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


def _resolve_expr(
    expr: str,
    *,
    input_data: Optional[Mapping[str, Any]],
    context: Optional[Mapping[str, Any]],
    step_context: Optional[Mapping[str, Any]],
) -> str:
    parts = [p for p in expr.strip().split(".") if p]
    if not parts:
        return ""
    head, rest = parts[0], parts[1:]
    val: Any = None
    if head == "input" and rest:
        val = _walk_path(input_data, rest)
    elif head == "context" and rest:
        val = _walk_path(context, rest)
    elif head == "step" and rest:
        val = _walk_path(step_context, rest)
    elif head == "item" and rest:
        val = _walk_path(step_context, parts)
        if val is None:
            val = _walk_path(step_context, rest)
    else:
        for source in (input_data, context, step_context):
            val = _walk_path(source, parts)
            if val is not None:
                break
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val, sort_keys=True, default=str)
    return str(val).strip()


def resolve_concurrency_key(
    template: Optional[str],
    *,
    default_key: str,
    input_data: Optional[Mapping[str, Any]] = None,
    context: Optional[Mapping[str, Any]] = None,
    step_context: Optional[Mapping[str, Any]] = None,
) -> str:
    """Interpolate a concurrency key expression like `{{input.customer_id}}` or `customer:{{input.id}}`.

    Falls back to `default_key` when `template` is omitted or resolves to an empty string.
    """
    fallback = (default_key or "default").strip()[:MAX_KEY_LENGTH]
    if not template or not str(template).strip():
        return fallback
    raw = str(template).strip()

    def _sub(match: re.Match[str]) -> str:
        return _resolve_expr(
            match.group(1),
            input_data=input_data,
            context=context,
            step_context=step_context,
        )

    rendered = _DOUBLE_BRACE_RE.sub(_sub, raw)
    rendered = _SINGLE_BRACE_RE.sub(_sub, rendered)
    cleaned = rendered.strip()
    if not cleaned:
        return fallback
    return cleaned[:MAX_KEY_LENGTH]


def _is_postgres(connection: Connection) -> bool:
    dialect = getattr(getattr(connection, "dialect", None), "name", "")
    return str(dialect).startswith("postgres")


def _now_expr(connection: Connection) -> str:
    return "clock_timestamp()" if _is_postgres(connection) else "CURRENT_TIMESTAMP"


def _json_cast(connection: Connection, param: str) -> str:
    return f"CAST(:{param} AS JSONB)" if _is_postgres(connection) else f":{param}"


def _as_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return default
    return default


_LEASE_SEQ_LOCK = threading.Lock()
_LEASE_SEQ = 0


def _make_lease_id() -> str:
    """Monotonically sortable lease id so `ORDER BY queued_at ASC, id ASC` is strict FIFO
    even when multiple runs enqueue inside the same timestamp tick or transaction."""
    global _LEASE_SEQ
    with _LEASE_SEQ_LOCK:
        _LEASE_SEQ = (_LEASE_SEQ + 1) & 0xFFFFFF
        seq = _LEASE_SEQ
    return f"wcl_{time.time_ns():016x}_{seq:06x}_{uuid.uuid4().hex[:6]}"


def _tables_ready(connection: Connection) -> bool:
    """True when the concurrency tables exist on this DB (guards legacy partial SQLite fixtures)."""
    try:
        if _is_postgres(connection):
            return bool(
                connection.execute(
                    text("SELECT to_regclass('workflow_concurrency_leases') IS NOT NULL")
                ).scalar()
            )
        row = connection.execute(
            text(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='workflow_concurrency_leases'"
            )
        ).first()
        return row is not None
    except Exception:  # noqa: BLE001
        return False


def _lock_bucket(
    connection: Connection, project_id: str, scope_key: str, resolved_key: str
) -> None:
    """Serialize admission and release for one `(project_id, scope_key, resolved_key)` bucket."""
    connection.execute(
        text(
            "INSERT INTO workflow_concurrency_buckets (project_id, scope_key, resolved_key) "
            "VALUES (:p, :s, :k) "
            "ON CONFLICT (project_id, scope_key, resolved_key) DO NOTHING"
        ),
        {"p": project_id, "s": scope_key, "k": resolved_key},
    )
    if _is_postgres(connection):
        connection.execute(
            text(
                "SELECT 1 FROM workflow_concurrency_buckets "
                "WHERE project_id = :p AND scope_key = :s AND resolved_key = :k FOR UPDATE"
            ),
            {"p": project_id, "s": scope_key, "k": resolved_key},
        )


def _bucket_counts(
    connection: Connection, project_id: str, scope_key: str, resolved_key: str
) -> tuple[int, int]:
    rows = connection.execute(
        text(
            "SELECT status, count(*) AS cnt FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND scope_key = :s AND resolved_key = :k "
            "  AND status IN ('active', 'queued') "
            "GROUP BY status"
        ),
        {"p": project_id, "s": scope_key, "k": resolved_key},
    ).mappings().all()
    counts = {str(r["status"]): int(r["cnt"]) for r in rows}
    return counts.get("active", 0), counts.get("queued", 0)


def _waiting_detail(
    *,
    scope_kind: str,
    scope_key: str,
    resolved_key: str,
    limit: int,
    active: int,
    queued: int,
    queue_position: int,
    step_id: Optional[str] = None,
) -> dict[str, Any]:
    if scope_kind == "step" and step_id:
        message = (
            f"{active} of {limit} executions of step '{step_id}' for {resolved_key} "
            f"are running (queued #{queue_position})"
        )
    else:
        message = (
            f"{active} of {limit} runs for {resolved_key} "
            f"are running (queued #{queue_position})"
        )
    detail: dict[str, Any] = {
        "reason": WAITING_REASON_CONCURRENCY,
        "scope_kind": scope_kind,
        "scope_key": scope_key,
        "concurrency_key": resolved_key,
        "limit": limit,
        "active": active,
        "queued": queued,
        "queue_position": queue_position,
        "message": message,
    }
    if step_id:
        detail["step_id"] = step_id
    return detail


def _safe_emit_event(
    connection: Connection,
    project_id: str,
    event_type: str,
    actor: str,
    entity_type: str,
    entity_id: str,
    data: dict[str, Any],
) -> None:
    try:
        from .core import emit_event

        if _is_postgres(connection):
            with connection.begin_nested():
                emit_event(connection, project_id, event_type, actor, entity_type, entity_id, data)
        else:
            emit_event(connection, project_id, event_type, actor, entity_type, entity_id, data)
    except Exception:  # noqa: BLE001 — event table may be omitted in minimal SQLite unit fixtures
        log.debug("could not emit concurrency event %s", event_type, exc_info=True)


def acquire_workflow_slot(
    connection: Connection,
    *,
    project_id: str,
    run_id: str,
    scope_key: str,
    resolved_key: str,
    limit: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Acquire a workflow-level concurrency slot, or enqueue the run in FIFO order.

    Never raises for capacity exhaustion: over the limit, returns `admitted=False` with
    `waiting_reason="concurrency_limit"` and structured `waiting_detail`.
    """
    if not _tables_ready(connection):
        return {
            "admitted": True,
            "status": "active",
            "lease_id": None,
            "scope_kind": "workflow",
            "scope_key": scope_key,
            "concurrency_key": resolved_key,
            "limit": limit,
            "active": 1,
            "queued": 0,
            "queue_position": 0,
            "waiting_reason": None,
            "waiting_detail": {},
            "message": None,
        }

    _lock_bucket(connection, project_id, scope_key, resolved_key)
    existing = connection.execute(
        text(
            "SELECT id, status, scope_key, resolved_key, limit_value "
            "FROM workflow_concurrency_leases "
            "WHERE holder_run_id = :r AND scope_kind = 'workflow' "
            "  AND status IN ('active', 'queued') "
            "ORDER BY created_at ASC LIMIT 1"
        ),
        {"r": run_id},
    ).mappings().first()
    active, queued = _bucket_counts(connection, project_id, scope_key, resolved_key)
    if existing:
        if existing["status"] == "active":
            return {
                "admitted": True,
                "status": "active",
                "lease_id": existing["id"],
                "scope_kind": "workflow",
                "scope_key": existing["scope_key"],
                "concurrency_key": existing["resolved_key"],
                "limit": int(existing["limit_value"]),
                "active": active,
                "queued": queued,
                "queue_position": 0,
                "waiting_reason": None,
                "waiting_detail": {},
                "message": None,
            }
        pos = _queue_position(connection, project_id, scope_key, resolved_key, str(existing["id"]))
        detail = _waiting_detail(
            scope_kind="workflow",
            scope_key=scope_key,
            resolved_key=resolved_key,
            limit=limit,
            active=active,
            queued=queued,
            queue_position=pos,
        )
        return {
            "admitted": False,
            "status": "queued",
            "lease_id": existing["id"],
            "scope_kind": "workflow",
            "scope_key": scope_key,
            "concurrency_key": resolved_key,
            "limit": limit,
            "active": active,
            "queued": queued,
            "queue_position": pos,
            "waiting_reason": WAITING_REASON_CONCURRENCY,
            "waiting_detail": detail,
            "message": detail["message"],
        }

    now_sql = _now_expr(connection)
    lease_id = _make_lease_id()
    if active < limit and queued == 0:
        connection.execute(
            text(
                f"INSERT INTO workflow_concurrency_leases ("
                f"  id, project_id, scope_kind, scope_key, resolved_key, "
                f"  holder_run_id, holder_step_run_id, limit_value, status, "
                f"  queued_at, admitted_at, created_at, updated_at"
                f") VALUES ("
                f"  :id, :p, 'workflow', :s, :k, :r, NULL, :lim, 'active', "
                f"  {now_sql}, {now_sql}, {now_sql}, {now_sql}"
                f")"
            ),
            {"id": lease_id, "p": project_id, "s": scope_key, "k": resolved_key,
             "r": run_id, "lim": limit},
        )
        _safe_emit_event(
            connection,
            project_id,
            "workflow.concurrency_admitted",
            actor,
            "workflow_run",
            run_id,
            {"scope_kind": "workflow", "scope_key": scope_key,
             "concurrency_key": resolved_key, "limit": limit, "active": active + 1},
        )
        return {
            "admitted": True,
            "status": "active",
            "lease_id": lease_id,
            "scope_kind": "workflow",
            "scope_key": scope_key,
            "concurrency_key": resolved_key,
            "limit": limit,
            "active": active + 1,
            "queued": 0,
            "queue_position": 0,
            "waiting_reason": None,
            "waiting_detail": {},
            "message": None,
        }

    connection.execute(
        text(
            f"INSERT INTO workflow_concurrency_leases ("
            f"  id, project_id, scope_kind, scope_key, resolved_key, "
            f"  holder_run_id, holder_step_run_id, limit_value, status, "
            f"  queued_at, admitted_at, created_at, updated_at"
            f") VALUES ("
            f"  :id, :p, 'workflow', :s, :k, :r, NULL, :lim, 'queued', "
            f"  {now_sql}, NULL, {now_sql}, {now_sql}"
            f")"
        ),
        {"id": lease_id, "p": project_id, "s": scope_key, "k": resolved_key,
         "r": run_id, "lim": limit},
    )
    position = queued + 1
    detail = _waiting_detail(
        scope_kind="workflow",
        scope_key=scope_key,
        resolved_key=resolved_key,
        limit=limit,
        active=active,
        queued=position,
        queue_position=position,
    )
    _safe_emit_event(
        connection,
        project_id,
        "workflow.concurrency_queued",
        actor,
        "workflow_run",
        run_id,
        detail,
    )
    return {
        "admitted": False,
        "status": "queued",
        "lease_id": lease_id,
        "scope_kind": "workflow",
        "scope_key": scope_key,
        "concurrency_key": resolved_key,
        "limit": limit,
        "active": active,
        "queued": position,
        "queue_position": position,
        "waiting_reason": WAITING_REASON_CONCURRENCY,
        "waiting_detail": detail,
        "message": detail["message"],
    }


def _queue_position(
    connection: Connection, project_id: str, scope_key: str, resolved_key: str, lease_id: str
) -> int:
    rows = connection.execute(
        text(
            "SELECT id FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND scope_key = :s AND resolved_key = :k "
            "  AND status = 'queued' "
            "ORDER BY queued_at ASC, id ASC"
        ),
        {"p": project_id, "s": scope_key, "k": resolved_key},
    ).scalars().all()
    for idx, lid in enumerate(rows, start=1):
        if str(lid) == lease_id:
            return idx
    return max(1, len(rows))


def _refresh_queued_workflow_positions(
    connection: Connection, project_id: str, scope_key: str, resolved_key: str, limit: int
) -> None:
    """Keep `waiting_detail.queue_position` accurate on remaining queued runs in this bucket."""
    active, queued = _bucket_counts(connection, project_id, scope_key, resolved_key)
    if queued == 0:
        return
    rows = connection.execute(
        text(
            "SELECT id, holder_run_id FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND scope_key = :s AND resolved_key = :k "
            "  AND scope_kind = 'workflow' AND status = 'queued' "
            "ORDER BY queued_at ASC, id ASC"
        ),
        {"p": project_id, "s": scope_key, "k": resolved_key},
    ).mappings().all()
    now_sql = _now_expr(connection)
    jcast = _json_cast(connection, "detail")
    for pos, row in enumerate(rows, start=1):
        detail = _waiting_detail(
            scope_kind="workflow",
            scope_key=scope_key,
            resolved_key=resolved_key,
            limit=limit,
            active=active,
            queued=len(rows),
            queue_position=pos,
        )
        connection.execute(
            text(
                f"UPDATE workflow_runs "
                f"SET waiting_reason = :wr, waiting_detail = {jcast}, "
                f"    blocked_reason = :msg, updated_at = {now_sql} "
                f"WHERE id = :r AND status = 'queued'"
            ),
            {
                "wr": WAITING_REASON_CONCURRENCY,
                "detail": json.dumps(detail),
                "msg": detail["message"],
                "r": row["holder_run_id"],
            },
        )


def release_workflow_slot(
    connection: Connection,
    *,
    project_id: str,
    run_id: str,
    activate_run_fn: Optional[Callable[[Connection, str], None]] = None,
) -> list[str]:
    """Release workflow (and any step) concurrency leases held by `run_id` and admit queued waiters.

    Returns the list of newly admitted queued `run_id`s.
    """
    if not _tables_ready(connection):
        return []

    # Release any step-level leases belonging to this run too.
    release_step_slots_for_run(connection, project_id=project_id, run_id=run_id)

    leases = connection.execute(
        text(
            "SELECT id, scope_key, resolved_key, limit_value, status "
            "FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND holder_run_id = :r "
            "  AND scope_kind = 'workflow' AND status IN ('active', 'queued')"
        ),
        {"p": project_id, "r": run_id},
    ).mappings().all()
    if not leases:
        return []

    now_sql = _now_expr(connection)
    admitted: list[str] = []
    buckets: dict[tuple[str, str], int] = {}
    for lease in leases:
        scope_key = str(lease["scope_key"])
        resolved_key = str(lease["resolved_key"])
        limit = int(lease["limit_value"])
        _lock_bucket(connection, project_id, scope_key, resolved_key)
        connection.execute(
            text(
                f"UPDATE workflow_concurrency_leases "
                f"SET status = 'released', released_at = {now_sql}, updated_at = {now_sql} "
                f"WHERE id = :id AND status IN ('active', 'queued')"
            ),
            {"id": lease["id"]},
        )
        buckets[(scope_key, resolved_key)] = limit

    for (scope_key, resolved_key), limit in buckets.items():
        admitted.extend(
            _promote_queued_workflows(
                connection,
                project_id=project_id,
                scope_key=scope_key,
                resolved_key=resolved_key,
                limit=limit,
                activate_run_fn=activate_run_fn,
            )
        )
        _refresh_queued_workflow_positions(connection, project_id, scope_key, resolved_key, limit)
    return admitted


def _promote_queued_workflows(
    connection: Connection,
    *,
    project_id: str,
    scope_key: str,
    resolved_key: str,
    limit: int,
    activate_run_fn: Optional[Callable[[Connection, str], None]] = None,
) -> list[str]:
    now_sql = _now_expr(connection)
    empty_json = "'{}'::jsonb" if _is_postgres(connection) else "'{}'"
    admitted: list[str] = []
    active, _ = _bucket_counts(connection, project_id, scope_key, resolved_key)
    if active >= limit:
        return admitted

    waiters = connection.execute(
        text(
            "SELECT id, holder_run_id, limit_value FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND scope_key = :s AND resolved_key = :k "
            "  AND scope_kind = 'workflow' AND status = 'queued' "
            "ORDER BY queued_at ASC, id ASC"
        ),
        {"p": project_id, "s": scope_key, "k": resolved_key},
    ).mappings().all()

    for waiter in waiters:
        eff_limit = min(limit, int(waiter["limit_value"]))
        if active >= eff_limit:
            break
        next_run_id = str(waiter["holder_run_id"])
        run_row = connection.execute(
            text("SELECT id, status, actor FROM workflow_runs WHERE id = :r"),
            {"r": next_run_id},
        ).mappings().first()
        if run_row is None or str(run_row["status"]) != "queued":
            # Stale queued lease (e.g., run was cancelled or deleted): release and continue FIFO.
            connection.execute(
                text(
                    f"UPDATE workflow_concurrency_leases "
                    f"SET status = 'released', released_at = {now_sql}, updated_at = {now_sql} "
                    f"WHERE id = :id"
                ),
                {"id": waiter["id"]},
            )
            continue

        connection.execute(
            text(
                f"UPDATE workflow_concurrency_leases "
                f"SET status = 'active', admitted_at = {now_sql}, updated_at = {now_sql} "
                f"WHERE id = :id"
            ),
            {"id": waiter["id"]},
        )
        if _is_postgres(connection):
            connection.execute(
                text(
                    "UPDATE workflow_runs "
                    "SET status = 'running', blocked_reason = NULL, waiting_reason = NULL, "
                    "    waiting_detail = '{}'::jsonb, advance_requested_at = clock_timestamp(), "
                    "    updated_at = clock_timestamp() "
                    "WHERE id = :r AND status = 'queued'"
                ),
                {"r": next_run_id},
            )
        else:
            connection.execute(
                text(
                    "UPDATE workflow_runs "
                    "SET status = 'running', blocked_reason = NULL, waiting_reason = NULL, "
                    "    waiting_detail = '{}', advance_requested_at = CURRENT_TIMESTAMP, "
                    "    updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = :r AND status = 'queued'"
                ),
                {"r": next_run_id},
            )
        active += 1
        admitted.append(next_run_id)
        if activate_run_fn is not None:
            activate_run_fn(connection, next_run_id)
        else:
            try:
                from . import workflows

                workflows._activate_queued_run(connection, next_run_id)
            except Exception:  # noqa: BLE001 — minimal test harnesses may not have full workflow specs
                log.debug("activate_queued_run skipped for %s", next_run_id, exc_info=True)
        _safe_emit_event(
            connection,
            project_id,
            "workflow.concurrency_admitted",
            str(run_row.get("actor") or "system"),
            "workflow_run",
            next_run_id,
            {
                "scope_kind": "workflow",
                "scope_key": scope_key,
                "concurrency_key": resolved_key,
                "limit": eff_limit,
                "active": active,
                "from_queue": True,
            },
        )
    return admitted


def acquire_step_slot(
    connection: Connection,
    *,
    project_id: str,
    run_id: str,
    step_run_id: str,
    step_id: str,
    scope_key: str,
    resolved_key: str,
    limit: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Acquire a step-level concurrency slot or enqueue the step in FIFO order.

    If `step_run_id` already holds an `'active'` lease (e.g., it was promoted from `'queued'`
    and transitioned back to `'ready'`), returns `admitted=True` idempotently.
    """
    if not _tables_ready(connection):
        return {
            "admitted": True,
            "status": "active",
            "lease_id": None,
            "scope_kind": "step",
            "scope_key": scope_key,
            "concurrency_key": resolved_key,
            "limit": limit,
            "active": 1,
            "queued": 0,
            "queue_position": 0,
            "waiting_reason": None,
            "waiting_detail": {},
            "message": None,
        }

    _lock_bucket(connection, project_id, scope_key, resolved_key)
    existing = connection.execute(
        text(
            "SELECT id, status, scope_key, resolved_key, limit_value "
            "FROM workflow_concurrency_leases "
            "WHERE holder_step_run_id = :sr AND scope_kind = 'step' "
            "  AND status IN ('active', 'queued') "
            "ORDER BY created_at ASC LIMIT 1"
        ),
        {"sr": step_run_id},
    ).mappings().first()
    active, queued = _bucket_counts(connection, project_id, scope_key, resolved_key)
    if existing:
        if existing["status"] == "active":
            return {
                "admitted": True,
                "status": "active",
                "lease_id": existing["id"],
                "scope_kind": "step",
                "scope_key": existing["scope_key"],
                "concurrency_key": existing["resolved_key"],
                "limit": int(existing["limit_value"]),
                "active": active,
                "queued": queued,
                "queue_position": 0,
                "waiting_reason": None,
                "waiting_detail": {},
                "message": None,
            }
        pos = _queue_position(connection, project_id, scope_key, resolved_key, str(existing["id"]))
        detail = _waiting_detail(
            scope_kind="step",
            scope_key=scope_key,
            resolved_key=resolved_key,
            limit=limit,
            active=active,
            queued=queued,
            queue_position=pos,
            step_id=step_id,
        )
        return {
            "admitted": False,
            "status": "queued",
            "lease_id": existing["id"],
            "scope_kind": "step",
            "scope_key": scope_key,
            "concurrency_key": resolved_key,
            "limit": limit,
            "active": active,
            "queued": queued,
            "queue_position": pos,
            "waiting_reason": WAITING_REASON_CONCURRENCY,
            "waiting_detail": detail,
            "message": detail["message"],
        }

    now_sql = _now_expr(connection)
    lease_id = _make_lease_id()
    if active < limit and queued == 0:
        connection.execute(
            text(
                f"INSERT INTO workflow_concurrency_leases ("
                f"  id, project_id, scope_kind, scope_key, resolved_key, "
                f"  holder_run_id, holder_step_run_id, limit_value, status, "
                f"  queued_at, admitted_at, created_at, updated_at"
                f") VALUES ("
                f"  :id, :p, 'step', :s, :k, :r, :sr, :lim, 'active', "
                f"  {now_sql}, {now_sql}, {now_sql}, {now_sql}"
                f")"
            ),
            {"id": lease_id, "p": project_id, "s": scope_key, "k": resolved_key,
             "r": run_id, "sr": step_run_id, "lim": limit},
        )
        return {
            "admitted": True,
            "status": "active",
            "lease_id": lease_id,
            "scope_kind": "step",
            "scope_key": scope_key,
            "concurrency_key": resolved_key,
            "limit": limit,
            "active": active + 1,
            "queued": 0,
            "queue_position": 0,
            "waiting_reason": None,
            "waiting_detail": {},
            "message": None,
        }

    connection.execute(
        text(
            f"INSERT INTO workflow_concurrency_leases ("
            f"  id, project_id, scope_kind, scope_key, resolved_key, "
            f"  holder_run_id, holder_step_run_id, limit_value, status, "
            f"  queued_at, admitted_at, created_at, updated_at"
            f") VALUES ("
            f"  :id, :p, 'step', :s, :k, :r, :sr, :lim, 'queued', "
            f"  {now_sql}, NULL, {now_sql}, {now_sql}"
            f")"
        ),
        {"id": lease_id, "p": project_id, "s": scope_key, "k": resolved_key,
         "r": run_id, "sr": step_run_id, "lim": limit},
    )
    position = queued + 1
    detail = _waiting_detail(
        scope_kind="step",
        scope_key=scope_key,
        resolved_key=resolved_key,
        limit=limit,
        active=active,
        queued=position,
        queue_position=position,
        step_id=step_id,
    )
    _safe_emit_event(
        connection,
        project_id,
        "workflow.step_concurrency_queued",
        actor,
        "workflow_run",
        run_id,
        {**detail, "step_run_id": step_run_id},
    )
    return {
        "admitted": False,
        "status": "queued",
        "lease_id": lease_id,
        "scope_kind": "step",
        "scope_key": scope_key,
        "concurrency_key": resolved_key,
        "limit": limit,
        "active": active,
        "queued": position,
        "queue_position": position,
        "waiting_reason": WAITING_REASON_CONCURRENCY,
        "waiting_detail": detail,
        "message": detail["message"],
    }


def release_step_slot(
    connection: Connection,
    *,
    project_id: str,
    step_run_id: str,
) -> list[dict[str, str]]:
    """Release step concurrency lease(s) held by `step_run_id` and wake oldest queued step(s)."""
    if not _tables_ready(connection):
        return []

    leases = connection.execute(
        text(
            "SELECT id, scope_key, resolved_key, limit_value "
            "FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND holder_step_run_id = :sr "
            "  AND scope_kind = 'step' AND status IN ('active', 'queued')"
        ),
        {"p": project_id, "sr": step_run_id},
    ).mappings().all()
    if not leases:
        return []

    now_sql = _now_expr(connection)
    buckets: dict[tuple[str, str], int] = {}
    for lease in leases:
        scope_key = str(lease["scope_key"])
        resolved_key = str(lease["resolved_key"])
        limit = int(lease["limit_value"])
        _lock_bucket(connection, project_id, scope_key, resolved_key)
        connection.execute(
            text(
                f"UPDATE workflow_concurrency_leases "
                f"SET status = 'released', released_at = {now_sql}, updated_at = {now_sql} "
                f"WHERE id = :id AND status IN ('active', 'queued')"
            ),
            {"id": lease["id"]},
        )
        buckets[(scope_key, resolved_key)] = limit

    promoted: list[dict[str, str]] = []
    for (scope_key, resolved_key), limit in buckets.items():
        promoted.extend(
            _promote_queued_steps(
                connection,
                project_id=project_id,
                scope_key=scope_key,
                resolved_key=resolved_key,
                limit=limit,
            )
        )
    return promoted


def release_step_slots_for_run(
    connection: Connection,
    *,
    project_id: str,
    run_id: str,
) -> list[dict[str, str]]:
    """Release all step-level concurrency leases held by `run_id` (e.g., on run cancel/stop)."""
    if not _tables_ready(connection):
        return []
    step_ids = connection.execute(
        text(
            "SELECT DISTINCT holder_step_run_id FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND holder_run_id = :r "
            "  AND scope_kind = 'step' AND status IN ('active', 'queued') "
            "  AND holder_step_run_id IS NOT NULL"
        ),
        {"p": project_id, "r": run_id},
    ).scalars().all()
    promoted: list[dict[str, str]] = []
    for sid in step_ids:
        promoted.extend(release_step_slot(connection, project_id=project_id, step_run_id=str(sid)))
    return promoted


def _promote_queued_steps(
    connection: Connection,
    *,
    project_id: str,
    scope_key: str,
    resolved_key: str,
    limit: int,
) -> list[dict[str, str]]:
    now_sql = _now_expr(connection)
    empty_json = "'{}'::jsonb" if _is_postgres(connection) else "'{}'"
    promoted: list[dict[str, str]] = []
    active, _ = _bucket_counts(connection, project_id, scope_key, resolved_key)
    if active >= limit:
        return promoted

    waiters = connection.execute(
        text(
            "SELECT id, holder_run_id, holder_step_run_id, limit_value "
            "FROM workflow_concurrency_leases "
            "WHERE project_id = :p AND scope_key = :s AND resolved_key = :k "
            "  AND scope_kind = 'step' AND status = 'queued' "
            "ORDER BY queued_at ASC, id ASC"
        ),
        {"p": project_id, "s": scope_key, "k": resolved_key},
    ).mappings().all()

    for waiter in waiters:
        eff_limit = min(limit, int(waiter["limit_value"]))
        if active >= eff_limit:
            break
        sr_id = str(waiter["holder_step_run_id"] or "")
        next_run_id = str(waiter["holder_run_id"])
        step_row = connection.execute(
            text(
                "SELECT s.id, s.step_id, s.status AS step_status, r.status AS run_status, r.actor "
                "FROM workflow_step_runs s "
                "JOIN workflow_runs r ON r.id = s.workflow_run_id "
                "WHERE s.id = :sr"
            ),
            {"sr": sr_id},
        ).mappings().first()
        if (
            step_row is None
            or str(step_row["step_status"]) != "waiting"
            or str(step_row["run_status"]) not in ("running", "waiting")
        ):
            connection.execute(
                text(
                    f"UPDATE workflow_concurrency_leases "
                    f"SET status = 'released', released_at = {now_sql}, updated_at = {now_sql} "
                    f"WHERE id = :id"
                ),
                {"id": waiter["id"]},
            )
            continue

        connection.execute(
            text(
                f"UPDATE workflow_concurrency_leases "
                f"SET status = 'active', admitted_at = {now_sql}, updated_at = {now_sql} "
                f"WHERE id = :id"
            ),
            {"id": waiter["id"]},
        )
        connection.execute(
            text(
                f"UPDATE workflow_step_runs "
                f"SET status = 'ready', waiting_reason = NULL, "
                f"    waiting_detail = {empty_json}, run_after = {now_sql}, "
                f"    updated_at = {now_sql} "
                f"WHERE id = :sr AND status = 'waiting'"
            ),
            {"sr": sr_id},
        )
        connection.execute(
            text(
                f"UPDATE workflow_runs "
                f"SET waiting_reason = CASE WHEN waiting_reason = :wr THEN NULL ELSE waiting_reason END, "
                f"    waiting_detail = CASE WHEN waiting_reason = :wr THEN {empty_json} ELSE waiting_detail END, "
                f"    advance_requested_at = {now_sql}, updated_at = {now_sql} "
                f"WHERE id = :r"
            ),
            {"wr": WAITING_REASON_CONCURRENCY, "r": next_run_id},
        )
        active += 1
        promoted.append({"run_id": next_run_id, "step_run_id": sr_id})
        _safe_emit_event(
            connection,
            project_id,
            "workflow.step_concurrency_admitted",
            str(step_row.get("actor") or "system"),
            "workflow_run",
            next_run_id,
            {
                "scope_kind": "step",
                "scope_key": scope_key,
                "step_id": step_row["step_id"],
                "step_run_id": sr_id,
                "concurrency_key": resolved_key,
                "limit": eff_limit,
                "active": active,
                "from_queue": True,
            },
        )
    return promoted


def list_workflow_concurrency_limits(
    connection: Connection, project_id: str
) -> dict[str, Any]:
    """Return every configured workflow and step concurrency limit for `project_id` with live counts."""
    defs = connection.execute(
        text(
            """
            SELECT d.id AS definition_id, d.workflow_key, d.name AS workflow_name,
                   v.id AS version_id, v.version, v.status AS version_status, v.spec
            FROM workflow_definitions d
            JOIN workflow_versions v ON v.workflow_definition_id = d.id
            WHERE d.project_id = :p
            ORDER BY d.workflow_key ASC,
                     CASE WHEN v.status = 'published' THEN 0 ELSE 1 END ASC,
                     v.version DESC
            """
        ),
        {"p": project_id},
    ).mappings().all()

    latest_by_def: dict[str, Mapping[str, Any]] = {}
    for row in defs:
        did = str(row["definition_id"])
        if did not in latest_by_def:
            latest_by_def[did] = row

    live_by_scope: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    if _tables_ready(connection):
        lease_rows = connection.execute(
            text(
                "SELECT scope_kind, scope_key, resolved_key, status, "
                "       MAX(limit_value) AS limit_value, count(*) AS cnt "
                "FROM workflow_concurrency_leases "
                "WHERE project_id = :p AND status IN ('active', 'queued') "
                "GROUP BY scope_kind, scope_key, resolved_key, status "
                "ORDER BY scope_key ASC, resolved_key ASC"
            ),
            {"p": project_id},
        ).mappings().all()
        for lr in lease_rows:
            s_pair = (str(lr["scope_kind"]), str(lr["scope_key"]))
            r_key = str(lr["resolved_key"])
            bucket = live_by_scope.setdefault(s_pair, {}).setdefault(
                r_key, {"key": r_key, "active": 0, "queued": 0, "limit": int(lr["limit_value"])}
            )
            bucket[str(lr["status"])] = int(lr["cnt"])
            bucket["limit"] = int(lr["limit_value"])

    limits: list[dict[str, Any]] = []
    seen_scopes: set[tuple[str, str]] = set()

    for row in latest_by_def.values():
        spec = _as_json(row["spec"], {})
        if not isinstance(spec, Mapping):
            continue
        wf_key = str(row["workflow_key"])
        wf_name = str(row["workflow_name"] or wf_key)
        def_id = str(row["definition_id"])

        wf_cfg = workflow_concurrency_config(spec)
        if wf_cfg is not None:
            s_key = workflow_scope_key(wf_key)
            s_pair = ("workflow", s_key)
            seen_scopes.add(s_pair)
            keys = sorted(live_by_scope.get(s_pair, {}).values(), key=lambda x: x["key"])
            limits.append(
                {
                    "scope_kind": "workflow",
                    "workflow_definition_id": def_id,
                    "workflow_key": wf_key,
                    "workflow_name": wf_name,
                    "step_id": None,
                    "scope_key": s_key,
                    "limit": wf_cfg.limit,
                    "key_expression": wf_cfg.key,
                    "active_count": sum(k["active"] for k in keys),
                    "queued_count": sum(k["queued"] for k in keys),
                    "keys": keys,
                }
            )

        for step in spec.get("steps") or []:
            if not isinstance(step, Mapping):
                continue
            s_cfg = step_concurrency_config(step)
            if s_cfg is None:
                continue
            sid = str(step.get("id") or "")
            if not sid:
                continue
            s_key = step_scope_key(wf_key, sid)
            s_pair = ("step", s_key)
            seen_scopes.add(s_pair)
            keys = sorted(live_by_scope.get(s_pair, {}).values(), key=lambda x: x["key"])
            limits.append(
                {
                    "scope_kind": "step",
                    "workflow_definition_id": def_id,
                    "workflow_key": wf_key,
                    "workflow_name": wf_name,
                    "step_id": sid,
                    "scope_key": s_key,
                    "limit": s_cfg.limit,
                    "key_expression": s_cfg.key,
                    "active_count": sum(k["active"] for k in keys),
                    "queued_count": sum(k["queued"] for k in keys),
                    "keys": keys,
                }
            )

    # Also surface any live buckets from older pinned workflow versions.
    for (scope_kind, scope_key), key_map in sorted(live_by_scope.items()):
        if (scope_kind, scope_key) in seen_scopes:
            continue
        keys = sorted(key_map.values(), key=lambda x: x["key"])
        parts = scope_key.split(":")
        wf_key = parts[1] if len(parts) > 1 else scope_key
        step_id = parts[2] if scope_kind == "step" and len(parts) > 2 else None
        limits.append(
            {
                "scope_kind": scope_kind,
                "workflow_definition_id": None,
                "workflow_key": wf_key,
                "workflow_name": wf_key,
                "step_id": step_id,
                "scope_key": scope_key,
                "limit": max((k["limit"] for k in keys), default=1),
                "key_expression": None,
                "active_count": sum(k["active"] for k in keys),
                "queued_count": sum(k["queued"] for k in keys),
                "keys": keys,
            }
        )

    return {
        "project_id": project_id,
        "limits": limits,
        "total_limits": len(limits),
        "total_active": sum(item["active_count"] for item in limits),
        "total_queued": sum(item["queued_count"] for item in limits),
    }
