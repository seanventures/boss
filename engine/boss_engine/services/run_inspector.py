"""Unified Run Inspector projection service (BOSSAPP-1517).

Normalizes ANY BOSS run kind (``workflow``, ``build``, ``meeting``, ``deploy``)
into a single canonical inspection timeline::

    {
      "run_id": "...",
      "project_id": "...",
      "run_kind": "workflow" | "build" | "meeting" | "deploy",
      "title": "...",
      "status": "...",
      "started_at": "...",
      "completed_at": "...",
      "duration_ms": 1234,
      "cost_usd_micros": 42000,
      "steps": [
        {
          "step_id": "...",
          "step_name": "...",
          "kind": "...",
          "status": "...",
          "attempt": 2,
          "max_attempts": 3,
          "retries": 1,
          "attempts": [...],
          "waits": [...],
          "provenance": "...",
          "output_preview": "...",
          "cost_usd_micros": 0,
          "started_at": "...",
          "completed_at": "...",
          "duration_ms": 100,
          "error": null
        }
      ],
      "waits": [...],
      "receipts": [...],
      "summary": {...}
    }

Tenant-scoped to ``project_id`` on every query, dialect-aware (PostgreSQL and
SQLite), and resilient when optional auxiliary tables are absent in minimal
test schemas.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
from typing import Any, Mapping, Optional

from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.engine import Connection

RUN_KINDS: tuple[str, ...] = ("workflow", "build", "meeting", "deploy")
MEETING_PHASES: tuple[str, ...] = (
    "research",
    "round1",
    "round2",
    "synthesis",
    "draft",
    "finalize",
)


class RunInspectorError(RuntimeError):
    """Base error for run inspection."""


class RunNotFoundError(RunInspectorError):
    """Raised when ``run_id`` does not exist in ``project_id``."""


class InvalidRunKindError(RunInspectorError):
    """Raised when an unsupported ``run_kind`` filter is supplied."""


def _json_value(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default
    return raw


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    text_val = str(value).strip()
    return text_val or None


def _duration_ms(start: Any, end: Any) -> Optional[int]:
    dt_start = _parse_dt(start)
    dt_end = _parse_dt(end)
    if dt_start is None or dt_end is None:
        return None
    delta = int((dt_end - dt_start).total_seconds() * 1000)
    return max(0, delta)


def _preview(value: Any, limit: int = 180) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        for key in (
            "summary",
            "headline",
            "message",
            "outcome",
            "decision",
            "answer",
            "pull_request_url",
            "status",
        ):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()[:limit]
        if not value:
            return ""
        return json.dumps(dict(value), sort_keys=True, default=str)[:limit]
    if isinstance(value, list):
        if not value:
            return ""
        return json.dumps(value, default=str)[:limit]
    return str(value).strip()[:limit]


def _int_micros(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
        return max(0, parsed)
    except (TypeError, ValueError):
        return 0


def _table_set(connection: Connection) -> set[str]:
    try:
        return set(sa_inspect(connection).get_table_names())
    except Exception:  # noqa: BLE001
        return set()


def _column_set(connection: Connection, table_name: str) -> set[str]:
    try:
        return {c["name"] for c in sa_inspect(connection).get_columns(table_name)}
    except Exception:  # noqa: BLE001
        return set()


def _select_existing(
    connection: Connection,
    table_name: str,
    wanted_cols: list[str],
    where_sql: str,
    params: dict[str, Any],
    *,
    order_sql: str = "",
) -> list[dict[str, Any]]:
    cols = _column_set(connection, table_name)
    present = [c for c in wanted_cols if c in cols]
    if not present:
        return []
    sql = f"SELECT {', '.join(present)} FROM {table_name} WHERE {where_sql}"
    if order_sql:
        sql += f" ORDER BY {order_sql}"
    rows = connection.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows]


def _fetch_decision_wait(
    connection: Connection,
    tables: set[str],
    *,
    project_id: str,
    decision_id: Optional[str],
    step_id: str,
    fallback_reason: str = "Approval required",
) -> Optional[dict[str, Any]]:
    if not decision_id:
        return None
    if "decisions" in tables:
        rows = _select_existing(
            connection,
            "decisions",
            ["id", "status", "title", "prompt", "decided_by", "created_at", "decided_at", "updated_at"],
            "id = :did AND project_id = :pid",
            {"did": decision_id, "pid": project_id},
        )
        if rows:
            row = rows[0]
            raw_status = str(row.get("status") or "pending").lower()
            status = (
                "waiting"
                if raw_status in ("open", "pending", "awaiting", "waiting")
                else raw_status
            )
            return {
                "wait_id": str(row["id"]),
                "wait_kind": "approval",
                "step_id": step_id,
                "status": status,
                "reason": str(row.get("title") or row.get("prompt") or fallback_reason),
                "waiting_on": str(row.get("decided_by") or "person"),
                "started_at": _iso(row.get("created_at")),
                "resolved_at": _iso(row.get("decided_at")) if status != "waiting" else None,
                "expires_at": None,
            }
    return {
        "wait_id": str(decision_id),
        "wait_kind": "approval",
        "step_id": step_id,
        "status": "waiting",
        "reason": fallback_reason,
        "waiting_on": "person",
        "started_at": None,
        "resolved_at": None,
        "expires_at": None,
    }


def _collect_receipts_and_costs(
    connection: Connection,
    tables: set[str],
    *,
    project_id: str,
    run_id: str,
    task_id: Optional[str] = None,
    extra_receipt_ids: Optional[list[str]] = None,
) -> tuple[list[dict[str, Any]], int]:
    """Collect deduplicated effect/resource/cost receipts and observed spend for a run."""
    receipts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    extra_ids = {str(x) for x in (extra_receipt_ids or []) if str(x or "").strip()}
    observed_cost_micros = 0

    def _add_receipt(item: dict[str, Any]) -> None:
        key = (str(item.get("kind") or "effect"), str(item.get("receipt_id") or ""))
        if key in seen or not key[1]:
            return
        seen.add(key)
        receipts.append(item)

    if "receipts" in tables:
        rows = _select_existing(
            connection,
            "receipts",
            ["id", "dedupe_key", "effect_kind", "effect_scope", "status", "provider_ref", "created_at"],
            "project_id = :pid",
            {"pid": project_id},
            order_sql="created_at ASC",
        )
        for r in rows:
            rid = str(r.get("id") or "")
            dedupe = str(r.get("dedupe_key") or "")
            scope = _json_value(r.get("effect_scope"), {})
            scope_str = json.dumps(scope, default=str) if isinstance(scope, (dict, list)) else str(scope)
            matched = (
                rid in extra_ids
                or run_id in dedupe
                or run_id in scope_str
                or (task_id and (task_id in dedupe or task_id in scope_str))
            )
            if matched:
                _add_receipt(
                    {
                        "receipt_id": rid,
                        "kind": "effect",
                        "dedupe_key": dedupe,
                        "effect_kind": str(r.get("effect_kind") or "effect"),
                        "status": str(r.get("status") or "succeeded"),
                        "provider_ref": r.get("provider_ref"),
                        "cost_usd_micros": None,
                        "created_at": _iso(r.get("created_at")),
                    }
                )

    if "resource_receipts" in tables:
        rows = _select_existing(
            connection,
            "resource_receipts",
            ["id", "dedupe_key", "provider", "action", "resource_type", "resource_ref", "status", "provider_ref", "created_at"],
            "project_id = :pid",
            {"pid": project_id},
            order_sql="created_at ASC",
        )
        for r in rows:
            rid = str(r.get("id") or "")
            dedupe = str(r.get("dedupe_key") or "")
            ref = str(r.get("resource_ref") or "")
            if rid in extra_ids or run_id in dedupe or run_id in ref:
                _add_receipt(
                    {
                        "receipt_id": rid,
                        "kind": "resource",
                        "dedupe_key": dedupe,
                        "effect_kind": f"{r.get('provider') or 'provider'}.{r.get('action') or 'action'}",
                        "status": str(r.get("status") or "succeeded"),
                        "provider_ref": r.get("provider_ref"),
                        "cost_usd_micros": None,
                        "created_at": _iso(r.get("created_at")),
                    }
                )

    if "cost_events" in tables:
        rows = _select_existing(
            connection,
            "cost_events",
            ["id", "task_id", "provider", "category", "amount_usd_micros", "source_ref", "receipt_id", "metadata", "created_at"],
            "project_id = :pid",
            {"pid": project_id},
            order_sql="created_at ASC",
        )
        for r in rows:
            meta = _json_value(r.get("metadata"), {})
            meta_str = json.dumps(meta, default=str) if isinstance(meta, (dict, list)) else str(meta)
            src = str(r.get("source_ref") or "")
            matched = (
                run_id in src
                or run_id in meta_str
                or (task_id and str(r.get("task_id") or "") == task_id)
                or (r.get("receipt_id") and str(r.get("receipt_id")) in extra_ids)
            )
            if matched:
                amt = _int_micros(r.get("amount_usd_micros"))
                observed_cost_micros += amt
                _add_receipt(
                    {
                        "receipt_id": str(r.get("id") or ""),
                        "kind": "cost",
                        "dedupe_key": src or str(r.get("id") or ""),
                        "effect_kind": f"{r.get('provider') or 'cost'}.{r.get('category') or 'spend'}",
                        "status": "recorded",
                        "provider_ref": r.get("receipt_id"),
                        "cost_usd_micros": amt,
                        "created_at": _iso(r.get("created_at")),
                    }
                )

    return receipts, observed_cost_micros


def _build_summary(
    steps: list[dict[str, Any]],
    waits: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
) -> dict[str, int]:
    return {
        "total_steps": len(steps),
        "completed_steps": sum(
            1 for s in steps if s.get("status") in ("succeeded", "completed", "skipped")
        ),
        "failed_steps": sum(
            1 for s in steps if s.get("status") in ("failed", "deadlettered")
        ),
        "waiting_steps": sum(1 for s in steps if s.get("status") == "waiting"),
        "total_retries": sum(int(s.get("retries") or 0) for s in steps),
        "active_waits": sum(1 for w in waits if w.get("status") == "waiting"),
        "receipt_count": len(receipts),
    }


def _inspect_workflow(
    connection: Connection,
    tables: set[str],
    *,
    project_id: str,
    run_id: str,
) -> Optional[dict[str, Any]]:
    if "workflow_runs" not in tables:
        return None
    runs = _select_existing(
        connection,
        "workflow_runs",
        [
            "id",
            "project_id",
            "workflow_definition_id",
            "status",
            "actor",
            "input",
            "output",
            "context",
            "blocked_reason",
            "error",
            "created_at",
            "completed_at",
            "updated_at",
        ],
        "id = :id AND project_id = :pid",
        {"id": run_id, "pid": project_id},
    )
    if not runs:
        return None
    run = runs[0]
    ctx = _json_value(run.get("context"), {})
    inp = _json_value(run.get("input"), {})
    title = str(
        (ctx.get("title") if isinstance(ctx, dict) else None)
        or (inp.get("title") if isinstance(inp, dict) else None)
        or run.get("workflow_definition_id")
        or run_id
    )

    step_rows: list[dict[str, Any]] = []
    if "workflow_step_runs" in tables:
        step_rows = _select_existing(
            connection,
            "workflow_step_runs",
            [
                "id",
                "step_id",
                "step_kind",
                "iteration",
                "status",
                "output",
                "binding_snapshot",
                "attempt",
                "max_attempts",
                "decision_id",
                "last_error",
                "started_at",
                "completed_at",
                "created_at",
                "updated_at",
            ],
            "workflow_run_id = :rid AND project_id = :pid",
            {"rid": run_id, "pid": project_id},
            order_sql="created_at ASC, step_id ASC, iteration ASC",
        )

    # Index output chunks by (step_id, attempt) and step_id for writer provenance & output previews.
    chunks_by_step: dict[str, list[dict[str, Any]]] = {}
    if "workflow_step_output_chunks" in tables:
        chunk_rows = _select_existing(
            connection,
            "workflow_step_output_chunks",
            ["step_id", "attempt", "seq", "stream", "content", "writer_provenance", "writer_principal", "created_at"],
            "workflow_run_id = :rid AND project_id = :pid",
            {"rid": run_id, "pid": project_id},
            order_sql="attempt ASC, seq ASC",
        )
        for ch in chunk_rows:
            chunks_by_step.setdefault(str(ch["step_id"]), []).append(ch)

    # Index hooks by step_run_id
    hooks_by_sr: dict[str, list[dict[str, Any]]] = {}
    orphan_hooks: list[dict[str, Any]] = []
    if "run_hooks" in tables:
        hook_rows = _select_existing(
            connection,
            "run_hooks",
            [
                "id",
                "step_run_id",
                "purpose",
                "caller_policy",
                "status",
                "received_by",
                "received_at",
                "expires_at",
                "created_at",
            ],
            "run_id = :rid AND project_id = :pid",
            {"rid": run_id, "pid": project_id},
            order_sql="created_at ASC",
        )
        for h in hook_rows:
            policy = _json_value(h.get("caller_policy"), {})
            pol_name = (
                str(policy.get("policy") or "hook")
                if isinstance(policy, dict)
                else str(policy or "hook")
            )
            raw_st = str(h.get("status") or "open").lower()
            wait_status = "waiting" if raw_st == "open" else raw_st
            wait_obj = {
                "wait_id": str(h["id"]),
                "wait_kind": "hook",
                "step_id": "",
                "status": wait_status,
                "reason": f"Waiting for {pol_name} hook ({h.get('purpose') or 'hook'})",
                "waiting_on": str(h.get("received_by") or pol_name),
                "started_at": _iso(h.get("created_at")),
                "resolved_at": _iso(h.get("received_at")),
                "expires_at": _iso(h.get("expires_at")),
            }
            sr_id = str(h.get("step_run_id") or "")
            if sr_id:
                hooks_by_sr.setdefault(sr_id, []).append(wait_obj)
            else:
                orphan_hooks.append(wait_obj)

    steps: list[dict[str, Any]] = []
    all_waits: list[dict[str, Any]] = []
    step_cost_total = 0
    extra_receipt_ids: list[str] = []

    for sr in step_rows:
        sr_id = str(sr.get("id") or "")
        sid = str(sr.get("step_id") or "")
        kind = str(sr.get("step_kind") or "task")
        status = str(sr.get("status") or "pending")
        out = _json_value(sr.get("output"), {})
        if not isinstance(out, dict):
            out = {"value": out}
        binding = _json_value(sr.get("binding_snapshot"), {})
        if not isinstance(binding, dict):
            binding = {}
        attempt = int(sr.get("attempt") or 0)
        max_attempts = int(sr.get("max_attempts") or 3)
        retries = max(0, attempt - 1) if attempt > 0 else 0
        step_chunks = chunks_by_step.get(sid, [])
        provenance = str(out.get("writer_provenance") or "")
        if not provenance and step_chunks:
            provenance = str(step_chunks[-1].get("writer_provenance") or "")
        if not provenance:
            actor = str(out.get("ran_as") or run.get("actor") or "worker")
            provenance = f"{actor}:step:{sid}#{max(attempt, 1)}"

        # Build per-attempt timeline
        attempts_list: list[dict[str, Any]] = []
        if attempt > 0:
            for num in range(1, attempt + 1):
                is_last = num == attempt
                att_chunks = [c for c in step_chunks if int(c.get("attempt") or 0) == num]
                att_prov = (
                    str(att_chunks[-1].get("writer_provenance") or "")
                    if att_chunks
                    else (provenance if is_last else f"worker:step:{sid}#{num}")
                )
                att_status = status if is_last else "failed"
                attempts_list.append(
                    {
                        "attempt": num,
                        "status": att_status,
                        "started_at": _iso(sr.get("started_at")) if is_last else _iso(sr.get("created_at")),
                        "completed_at": _iso(sr.get("completed_at")) if is_last else None,
                        "duration_ms": _duration_ms(sr.get("started_at"), sr.get("completed_at")) if is_last else None,
                        "error": sr.get("last_error") if (is_last and status in ("failed", "deadlettered")) else (
                            None if is_last else "retried after failure"
                        ),
                        "provenance": att_prov,
                    }
                )

        step_waits: list[dict[str, Any]] = []
        for hw in hooks_by_sr.get(sr_id, []):
            w = {**hw, "step_id": sid}
            step_waits.append(w)
            all_waits.append(w)

        if sr.get("decision_id"):
            dw = _fetch_decision_wait(
                connection,
                tables,
                project_id=project_id,
                decision_id=str(sr["decision_id"]),
                step_id=sid,
            )
            if dw is not None:
                step_waits.append(dw)
                all_waits.append(dw)
        elif status == "waiting" and not step_waits:
            wait_kind = "hook" if kind == "hook" else ("timer" if kind == "timer" else "approval")
            w = {
                "wait_id": f"wait_{sr_id}",
                "wait_kind": wait_kind,
                "step_id": sid,
                "status": "waiting",
                "reason": str(out.get("waiting_reason") or f"Step '{sid}' is waiting"),
                "waiting_on": str(out.get("waiting_on") or kind),
                "started_at": _iso(sr.get("started_at") or sr.get("updated_at")),
                "resolved_at": None,
                "expires_at": None,
            }
            step_waits.append(w)
            all_waits.append(w)

        step_cost = _int_micros(out.get("cost_usd_micros"))
        step_cost_total += step_cost
        if out.get("receipt_id"):
            extra_receipt_ids.append(str(out["receipt_id"]))

        preview = _preview(out)
        if not preview and step_chunks:
            preview = str(step_chunks[-1].get("content") or "").strip()[:180]

        steps.append(
            {
                "step_id": sid,
                "step_name": str(binding.get("title") or sid),
                "kind": kind,
                "status": status,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "retries": retries,
                "attempts": attempts_list,
                "waits": step_waits,
                "provenance": provenance,
                "output_preview": preview,
                "cost_usd_micros": step_cost,
                "started_at": _iso(sr.get("started_at") or sr.get("created_at")),
                "completed_at": _iso(sr.get("completed_at")),
                "duration_ms": _duration_ms(sr.get("started_at"), sr.get("completed_at")),
                "error": sr.get("last_error"),
            }
        )

    for hw in orphan_hooks:
        all_waits.append(hw)

    receipts, observed_cost = _collect_receipts_and_costs(
        connection,
        tables,
        project_id=project_id,
        run_id=run_id,
        extra_receipt_ids=extra_receipt_ids,
    )
    total_cost = max(step_cost_total, observed_cost) if (step_cost_total and observed_cost) else (
        step_cost_total + observed_cost
    )
    started_at = _iso(run.get("created_at"))
    completed_at = _iso(run.get("completed_at"))
    end_ref = completed_at or _iso(run.get("updated_at"))
    return {
        "run_id": run_id,
        "project_id": project_id,
        "run_kind": "workflow",
        "title": title,
        "status": str(run.get("status") or "unknown"),
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_ms": _duration_ms(started_at, end_ref),
        "cost_usd_micros": total_cost,
        "steps": steps,
        "waits": all_waits,
        "receipts": receipts,
        "summary": _build_summary(steps, all_waits, receipts),
    }


def _inspect_build(
    connection: Connection,
    tables: set[str],
    *,
    project_id: str,
    run_id: str,
) -> Optional[dict[str, Any]]:
    if "code_task_runs" not in tables:
        return None
    runs = _select_existing(
        connection,
        "code_task_runs",
        [
            "id",
            "project_id",
            "task_id",
            "status",
            "phase",
            "title",
            "state",
            "usage",
            "pull_request_url",
            "decision_id",
            "error",
            "created_at",
            "updated_at",
        ],
        "id = :id AND project_id = :pid",
        {"id": run_id, "pid": project_id},
    )
    if not runs:
        return None
    run = runs[0]
    state = _json_value(run.get("state"), {})
    if not isinstance(state, dict):
        state = {}
    usage = _json_value(run.get("usage"), {})
    if not isinstance(usage, dict):
        usage = {}

    recorded_rows: list[dict[str, Any]] = []
    if "build_recorded_steps" in tables:
        recorded_rows = _select_existing(
            connection,
            "build_recorded_steps",
            [
                "id",
                "step_name",
                "step_index",
                "attempt",
                "status",
                "result",
                "checkpoint",
                "worker_id",
                "started_at",
                "completed_at",
                "error",
                "created_at",
                "updated_at",
            ],
            "run_id = :rid AND project_id = :pid",
            {"rid": run_id, "pid": project_id},
            order_sql="step_index ASC, attempt ASC",
        )

    steps: list[dict[str, Any]] = []
    grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for row in recorded_rows:
        grouped.setdefault(str(row["step_name"]), []).append(row)

    step_cost_sum = 0
    for step_name, rows_for_step in grouped.items():
        latest = rows_for_step[-1]
        latest_res = _json_value(latest.get("result"), {})
        if not isinstance(latest_res, dict):
            latest_res = {"value": latest_res}
        latest_ckpt = _json_value(latest.get("checkpoint"), {})
        if not isinstance(latest_ckpt, dict):
            latest_ckpt = {}
        attempts_list: list[dict[str, Any]] = []
        step_cost = 0
        for r in rows_for_step:
            r_res = _json_value(r.get("result"), {})
            if isinstance(r_res, dict):
                step_cost += _int_micros(r_res.get("cost_usd_micros"))
            w_id = str(r.get("worker_id") or "builder")
            att_num = int(r.get("attempt") or 1)
            attempts_list.append(
                {
                    "attempt": att_num,
                    "status": "succeeded" if r.get("status") == "completed" else str(r.get("status") or "pending"),
                    "started_at": _iso(r.get("started_at") or r.get("created_at")),
                    "completed_at": _iso(r.get("completed_at")),
                    "duration_ms": _duration_ms(r.get("started_at"), r.get("completed_at")),
                    "error": r.get("error"),
                    "provenance": f"{w_id}:step:{step_name}#{att_num}",
                }
            )
        step_cost_sum += step_cost
        latest_status = "succeeded" if latest.get("status") == "completed" else str(latest.get("status") or "pending")
        latest_att = int(latest.get("attempt") or len(rows_for_step))
        latest_worker = str(latest.get("worker_id") or "builder")
        preview = _preview(latest_res) or _preview(latest_ckpt)
        steps.append(
            {
                "step_id": step_name,
                "step_name": step_name.replace("_", " ").title(),
                "kind": "build_step",
                "status": latest_status,
                "attempt": latest_att,
                "max_attempts": max(3, latest_att),
                "retries": max(0, len(rows_for_step) - 1),
                "attempts": attempts_list,
                "waits": [],
                "provenance": f"{latest_worker}:step:{step_name}#{latest_att}",
                "output_preview": preview,
                "cost_usd_micros": step_cost,
                "started_at": _iso(rows_for_step[0].get("started_at") or rows_for_step[0].get("created_at")),
                "completed_at": _iso(latest.get("completed_at")),
                "duration_ms": _duration_ms(
                    rows_for_step[0].get("started_at") or rows_for_step[0].get("created_at"),
                    latest.get("completed_at") or latest.get("updated_at"),
                ),
                "error": latest.get("error"),
            }
        )

    if not steps:
        # Graceful fallback when a build has not yet written build_recorded_steps
        phase = str(run.get("phase") or "queued")
        st = "succeeded" if run.get("status") == "completed" else str(run.get("status") or "running")
        steps.append(
            {
                "step_id": phase,
                "step_name": phase.replace("_", " ").title(),
                "kind": "build_step",
                "status": st,
                "attempt": 1,
                "max_attempts": 3,
                "retries": 0,
                "attempts": [
                    {
                        "attempt": 1,
                        "status": st,
                        "started_at": _iso(run.get("created_at")),
                        "completed_at": _iso(run.get("updated_at")) if st in ("succeeded", "failed") else None,
                        "duration_ms": _duration_ms(run.get("created_at"), run.get("updated_at")),
                        "error": run.get("error"),
                        "provenance": f"builder:step:{phase}#1",
                    }
                ],
                "waits": [],
                "provenance": f"builder:step:{phase}#1",
                "output_preview": _preview(state) or str(run.get("pull_request_url") or ""),
                "cost_usd_micros": _int_micros(usage.get("cost_usd_micros")),
                "started_at": _iso(run.get("created_at")),
                "completed_at": _iso(run.get("updated_at")) if st in ("succeeded", "failed") else None,
                "duration_ms": _duration_ms(run.get("created_at"), run.get("updated_at")),
                "error": run.get("error"),
            }
        )

    waits: list[dict[str, Any]] = []
    if run.get("decision_id"):
        dw = _fetch_decision_wait(
            connection,
            tables,
            project_id=project_id,
            decision_id=str(run["decision_id"]),
            step_id=steps[-1]["step_id"] if steps else "pr",
            fallback_reason="Build decision approval required",
        )
        if dw is not None:
            waits.append(dw)
            if steps:
                steps[-1]["waits"].append(dw)

    receipts, observed_cost = _collect_receipts_and_costs(
        connection,
        tables,
        project_id=project_id,
        run_id=run_id,
        task_id=run.get("task_id"),
    )
    usage_cost = _int_micros(usage.get("cost_usd_micros"))
    total_cost = max(usage_cost, step_cost_sum, observed_cost)
    started_at = _iso(run.get("created_at"))
    is_done = str(run.get("status") or "").lower() in ("completed", "failed", "cancelled")
    completed_at = _iso(run.get("updated_at")) if is_done else None
    return {
        "run_id": run_id,
        "project_id": project_id,
        "run_kind": "build",
        "title": str(run.get("title") or run_id),
        "status": str(run.get("status") or "unknown"),
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_ms": _duration_ms(started_at, completed_at or _iso(run.get("updated_at"))),
        "cost_usd_micros": total_cost,
        "steps": steps,
        "waits": waits,
        "receipts": receipts,
        "summary": _build_summary(steps, waits, receipts),
    }


def _inspect_meeting(
    connection: Connection,
    tables: set[str],
    *,
    project_id: str,
    run_id: str,
) -> Optional[dict[str, Any]]:
    if "meeting_runs" not in tables:
        return None
    runs = _select_existing(
        connection,
        "meeting_runs",
        [
            "id",
            "project_id",
            "task_id",
            "status",
            "phase",
            "directive",
            "role_keys",
            "state",
            "usage",
            "meeting_id",
            "minutes_artifact_id",
            "decision_id",
            "error",
            "created_at",
            "updated_at",
        ],
        "id = :id AND project_id = :pid",
        {"id": run_id, "pid": project_id},
    )
    if not runs:
        return None
    run = runs[0]
    state = _json_value(run.get("state"), {})
    if not isinstance(state, dict):
        state = {}
    usage = _json_value(run.get("usage"), {})
    if not isinstance(usage, dict):
        usage = {}
    roles = _json_value(run.get("role_keys"), [])
    role_label = ",".join(str(r) for r in roles[:3]) if isinstance(roles, list) and roles else "panel"
    current_phase = str(run.get("phase") or "research").lower()
    run_status = str(run.get("status") or "running").lower()

    phase_idx = (
        len(MEETING_PHASES)
        if current_phase == "done" or run_status == "completed"
        else (
            MEETING_PHASES.index(current_phase)
            if current_phase in MEETING_PHASES
            else 0
        )
    )

    steps: list[dict[str, Any]] = []
    started_at = _iso(run.get("created_at"))
    updated_at = _iso(run.get("updated_at"))
    for idx, phase in enumerate(MEETING_PHASES):
        phase_data = state.get(phase)
        if phase == "draft" and phase_data is None:
            phase_data = state.get("prd_markdown")
        if idx < phase_idx or (phase_data is not None and run_status == "completed"):
            st = "succeeded"
        elif idx == phase_idx:
            if run_status == "failed":
                st = "failed"
            elif run_status == "waiting":
                st = "waiting"
            else:
                st = "running"
        else:
            st = "pending"
        prov = f"meeting:{role_label}:step:{phase}#1"
        att_list = (
            [
                {
                    "attempt": 1,
                    "status": st,
                    "started_at": started_at,
                    "completed_at": updated_at if st in ("succeeded", "failed") else None,
                    "duration_ms": None,
                    "error": run.get("error") if st == "failed" else None,
                    "provenance": prov,
                }
            ]
            if st != "pending"
            else []
        )
        steps.append(
            {
                "step_id": phase,
                "step_name": phase.replace("_", " ").title(),
                "kind": "meeting_phase",
                "status": st,
                "attempt": 1 if st != "pending" else 0,
                "max_attempts": 1,
                "retries": 0,
                "attempts": att_list,
                "waits": [],
                "provenance": prov,
                "output_preview": _preview(phase_data),
                "cost_usd_micros": 0,
                "started_at": started_at if st != "pending" else None,
                "completed_at": updated_at if st in ("succeeded", "failed") else None,
                "duration_ms": None,
                "error": run.get("error") if st == "failed" else None,
            }
        )

    waits: list[dict[str, Any]] = []
    if run.get("decision_id"):
        dw = _fetch_decision_wait(
            connection,
            tables,
            project_id=project_id,
            decision_id=str(run["decision_id"]),
            step_id="finalize",
            fallback_reason="Meeting PRD/minutes sign-off",
        )
        if dw is not None:
            waits.append(dw)
            steps[-1]["waits"].append(dw)

    receipts, observed_cost = _collect_receipts_and_costs(
        connection,
        tables,
        project_id=project_id,
        run_id=run_id,
        task_id=run.get("task_id"),
    )
    usage_cost = _int_micros(usage.get("cost_usd_micros"))
    total_cost = max(usage_cost, observed_cost)
    completed_at = updated_at if run_status in ("completed", "failed", "cancelled") else None
    return {
        "run_id": run_id,
        "project_id": project_id,
        "run_kind": "meeting",
        "title": str(run.get("directive") or run_id)[:120],
        "status": str(run.get("status") or "unknown"),
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_ms": _duration_ms(started_at, completed_at or updated_at),
        "cost_usd_micros": total_cost,
        "steps": steps,
        "waits": waits,
        "receipts": receipts,
        "summary": _build_summary(steps, waits, receipts),
    }


def _inspect_deploy(
    connection: Connection,
    tables: set[str],
    *,
    project_id: str,
    run_id: str,
) -> Optional[dict[str, Any]]:
    if "deployment_runs" not in tables:
        return None
    runs = _select_existing(
        connection,
        "deployment_runs",
        [
            "id",
            "project_id",
            "deployment_target_id",
            "changeset_id",
            "decision_id",
            "app_name",
            "environment",
            "repo",
            "target_kind",
            "target_ref",
            "commit_ref",
            "status",
            "release_packet",
            "health_check_results",
            "rollback_plan",
            "release_receipt_ids",
            "created_by",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "failure_reason",
        ],
        "id = :id AND project_id = :pid",
        {"id": run_id, "pid": project_id},
    )
    if not runs:
        return None
    run = runs[0]
    packet = _json_value(run.get("release_packet"), {})
    if not isinstance(packet, dict):
        packet = {}
    health_results = _json_value(run.get("health_check_results"), [])
    if not isinstance(health_results, list):
        health_results = []
    rollback_plan = _json_value(run.get("rollback_plan"), [])
    receipt_ids = _json_value(run.get("release_receipt_ids"), [])
    if not isinstance(receipt_ids, list):
        receipt_ids = []

    raw_status = str(run.get("status") or "created").lower()
    actor = str(run.get("created_by") or "deployer")
    created_at = _iso(run.get("created_at"))
    started_at = _iso(run.get("started_at") or run.get("created_at"))
    finished_at = _iso(run.get("finished_at"))
    updated_at = _iso(run.get("updated_at"))
    env = str(run.get("environment") or "env")
    app_name = str(run.get("app_name") or "app")

    waits: list[dict[str, Any]] = []
    approval_wait: Optional[dict[str, Any]] = None
    if run.get("decision_id"):
        approval_wait = _fetch_decision_wait(
            connection,
            tables,
            project_id=project_id,
            decision_id=str(run["decision_id"]),
            step_id="approval",
            fallback_reason=f"Approve deploy of {app_name} to {env}",
        )
    elif raw_status in ("awaiting_approval", "pending_approval", "waiting"):
        approval_wait = {
            "wait_id": f"wait_deploy_{run_id}",
            "wait_kind": "approval",
            "step_id": "approval",
            "status": "waiting",
            "reason": f"Approve deploy of {app_name} to {env}",
            "waiting_on": "person",
            "started_at": created_at,
            "resolved_at": None,
            "expires_at": None,
        }
    if approval_wait is not None:
        waits.append(approval_wait)

    # Derive deploy stage statuses from lifecycle state
    approval_waiting = approval_wait is not None and approval_wait["status"] == "waiting"
    is_succeeded = raw_status in ("succeeded", "completed", "healthy", "live", "deployed")
    is_failed = raw_status in ("failed", "error", "unhealthy")
    is_rolled_back = raw_status in ("rolled_back", "rollback", "compensated")
    is_applying = raw_status in ("running", "applying", "in_progress", "deploying")

    def _stage(
        step_id: str,
        step_name: str,
        status: str,
        preview: str,
        *,
        step_waits: Optional[list[dict[str, Any]]] = None,
        error: Optional[str] = None,
    ) -> dict[str, Any]:
        prov = f"deploy:{actor}:step:{step_id}#1"
        ran = status != "pending"
        return {
            "step_id": step_id,
            "step_name": step_name,
            "kind": "deploy_stage",
            "status": status,
            "attempt": 1 if ran else 0,
            "max_attempts": 1,
            "retries": 0,
            "attempts": (
                [
                    {
                        "attempt": 1,
                        "status": status,
                        "started_at": started_at,
                        "completed_at": finished_at if status in ("succeeded", "failed") else None,
                        "duration_ms": _duration_ms(started_at, finished_at) if status in ("succeeded", "failed") else None,
                        "error": error,
                        "provenance": prov,
                    }
                ]
                if ran
                else []
            ),
            "waits": list(step_waits or []),
            "provenance": prov,
            "output_preview": preview,
            "cost_usd_micros": 0,
            "started_at": started_at if ran else None,
            "completed_at": finished_at if status in ("succeeded", "failed") else None,
            "duration_ms": _duration_ms(started_at, finished_at) if status in ("succeeded", "failed") else None,
            "error": error,
        }

    steps: list[dict[str, Any]] = [
        _stage(
            "prepare",
            "Prepare release packet",
            "succeeded",
            _preview(packet) or f"{app_name} -> {env} ({run.get('target_ref') or ''})",
        )
    ]

    if approval_wait is not None:
        app_status = (
            "waiting"
            if approval_wait["status"] == "waiting"
            else ("failed" if approval_wait["status"] == "rejected" else "succeeded")
        )
        steps.append(
            _stage(
                "approval",
                "Release approval",
                app_status,
                approval_wait["reason"],
                step_waits=[approval_wait],
            )
        )

    apply_status = (
        "pending"
        if approval_waiting or raw_status == "created"
        else ("running" if is_applying else ("failed" if (is_failed and not health_results) else "succeeded"))
    )
    steps.append(
        _stage(
            "apply",
            f"Deploy to {env}",
            apply_status,
            f"target={run.get('target_kind')}:{run.get('target_ref')} commit={run.get('commit_ref') or 'latest'}",
            error=run.get("failure_reason") if apply_status == "failed" else None,
        )
    )

    health_status = (
        "succeeded"
        if is_succeeded
        else (
            "failed"
            if (is_failed and health_results) or is_rolled_back
            else ("pending" if apply_status != "succeeded" else "running")
        )
    )
    steps.append(
        _stage(
            "health_check",
            "Health verification",
            health_status,
            _preview(health_results) or f"{len(health_results)} check(s)",
            error=run.get("failure_reason") if health_status == "failed" else None,
        )
    )

    if is_rolled_back:
        steps.append(
            _stage(
                "rollback",
                "Rollback release",
                "succeeded",
                _preview(rollback_plan) or "Rollback executed",
            )
        )

    receipts, observed_cost = _collect_receipts_and_costs(
        connection,
        tables,
        project_id=project_id,
        run_id=run_id,
        extra_receipt_ids=[str(x) for x in receipt_ids],
    )
    # Include any release_receipt_ids not already resolved from DB tables.
    existing_ids = {r["receipt_id"] for r in receipts}
    for rid in receipt_ids:
        s_rid = str(rid)
        if s_rid and s_rid not in existing_ids:
            receipts.append(
                {
                    "receipt_id": s_rid,
                    "kind": "resource",
                    "dedupe_key": f"deploy:{run_id}:{s_rid}",
                    "effect_kind": "deploy.release",
                    "status": "succeeded" if is_succeeded else raw_status,
                    "provider_ref": run.get("target_ref"),
                    "cost_usd_micros": None,
                    "created_at": finished_at or updated_at,
                }
            )

    packet_cost = _int_micros(packet.get("cost_usd_micros"))
    total_cost = max(packet_cost, observed_cost)
    return {
        "run_id": run_id,
        "project_id": project_id,
        "run_kind": "deploy",
        "title": f"Deploy {app_name} ({env})",
        "status": raw_status,
        "started_at": started_at,
        "completed_at": finished_at,
        "duration_ms": _duration_ms(started_at, finished_at or updated_at),
        "cost_usd_micros": total_cost,
        "steps": steps,
        "waits": waits,
        "receipts": receipts,
        "summary": _build_summary(steps, waits, receipts),
    }


def _probe_order(run_id: str, run_kind: Optional[str]) -> list[str]:
    if run_kind is not None:
        cleaned = str(run_kind).strip().lower()
        if cleaned not in RUN_KINDS:
            raise InvalidRunKindError(
                f"run_kind must be one of {', '.join(RUN_KINDS)}; got {run_kind!r}."
            )
        return [cleaned]
    rid = str(run_id or "").lower()
    if rid.startswith("wfr_"):
        return ["workflow", "build", "meeting", "deploy"]
    if rid.startswith(("crun_", "build_")):
        return ["build", "workflow", "meeting", "deploy"]
    if rid.startswith(("mrun_", "mtg_")):
        return ["meeting", "workflow", "build", "deploy"]
    if rid.startswith(("deprun_", "dep_")):
        return ["deploy", "workflow", "build", "meeting"]
    return list(RUN_KINDS)


def inspect_run(
    connection: Connection,
    run_id: str,
    *,
    project_id: str,
    run_kind: Optional[str] = None,
) -> dict[str, Any]:
    """Inspect ANY BOSS run (workflow, build, meeting, or deploy) in one unified shape."""
    tables = _table_set(connection)
    inspectors = {
        "workflow": _inspect_workflow,
        "build": _inspect_build,
        "meeting": _inspect_meeting,
        "deploy": _inspect_deploy,
    }
    for kind in _probe_order(run_id, run_kind):
        result = inspectors[kind](
            connection,
            tables,
            project_id=project_id,
            run_id=run_id,
        )
        if result is not None:
            wait = _environment_wait(connection, kind, run_id)
            if wait:
                result["waiting_on_environment"] = wait
            return result
    raise RunNotFoundError(
        f"Run {run_id!r} was not found in project {project_id!r}."
    )


def _environment_wait(connection: Connection, kind: str, run_id: str) -> Optional[dict[str, Any]]:
    """WAITING ON THE ENVIRONMENT (environment_blockers, BOSSAPP-1561): the same words every
    surface shows — "Waiting on the network · since 13:02 UTC" and the fix — or None."""
    from . import stuck_work

    try:
        with connection.begin_nested():
            if kind == "workflow":
                why = stuck_work.workflow_wait_reason(connection, run_id)
            elif kind == "build":
                row = stuck_work._load(connection, run_id)
                why = stuck_work.wait_reason(connection, row) if row else None
            else:
                return None
    except Exception:  # noqa: BLE001 — an inspection never fails over its wait line
        return None
    if not why or not str(why.get("code") or "").startswith("environment:"):
        return None
    return {"cause": why["code"].split(":", 1)[1], "words": why["words"],
            "fix": why.get("detail") or "", "since": why.get("since")}
