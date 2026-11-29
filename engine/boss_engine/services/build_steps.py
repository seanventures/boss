"""Durable, resumable recorded steps for governed builds (BOSSAPP-1515).

A build is a sequence of recorded steps:

    workspace -> design -> plan -> write -> test -> review -> repair -> pr

Each step records its attempt, input snapshot, durable result, and checkpoint
in ``build_recorded_steps`` before the build advances to the next step. After
an API or worker restart (including a hard kill mid-step), the build reloads
every completed (or skipped) step from Postgres, restores its recorded outputs
and checkpoints, skips every finished step without re-executing it, and resumes
cleanly at the exact interrupted step.

SQL here is dialect-aware (PostgreSQL JSONB / SQLite TEXT) and never uses
colon casts (``:param::type``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Any, Callable, Mapping, Optional, Sequence
from uuid import uuid4

from sqlalchemy import text

#: Canonical ordered build step pipeline (BOSSAPP-1515).
BUILD_STEP_ORDER: tuple[str, ...] = (
    "workspace",
    "design",
    "plan",
    "write",
    "test",
    "review",
    "repair",
    "pr",
)

BUILD_STEP_INDEX: dict[str, int] = {
    name: idx for idx, name in enumerate(BUILD_STEP_ORDER)
}

TERMINAL_DONE_STATUSES: frozenset[str] = frozenset({"completed", "skipped"})
ALL_STEP_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "completed", "failed", "skipped"}
)

#: Maps legacy governed_code_task_service stage names onto the canonical 8-step sequence.
LEGACY_STAGE_TO_BUILD_STEP: dict[str, str] = {
    "workspace": "workspace",
    "provision": "workspace",
    "provisioning": "workspace",
    "design": "design",
    "plan": "plan",
    "implement": "write",
    "write": "write",
    "coding": "write",
    "write_tests": "test",
    "test": "test",
    "validate": "test",
    "validating": "test",
    "review": "review",
    "repair": "repair",
    "pr": "pr",
    "open_pr": "pr",
    "opening_pr": "pr",
    "deliver": "pr",
}


class BuildStepError(ValueError):
    """Base error for recorded build step operations."""


class UnknownBuildStepError(BuildStepError):
    """Raised when a caller names a step outside BUILD_STEP_ORDER."""


class StepAlreadyCompletedError(BuildStepError):
    """Raised if a caller attempts to start a step that already completed."""


@dataclass(frozen=True)
class BuildStepContext:
    """Execution context handed to a build step handler."""

    project_id: str
    run_id: str
    step_name: str
    step_index: int
    attempt: int
    worker_id: Optional[str] = None
    prior_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    prior_checkpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StepOutcome:
    """Structured return value for a build step handler."""

    result: dict[str, Any] = field(default_factory=dict)
    checkpoint: dict[str, Any] = field(default_factory=dict)
    skipped: bool = False
    skip_reason: str = ""


StepHandler = Callable[[BuildStepContext], Any]


def _dialect_name(connection: Any) -> str:
    try:
        return str(connection.engine.dialect.name or "").lower()
    except Exception:  # noqa: BLE001
        dialect = getattr(connection, "dialect", None)
        return str(getattr(dialect, "name", "") or "").lower()


def _is_sqlite(connection: Any) -> bool:
    return _dialect_name(connection) == "sqlite"


def _json_expr(connection: Any, param: str) -> str:
    return f":{param}" if _is_sqlite(connection) else f"CAST(:{param} AS JSONB)"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _dump_json(value: Any) -> str:
    if value is None:
        return "{}"
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str, sort_keys=True)


def _load_json(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {"value": parsed}
    return {}


def _iso_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "project_id": str(row["project_id"]),
        "run_id": str(row["run_id"]),
        "step_name": str(row["step_name"]),
        "step_index": int(row["step_index"]),
        "attempt": int(row["attempt"]),
        "status": str(row["status"]),
        "input_snapshot": _load_json(row.get("input_snapshot")),
        "result": _load_json(row.get("result")),
        "checkpoint": _load_json(row.get("checkpoint")),
        "worker_id": row.get("worker_id"),
        "started_at": _iso_or_none(row.get("started_at")),
        "completed_at": _iso_or_none(row.get("completed_at")),
        "error": row.get("error"),
        "created_at": _iso_or_none(row.get("created_at")),
        "updated_at": _iso_or_none(row.get("updated_at")),
    }


def validate_step_name(step_name: str) -> str:
    cleaned = str(step_name or "").strip().lower()
    if cleaned not in BUILD_STEP_INDEX:
        raise UnknownBuildStepError(
            f"Unknown build step {step_name!r}; expected one of {BUILD_STEP_ORDER}."
        )
    return cleaned


def canonical_step_name(stage: str) -> Optional[str]:
    """Translate a legacy governed stage name into one of BUILD_STEP_ORDER, or None."""
    cleaned = str(stage or "").strip().lower()
    return LEGACY_STAGE_TO_BUILD_STEP.get(cleaned)


def _find_completed_row(
    connection: Any,
    run_id: str,
    step_name: str,
) -> Optional[dict[str, Any]]:
    row = connection.execute(
        text(
            "SELECT * FROM build_recorded_steps "
            "WHERE run_id = :run_id AND step_name = :step_name "
            "  AND status IN ('completed', 'skipped') "
            "ORDER BY attempt DESC LIMIT 1"
        ),
        {"run_id": run_id, "step_name": step_name},
    ).mappings().first()
    return _row_to_dict(row) if row is not None else None


def record_step_start(
    connection: Any,
    *,
    project_id: str,
    run_id: str,
    step_name: str,
    attempt: Optional[int] = None,
    input_snapshot: Optional[Mapping[str, Any]] = None,
    worker_id: Optional[str] = None,
) -> dict[str, Any]:
    """Durably record that a build step attempt has started.

    Refuses to start a step that already has a ``completed`` or ``skipped`` row
    so a restart or redelivery can never silently repeat finished work.
    """
    canonical = validate_step_name(step_name)
    existing_done = _find_completed_row(connection, run_id, canonical)
    if existing_done is not None:
        raise StepAlreadyCompletedError(
            f"Build step {canonical!r} for run {run_id!r} already finished "
            f"(status={existing_done['status']}, attempt={existing_done['attempt']})."
        )

    if attempt is None:
        max_attempt = connection.execute(
            text(
                "SELECT COALESCE(MAX(attempt), 0) FROM build_recorded_steps "
                "WHERE run_id = :run_id AND step_name = :step_name"
            ),
            {"run_id": run_id, "step_name": canonical},
        ).scalar()
        next_attempt = int(max_attempt or 0) + 1
    else:
        next_attempt = int(attempt)
        if next_attempt < 1:
            raise BuildStepError(f"attempt must be >= 1, got {attempt!r}")

    now = _utcnow()
    row_id = f"bstep_{uuid4().hex[:16]}"
    step_index = BUILD_STEP_INDEX[canonical]
    snap_expr = _json_expr(connection, "input_snapshot")
    empty_result_expr = _json_expr(connection, "result")
    empty_ckpt_expr = _json_expr(connection, "checkpoint")

    connection.execute(
        text(
            "INSERT INTO build_recorded_steps ("
            "  id, project_id, run_id, step_name, step_index, attempt, status, "
            "  input_snapshot, result, checkpoint, worker_id, "
            "  started_at, created_at, updated_at"
            ") VALUES ("
            f"  :id, :project_id, :run_id, :step_name, :step_index, :attempt, 'running', "
            f"  {snap_expr}, {empty_result_expr}, {empty_ckpt_expr}, :worker_id, "
            "  :now, :now, :now"
            ")"
        ),
        {
            "id": row_id,
            "project_id": project_id,
            "run_id": run_id,
            "step_name": canonical,
            "step_index": step_index,
            "attempt": next_attempt,
            "input_snapshot": _dump_json(dict(input_snapshot or {})),
            "result": "{}",
            "checkpoint": "{}",
            "worker_id": worker_id,
            "now": now,
        },
    )
    row = connection.execute(
        text("SELECT * FROM build_recorded_steps WHERE id = :id"),
        {"id": row_id},
    ).mappings().one()
    return _row_to_dict(row)


def record_step_complete(
    connection: Any,
    *,
    run_id: str,
    step_name: str,
    attempt: int,
    result: Optional[Mapping[str, Any]] = None,
    checkpoint: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Durably record a build step attempt's final result and checkpoint."""
    canonical = validate_step_name(step_name)
    now = _utcnow()
    res_expr = _json_expr(connection, "result")
    ckpt_expr = _json_expr(connection, "checkpoint")

    updated = connection.execute(
        text(
            "UPDATE build_recorded_steps "
            f"SET status = 'completed', result = {res_expr}, checkpoint = {ckpt_expr}, "
            "    error = NULL, completed_at = :now, updated_at = :now "
            "WHERE run_id = :run_id AND step_name = :step_name AND attempt = :attempt"
        ),
        {
            "run_id": run_id,
            "step_name": canonical,
            "attempt": int(attempt),
            "result": _dump_json(dict(result or {})),
            "checkpoint": _dump_json(dict(checkpoint or {})),
            "now": now,
        },
    )
    if getattr(updated, "rowcount", 0) == 0:
        raise BuildStepError(
            f"No recorded build step found for run={run_id!r}, step={canonical!r}, attempt={attempt}."
        )
    row = connection.execute(
        text(
            "SELECT * FROM build_recorded_steps "
            "WHERE run_id = :run_id AND step_name = :step_name AND attempt = :attempt"
        ),
        {"run_id": run_id, "step_name": canonical, "attempt": int(attempt)},
    ).mappings().one()
    return _row_to_dict(row)


def record_step_skipped(
    connection: Any,
    *,
    project_id: str,
    run_id: str,
    step_name: str,
    attempt: Optional[int] = None,
    reason: str = "",
    result: Optional[Mapping[str, Any]] = None,
    checkpoint: Optional[Mapping[str, Any]] = None,
    worker_id: Optional[str] = None,
) -> dict[str, Any]:
    """Mark a step attempt as skipped (either updating an active attempt or inserting one)."""
    canonical = validate_step_name(step_name)
    now = _utcnow()
    merged_result = dict(result or {})
    if reason:
        merged_result.setdefault("skip_reason", reason)
    res_expr = _json_expr(connection, "result")
    ckpt_expr = _json_expr(connection, "checkpoint")

    if attempt is not None:
        updated = connection.execute(
            text(
                "UPDATE build_recorded_steps "
                f"SET status = 'skipped', result = {res_expr}, checkpoint = {ckpt_expr}, "
                "    error = NULL, completed_at = :now, updated_at = :now "
                "WHERE run_id = :run_id AND step_name = :step_name AND attempt = :attempt"
            ),
            {
                "run_id": run_id,
                "step_name": canonical,
                "attempt": int(attempt),
                "result": _dump_json(merged_result),
                "checkpoint": _dump_json(dict(checkpoint or {})),
                "now": now,
            },
        )
        if getattr(updated, "rowcount", 0) > 0:
            row = connection.execute(
                text(
                    "SELECT * FROM build_recorded_steps "
                    "WHERE run_id = :run_id AND step_name = :step_name AND attempt = :attempt"
                ),
                {"run_id": run_id, "step_name": canonical, "attempt": int(attempt)},
            ).mappings().one()
            return _row_to_dict(row)

    max_attempt = connection.execute(
        text(
            "SELECT COALESCE(MAX(attempt), 0) FROM build_recorded_steps "
            "WHERE run_id = :run_id AND step_name = :step_name"
        ),
        {"run_id": run_id, "step_name": canonical},
    ).scalar()
    next_attempt = int(attempt) if attempt is not None else int(max_attempt or 0) + 1
    row_id = f"bstep_{uuid4().hex[:16]}"
    snap_expr = _json_expr(connection, "input_snapshot")
    connection.execute(
        text(
            "INSERT INTO build_recorded_steps ("
            "  id, project_id, run_id, step_name, step_index, attempt, status, "
            "  input_snapshot, result, checkpoint, worker_id, "
            "  started_at, completed_at, created_at, updated_at"
            ") VALUES ("
            f"  :id, :project_id, :run_id, :step_name, :step_index, :attempt, 'skipped', "
            f"  {snap_expr}, {res_expr}, {ckpt_expr}, :worker_id, "
            "  :now, :now, :now, :now"
            ")"
        ),
        {
            "id": row_id,
            "project_id": project_id,
            "run_id": run_id,
            "step_name": canonical,
            "step_index": BUILD_STEP_INDEX[canonical],
            "attempt": next_attempt,
            "input_snapshot": "{}",
            "result": _dump_json(merged_result),
            "checkpoint": _dump_json(dict(checkpoint or {})),
            "worker_id": worker_id,
            "now": now,
        },
    )
    row = connection.execute(
        text("SELECT * FROM build_recorded_steps WHERE id = :id"),
        {"id": row_id},
    ).mappings().one()
    return _row_to_dict(row)


def record_step_failed(
    connection: Any,
    *,
    run_id: str,
    step_name: str,
    attempt: int,
    error: str,
    checkpoint: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Durably record that a build step attempt failed with a visible error."""
    canonical = validate_step_name(step_name)
    now = _utcnow()
    ckpt_expr = _json_expr(connection, "checkpoint")

    updated = connection.execute(
        text(
            "UPDATE build_recorded_steps "
            f"SET status = 'failed', error = :error, checkpoint = {ckpt_expr}, "
            "    completed_at = :now, updated_at = :now "
            "WHERE run_id = :run_id AND step_name = :step_name AND attempt = :attempt"
        ),
        {
            "run_id": run_id,
            "step_name": canonical,
            "attempt": int(attempt),
            "error": str(error or "build step failed")[:4000],
            "checkpoint": _dump_json(dict(checkpoint or {})),
            "now": now,
        },
    )
    if getattr(updated, "rowcount", 0) == 0:
        raise BuildStepError(
            f"No recorded build step found for run={run_id!r}, step={canonical!r}, attempt={attempt}."
        )
    row = connection.execute(
        text(
            "SELECT * FROM build_recorded_steps "
            "WHERE run_id = :run_id AND step_name = :step_name AND attempt = :attempt"
        ),
        {"run_id": run_id, "step_name": canonical, "attempt": int(attempt)},
    ).mappings().one()
    return _row_to_dict(row)


def record_stage_completion_idempotent(
    connection: Any,
    *,
    project_id: str,
    run_id: str,
    stage: str,
    result: Optional[Mapping[str, Any]] = None,
    checkpoint: Optional[Mapping[str, Any]] = None,
    worker_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Idempotently record a completed governed-build stage into ``build_recorded_steps``.

    Translates legacy stage labels (such as ``implement`` -> ``write`` or
    ``write_tests`` -> ``test``) onto ``BUILD_STEP_ORDER``. If the step is
    already recorded as ``completed``, returns that existing row without
    duplicating it.
    """
    canonical = canonical_step_name(stage)
    if canonical is None:
        return None
    existing = _find_completed_row(connection, run_id, canonical)
    if existing is not None:
        return existing

    # If there is an active running row, complete it; otherwise create attempt N and complete it.
    running = connection.execute(
        text(
            "SELECT attempt FROM build_recorded_steps "
            "WHERE run_id = :run_id AND step_name = :step_name AND status = 'running' "
            "ORDER BY attempt DESC LIMIT 1"
        ),
        {"run_id": run_id, "step_name": canonical},
    ).scalar()
    if running is not None:
        return record_step_complete(
            connection,
            run_id=run_id,
            step_name=canonical,
            attempt=int(running),
            result=result or {"legacy_stage": stage},
            checkpoint=checkpoint or {},
        )

    started = record_step_start(
        connection,
        project_id=project_id,
        run_id=run_id,
        step_name=canonical,
        input_snapshot={"legacy_stage": stage},
        worker_id=worker_id,
    )
    return record_step_complete(
        connection,
        run_id=run_id,
        step_name=canonical,
        attempt=started["attempt"],
        result=result or {"legacy_stage": stage},
        checkpoint=checkpoint or {},
    )


def load_recorded_steps(
    connection: Any,
    run_id: str,
    *,
    project_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Load every recorded step attempt for a build run, ordered by step_index and attempt."""
    if project_id is not None:
        rows = connection.execute(
            text(
                "SELECT * FROM build_recorded_steps "
                "WHERE run_id = :run_id AND project_id = :project_id "
                "ORDER BY step_index ASC, attempt ASC"
            ),
            {"run_id": run_id, "project_id": project_id},
        ).mappings().all()
    else:
        rows = connection.execute(
            text(
                "SELECT * FROM build_recorded_steps "
                "WHERE run_id = :run_id "
                "ORDER BY step_index ASC, attempt ASC"
            ),
            {"run_id": run_id},
        ).mappings().all()
    return [_row_to_dict(r) for r in rows]


def load_completed_steps(
    connection: Any,
    run_id: str,
    *,
    project_id: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{step_name: row}`` for every completed or skipped step of ``run_id``."""
    completed: dict[str, dict[str, Any]] = {}
    for row in load_recorded_steps(connection, run_id, project_id=project_id):
        if row["status"] in TERMINAL_DONE_STATUSES:
            completed[row["step_name"]] = row
    return completed


def next_pending_step(
    connection: Any,
    run_id: str,
    *,
    project_id: Optional[str] = None,
    step_order: Sequence[str] = BUILD_STEP_ORDER,
) -> Optional[str]:
    """Return the first step in ``step_order`` not yet completed/skipped, or None if done."""
    done = load_completed_steps(connection, run_id, project_id=project_id)
    for step_name in step_order:
        canonical = validate_step_name(step_name)
        if canonical not in done:
            return canonical
    return None


def build_resume_summary(
    connection: Any,
    run_id: str,
    *,
    project_id: Optional[str] = None,
    step_order: Sequence[str] = BUILD_STEP_ORDER,
) -> dict[str, Any]:
    """Return a structured read model of a build's recorded steps and resume state."""
    attempts = load_recorded_steps(connection, run_id, project_id=project_id)
    by_step: dict[str, list[dict[str, Any]]] = {}
    for row in attempts:
        by_step.setdefault(row["step_name"], []).append(row)

    canonical_order = [validate_step_name(s) for s in step_order]
    steps_view: list[dict[str, Any]] = []
    completed_names: list[str] = []
    next_step: Optional[str] = None

    for step_name in canonical_order:
        step_attempts = by_step.get(step_name, [])
        latest = step_attempts[-1] if step_attempts else None
        done_row = next(
            (r for r in reversed(step_attempts) if r["status"] in TERMINAL_DONE_STATUSES),
            None,
        )
        effective = done_row or latest
        if done_row is not None:
            completed_names.append(step_name)
        elif next_step is None:
            next_step = step_name

        steps_view.append(
            {
                "step_name": step_name,
                "step_index": BUILD_STEP_INDEX[step_name],
                "status": effective["status"] if effective is not None else "pending",
                "attempt": effective["attempt"] if effective is not None else 0,
                "attempt_count": len(step_attempts),
                "result": effective["result"] if effective is not None else {},
                "checkpoint": effective["checkpoint"] if effective is not None else {},
                "worker_id": effective["worker_id"] if effective is not None else None,
                "started_at": effective["started_at"] if effective is not None else None,
                "completed_at": effective["completed_at"] if effective is not None else None,
                "error": effective["error"] if effective is not None else None,
            }
        )

    is_complete = next_step is None
    return {
        "run_id": run_id,
        "project_id": project_id,
        "step_order": canonical_order,
        "steps": steps_view,
        "attempts": attempts,
        "completed_steps": completed_names,
        "next_step": next_step,
        "is_complete": is_complete,
        "resumable": bool(completed_names) and not is_complete,
    }


def _normalize_outcome(raw: Any) -> StepOutcome:
    if isinstance(raw, StepOutcome):
        return raw
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], Mapping) and isinstance(raw[1], Mapping):
        return StepOutcome(result=dict(raw[0]), checkpoint=dict(raw[1]))
    if isinstance(raw, Mapping):
        data = dict(raw)
        if data.get("__skip__"):
            return StepOutcome(
                result=dict(data.get("result") or {}),
                checkpoint=dict(data.get("checkpoint") or {}),
                skipped=True,
                skip_reason=str(data.get("reason") or data.get("skip_reason") or ""),
            )
        checkpoint = data.get("checkpoint")
        if isinstance(checkpoint, Mapping) and "result" in data and isinstance(data["result"], Mapping):
            return StepOutcome(result=dict(data["result"]), checkpoint=dict(checkpoint))
        return StepOutcome(result=data, checkpoint={})
    if raw is None:
        return StepOutcome()
    return StepOutcome(result={"value": raw}, checkpoint={})


class BuildStepRunner:
    """Executes a governed build phase-by-phase with durable per-step commits.

    Each completed step commits its result and checkpoint to Postgres before the
    next step starts. If the API or worker process is killed mid-build and later
    restarted, a fresh ``BuildStepRunner`` reloads completed steps, restores
    their recorded outputs/checkpoints, skips every finished step, and resumes
    at the exact interrupted step.
    """

    def __init__(self, engine: Any, *, worker_id: Optional[str] = None) -> None:
        self.engine = engine
        self.worker_id = worker_id

    def run(
        self,
        *,
        project_id: str,
        run_id: str,
        handlers: Mapping[str, StepHandler],
        worker_id: Optional[str] = None,
        initial_context: Optional[Mapping[str, Any]] = None,
        step_order: Sequence[str] = BUILD_STEP_ORDER,
        on_step_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        effective_worker_id = worker_id or self.worker_id
        canonical_order = [validate_step_name(s) for s in step_order]

        # Reload already-completed steps from Postgres so a resumed run skips every finished step.
        with self.engine.connect() as conn:
            completed = load_completed_steps(conn, run_id, project_id=project_id)

        prior_results: dict[str, dict[str, Any]] = {
            name: dict(row["result"]) for name, row in completed.items()
        }
        prior_checkpoints: dict[str, dict[str, Any]] = {
            name: dict(row["checkpoint"]) for name, row in completed.items()
        }
        shared_context: dict[str, Any] = dict(initial_context or {})

        resumed_steps: list[str] = []
        executed_steps: list[str] = []

        for step_name in canonical_order:
            if step_name in completed:
                resumed_steps.append(step_name)
                if on_step_event is not None:
                    on_step_event("step.resumed_skipped", completed[step_name])
                continue

            handler = handlers.get(step_name)
            if handler is None:
                raise BuildStepError(
                    f"No handler registered for build step {step_name!r} (run_id={run_id!r})."
                )

            input_snapshot = {
                "completed_prior_steps": sorted(prior_results.keys()),
                "step_index": BUILD_STEP_INDEX[step_name],
            }
            with self.engine.begin() as conn:
                started = record_step_start(
                    conn,
                    project_id=project_id,
                    run_id=run_id,
                    step_name=step_name,
                    input_snapshot=input_snapshot,
                    worker_id=effective_worker_id,
                )
            if on_step_event is not None:
                on_step_event("step.started", started)

            step_ctx = BuildStepContext(
                project_id=project_id,
                run_id=run_id,
                step_name=step_name,
                step_index=BUILD_STEP_INDEX[step_name],
                attempt=int(started["attempt"]),
                worker_id=effective_worker_id,
                prior_results={k: dict(v) for k, v in prior_results.items()},
                prior_checkpoints={k: dict(v) for k, v in prior_checkpoints.items()},
                context=shared_context,
            )

            try:
                raw_outcome = handler(step_ctx)
            except Exception as exc:
                with self.engine.begin() as conn:
                    failed_row = record_step_failed(
                        conn,
                        run_id=run_id,
                        step_name=step_name,
                        attempt=int(started["attempt"]),
                        error=f"{type(exc).__name__}: {exc}",
                        checkpoint={"interrupted_at_step": step_name},
                    )
                if on_step_event is not None:
                    on_step_event("step.failed", failed_row)
                raise

            outcome = _normalize_outcome(raw_outcome)
            with self.engine.begin() as conn:
                if outcome.skipped:
                    finished = record_step_skipped(
                        conn,
                        project_id=project_id,
                        run_id=run_id,
                        step_name=step_name,
                        attempt=int(started["attempt"]),
                        reason=outcome.skip_reason,
                        result=outcome.result,
                        checkpoint=outcome.checkpoint,
                        worker_id=effective_worker_id,
                    )
                else:
                    finished = record_step_complete(
                        conn,
                        run_id=run_id,
                        step_name=step_name,
                        attempt=int(started["attempt"]),
                        result=outcome.result,
                        checkpoint=outcome.checkpoint,
                    )

            prior_results[step_name] = dict(finished["result"])
            prior_checkpoints[step_name] = dict(finished["checkpoint"])
            executed_steps.append(step_name)
            if on_step_event is not None:
                on_step_event(
                    "step.skipped" if outcome.skipped else "step.completed",
                    finished,
                )

        with self.engine.connect() as conn:
            summary = build_resume_summary(
                conn, run_id, project_id=project_id, step_order=canonical_order
            )

        return {
            "status": "completed",
            "run_id": run_id,
            "project_id": project_id,
            "worker_id": effective_worker_id,
            "executed_steps": executed_steps,
            "resumed_steps": resumed_steps,
            "results": prior_results,
            "checkpoints": prior_checkpoints,
            "summary": summary,
        }

    def run_next_step(
        self,
        *,
        project_id: str,
        run_id: str,
        handlers: Mapping[str, StepHandler],
        worker_id: Optional[str] = None,
        initial_context: Optional[Mapping[str, Any]] = None,
        step_order: Sequence[str] = BUILD_STEP_ORDER,
        on_step_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        """Execute at most ONE pending build step and commit its durable result."""
        canonical_order = [validate_step_name(s) for s in step_order]
        with self.engine.connect() as conn:
            pending = next_pending_step(
                conn, run_id, project_id=project_id, step_order=canonical_order
            )
            if pending is None:
                summary = build_resume_summary(
                    conn, run_id, project_id=project_id, step_order=canonical_order
                )
                return {
                    "status": "completed",
                    "run_id": run_id,
                    "project_id": project_id,
                    "step_name": None,
                    "done": True,
                    "summary": summary,
                }

        idx = canonical_order.index(pending)
        prefix_order = canonical_order[: idx + 1]
        res = self.run(
            project_id=project_id,
            run_id=run_id,
            handlers=handlers,
            worker_id=worker_id,
            initial_context=initial_context,
            step_order=prefix_order,
            on_step_event=on_step_event,
        )
        with self.engine.connect() as conn:
            full_summary = build_resume_summary(
                conn, run_id, project_id=project_id, step_order=canonical_order
            )
        return {
            "status": "completed" if full_summary["is_complete"] else "step_completed",
            "run_id": run_id,
            "project_id": project_id,
            "step_name": pending,
            "done": full_summary["is_complete"],
            "next_step": full_summary["next_step"],
            "executed_steps": res["executed_steps"],
            "resumed_steps": res["resumed_steps"],
            "results": res["results"],
            "checkpoints": res["checkpoints"],
            "summary": full_summary,
        }


def run_build_steps_resumable(
    engine: Any,
    *,
    project_id: str,
    run_id: str,
    handlers: Mapping[str, StepHandler],
    worker_id: Optional[str] = None,
    initial_context: Optional[Mapping[str, Any]] = None,
    step_order: Sequence[str] = BUILD_STEP_ORDER,
    on_step_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Convenience entry point to run or resume a build through its recorded step sequence."""
    runner = BuildStepRunner(engine, worker_id=worker_id)
    return runner.run(
        project_id=project_id,
        run_id=run_id,
        handlers=handlers,
        worker_id=worker_id,
        initial_context=initial_context,
        step_order=step_order,
        on_step_event=on_step_event,
    )
