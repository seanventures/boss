from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import bindparam, column as sql_column, select, table as sql_table, text
from sqlalchemy.engine import Connection

from ..config import Settings
from .agent_runtime import AgentRuntimeService
from .budget import BudgetGovernor
from .comms import CommsService
from .core import (
    create_artifact,
    create_blocking_decision,
    emit_event,
    make_id,
    now_utc,
    normalize_data_boundary,
)
from .work_orchestration import WorkOrchestrationService


class LeaseNotFoundError(RuntimeError):
    pass


class JobDeferredError(RuntimeError):
    """The job was not leased because budget or capacity policy refused it."""


def resolve_job_data_boundary(
    connection: Connection,
    task_id: Optional[str],
    payload: dict[str, Any],
    data_boundary: Optional[str],
) -> str:
    """Resolve a job boundary without constructing the budget-aware lease service."""
    if data_boundary:
        return normalize_data_boundary(data_boundary)
    payload_boundary = payload.get("data_boundary")
    if isinstance(payload_boundary, str) and payload_boundary.strip():
        return normalize_data_boundary(payload_boundary)
    if task_id:
        row = connection.execute(
            text("SELECT data_boundary FROM tasks WHERE id = :task_id"),
            {"task_id": task_id},
        ).mappings().first()
        if row:
            return normalize_data_boundary(row["data_boundary"])
    return "internal"



#: Which run table a job kind's ``payload["run_id"]`` names.
#:
#: CANCEL MUST BE AN INSTRUCTION, NOT A RACE.
#:
#: Every phase enqueues its successor when it finishes, and nothing consulted the run's status
#: before doing so. Cancelling a meeting set the run to `cancelled` and the worker then queued
#: the NEXT `meeting.step` for it anyway; it had to be cancelled repeatedly before it stayed
#: clean. `cancel_queued_job` closes the run and the job THAT EXISTS — it cannot close one that
#: has not been created yet. On a paid path that is spend continuing after an operator said stop.
#:
#: The check lives here, in the one function every enqueue passes through, keyed on a field
#: these payloads already carry. Wiring it into each caller instead is how the same rule ends up
#: expressed in seven places and satisfied in five (S3).
_RUN_TABLE_FOR_KIND: dict[str, str] = {
    "meeting.step": "meeting_runs",
    "code.task": "code_task_runs",
    "discovery.step": "discovery_runs",
    "discovery.run": "discovery_runs",
    # An agent run on a worker (AP-P2): a cancelled or finished run gets no new job.
    "agent.run": "agent_runs",
    # Quick Lane (BOSSAPP-795): a cancelled or completed quick fix gets no follow-up job.
    "quick.fix": "quick_lane_runs",
}

#: A run in one of these can never advance, so nothing should be queued on its behalf.
_TERMINAL_RUN_STATES = ("completed", "failed", "cancelled")


def job_run_id(kind: str, payload: dict[str, Any]) -> Optional[str]:
    """The run named by a supported job; old Discovery payloads remain readable."""
    if kind not in _RUN_TABLE_FOR_KIND:
        return None
    legacy = payload.get("run_id")
    current = payload.get("discovery_run_id") if kind.startswith("discovery.") else None
    for value in (current, legacy):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("Invalid run reference.")
    if current is not None and legacy is not None and current != legacy:
        raise ValueError("Conflicting Discovery run references.")
    return current if current is not None else legacy


# A RUN'S EPOCH OUTLIVES THE JOB THAT STAMPED IT (BOSSAPP-1364). fence_epoch counted per JOB, but
# the run row keeps the highest epoch any of its jobs ever reached. A build whose first job was
# reclaimed once (epoch 2) parks on a plan; approving it enqueues a NEW job, whose first lease
# was epoch 1 — older than the run's 2 — so run_fencing.claim_run fenced the approved resume
# every time and the Shepherd later closed the run as abandoned. The next epoch of a code.task
# job is therefore one past the larger of its own and its run's: epochs stay comparable across
# every job that ever drives the run, and each handover still moves strictly forward.
_NEXT_EPOCH_SQL = (
    "GREATEST(jobs.fence_epoch, COALESCE((SELECT r.fence_epoch FROM code_task_runs r "
    "WHERE jobs.kind = 'code.task' AND r.id = jobs.payload->>'run_id'), 0)) + 1"
)


def stamp_run_epoch(connection, kind: str, payload: dict[str, Any], epoch: int) -> None:
    """OWNERSHIP OF THE RUN CHANGES HANDS WITH THE LEASE (BOSSAPP-986). The run row carries the
    epoch of the lease that owns it, stamped where the lease is granted — monotonically, so a
    late write from an older claim can never move it back. run_fencing.claim_run then refuses an
    executor whose epoch is older than this."""
    if kind != "code.task":
        return
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    run_ref = job_run_id(kind, payload if isinstance(payload, dict) else {})
    if run_ref:
        connection.execute(
            text("UPDATE code_task_runs SET fence_epoch = :epoch "
                 "WHERE id = :run_id AND fence_epoch < :epoch"),
            {"run_id": run_ref, "epoch": int(epoch)},
        )


def run_job_match_sql(table: str, run_ref: str) -> str:
    """Fixed-kind linkage for internal SQL; callers supply their own project predicate."""
    if table == "security_scans":
        # A scan's job names its scan, not a run (security_scan.service, enqueue_job).
        return f"j.kind = 'security.scan' AND j.payload->>'scan_id' = {run_ref}"
    kinds = [kind for kind, mapped in _RUN_TABLE_FOR_KIND.items() if mapped == table]
    if not kinds:
        return f"j.payload->>'run_id' = {run_ref}"
    allowed = ",".join("'" + kind + "'" for kind in kinds)
    reference = "j.payload->>'run_id'"
    compatible = ""
    if table == "discovery_runs":
        reference = "COALESCE(j.payload->>'discovery_run_id', j.payload->>'run_id')"
        compatible = (" AND (j.payload->>'discovery_run_id' IS NULL OR "
                      "j.payload->>'run_id' IS NULL OR "
                      "j.payload->>'discovery_run_id' = j.payload->>'run_id')")
    return f"j.kind IN ({allowed}) AND {reference} = {run_ref}{compatible}"


def stopped_run_reason(
    connection: Connection, kind: str, payload: dict[str, Any], project_id: Optional[str] = None
) -> Optional[str]:
    """Why this job must not be queued, or None to proceed.

    Extracted so the RULE can be tested without going through the INSERT — which uses
    Postgres-only `ON CONFLICT ... DO NOTHING RETURNING` and therefore cannot run on a
    throwaway SQLite database. A rule that can only be exercised via the one statement that
    needs production infrastructure is a rule that quietly stops being exercised.

    Unmapped/legacy kinds retain their historical handling for absent rows/tables.
    Discovery writes its row first and fails closed on missing or conflicting lineage.
    Other kinds may create their run row after the first enqueue, so their existing
    missing-row behavior is preserved.
    """
    table = _RUN_TABLE_FOR_KIND.get(kind)
    run_id = job_run_id(kind, payload or {})
    if not table:
        return None
    if not run_id:
        return "Discovery job is missing its run reference" if table == "discovery_runs" else None
    try:
        run_table = sql_table(table, sql_column("id"), sql_column("status"), sql_column("project_id"))
        query = select(run_table.c.status).where(run_table.c.id == run_id)
        if project_id:
            query = query.where(run_table.c.project_id == project_id)
        cur = connection.execute(query.with_for_update()).first()
    except Exception:  # noqa: BLE001
        if table == "discovery_runs":
            raise  # Discovery writes its run first; unavailable lineage cannot authorize work.
        return None
    if cur is None:
        if table == "discovery_runs":
            return "Discovery run does not exist in this project; not queueing work"
        return None  # other run kinds may write the row after their first job
    status = str(cur[0] or "")
    if status not in _TERMINAL_RUN_STATES:
        return None
    return f"{table[:-1]} {run_id} is {status}; not queueing further work for it"


def _run_placement(connection: Connection, run_id: str) -> dict[str, Any]:
    """`{"runtime": "microvm", "deployment_id": ...}` for a run of a microvm deployment, else {}."""
    row = connection.execute(
        text("SELECT finalize_ctx->>'runtime', finalize_ctx->>'deployment_id' FROM agent_runs "
             "WHERE id = :r"), {"r": run_id}).first()
    if row is None or row[0] != "microvm":
        return {}
    return {"runtime": "microvm", "deployment_id": row[1]}


def enqueue_job(
    connection: Connection,
    project_id: str,
    kind: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    task_id: Optional[str] = None,
    priority: int = 100,
    max_attempts: int = 3,
    run_after_seconds: int = 0,
    data_boundary: Optional[str] = None,
    dedupe_key: Optional[str] = None,
    work_item_id: Optional[str] = None,
    tracker_binding_id: Optional[str] = None,
    allocation_id: Optional[str] = None,
    priority_score: Optional[float] = None,
    workload_class: str = "general",
    resource_units: int = 1,
    on_behalf_of: Optional[Any] = None,
    role_key: Optional[str] = None,
) -> dict[str, Any]:
    """Insert a queued job without importing budget, entitlement, or agent services.

    ``role_key`` (or a ``role_key`` in the payload) names the agent the job runs as, so that
    role's run policy (role_run_policy, BOSSAPP-857) is enforced when it is claimed.

    A non-null ``dedupe_key`` makes enqueue idempotent within a project.  Budget
    and reservation enforcement intentionally remains at lease time.

    Every job carries WHO it is for (IDENTITY.md §7.14, R8): ``on_behalf_of`` (an
    ``identity.lineage.Acting``) or the ambient acting context, stamped into the payload as
    ``_identity`` {on_behalf_of, grant_id, chain, run_id} and written to the row's
    ``on_behalf_of`` / ``grant_id`` / ``chain`` / ``on_behalf_system`` columns. The worker's own
    identity never authorizes an effect. Work enqueued outside any request (a system thread, a
    webhook) is stamped as BOSS's own (``sys_worker``, system), never left unattributed.
    """
    from boss_engine.identity import lineage as _identity_lineage

    ambient = _identity_lineage.current()
    nobody_else = ambient is None or (str(ambient.principal_id).startswith("sys_") and not ambient.grant_id)
    if on_behalf_of is None and nobody_else and (payload or {}).get("workflow_run_id"):
        # Work the worker (or a system thread) queues for a workflow run carries that run's
        # recorded authority, not the worker's: a person's request keeps its own.
        from boss_engine.identity import consent as _identity_consent

        on_behalf_of = _identity_consent.acting_for_workflow_run(connection, str(payload["workflow_run_id"]))
    if on_behalf_of is None and nobody_else and kind == "code.task" and (payload or {}).get("run_id"):
        # A build re-enqueued by a system thread or the worker (retry, resume, spend-cap failover,
        # reclaim) carries the authority it was STARTED under, never sys_worker (#6).
        from boss_engine.identity import runs as _identity_runs

        on_behalf_of = _identity_runs.original_build_authority(connection, str(payload["run_id"]))
    if kind in ("agent.run", "agent.resume") and (payload or {}).get("run_id") \
            and "runtime" not in (payload or {}):
        # WHERE AN AGENT RUN EXECUTES IS THE RUN'S, NOT THE ENQUEUER'S (P8a): every job of a run
        # admitted on a `runtime: microvm` deployment — its first job, a resume after a person
        # answered, a retry — carries the run's placement, so no local worker ever claims it.
        payload = {**(payload or {}), **_run_placement(connection, str(payload["run_id"]))}
    # WHERE IT MAY BE CLAIMED (boss-eventing-lld.md §8.2): 'deployment:<id>' only by that
    # deployment's hosts (run_plane.claim_for_host); NULL (local) by local workers.
    target = (f"deployment:{payload['deployment_id']}"
              if (payload or {}).get("runtime") == "microvm" and payload.get("deployment_id")
              else None)
    job_payload, identity_columns = _identity_lineage.stamp_job_row(payload, on_behalf_of, kind=kind)
    boundary = resolve_job_data_boundary(
        connection, task_id, job_payload, data_boundary
    )
    job_id = make_id("job")
    run_after = now_utc() + timedelta(seconds=run_after_seconds)
    # Fail closed on bad FK refs (avoid IntegrityError → 500)
    for table, column, value in (
        ("tasks", "task_id", task_id),
        ("work_items", "work_item_id", work_item_id),
        ("work_tracker_bindings", "tracker_binding_id", tracker_binding_id),
        ("resource_allocations", "allocation_id", allocation_id),
    ):
        if value:
            exists = connection.execute(
                text(
                    f"SELECT 1 FROM {table} WHERE id = :id AND project_id = :project_id LIMIT 1"
                ),
                {"id": value, "project_id": project_id},
            ).first()
            if not exists:
                raise ValueError(
                    f"{column} references an unknown record in this project."
                )

    # Refuse to queue work for a run that has already stopped. See _RUN_TABLE_FOR_KIND.
    _skip = stopped_run_reason(connection, kind, job_payload, project_id)
    if _skip:
        return {
            "id": None, "project_id": project_id, "task_id": task_id,
            "kind": kind, "status": "skipped", "created": False,
            "dedupe_key": None,
            "skipped_reason": _skip,
        }

    row = connection.execute(
        text(
            """
            INSERT INTO jobs (
                id, project_id, task_id, work_item_id, tracker_binding_id,
                allocation_id, kind, priority, priority_score, workload_class,
                resource_units, status, payload, data_boundary, max_attempts,
                attempt, run_after, dedupe_key, on_behalf_of, grant_id, chain, on_behalf_system,
                role_key, target
            )
            VALUES (
                :id, :project_id, :task_id, :work_item_id, :tracker_binding_id,
                :allocation_id, :kind, :priority, :priority_score,
                :workload_class, :resource_units, 'queued',
                CAST(:payload AS JSONB), :data_boundary, :max_attempts,
                0, :run_after, :dedupe_key, :on_behalf_of, :grant_id, CAST(:chain AS JSONB), :on_behalf_system,
                :role_key, :target
            )
            ON CONFLICT (project_id, dedupe_key)
              WHERE dedupe_key IS NOT NULL
            DO NOTHING
            RETURNING id, project_id, task_id, work_item_id,
                      tracker_binding_id, allocation_id, kind, status,
                      data_boundary, priority, priority_score, workload_class,
                      resource_units, max_attempts, attempt, run_after, dedupe_key
            """
        ),
        {
            "id": job_id,
            "project_id": project_id,
            "task_id": task_id,
            "work_item_id": work_item_id,
            "tracker_binding_id": tracker_binding_id,
            "allocation_id": allocation_id,
            "kind": kind,
            "priority": priority,
            "priority_score": priority_score,
            "workload_class": workload_class,
            "resource_units": max(1, int(resource_units)),
            "payload": json.dumps(job_payload),
            "data_boundary": boundary,
            "max_attempts": max_attempts,
            "run_after": run_after,
            "dedupe_key": dedupe_key,
            **identity_columns,
            "role_key": (str(role_key or (payload or {}).get("role_key") or "").strip() or None),
            "target": target,
        },
    ).mappings().first()
    created = row is not None
    if row is None:
        row = connection.execute(
            text(
                """
                SELECT id, project_id, task_id, work_item_id,
                       tracker_binding_id, allocation_id, kind, status,
                       data_boundary, priority, priority_score, workload_class,
                       resource_units, max_attempts, attempt, run_after, dedupe_key
                FROM jobs
                WHERE project_id = :project_id AND dedupe_key = :dedupe_key
                """
            ),
            {"project_id": project_id, "dedupe_key": dedupe_key},
        ).mappings().first()
    if row is None:
        raise RuntimeError("Job enqueue did not create or find a deduplicated job.")

    if created:
        emit_event(
            connection,
            project_id,
            "job.created",
            "control_plane",
            "job",
            row["id"],
            {
                "kind": kind,
                "task_id": task_id,
                "data_boundary": boundary,
                "dedupe_key": dedupe_key,
            },
        )
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "task_id": row["task_id"],
        "work_item_id": row["work_item_id"],
        "tracker_binding_id": row["tracker_binding_id"],
        "allocation_id": row["allocation_id"],
        "kind": row["kind"],
        "status": row["status"],
        "data_boundary": row["data_boundary"],
        "priority": int(row["priority"]),
        "priority_score": (
            float(row["priority_score"])
            if row["priority_score"] is not None
            else None
        ),
        "workload_class": row["workload_class"],
        "resource_units": int(row["resource_units"]),
        "max_attempts": int(row["max_attempts"]),
        "attempt": int(row["attempt"]),
        "run_after": row["run_after"].isoformat(),
        "dedupe_key": row["dedupe_key"],
        "created": created,
    }


# --------------------------------------------------------------------------- #
# Job priority — ONE table, because scattered magic numbers ranked us backwards
# --------------------------------------------------------------------------- #
# `claim_job` orders by `priority ASC`, so a LOWER number runs SOONER.
#
# These were invented per call site — 40, 45, 46, 48, 80 across six services — with no shared
# table and no statement of what the ordering meant. The result was exactly backwards: a
# `code.task` sat at 46 and a `meeting.step` at 48, so batch build work outranked the meeting
# an operator was watching. It stayed invisible until something produced batch work in bulk;
# then eleven code tasks queued ahead of a PRD meeting and it never started.
#
# The ordering rule is WHO IS WAITING, not what kind of work it is:
#   * a person watching a screen right now      -> INTERACTIVE
#   * work a person asked for and walked away   -> REQUESTED
#   * work the system decided to do by itself   -> BACKGROUND
#
# A shepherd retry is BACKGROUND even though it is a code.task, and a meeting is INTERACTIVE
# even though it is cheap: provenance decides, not kind.
#: Above a person, and the only band that may be: work whose DELAY costs money or safety.
#: The janitor terminating a paid droplet is the case — every minute it waits is spend — and a
#: deployment the operator already approved. Nothing else belongs here; a bare literal below
#: INTERACTIVE is a bug, which is what test_no_service_invents_a_priority_above_interactive
#: exists to catch.
JOB_PRIORITY_URGENT = 10

JOB_PRIORITY_INTERACTIVE = 20
JOB_PRIORITY_REQUESTED = 46
JOB_PRIORITY_BACKGROUND = 90
#: Machine evaluation work — QA benchmarks, canaries, bake-offs. Nobody is ever waiting on it,
#: so it yields to everything, always. It ran ABOVE every other class until 2026-08-22.
JOB_PRIORITY_BULK = 95


#: When this process started: a lease lost before it was lost by an older BOSS.
PROCESS_STARTED_AT = now_utc()


class JobLeaseService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.budget = BudgetGovernor(settings)
        self.comms = CommsService(settings)
        self.agent_runtime = AgentRuntimeService(settings)
        self.work_orchestration = WorkOrchestrationService(settings)

    def list_jobs(
        self,
        connection: Connection,
        project_id: str,
        *,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        task_id: Optional[str] = None,
        include_terminal: bool = True,
        sort: str = "status_priority",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200.")
        if offset < 0:
            raise ValueError("offset must be >= 0.")
        filters = ["j.project_id = :project_id"]
        params: dict[str, Any] = {
            "project_id": project_id,
            "limit": limit,
            "offset": offset,
        }
        if status:
            filters.append("j.status = :status")
            params["status"] = status
        if kind:
            filters.append("j.kind = :kind")
            params["kind"] = kind
        if task_id:
            filters.append("j.task_id = :task_id")
            params["task_id"] = task_id
        if not include_terminal:
            filters.append(
                "j.status NOT IN ('succeeded', 'cancelled', 'deadlettered')"
            )
        where_clause = " AND ".join(filters)
        order_key = (sort or "status_priority").strip().lower()
        if order_key == "updated":
            order_sql = "j.updated_at DESC NULLS LAST, j.created_at DESC"
        elif order_key == "created":
            order_sql = "j.created_at DESC"
        else:
            order_sql = """
                  CASE j.status
                    WHEN 'deadlettered' THEN 0
                    WHEN 'failed_final' THEN 1
                    WHEN 'failed_retryable' THEN 2
                    WHEN 'leased' THEN 3
                    WHEN 'running' THEN 4
                    WHEN 'queued' THEN 5
                    ELSE 6
                  END,
                  j.priority_score DESC NULLS LAST,
                  j.priority ASC,
                  j.run_after ASC,
                  j.created_at DESC
            """
        rows = connection.execute(
            text(
                f"""
                SELECT j.id, j.project_id, j.task_id, t.title AS task_title,
                       j.work_item_id, j.tracker_binding_id, j.allocation_id,
                       w.title AS work_title, b.external_key, b.external_url,
                       p.provider_key AS tracker_provider,
                       j.kind, j.status, j.priority, j.priority_score,
                       j.workload_class, j.resource_units,
                       j.attempt, j.max_attempts,
                       j.data_boundary, j.run_after, j.lease_owner,
                       j.lease_expires_at, j.heartbeat_at, j.last_error,
                       j.created_at, j.updated_at
                FROM jobs j
                LEFT JOIN tasks t ON t.id = j.task_id
                LEFT JOIN work_items w ON w.id = j.work_item_id
                LEFT JOIN work_tracker_bindings b ON b.id = j.tracker_binding_id
                LEFT JOIN work_tracker_providers p ON p.id = b.provider_id
                WHERE {where_clause}
                ORDER BY {order_sql}
                LIMIT :limit OFFSET :offset
                """
            ),
            params,
        ).mappings().all()
        return [self._serialize_job_row(row) for row in rows]

    def create_job(
        self,
        connection: Connection,
        project_id: str,
        kind: str,
        payload: Optional[dict[str, Any]] = None,
        task_id: Optional[str] = None,
        priority: int = 100,
        max_attempts: int = 3,
        run_after_seconds: int = 0,
        data_boundary: Optional[str] = None,
        work_item_id: Optional[str] = None,
        tracker_binding_id: Optional[str] = None,
        allocation_id: Optional[str] = None,
        priority_score: Optional[float] = None,
        workload_class: str = "general",
        resource_units: int = 1,
        dedupe_key: Optional[str] = None,
    ) -> dict[str, Any]:
        job = enqueue_job(
            connection,
            project_id,
            kind,
            payload,
            task_id=task_id,
            priority=priority,
            max_attempts=max_attempts,
            run_after_seconds=run_after_seconds,
            data_boundary=data_boundary,
            dedupe_key=dedupe_key,
            work_item_id=work_item_id,
            tracker_binding_id=tracker_binding_id,
            allocation_id=allocation_id,
            priority_score=priority_score,
            workload_class=workload_class,
            resource_units=resource_units,
        )
        # Preserve the public return shape used before enqueue_job was
        # extracted.  Dispatcher-only metadata belongs on the free function.
        # The skip path (stopped run) has these keys too; popping without a
        # default crashed the completing meeting.step after an operator cancel.
        job.pop("dedupe_key", None)
        job.pop("created", None)
        return job

    def cancel_queued_job(
        self, connection: Connection, job_id: str, *, reason: str, actor: str = "operator",
        force: bool = False, project_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Cancel a job that has not started. Never touches one that is running.

        There was no way to un-queue work. When a bulk producer filled the queue, the only
        remedy was to wait it out — an autopilot sweep put eleven code tasks in front of an
        operator's meeting and there was no lever anywhere to take them back.

        Deliberately refuses anything leased or running: killing work mid-flight leaves a
        half-written branch and a lease nobody owns, which is a worse problem than the queue.

        `force=True` overrides that, and is for the case where a running job is the thing
        BLOCKING an operator — a wedged benchmark holding the only worker slot while a meeting
        waits. The half-written branch is real; it is chosen deliberately over an operator
        waiting indefinitely, and the caller says so in `reason`.
        """
        job_table = sql_table("jobs", *(sql_column(name) for name in
                              ("id", "status", "kind", "payload", "project_id")))
        row = connection.execute(
            select(job_table).where(job_table.c.id == job_id).with_for_update()
        ).mappings().first()
        if not row:
            return {"ok": False, "error": "no such job"}
        if project_id and row["project_id"] != project_id:
            return {"ok": False, "error": "no such job in this project"}
        if row["status"] in ("succeeded", "cancelled", "deadlettered"):
            return {"ok": True, "job_id": job_id, "status": row["status"],
                    "note": "already terminal"}
        if row["status"] not in ("queued", "failed_retryable") and not force:
            return {"ok": False, "job_id": job_id, "status": row["status"],
                    "error": f"job is {row['status']}; only a job that has not started "
                             "can be cancelled (pass force=true to stop it anyway)"}
        connection.execute(
            text("UPDATE jobs SET status = 'cancelled', "
                 "last_error = CAST(:e AS JSONB), updated_at = :now WHERE id = :id "
                 + ("" if force else "AND status IN ('queued','failed_retryable')")),
            {"id": job_id, "now": now_utc(),
             "e": json.dumps({"message": "cancelled before start", "reason": reason,
                              "actor": actor})})
        # A CANCELLED JOB MUST CLOSE ITS RUN.
        #
        # Cancelling nine jobs left nineteen code_task_runs sitting at status='running',
        # phase='queued' — work that will never start, reported forever as in flight. The job
        # is the execution; the run is what the operator SEES, and closing one without the
        # other is how a console comes to show nineteen running tasks and no worker busy.
        run_id = None
        payload = row["payload"] if "payload" in row.keys() else None
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = None
        if isinstance(payload, dict):
            run_id = job_run_id(row["kind"], payload)
        if run_id:
            table = _RUN_TABLE_FOR_KIND[row["kind"]]
            connection.execute(
                text(f"UPDATE {table} SET status = 'cancelled', "
                     "error = COALESCE(error, :e), updated_at = :now "
                     "WHERE id = :r AND project_id = :project AND status NOT IN "
                     "('completed','failed','cancelled')"),
                {"r": run_id, "project": row["project_id"], "now": now_utc(),
                 "e": f"cancelled with its job: {reason}"})
        return {"ok": True, "job_id": job_id, "kind": row["kind"], "status": "cancelled",
                "run_id": run_id}

    def claim_job(
        self,
        connection: Connection,
        worker_id: str,
        capabilities: list[str],
        lease_ttl_seconds: int,
        worker_memory: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """`worker_memory`: what the polling worker's container holds ({limit_mb, used_mb,
        unreclaimable_mb, worker}); a light agent is admitted against THAT container's room,
        since it runs there, not in this API (BOSSAPP-1512)."""
        if not capabilities:
            return None
        # A DRAINING API LEASES NOTHING (stability spec §4a.5): it is about to stop, and work
        # leased now would be interrupted seconds later.
        from . import owned_process
        if owned_process.draining():
            return None
        # THE INSTALL-WIDE WORK HOLD (Infra Agent, BOSSAPP-1157; work_hold.py): while a storage
        # incident is being cleaned, no non-exempt job is leased. Read once per claim (cached).
        from . import work_hold

        infra_hold = work_hold.state(connection) if work_hold.active(connection) else None

        lease_token = f"lease_{uuid4().hex}"
        lease_token_hash = self._hash_token(lease_token)
        current_time = now_utc()
        lease_expires_at = current_time + timedelta(seconds=lease_ttl_seconds)

        # AN ARCHIVED PROJECT RUNS NOTHING (projects_archive): its jobs stay queued, untouched,
        # and run once it is restored. Queueing is not refused here on purpose: a run in flight
        # when its project was archived keeps its next step, instead of losing it for good. New
        # work is refused at its doors (start_code_task, start_run, schedules, index requests).
        from . import projects_archive

        candidate_statement = text(
            """
            SELECT id, project_id, task_id, work_item_id, tracker_binding_id,
                   allocation_id, kind, payload, data_boundary, priority_score,
                   workload_class, resource_units, attempt, max_attempts, status,
                   last_error, priority, role_key
            FROM jobs
            WHERE kind IN :capabilities
              AND """ + projects_archive.live_sql("jobs.project_id") + """
              -- A RUN OF A `runtime: microvm` DEPLOYMENT IS NEVER A LOCAL WORKER'S (P8a): its
              -- job's target is 'deployment:<id>', claimed only by that deployment's hosts
              -- through the run plane (services/run_plane.claim_for_host). A local worker
              -- claims the local target only (NULL, or 'local' spelled out; P9a-5).
              AND (target IS NULL OR target = 'local')
              AND (
                (run_after <= :now_utc
                 AND (
                   status IN ('queued', 'failed_retryable')
                   -- reclaim leased OR running jobs whose lease expired: a worker that
                   -- crashed mid-job leaves it 'running', and it must be recoverable.
                   OR (status IN ('leased', 'running') AND lease_expires_at <= :now_utc)
                 ))
                -- A PERSON'S BUILD WAITING FOR ROOM IS ASKED AGAIN ON EVERY POLL. Deferring
                -- it for 20s (host_capacity) made the next free slot go to whichever deferred
                -- job's timer ran out first — usually an autonomous pass queued earlier.
                OR (status = 'queued' AND priority < :background
                    AND last_error->>'code' = 'host_capacity')
              )
            ORDER BY
              CASE status
                WHEN 'leased' THEN 0
                WHEN 'running' THEN 0
                WHEN 'failed_retryable' THEN 1
                ELSE 2
              END,
              priority_score DESC NULLS LAST,
              priority ASC,
              created_at ASC
            LIMIT 10
            FOR UPDATE SKIP LOCKED
            """
        ).bindparams(bindparam("capabilities", expanding=True))
        candidates = connection.execute(
            candidate_statement,
            {
                "capabilities": capabilities,
                "now_utc": current_time,
                "background": JOB_PRIORITY_BACKGROUND,
            },
        ).mappings().all()
        if not candidates:
            return None

        # G3 — under budget pressure, re-rank claim candidates by value density.
        candidates = self._prefer_value_under_budget_pressure(
            connection, list(candidates)
        )

        admission_cap = None
        # One light-admission verdict per claim: nothing is leased between two candidates of
        # one claim (the first admitted is leased and returned), so the next would read the
        # same numbers again under the global admission lock.
        light_verdict: Any = None
        # A WORK TREE ON HOLD (BOSSAPP-878, mode pause): its jobs stay queued, untouched, and
        # are claimable again the moment the tree is restored.
        from . import work_holds

        held = work_holds.held_items(
            connection, [c["work_item_id"] for c in candidates if c.get("work_item_id")],
            mode="pause")
        for candidate in candidates:
            if candidate.get("work_item_id") in held:
                continue
            if infra_hold is not None and not work_hold.exempt_job(connection, candidate, infra_hold):
                # Left queued, stamped "paused by Infra Agent" (no attempt spent): the console
                # says why, and release sets run_after = now() oldest first.
                if candidate["status"] not in {"leased", "running"}:
                    work_hold.stamp_queued_job(connection, candidate["id"], infra_hold)
                continue
            payload = candidate["payload"] or {}
            # AN IRREVERSIBLE EFFECT WHOSE HOLDER DIED IS NEVER RE-RUN BLIND (BOSSAPP-986).
            # A reclaim means the previous worker stopped answering MID-FLIGHT — after it may
            # have asked GitHub to merge and before it recorded the answer. For a kind whose
            # duplicate cannot be undone, the outcome must be KNOWN before anything retries:
            # the job parks in unknown_outcome and the reconciler asks the provider.
            if candidate["status"] in {"leased", "running"}:
                from . import durable_operations

                if durable_operations.side_effect_class(candidate["kind"]) == (
                        durable_operations.IRREVERSIBLE):
                    with connection.begin_nested():
                        durable_operations.park_job_unknown_outcome(
                            connection, dict(candidate),
                            {"type": "LeaseLost",
                             "message": "its worker stopped answering mid-operation"},
                            actor=worker_id,
                            cause="the lease expired while the operation was in flight")
                        self.work_orchestration.release_job_slot(
                            connection,
                            project_id=candidate["project_id"],
                            job_id=candidate["id"],
                            allocation_id=candidate["allocation_id"],
                            resource_units=int(candidate["resource_units"] or 1),
                            reason="unknown_outcome_hold",
                        )
                    continue
            # A LAPSED LEASE ON A LIVE BUILD IS NOT A LOST ATTEMPT. The worker's lease is only
            # the queue's view; the build itself executes in an API process that holds the run's
            # claim (run_liveness). When the laptop sleeps, Docker's VM freezes with it, the
            # lease (300 s) runs out during the sleep, and on wake another slot reclaims the job
            # and JOINS the still-live execution — nothing is redone. Counting that reclaim as an
            # attempt made three lid closes deadletter two healthy overnight builds and cancel
            # their live agents ("exited 143"; crun_f7740690, crun_d5d0a6a9, 2026-12-27). Only a
            # build nobody is executing any more spends an attempt or is retired.
            reclaim_alive = (candidate["status"] in {"leased", "running"}
                             and self._reclaimed_build_still_executing(connection, candidate))
            # A RECLAIM PAST ITS LAST ATTEMPT ENDS HERE. Reclaiming an expired lease added an
            # attempt and never compared it with max_attempts, so a job whose every attempt died
            # before it could report (the step endpoint 500'd, the worker's fail() hit a reset
            # connection) was re-leased every five minutes for hours: four CVE builds on the
            # laptop reached attempt 30 of 3 while the console said "Queued" (2026-11-07).
            if (candidate["status"] in {"leased", "running"} and not reclaim_alive
                    and int(candidate["attempt"] or 0) >= int(candidate["max_attempts"] or 1)):
                with connection.begin_nested():
                    self.retire_lost_lease(
                        connection, candidate["id"], actor=worker_id,
                        reason=(f"Every attempt ({candidate['attempt']} of "
                                f"{candidate['max_attempts']}) stopped without reporting back: "
                                "its worker lost the lease each time. BOSS stopped retrying it."))
                continue
            # THE MACHINE IS ASKED BEFORE A HEAVY JOB STARTS (stability spec §4b.2). A queued
            # build costs nothing; a thrashing host slows every build and the control plane
            # with it. A reclaim (its previous holder is gone) is never held back.
            if candidate["status"] not in {"leased", "running"}:
                from . import admission
                if admission.profile_for_job(candidate["kind"]) is not None:
                    # AUTONOMOUS WORK YIELDS. A build the system chose to do (a Metatron
                    # pass, a captain swarm, a shepherd retry — BACKGROUND or lower at
                    # creation) does not take a heavy slot while a person's build is
                    # waiting for one: seven of thirteen builds were a captain's quality
                    # pass while the operator's build sat queued behind them.
                    if self._autonomous_must_yield(connection, candidate, capabilities):
                        continue
                    try:
                        if admission_cap is None:
                            admission_cap = admission.sample()
                        # In a savepoint: a failed statement must not abort the claim.
                        with connection.begin_nested():
                            verdict = admission.admit_job(connection, candidate["kind"],
                                                          cap=admission_cap)
                    except Exception:  # noqa: BLE001 — an unreadable host never blocks work
                        verdict = None
                    if verdict is not None and not verdict.admitted:
                        self._defer_for_host_capacity(connection, candidate, verdict)
                        continue
                    if verdict is not None:
                        self._note_disk_recovered(connection, candidate, verdict)
                        if getattr(verdict, "warning", None):
                            self._note_memory_warning(connection, candidate, verdict)
                elif admission.light_profile_for_job(candidate["kind"]) is not None:
                    # AN AGENT THAT ONLY THINKS IS ADMITTED TOO (BOSSAPP-1512): a workflow's
                    # parallel agent steps run as many at once as the machine has memory for,
                    # and the rest wait queued, saying why — never past memory admission.
                    if light_verdict is None:
                        try:
                            if admission_cap is None:
                                admission_cap = admission.sample()
                            with connection.begin_nested():
                                light_verdict = admission.admit_light_job(
                                    connection, candidate["kind"], cap=admission_cap,
                                    worker=admission.worker_room(worker_memory, worker_id))
                        except Exception:  # noqa: BLE001 — an unreadable host never blocks work
                            light_verdict = False
                    verdict = light_verdict or None
                    if verdict is not None and not verdict.admitted:
                        self._defer_for_host_capacity(
                            connection, candidate, verdict,
                            seconds=admission.LIGHT_DEFER_SECONDS, what="agents")
                        continue
            allocated, allocation_reason = (
                self.work_orchestration.reserve_job_slot(
                    connection,
                    project_id=candidate["project_id"],
                    job_id=candidate["id"],
                    job_kind=candidate["kind"],
                    work_item_id=candidate["work_item_id"],
                    tracker_binding_id=candidate["tracker_binding_id"],
                    allocation_id=candidate["allocation_id"],
                    resource_units=int(candidate["resource_units"] or 1),
                    already_held=candidate["status"] in {"leased", "running"},
                )
            )
            if not allocated:
                self._defer_for_resource_allocation(
                    connection,
                    candidate["project_id"],
                    candidate["id"],
                    candidate["work_item_id"],
                    allocation_reason,
                )
                continue
            budget_policy = self._budget_state_policy_for_job(
                connection,
                candidate["project_id"],
                candidate["task_id"],
                candidate["id"],
                candidate["kind"],
            )
            if budget_policy is not None:
                self.work_orchestration.release_job_slot(
                    connection,
                    project_id=candidate["project_id"],
                    job_id=candidate["id"],
                    allocation_id=candidate["allocation_id"],
                    resource_units=int(candidate["resource_units"] or 1),
                    reason="budget_state_deferred",
                )
                self._defer_for_budget_state(
                    connection,
                    candidate["project_id"],
                    candidate["task_id"],
                    candidate["id"],
                    candidate["kind"],
                    budget_policy,
                )
                continue
            # THE ROLE'S OWN RUN POLICY (BOSSAPP-857): one runaway agent must not take the whole
            # project's envelope. Asked only of a job that names a role whose policy is set; a
            # reclaim (its holder died) is never held back.
            policy_role = None
            if candidate["status"] not in {"leased", "running"}:
                from . import role_run_policy

                policy_role = role_run_policy.role_of(candidate)
                role_policy = (role_run_policy.policy_for(connection, candidate["project_id"],
                                                          policy_role)
                               if policy_role else {})
                if not role_policy:
                    policy_role = None
                else:
                    hold = role_run_policy.hold_for(connection, candidate["project_id"],
                                                    policy_role, candidate["id"], role_policy)
                    if hold is not None:
                        self.work_orchestration.release_job_slot(
                            connection,
                            project_id=candidate["project_id"],
                            job_id=candidate["id"],
                            allocation_id=candidate["allocation_id"],
                            resource_units=int(candidate["resource_units"] or 1),
                            reason="role_run_policy_deferred",
                        )
                        role_run_policy.defer(connection, candidate["id"], hold)
                        continue
            if self._requires_reservation(candidate["kind"], payload):
                reservation_id = self._reservation_id_from_payload(payload)
                reservation = (
                    self.budget.assert_active_reservation(
                        connection, candidate["project_id"], reservation_id
                    )
                    if reservation_id
                    else None
                )
                if not reservation:
                    self.work_orchestration.release_job_slot(
                        connection,
                        project_id=candidate["project_id"],
                        job_id=candidate["id"],
                        allocation_id=candidate["allocation_id"],
                        resource_units=int(candidate["resource_units"] or 1),
                        reason="budget_reservation_missing",
                    )
                    self._cancel_budget_blocked_job(
                        connection,
                        candidate["project_id"],
                        candidate["id"],
                        candidate["task_id"],
                        candidate["kind"],
                        reservation_id,
                    )
                    continue

            if policy_role:
                from . import role_run_policy

                role_run_policy.record_claim(connection, candidate["project_id"], policy_role,
                                             candidate["id"])
            row = connection.execute(
                text(
                    """
                    UPDATE jobs
                    SET status = 'leased',
                        lease_owner = :worker_id,
                        lease_token_hash = :lease_token_hash,
                        -- NEVER A LEASE THAT IS BORN EXPIRED. A claim frozen mid-transaction by a
                        -- host sleep computed its expiry before the sleep and committed after it:
                        -- the reclaim at 20:08:57 was already past its own expiry, and a second
                        -- slot reclaimed the same build five seconds later (job_fdc9edbd,
                        -- 2026-12-27). The TTL counts from when the row is written.
                        lease_expires_at = GREATEST(CAST(:lease_expires_at AS timestamptz),
                                                    clock_timestamp()
                                                    + make_interval(secs => :lease_ttl)),
                        heartbeat_at = :now_utc,
                        attempt = jobs.attempt + :attempt_step,
                        payload = COALESCE(jobs.payload, '{}'::jsonb) - 'takeover_from_epoch',
                        fence_epoch = """ + _NEXT_EPOCH_SQL + """,
                        updated_at = :now_utc
                    WHERE id = :job_id
                    RETURNING
                        id,
                        project_id,
                        task_id,
                        work_item_id,
                        tracker_binding_id,
                        allocation_id,
                        kind,
                        payload,
                        data_boundary,
                        priority_score,
                        workload_class,
                        resource_units,
                        attempt,
                        max_attempts,
                        lease_expires_at,
                        fence_epoch
                    """
                ),
                {
                    "job_id": candidate["id"],
                    "worker_id": worker_id,
                    "lease_token_hash": lease_token_hash,
                    "lease_expires_at": lease_expires_at,
                    "now_utc": current_time,
                    "lease_ttl": int(lease_ttl_seconds),
                    # A join of a live build keeps the attempt where the work actually is.
                    "attempt_step": 0 if (reclaim_alive and int(candidate["attempt"] or 0) > 0)
                    else 1,
                },
            ).mappings().one()

            # OWNERSHIP OF THE RUN CHANGES HANDS HERE TOO (BOSSAPP-986). The run row carries
            # the epoch of the lease that owns it, stamped where the lease is granted —
            # monotonically, so a late write from an older claim can never move it back.
            # run_fencing.claim_run then refuses an executor whose epoch is older than this.
            stamp_run_epoch(connection, row["kind"], row["payload"] or {},
                            int(row["fence_epoch"]))

            event_type = (
                "job.lease_reclaimed"
                if candidate["status"] in {"leased", "running"}
                else "job.leased"
            )
            emit_event(
                connection,
                row["project_id"],
                event_type,
                worker_id,
                "job",
                row["id"],
                {"attempt": row["attempt"], "kind": row["kind"],
                 **({"still_executing": True, "attempt_not_counted": True}
                    if reclaim_alive else {})},
            )
            if row["kind"] == "agent.studio.execute":
                connection.execute(
                    text(
                        "UPDATE agent_studio_runs SET status='leased', "
                        "updated_at=:updated_at WHERE job_id=:job_id"
                    ),
                    {
                        "job_id": row["id"],
                        "updated_at": current_time,
                    },
                )
            leased_payload = self.agent_runtime.attach_to_payload(
                connection,
                row["project_id"],
                job_kind=row["kind"],
                payload=row["payload"] or {},
            )
            return {
                "id": row["id"],
                "project_id": row["project_id"],
                "task_id": row["task_id"],
                "work_item_id": row["work_item_id"],
                "tracker_binding_id": row["tracker_binding_id"],
                "allocation_id": row["allocation_id"],
                "kind": row["kind"],
                "payload": leased_payload,
                "data_boundary": row["data_boundary"],
                "priority_score": (
                    float(row["priority_score"])
                    if row["priority_score"] is not None
                    else None
                ),
                "workload_class": row["workload_class"],
                "resource_units": int(row["resource_units"]),
                "attempt": row["attempt"],
                "max_attempts": row["max_attempts"],
                "lease_token": lease_token,
                "lease_expires_at": row["lease_expires_at"].isoformat(),
                "fence_epoch": int(row["fence_epoch"]),
            }

        return None

    def lease_owned_job(
        self,
        connection: Connection,
        *,
        project_id: str,
        job_id: str,
        worker_id: str,
        lease_ttl_seconds: int,
    ) -> dict[str, Any]:
        """Lease one job this project already queued.

        claim_job takes the next job of a kind in any project. A typed decision
        must not spend under somebody else's lease. Token, TTL, heartbeat, and
        attempt match claim_job.
        """
        if lease_ttl_seconds < 5 or lease_ttl_seconds > 3600:
            raise ValueError("lease_ttl_seconds must be between 5 and 3600.")
        row = connection.execute(
            text(
                """
                SELECT id, project_id, task_id, work_item_id, tracker_binding_id,
                       allocation_id, kind, payload, data_boundary, workload_class,
                       resource_units, status
                FROM jobs
                WHERE id = :job_id AND project_id = :project_id
                FOR UPDATE
                """
            ),
            {"job_id": job_id, "project_id": project_id},
        ).mappings().first()
        if not row:
            raise LeaseNotFoundError("Job not found.")
        if row["status"] not in {"queued", "failed_retryable"}:
            raise LeaseNotFoundError(f"Job is {row['status']}.")
        allocated, allocation_reason = self.work_orchestration.reserve_job_slot(
            connection,
            project_id=project_id,
            job_id=job_id,
            job_kind=row["kind"],
            work_item_id=row["work_item_id"],
            tracker_binding_id=row["tracker_binding_id"],
            allocation_id=row["allocation_id"],
            resource_units=int(row["resource_units"] or 1),
            already_held=False,
        )
        if not allocated:
            raise JobDeferredError(allocation_reason)
        policy = self._budget_state_policy_for_job(
            connection, project_id, row["task_id"], job_id, row["kind"],
        )
        if policy is not None:
            self.work_orchestration.release_job_slot(
                connection,
                project_id=project_id,
                job_id=job_id,
                allocation_id=row["allocation_id"],
                resource_units=int(row["resource_units"] or 1),
                reason="budget_state_deferred",
            )
            connection.execute(
                text(
                    """
                    UPDATE jobs
                    SET status = 'cancelled',
                        last_error = CAST(:last_error AS JSONB),
                        updated_at = :updated_at
                    WHERE id = :job_id
                    """
                ),
                {
                    "job_id": job_id,
                    "last_error": json.dumps({"reason": policy.get("reason")}),
                    "updated_at": now_utc(),
                },
            )
            raise JobDeferredError(str(policy.get("reason") or "budget_deferred"))

        current_time = now_utc()
        lease_token = f"lease_{uuid4().hex}"
        lease_expires_at = current_time + timedelta(seconds=lease_ttl_seconds)
        updated = connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'leased',
                    lease_owner = :worker_id,
                    lease_token_hash = :lease_token_hash,
                    lease_expires_at = :lease_expires_at,
                    heartbeat_at = :now_utc,
                    attempt = jobs.attempt + 1,
                    payload = COALESCE(jobs.payload, '{}'::jsonb) - 'takeover_from_epoch',
                    fence_epoch = """ + _NEXT_EPOCH_SQL + """,
                    updated_at = :now_utc
                WHERE id = :job_id
                RETURNING id, kind, payload, data_boundary, workload_class,
                          allocation_id, attempt, fence_epoch
                """
            ),
            {
                "job_id": job_id,
                "worker_id": worker_id,
                "lease_token_hash": self._hash_token(lease_token),
                "lease_expires_at": lease_expires_at,
                "now_utc": current_time,
            },
        ).mappings().one()
        stamp_run_epoch(connection, updated["kind"], updated["payload"] or {},
                        int(updated["fence_epoch"]))
        emit_event(
            connection,
            project_id,
            "job.leased",
            worker_id,
            "job",
            job_id,
            {"attempt": updated["attempt"], "kind": updated["kind"]},
        )
        payload = updated["payload"] or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        return {
            "id": updated["id"],
            "project_id": project_id,
            "kind": updated["kind"],
            "payload": payload,
            "data_boundary": updated["data_boundary"],
            "workload_class": updated["workload_class"],
            "allocation_id": updated["allocation_id"],
            "attempt": int(updated["attempt"]),
            "lease_token": lease_token,
            "lease_expires_at": lease_expires_at.isoformat(),
            "fence_epoch": int(updated["fence_epoch"]),
        }

    def heartbeat(
        self,
        connection: Connection,
        worker_id: str,
        job_id: str,
        lease_token: str,
        lease_ttl_seconds: int,
        handing_back: bool = False,
    ) -> dict[str, Any]:
        current_time = now_utc()
        lease_expires_at = current_time + timedelta(seconds=lease_ttl_seconds)
        row = self._load_leased_job_for_update(connection, worker_id, job_id, lease_token,
                                               allow_expired=handing_back)
        if row["lease_expires_at"] <= current_time and not handing_back:
            raise LeaseNotFoundError("Lease has expired.")
        if handing_back:
            # A DEPLOY IS NOT THE JOB'S FAILURE. The stopping worker shortens its lease so the job
            # is reclaimed in seconds, and reclaiming it adds an attempt — so two deploys during
            # one long build used two of its three attempts, and a third would have deadlettered
            # work that never failed (boss-1, 2026-10-02). Give the attempt back now; the
            # reclaim's increment then leaves the count where the work actually is.
            connection.execute(
                text("UPDATE jobs SET attempt = GREATEST(attempt - 1, 0) WHERE id = :job_id"),
                {"job_id": job_id},
            )
            emit_event(connection, row["project_id"], "job.handed_back", worker_id, "job",
                       job_id, {"reason": "worker stopping", "attempt_not_counted": True})

        next_status = "running" if row["status"] == "leased" else row["status"]
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = :status,
                    heartbeat_at = :heartbeat_at,
                    lease_expires_at = :lease_expires_at,
                    updated_at = :updated_at
                WHERE id = :job_id
                """
            ),
            {
                "status": next_status,
                "heartbeat_at": current_time,
                "lease_expires_at": lease_expires_at,
                "updated_at": current_time,
                "job_id": job_id,
            },
        )
        if not handing_back:
            self._renew_own_reservations(connection, row["project_id"], job_id, current_time)
        if row["kind"] == "agent.studio.execute":
            connection.execute(
                text(
                    "UPDATE agent_studio_runs SET status=:status, "
                    "updated_at=:updated_at WHERE job_id=:job_id"
                ),
                {
                    "status": next_status,
                    "updated_at": current_time,
                    "job_id": job_id,
                },
            )
        emit_event(
            connection,
            row["project_id"],
            "job.heartbeat",
            worker_id,
            "job",
            job_id,
            {"status": next_status},
        )
        return {
            "job_id": job_id,
            "status": next_status,
            "lease_expires_at": lease_expires_at.isoformat(),
        }

    def complete(
        self,
        connection: Connection,
        worker_id: str,
        job_id: str,
        lease_token: str,
        result: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        row = self._load_leased_job_for_update(connection, worker_id, job_id, lease_token,
                                               allow_expired=True)
        project_id = row["project_id"]
        result = result or {}
        proof = self._validate_completion_proof(row, worker_id, result)
        if proof["disposition"] == "rejected":
            timestamp = now_utc()
            connection.execute(
                text(
                    """
                    UPDATE jobs
                    SET last_error = CAST(:last_error AS JSONB),
                        heartbeat_at = :heartbeat_at,
                        updated_at = :updated_at
                    WHERE id = :job_id
                    """
                ),
                {
                    "job_id": job_id,
                    "last_error": json.dumps(
                        {
                            "code": "completion_proof_rejected",
                            "reasons": proof["reasons"],
                        }
                    ),
                    "heartbeat_at": timestamp,
                    "updated_at": timestamp,
                },
            )
            emit_event(
                connection,
                project_id,
                "job.completion_proof_rejected",
                worker_id,
                "job",
                job_id,
                {"reasons": proof["reasons"]},
            )
            return {
                "job_id": job_id,
                "status": "verification_pending",
                "proof_disposition": "rejected",
                "proof_rejection_reasons": proof["reasons"],
            }

        proof_artifact_id = None
        if proof["disposition"] == "accepted":
            proof_artifact_id = create_artifact(
                connection,
                self.settings,
                project_id,
                row.get("task_id"),
                "job_completion_proof",
                f"Completion proof for job {job_id}",
                {
                    "job_id": job_id,
                    "job_kind": row["kind"],
                    "worker_id": worker_id,
                    "contract": proof["contract"],
                    "proof": proof["proof"],
                    "disposition": "accepted",
                },
                created_by_job_id=job_id,
                data_boundary=row.get("data_boundary"),
            )
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'succeeded',
                    lease_owner = NULL,
                    lease_token_hash = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    last_error = '{}'::jsonb,
                    updated_at = :updated_at
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id, "updated_at": now_utc()},
        )
        self.work_orchestration.release_job_slot(
            connection,
            project_id=project_id,
            job_id=job_id,
            allocation_id=row.get("allocation_id"),
            resource_units=int(row.get("resource_units") or 1),
            reason="job_succeeded",
        )

        extras = self._finalize_success(
            connection,
            row,
            result,
        )
        extras["proof_disposition"] = proof["disposition"]
        if proof_artifact_id:
            extras["proof_artifact_id"] = proof_artifact_id
        emit_event(
            connection,
            project_id,
            "job.succeeded",
            worker_id,
            "job",
            job_id,
            {"kind": row["kind"], **extras},
        )
        return {"job_id": job_id, "status": "succeeded", **extras}

    def _validate_completion_proof(
        self,
        job_row: dict[str, Any],
        worker_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate an opt-in contract without granting an unchecked success state."""
        payload = job_row.get("payload") or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        contract = payload.get("completion_contract")
        if not contract:
            return {"disposition": "not_required", "reasons": []}
        if not isinstance(contract, dict):
            return {
                "disposition": "rejected",
                "reasons": ["completion_contract must be an object."],
            }

        reasons: list[str] = []
        for field in contract.get("required_result_fields") or []:
            if field not in result or result[field] in (None, ""):
                reasons.append(f"Missing required result field: {field}.")
        proof = result.get("completion_proof")
        if not isinstance(proof, dict):
            reasons.append("completion_proof is required.")
            proof = {}
        evidence_refs = proof.get("evidence_refs")
        if not isinstance(evidence_refs, list) or not all(
            isinstance(ref, str) and ref.strip() for ref in evidence_refs
        ):
            reasons.append("completion_proof.evidence_refs must be non-empty strings.")
        elif len(evidence_refs) < int(contract.get("min_evidence_refs") or 1):
            reasons.append("completion_proof does not include enough evidence references.")
        verifier_actor = proof.get("verifier_actor")
        if not isinstance(verifier_actor, str) or not verifier_actor.strip():
            reasons.append("completion_proof.verifier_actor is required.")
        elif contract.get("independent_verifier_required", True) and verifier_actor == worker_id:
            reasons.append(
                "completion_proof.verifier_actor must differ from the completing worker."
            )
        if proof.get("disposition") != "verified":
            reasons.append("completion_proof.disposition must be 'verified'.")
        if reasons:
            return {"disposition": "rejected", "reasons": reasons}
        return {
            "disposition": "accepted",
            "reasons": [],
            "contract": contract,
            "proof": proof,
        }

    def fail(
        self,
        connection: Connection,
        worker_id: str,
        job_id: str,
        lease_token: str,
        error: dict[str, Any],
        retryable: bool,
        retry_delay_seconds: int,
    ) -> dict[str, Any]:
        row = self._load_leased_job_for_update(connection, worker_id, job_id, lease_token,
                                               allow_expired=True)
        project_id = row["project_id"]
        current_time = now_utc()

        # AN IRREVERSIBLE EFFECT WITH AN AMBIGUOUS FAILURE IS NEVER RETRIED BLIND
        # (BOSSAPP-986). A timeout or a dropped connection mid-call means the merge, the
        # delete, the delivery MAY have happened. Whatever the worker thinks about
        # retryability, the job parks in unknown_outcome and the reconciler asks the provider
        # first; only a KNOWN outcome releases it (to a safe retry) or ends it.
        from . import durable_operations

        if durable_operations.must_park_unknown(row["kind"], error):
            held = durable_operations.park_job_unknown_outcome(
                connection, dict(row), error, actor=worker_id,
                cause=str(error.get("message") or error.get("type") or "ambiguous failure")[:200])
            self.work_orchestration.release_job_slot(
                connection,
                project_id=project_id,
                job_id=job_id,
                allocation_id=row.get("allocation_id"),
                resource_units=int(row.get("resource_units") or 1),
                reason="unknown_outcome_hold",
            )
            return held

        # THE ENVIRONMENT IS NOT THE WORK (environment_blockers, BOSSAPP-1561): parked with its
        # attempt handed back, woken the moment the blocker clears — never dead-lettered for it.
        # A build parks itself at its stage boundary (park_build); a chat turn has a person
        # waiting on it and says the plain reason there (model_failures.explain_turn_failure).
        if not str(row["kind"]).startswith(("code.task", "agent.")):
            from . import environment_blockers

            # No probe inside this transaction (readings only); a login/limit/outage counts
            # only when the failure names BOSS's own model source.
            blocker = environment_blockers.classify(
                str((error or {}).get("message") or (error or {}).get("error") or ""),
                source_id=(error or {}).get("source_id") or None, connection=connection)
            if blocker is not None:
                prior = connection.execute(text("SELECT last_error FROM jobs WHERE id = :id"),
                                           {"id": job_id}).scalar()
                parked, refused = environment_blockers.park_job(connection, self, dict(row),
                                                                blocker, prior)
                if parked is not None:
                    return parked
                error = {**(error or {}), "message": f"{refused} ({(error or {}).get('message') or ''})"}
                if refused.startswith("Waited"):
                    retryable = False

        if retryable and int(row["attempt"]) < int(row["max_attempts"]):
            next_run_after = current_time + timedelta(seconds=retry_delay_seconds)
            connection.execute(
                text(
                    """
                    UPDATE jobs
                    SET status = 'failed_retryable',
                        lease_owner = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at = NULL,
                        heartbeat_at = NULL,
                        last_error = CAST(:last_error AS JSONB),
                        run_after = :run_after,
                        updated_at = :updated_at
                    WHERE id = :job_id
                    """
                ),
                {
                    "job_id": job_id,
                    "last_error": json.dumps(error),
                    "run_after": next_run_after,
                    "updated_at": current_time,
                },
            )
            self.work_orchestration.release_job_slot(
                connection,
                project_id=project_id,
                job_id=job_id,
                allocation_id=row.get("allocation_id"),
                resource_units=int(row.get("resource_units") or 1),
                reason="job_retry_scheduled",
            )
            emit_event(
                connection,
                project_id,
                "job.failed_retryable",
                worker_id,
                "job",
                job_id,
                {
                    "attempt": row["attempt"],
                    "max_attempts": row["max_attempts"],
                    "run_after": next_run_after.isoformat(),
                },
            )
            self._mark_related_message_retrying(
                connection, row, retry_delay_seconds
            )
            self._mark_agent_system_failure(
                connection, row, error, terminal=False, actor=worker_id
            )
            return {
                "job_id": job_id,
                "status": "failed_retryable",
                "run_after": next_run_after.isoformat(),
                "deadletter_id": None,
            }

        return self._deadletter(connection, row, error, actor=worker_id)

    def _deadletter(self, connection: Connection, row: Any, error: dict[str, Any], *,
                    actor: str) -> dict[str, Any]:
        """The one terminal path for a job: failed_final -> a deadletter row -> deadlettered,
        and the run it carried (build, discovery, deploy) is told, in words."""
        row = dict(row)
        job_id = row["id"]
        project_id = row["project_id"]
        current_time = now_utc()
        worker_id = actor
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'failed_final',
                    lease_owner = NULL,
                    lease_token_hash = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    last_error = CAST(:last_error AS JSONB),
                    updated_at = :updated_at
                WHERE id = :job_id
                """
            ),
            {
                "job_id": job_id,
                "last_error": json.dumps(error),
                "updated_at": current_time,
            },
        )
        self.work_orchestration.release_job_slot(
            connection,
            project_id=project_id,
            job_id=job_id,
            allocation_id=row.get("allocation_id"),
            resource_units=int(row.get("resource_units") or 1),
            reason="job_failed_final",
        )
        emit_event(
            connection,
            project_id,
            "job.failed_final",
            worker_id,
            "job",
            job_id,
            {"attempt": row["attempt"], "max_attempts": row["max_attempts"]},
        )
        deadletter_id = make_id("dlq")
        connection.execute(
            text(
                """
                INSERT INTO deadletters (id, project_id, source_kind, source_id, reason, payload)
                VALUES (
                    :id, :project_id, 'job', :source_id, :reason, CAST(:payload AS JSONB)
                )
                """
            ),
            {
                "id": deadletter_id,
                "project_id": project_id,
                "source_id": job_id,
                "reason": error.get("message", "job failed"),
                "payload": json.dumps(error),
            },
        )
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'deadlettered',
                    updated_at = :updated_at
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id, "updated_at": current_time},
        )
        emit_event(
            connection,
            project_id,
            "job.deadlettered",
            worker_id,
            "job",
            job_id,
            {"deadletter_id": deadletter_id},
        )
        self._mark_related_message_deadlettered(connection, row, deadletter_id)
        self._mark_agent_system_failure(
            connection, row, error, terminal=True, actor=worker_id
        )
        self._mark_related_code_task_failed(connection, row, error, actor=worker_id)
        self._mark_related_discovery_failed(connection, row, error, actor=worker_id)
        if row.get("kind") == "deployment.stack_apply":
            # A deployment whose apply job died must not sit at `running` forever.
            from .stack_deploy import fail_for_deadlettered_job

            fail_for_deadlettered_job(connection, dict(row), error, self.settings)
        if row.get("kind") == "deployment.host_apply":
            # Same for a governed host deployment: fail the run in words, close its ChangeSet.
            from .governed_host_deploy import fail_for_deadlettered_job as fail_host_run

            fail_host_run(connection, dict(row), error, self.settings)
        if row.get("kind") == "github.pull_request.merge":
            # An approved merge whose job died must never sit silent (BOSSAPP-982): the person
            # approved, the API answered "approved", and nothing said the merge then failed.
            # The failure goes on the decision, reopened so Merge is a visible retry.
            from .merge_failures import on_job_deadlettered

            try:
                on_job_deadlettered(connection, dict(row), error)
            except Exception:  # noqa: BLE001 — the deadletter record itself must stand
                import logging

                logging.getLogger(__name__).warning(
                    "could not mark the merge decision for deadlettered job %s",
                    job_id, exc_info=True)
        return {
            "job_id": job_id,
            "status": "deadlettered",
            "run_after": None,
            "deadletter_id": deadletter_id,
        }

    def _mark_related_discovery_failed(
        self,
        connection: Connection,
        row: dict[str, Any],
        error: dict[str, Any],
        *,
        actor: str,
    ) -> None:
        """A deadlettered discovery.run job fails its discovery, with the reason in words.

        When the API refused the worker (409) the job deadlettered and the discovery stayed
        `running` at phase "queued": the Discovery page showed nothing wrong and a workflow
        waiting on its research waited forever. Only while this job is still the run's job, so
        a newer job queued for the same run is not undone. `failed_by_job` lets a requeue of
        this deadletter resume the same run (discovery_service.execute_discovery_job).
        """
        if row.get("kind") != "discovery.run":
            return
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        run_id = job_run_id(row["kind"], payload) or ""
        if not run_id:
            return
        from .model_failures import explain

        said = explain(error.get("message", ""), source_id="anthropic_claude_code")
        changed = connection.execute(
            text(
                """
                UPDATE discovery_runs
                SET status = 'failed', error = :error,
                    state = state || jsonb_build_object('failed_by_job', CAST(:job AS text),
                                                        'job_error', CAST(:raw AS text)),
                    updated_at = now()
                WHERE id = :run_id AND project_id = :project AND status = 'running' AND state->>'job_id' = :job
                """
            ),
            {"run_id": run_id, "project": row["project_id"], "job": row["id"], "raw": str(error.get("message", ""))[:1000],
             "error": f"Its worker job stopped. {said['headline']} {said['action']}"[:1000]},
        ).rowcount
        if changed:
            emit_event(connection, row["project_id"], "discovery.failed", actor,
                       "discovery_run", run_id,
                       {"reason": "job_deadlettered", "job_id": row["id"], "kind": said["kind"]})

    def _mark_related_code_task_failed(
        self,
        connection: Connection,
        row: dict[str, Any],
        error: dict[str, Any],
        *,
        actor: str,
    ) -> None:
        """Keep the code-task run truthful when its driving job deadletters.

        Without this, a `code.task` job that dies terminally (e.g. the step
        endpoint 500s on a config error) leaves the run stuck at
        status='running' phase='queued' forever — invisible failure in the
        console. Mirror the terminal job state onto the run."""
        if row.get("kind") != "code.task":
            return
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return
        run_id = payload.get("run_id")
        if not run_id:
            return
        message = str(error.get("message") or "job deadlettered")[:500]
        updated = connection.execute(
            text(
                """
                UPDATE code_task_runs
                SET status = 'failed',
                    error = :error,
                    updated_at = :updated_at
                WHERE id = :run_id
                  AND status NOT IN ('completed', 'failed', 'cancelled')
                """
            ),
            {"run_id": run_id, "error": message, "updated_at": now_utc()},
        )
        if updated.rowcount:
            emit_event(
                connection,
                row["project_id"],
                "code_task.failed",
                actor,
                "code_task_run",
                run_id,
                {"reason": "job_deadlettered", "job_id": row.get("id"), "error": message},
            )

    def _load_leased_job_for_update(
        self,
        connection: Connection,
        worker_id: str,
        job_id: str,
        lease_token: str,
        *,
        allow_expired: bool = False,
    ):
        row = connection.execute(
            text(
                """
                SELECT id, project_id, task_id, work_item_id, tracker_binding_id,
                       allocation_id, kind, payload, status, attempt, max_attempts,
                       data_boundary, workload_class, resource_units, lease_owner,
                       lease_token_hash, lease_expires_at, fence_epoch
                FROM jobs
                WHERE id = :job_id
                FOR UPDATE
                """
            ),
            {"job_id": job_id},
        ).mappings().first()
        if not row:
            raise LeaseNotFoundError("Job not found.")
        if row["lease_owner"] != worker_id:
            raise LeaseNotFoundError("Job lease is owned by another worker.")
        if row["lease_token_hash"] != self._hash_token(lease_token):
            raise LeaseNotFoundError("Lease token is invalid.")
        if row["status"] not in ("leased", "running"):
            raise LeaseNotFoundError("Job is not actively leased.")
        # AN EXPIRED LEASE NOBODY TOOK IS STILL OURS TO SETTLE. Owner and token still match and
        # the job is still leased/running, so no other worker has reclaimed it (a reclaim
        # rewrites both, under this same row lock). Refusing the completion here (409) threw
        # away finished work: the job sat until the reclaimer re-ran it from the top. Settling
        # (complete, fail, hand back) accepts it; anything that does new work under the lease
        # (heartbeat, require_active_lease) still refuses.
        if row["lease_expires_at"] <= now_utc() and not allow_expired:
            raise LeaseNotFoundError("Lease has expired.")
        return row

    #: A lease this long past its expiry with nobody reclaiming it is not coming back: its
    #: holder (a worker slot, an API thread running a setup proof) is gone. Heartbeats renew a
    #: lease every minute or two, so an hour is far past any live holder.
    ABANDONED_LEASE_MINUTES = 60

    @staticmethod
    def _reclaimed_build_still_executing(connection: Connection, job: Any) -> bool:
        """Is the build behind this expired code.task lease still executing (its API process
        holds the run's claim and is alive, or a boss-runner reports its turn alive)?

        The ONE liveness rule remedies already use (run_liveness.executing_now). False for any
        other kind, a job that names no run, or an unreadable answer: no proof of life is
        treated as dead, which is the pre-existing (attempt-counting) path."""
        if job.get("kind") != "code.task":
            return False
        payload = job.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return False
        run_id = payload.get("run_id") if isinstance(payload, dict) else None
        if not run_id:
            return False
        from . import run_liveness

        try:
            with connection.begin_nested():
                return bool(run_liveness.executing_now(connection, str(run_id)))
        except Exception:  # noqa: BLE001 — no answer is not proof of life
            return False

    def retire_lost_lease(self, connection: Connection, job_id: str, *, actor: str,
                          reason: str) -> Optional[dict[str, Any]]:
        """End a job whose lease expired and whose attempts are spent: the same terminal path a
        reported failure takes (deadletter row, slot released, its build marked failed in
        words). Only while it is still leased/running and expired; anything else is left alone."""
        row = connection.execute(text(
            """
            SELECT id, project_id, task_id, work_item_id, tracker_binding_id, allocation_id,
                   kind, payload, status, attempt, max_attempts, data_boundary, workload_class,
                   resource_units, lease_owner, lease_expires_at, heartbeat_at, last_error
            FROM jobs WHERE id = :id AND status IN ('leased', 'running')
              AND lease_expires_at <= :now
            FOR UPDATE SKIP LOCKED
            """), {"id": job_id, "now": now_utc()}).mappings().first()
        if not row:
            return None
        last = row.get("last_error") or {}
        if isinstance(last, str):
            try:
                last = json.loads(last)
            except ValueError:
                last = {"message": last}
        error = {"type": "LeaseLost", "code": "lease_lost", "message": reason[:500],
                 "attempt": int(row["attempt"] or 0), "max_attempts": int(row["max_attempts"] or 0),
                 "lease_owner": row.get("lease_owner"),
                 "previous_error": (last.get("message") if isinstance(last, dict) else None),
                 # Every attempt was lost while an OLDER BOSS ran (its lease ran out before this
                 # process started): the stuck-work Shepherd may try it once on this version.
                 "lost_on_older_boss": bool((row["heartbeat_at"] or row["lease_expires_at"])
                                            and (row["heartbeat_at"] or row["lease_expires_at"])
                                            <= PROCESS_STARTED_AT)}
        return self._deadletter(connection, row, error, actor=actor)

    def reap_lost_leases(self, connection: Connection, *, actor: str = "reaper",
                         minutes: Optional[int] = None) -> dict[str, int]:
        """Every job whose lease ran out long ago and nobody took back: spent attempts are
        retired (deadlettered, its run told why); the rest go back to the queue. Covers kinds no
        worker leases (a setup proof run in an API thread, an architecture draft from a worker
        id that no longer exists), which claim_job never sees."""
        horizon = now_utc() - timedelta(minutes=minutes or self.ABANDONED_LEASE_MINUTES)
        rows = connection.execute(text(
            "SELECT id, project_id, kind, attempt, max_attempts, lease_owner, lease_expires_at FROM jobs "
            "WHERE status IN ('leased', 'running') AND lease_expires_at < :h "
            "ORDER BY lease_expires_at LIMIT 200"), {"h": horizon}).mappings().all()
        out = {"retired": 0, "requeued": 0, "held_unknown": 0}
        for r in rows:
            silent = int((now_utc() - r["lease_expires_at"]).total_seconds() // 60)
            if self._readopt_runner_turn(connection, r, actor=actor, silent=silent):
                out["readopted"] = out.get("readopted", 0) + 1
                continue
            with connection.begin_nested():
                # The same rule as the claim path (BOSSAPP-986): an irreversible effect whose
                # holder vanished mid-flight is parked for reconciliation, never requeued blind
                # and never declared failed — either claim could be a lie until the provider
                # answers. Row re-read under lock inside the helper's own UPDATE.
                from . import durable_operations

                if durable_operations.side_effect_class(r["kind"]) == (
                        durable_operations.IRREVERSIBLE):
                    full = connection.execute(text(
                        "SELECT id, project_id, kind, payload, attempt, max_attempts, "
                        "allocation_id, resource_units FROM jobs WHERE id = :id "
                        "AND status IN ('leased', 'running') AND lease_expires_at < :h "
                        "FOR UPDATE SKIP LOCKED"),
                        {"id": r["id"], "h": horizon}).mappings().first()
                    if full:
                        durable_operations.park_job_unknown_outcome(
                            connection, dict(full),
                            {"type": "LeaseLost",
                             "message": "its worker stopped answering mid-operation"},
                            actor=actor,
                            cause=f"the lease was abandoned for {silent} min mid-operation")
                        self.work_orchestration.release_job_slot(
                            connection, project_id=full["project_id"], job_id=full["id"],
                            allocation_id=full.get("allocation_id"),
                            resource_units=int(full.get("resource_units") or 1),
                            reason="unknown_outcome_hold")
                        out["held_unknown"] += 1
                    continue
                if int(r["attempt"] or 0) >= int(r["max_attempts"] or 1):
                    done = self.retire_lost_lease(
                        connection, r["id"], actor=actor,
                        reason=(f"Its {r['kind']} job lost its holder ({r['lease_owner'] or 'no one'}) "
                                f"and nobody took it back for {silent} min; all "
                                f"{r['max_attempts']} attempt(s) are spent, so BOSS ended it."))
                    out["retired"] += 1 if done else 0
                else:
                    moved = connection.execute(text(
                        "UPDATE jobs SET status = 'queued', lease_owner = NULL, "
                        "lease_token_hash = NULL, lease_expires_at = NULL, heartbeat_at = NULL, "
                        "run_after = now(), updated_at = now() WHERE id = :id "
                        "AND status IN ('leased', 'running') AND lease_expires_at < :h"),
                        {"id": r["id"], "h": horizon}).rowcount
                    if moved:
                        out["requeued"] += 1
                        emit_event(connection, r["project_id"], "job.requeued_lost_lease", actor, "job",
                                   r["id"], {"kind": r["kind"], "silent_minutes": silent})
        return out

    def _readopt_runner_turn(self, connection: Connection, r: Any, *, actor: str, silent: int) -> bool:
        """BOSSAPP-828: before a lost lease is retired or requeued blind, ask the runner registry.
        A code task whose turn a boss-runner still owns and reports alive is RE-ADOPTED: its job
        goes back to the queue WITHOUT spending the attempt the lost lease took (defer_leased's
        rule), and the stage that picks it up re-attaches to the live turn instead of re-running.
        Never for any other kind, and never when nothing is alive (False: the usual path)."""
        if r["kind"] != "code.task":
            return False
        run_id = connection.execute(text("SELECT payload->>'run_id' FROM jobs WHERE id = :id"),
                                    {"id": r["id"]}).scalar()
        if not run_id:
            return False
        from . import runner_registry

        turn = runner_registry.live_session(connection, str(run_id))
        if turn is None:
            # THE SAME FOR A BUILD AN API PROCESS STILL EXECUTES: a host that slept longer than
            # the reap horizon (an hour with the lid closed) left the lease long expired, but the
            # build woke with the host and carries on. Re-queued without the attempt; the
            # redelivery joins the live execution (run_liveness.run_once).
            from . import run_liveness

            try:
                with connection.begin_nested():
                    alive = bool(run_liveness.executing(connection, str(run_id)))
            except Exception:  # noqa: BLE001 — no answer is not proof of life
                alive = False
            if not alive:
                return False
            turn = {"session_id": None, "runner_id": None, "seq": 0}
        moved = connection.execute(text(
            "UPDATE jobs SET status = 'queued', lease_owner = NULL, lease_token_hash = NULL, "
            "lease_expires_at = NULL, heartbeat_at = NULL, attempt = GREATEST(jobs.attempt - 1, 0), "
            "run_after = now(), updated_at = now() WHERE id = :id AND status IN ('leased', 'running')"),
            {"id": r["id"]}).rowcount
        if moved:
            emit_event(connection, r["project_id"], "job.readopted_runner", actor, "job", r["id"],
                       {"kind": r["kind"], "run_id": str(run_id), "runner_session": turn["session_id"],
                        "runner_id": turn["runner_id"], "acked_seq": int(turn["seq"] or 0),
                        "silent_minutes": silent,
                        "executing_in_api": turn["session_id"] is None})
        return bool(moved)

    def close_abandoned(
        self,
        connection: Connection,
        job_id: str,
        *,
        actor: str,
        succeeded: bool,
        reason: str,
    ) -> Optional[dict[str, Any]]:
        """Close a single-call job whose worker lost its lease, once its call is settled.

        Only for ModelGatewayService.settle_retained_invocation, which has already proved the
        job was not taken by another worker. A job no longer leased or running is left alone.
        """
        row = connection.execute(
            text(
                """
                UPDATE jobs
                SET status = :status, lease_owner = NULL, lease_token_hash = NULL,
                    lease_expires_at = NULL, heartbeat_at = NULL,
                    last_error = CAST(:last_error AS JSONB), updated_at = :updated_at
                WHERE id = :job_id AND status IN ('leased', 'running')
                RETURNING id, project_id, kind, allocation_id, resource_units
                """
            ),
            {"job_id": job_id, "status": "succeeded" if succeeded else "deadlettered",
             "last_error": json.dumps({} if succeeded else {"message": reason[:500]}),
             "updated_at": now_utc()},
        ).mappings().first()
        if not row:
            return None
        self.work_orchestration.release_job_slot(
            connection, project_id=row["project_id"], job_id=job_id,
            allocation_id=row.get("allocation_id"),
            resource_units=int(row.get("resource_units") or 1),
            reason="job_succeeded" if succeeded else "job_failed_final",
        )
        emit_event(connection, row["project_id"],
                   "job.succeeded" if succeeded else "job.deadlettered", actor, "job", job_id,
                   {"kind": row["kind"], "reason": reason})
        return dict(row)

    def require_active_lease(
        self,
        connection: Connection,
        worker_id: str,
        job_id: str,
        lease_token: str,
    ) -> dict[str, Any]:
        """Validate a worker lease before a side-effecting job endpoint runs."""
        return dict(
            self._load_leased_job_for_update(
                connection, worker_id, job_id, lease_token
            )
        )

    def defer_leased(
        self,
        connection: Connection,
        worker_id: str,
        job_id: str,
        lease_token: str,
        *,
        delay_seconds: int,
        reason: str,
        message: str,
    ) -> dict[str, Any]:
        """Hand a leased job back to the queue WITHOUT spending an attempt.

        For a job that is not failing but waiting on something it does not own — a target
        another deployment is still writing. Retrying it as a failure would deadletter a
        perfectly good job after a few backoffs, long before the thing it waits on finishes.
        The attempt the lease took is given back, so waiting is free however long it lasts.
        """
        row = self._load_leased_job_for_update(connection, worker_id, job_id, lease_token)
        run_after = now_utc() + timedelta(seconds=max(1, int(delay_seconds)))
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'queued',
                    attempt = GREATEST(jobs.attempt - 1, 0),
                    lease_owner = NULL,
                    lease_token_hash = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    run_after = :run_after,
                    last_error = CAST(:last_error AS JSONB),
                    updated_at = now()
                WHERE id = :job_id
                """
            ),
            {
                "job_id": job_id,
                "run_after": run_after,
                "last_error": json.dumps({"code": reason, "message": message}),
            },
        )
        self.work_orchestration.release_job_slot(
            connection,
            project_id=row["project_id"],
            job_id=job_id,
            allocation_id=row.get("allocation_id"),
            resource_units=int(row.get("resource_units") or 1),
            reason=reason,
        )
        emit_event(
            connection,
            row["project_id"],
            "job.deferred",
            worker_id,
            "job",
            job_id,
            {"reason": reason, "message": message, "run_after": run_after.isoformat()},
        )
        return {"job_id": job_id, "status": "queued", "run_after": run_after.isoformat()}

    def refund_rejoined_attempt(
        self,
        connection: Connection,
        job_id: str,
        lease_token: str,
    ) -> bool:
        """A REJOIN IS NOT AN ATTEMPT (build_host, Phase 0b-A). This lease's request joined a
        build still running in a build host: the attempt was spent only because the API that
        started the build went away (a restart, an upgrade), not because the build failed. Give
        it back, once for this lease; the job keeps its lease. True when one was given back."""
        if not job_id or not lease_token:
            return False
        row = connection.execute(
            text(
                """
                UPDATE jobs SET attempt = GREATEST(jobs.attempt - 1, 0), updated_at = now()
                WHERE id = :job_id AND lease_token_hash = :h
                  AND status IN ('leased', 'running') AND jobs.attempt > 0
                RETURNING project_id, kind, attempt
                """
            ),
            {"job_id": job_id, "h": self._hash_token(lease_token)},
        ).mappings().first()
        if row is None:
            return False
        emit_event(connection, row["project_id"], "job.rejoined", "boss", "job", job_id,
                   {"kind": row["kind"], "attempt": int(row["attempt"]),
                    "reason": "joined a build still running in its build host; the "
                              "attempt the redelivery took is given back"})
        return True

    def _finalize_success(
        self,
        connection: Connection,
        job_row,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        if job_row["kind"] in {"openai.plan", "agent.resume"}:
            return {
                "artifact_id": result.get("artifact_id"),
                "decision_id": result.get("decision_id"),
                "receipt_id": result.get("receipt_id"),
            }

        if job_row["kind"] == "work_tracker.issue.sync":
            binding = result.get("binding") or {}
            self._record_delivery_presence(
                connection,
                job_row,
                result,
                provider="plane",
                event_kind="issue.status",
                status="synced",
                summary=(
                    f"Work item synced to "
                    f"{binding.get('external_key') or 'Plane'}."
                ),
                external_url=binding.get("external_url"),
            )
            return {
                "receipt_id": result.get("receipt_id"),
                "binding_id": binding.get("id"),
                "external_issue_id": binding.get("external_issue_id"),
                "external_key": binding.get("external_key"),
                "external_url": binding.get("external_url"),
            }

        if job_row["kind"] in {"software_factory.propose_pr", "github.pull_request"}:
            self._record_delivery_presence(
                connection,
                job_row,
                result,
                provider="github",
                event_kind="pull_request.status",
                status="open" if result.get("pull_request_url") else "completed",
                summary=(
                    f"Pull request opened: {result.get('pull_request_url')}"
                    if result.get("pull_request_url")
                    else "GitHub change proposal completed without a pull request URL."
                ),
                external_url=result.get("pull_request_url"),
            )
            return {
                "artifact_id": result.get("artifact_id"),
                "diff_artifact_id": result.get("diff_artifact_id"),
                "test_report_artifact_id": result.get("test_report_artifact_id"),
                "security_review_artifact_id": result.get(
                    "security_review_artifact_id"
                ),
                "release_go_no_go_artifact_id": result.get(
                    "release_go_no_go_artifact_id"
                ),
                "decision_id": result.get("decision_id"),
                "receipt_id": result.get("receipt_id"),
                "pull_request_url": result.get("pull_request_url"),
                "branch_name": result.get("branch_name"),
                "validation_status": result.get("validation_status"),
                "validation_summary": result.get("validation_summary"),
                "validation_sources": result.get("validation_sources") or [],
                "local_validation_receipt_id": result.get(
                    "local_validation_receipt_id"
                ),
            }

        if job_row["kind"] == "docs.update":
            return {
                "receipt_id": result.get("receipt_id"),
                "pull_request_url": result.get("pull_request_url"),
                "branch_name": result.get("branch_name"),
                "feature_id": result.get("feature_id"),
                "doc_path": result.get("doc_path"),
            }

        if job_row["kind"] == "github.pull_request.merge":
            self._record_delivery_presence(
                connection,
                job_row,
                result,
                provider="github",
                event_kind="pull_request.status",
                status="merged",
                summary=(
                    f"Pull request merged at {result.get('merged_sha') or 'unknown SHA'}."
                ),
                external_url=result.get("pull_request_url"),
            )
            return {
                "artifact_id": result.get("artifact_id"),
                "decision_id": result.get("decision_id"),
                "receipt_id": result.get("receipt_id"),
                "deployment_decision_id": result.get("deployment_decision_id"),
                "pull_request_url": result.get("pull_request_url"),
                "branch_name": result.get("branch_name"),
                "merged_sha": result.get("merged_sha"),
            }

        if job_row["kind"] == "github.deployment.create":
            self._record_delivery_presence(
                connection,
                job_row,
                result,
                provider="github",
                event_kind="deployment.status",
                status=str(result.get("deployment_status") or "created"),
                summary=(
                    f"Deployment {result.get('deployment_status') or 'created'} "
                    f"for {result.get('environment') or 'target environment'}."
                ),
                external_url=result.get("deployment_url"),
            )
            return {
                "artifact_id": result.get("artifact_id"),
                "decision_id": result.get("decision_id"),
                "receipt_id": result.get("receipt_id"),
                "environment": result.get("environment"),
                "deployment_id": result.get("deployment_id"),
                "deployment_status": result.get("deployment_status"),
                "deployment_url": result.get("deployment_url"),
                "merged_sha": result.get("merged_sha"),
                "rollout_id": result.get("rollout_id"),
                "rollout_artifact_id": result.get("rollout_artifact_id"),
                "rollout_status": result.get("rollout_status"),
                "rollout_stage": result.get("rollout_stage"),
            }

        if job_row["kind"] == "comms.outbox.deliver":
            payload = job_row["payload"] or {}
            channel = str(payload.get("channel") or "")
            if channel.startswith("mattermost:"):
                self._record_delivery_presence(
                    connection,
                    job_row,
                    result,
                    provider="mattermost",
                    event_kind="message.status",
                    status=str(result.get("status") or "delivered"),
                    summary=(
                        f"Mattermost delivery {result.get('status') or 'completed'} "
                        f"to {channel.removeprefix('mattermost:')}."
                    ),
                    external_url=None,
                )
            return {
                "receipt_id": result.get("receipt_id"),
            }

        if job_row["kind"] == "a2a.dispatch":
            return {
                "receipt_id": result.get("receipt_id"),
                "message_id": result.get("id") or result.get("message_id"),
                "redis_stream_id": result.get("redis_stream_id"),
            }

        if job_row["kind"] == "infra.droplet.create":
            return {
                "artifact_id": result.get("artifact_id"),
                "decision_id": result.get("decision_id"),
                "receipt_id": result.get("receipt_id"),
                "resource_id": result.get("resource_id"),
                "provider_ref": result.get("provider_ref"),
                "provider_resource_id": result.get("provider_resource_id"),
                "resource_name": result.get("resource_name"),
                "expires_at": result.get("expires_at"),
            }

        if job_row["kind"] == "infra.droplet.delete":
            return {
                "artifact_id": result.get("artifact_id"),
                "decision_id": result.get("decision_id"),
                "receipt_id": result.get("receipt_id"),
                "resource_id": result.get("resource_id"),
                "provider_ref": result.get("provider_ref"),
            }

        if job_row["kind"] == "agent.orchestrator.next_move":
            # Control-plane already created a receipt + orchestration events.
            return {
                "receipt_id": result.get("receipt_id"),
                "plan_id": result.get("plan_id"),
                "actions": result.get("actions") or [],
                "ready_task_ids": result.get("ready_task_ids") or [],
                "blocked_task_ids": result.get("blocked_task_ids") or [],
            }

        if str(job_row["kind"]).startswith("agent."):
            payload = job_row["payload"] or {}
            agent_module = result.get("agent_module") or payload.get("agent_module") or {}
            role_key = (
                ((agent_module or {}).get("role_key"))
                or str(job_row["kind"]).split(".")[1]
            )
            artifact_type = "agent_brief"
            if job_row["kind"] == "agent.studio.execute":
                runtime_contract = (
                    ((payload.get("agent_runtime") or {}).get("compiled_prompt") or {})
                    .get("runtime_contract")
                )
                declared_type = (
                    runtime_contract.get("artifact_type")
                    if isinstance(runtime_contract, dict)
                    else None
                )
                if (
                    isinstance(declared_type, str)
                    and declared_type
                    and declared_type.replace("_", "").isalnum()
                    and declared_type[0].isalpha()
                    and len(declared_type) <= 64
                ):
                    artifact_type = declared_type
            artifact_id = create_artifact(
                connection,
                self.settings,
                job_row["project_id"],
                job_row["task_id"],
                artifact_type,
                f"{role_key} {artifact_type.replace('_', ' ')}",
                {
                    "job_kind": job_row["kind"],
                    "output_contract": (
                        ((payload.get("agent_runtime") or {}).get("compiled_prompt") or {})
                        .get("runtime_contract")
                    ),
                    "summary": result.get("summary"),
                    "findings": result.get("findings") or [],
                    "recommendations": result.get("recommendations") or [],
                    "required_decisions": result.get("required_decisions") or [],
                    "evidence_refs": result.get("evidence_refs") or [],
                    "strategy_id": result.get("strategy_id"),
                    "grounding_status": result.get("grounding_status"),
                    "work_product": result.get("work_product") or {},
                    "agent_module": agent_module,
                    "agent_runtime": result.get("agent_runtime")
                    or payload.get("agent_runtime")
                    or {},
                    "prompt_excerpt": result.get("prompt_excerpt"),
                },
                created_by_job_id=job_row["id"],
            )
            emit_event(
                connection,
                job_row["project_id"],
                "agent.brief_created",
                "worker",
                "artifact",
                artifact_id,
                {
                    "job_id": job_row["id"],
                    "job_kind": job_row["kind"],
                    "role_key": role_key,
                },
            )
            if job_row["kind"] == "agent.studio.execute":
                from .agent_studio import AgentStudioService

                AgentStudioService(self.settings).record_job_success(
                    connection,
                    project_id=job_row["project_id"],
                    job_id=job_row["id"],
                    result=result,
                    artifact_id=artifact_id,
                    actor="worker",
                )
            return {"artifact_id": artifact_id}

        if job_row["kind"] == "enterprise.marketplace.validate":
            payload = job_row["payload"] or {}
            module_id = result.get("module_id") or payload.get("module_id")
            artifact_id = create_artifact(
                connection,
                self.settings,
                job_row["project_id"],
                job_row["task_id"],
                "entitlement_gate_report",
                f"Marketplace entitlement validation for {module_id or 'module'}",
                {
                    "job_kind": job_row["kind"],
                    "summary": result.get("summary"),
                    "status": result.get("status"),
                    "module_id": module_id,
                    "required_entitlement": result.get("required_entitlement"),
                    "entitlement_status": result.get("entitlement_status"),
                    "findings": result.get("findings") or [],
                    "recommendations": result.get("recommendations") or [],
                    "required_decisions": result.get("required_decisions") or [],
                    "evidence_refs": result.get("evidence_refs") or [],
                    "work_product": result.get("work_product") or {},
                    "agent_module": result.get("agent_module")
                    or payload.get("agent_module")
                    or {},
                    "agent_runtime": result.get("agent_runtime")
                    or payload.get("agent_runtime")
                    or {},
                },
                created_by_job_id=job_row["id"],
            )
            emit_event(
                connection,
                job_row["project_id"],
                "enterprise.marketplace_validated",
                "worker",
                "artifact",
                artifact_id,
                {
                    "job_id": job_row["id"],
                    "module_id": module_id,
                    "status": result.get("status"),
                },
            )
            return {"artifact_id": artifact_id}

        if job_row["kind"] not in {"plan.command", "plan.generate"}:
            return {}

        payload = job_row["payload"] or {}
        task_title = self._task_title(connection, job_row["task_id"])
        artifact_id = create_artifact(
            connection,
            self.settings,
            job_row["project_id"],
            job_row["task_id"],
            "plan_draft",
            f"Plan draft for {task_title or payload.get('command', 'command')}",
            {
                "command": payload.get("command"),
                "constraints": payload.get("constraints", {}),
                "summary": result.get("summary"),
                "objectives": result.get("objectives", []),
                "steps": result.get("steps", []),
                "risks": result.get("risks", []),
                "done_when": result.get("done_when", []),
                "agent_module": result.get("agent_module") or payload.get("agent_module") or {},
            },
            created_by_job_id=job_row["id"],
        )
        decision_id = create_blocking_decision(
            connection,
            job_row["project_id"],
            job_row["task_id"],
            f"Review plan draft for {task_title or 'queued task'}",
            {
                "action": "review_plan_draft",
                "artifact_id": artifact_id,
            },
            {},
            "plan_ready_for_review",
        )
        emit_event(
            connection,
            job_row["project_id"],
            "plan.created",
            "worker",
            "artifact",
            artifact_id,
            {"job_id": job_row["id"], "decision_id": decision_id},
        )
        return {"artifact_id": artifact_id, "decision_id": decision_id}

    def _mark_agent_system_failure(
        self,
        connection: Connection,
        job_row,
        error: dict[str, Any],
        *,
        terminal: bool,
        actor: str,
    ) -> None:
        if job_row["kind"] == "agent.studio.execute":
            from .agent_studio import AgentStudioService

            AgentStudioService(self.settings).record_job_failure(
                connection,
                project_id=job_row["project_id"],
                job_id=job_row["id"],
                error=error,
                terminal=terminal,
                actor=actor,
            )
        elif job_row["kind"] == "a2a.dispatch":
            from .agent_bus import A2AService

            A2AService(self.settings).mark_dispatch_failure(
                connection,
                project_id=job_row["project_id"],
                job_id=job_row["id"],
                error=error,
                terminal=terminal,
            )

    def _record_delivery_presence(
        self,
        connection: Connection,
        job_row,
        result: dict[str, Any],
        *,
        provider: str,
        event_kind: str,
        status: str,
        summary: str,
        external_url: Optional[str],
    ) -> None:
        reported_receipt_id = result.get("receipt_id")
        receipt_id = None
        if reported_receipt_id:
            receipt_id = connection.execute(
                text(
                    """
                    SELECT id
                    FROM receipts
                    WHERE id = :receipt_id
                      AND project_id = :project_id
                    """
                ),
                {
                    "receipt_id": reported_receipt_id,
                    "project_id": job_row["project_id"],
                },
            ).scalar_one_or_none()
        self.work_orchestration.record_delivery_event(
            connection,
            project_id=job_row["project_id"],
            provider=provider,
            event_kind=event_kind,
            subject_type=(
                "work_item" if job_row.get("work_item_id") else "job"
            ),
            subject_id=job_row.get("work_item_id") or job_row["id"],
            status=status,
            summary=summary,
            dedupe_key=f"presence:{job_row['id']}:{event_kind}",
            external_url=external_url,
            receipt_id=receipt_id,
            metadata={
                "job_id": job_row["id"],
                "task_id": job_row.get("task_id"),
                "tracker_binding_id": job_row.get("tracker_binding_id"),
                "allocation_id": job_row.get("allocation_id"),
                "reported_receipt_id": reported_receipt_id,
                "receipt_reference_status": (
                    "resolved"
                    if receipt_id
                    else "not_reported"
                    if not reported_receipt_id
                    else "unresolved"
                ),
            },
        )

    def _task_title(self, connection: Connection, task_id: Optional[str]) -> Optional[str]:
        if not task_id:
            return None
        return connection.execute(
            text("SELECT title FROM tasks WHERE id = :task_id"),
            {"task_id": task_id},
        ).scalar_one_or_none()

    def _serialize_job_row(self, row) -> dict[str, Any]:
        last_error = row["last_error"] or {}
        if not isinstance(last_error, dict):
            last_error = {}
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "task_id": row["task_id"],
            "task_title": row.get("task_title"),
            "work_item_id": row.get("work_item_id"),
            "work_title": row.get("work_title"),
            "tracker_binding_id": row.get("tracker_binding_id"),
            "tracker_provider": row.get("tracker_provider"),
            "external_key": row.get("external_key"),
            "external_url": row.get("external_url"),
            "allocation_id": row.get("allocation_id"),
            "kind": row["kind"],
            "status": row["status"],
            "data_boundary": row.get("data_boundary") or "internal",
            "priority": row["priority"],
            "priority_score": (
                float(row["priority_score"])
                if row.get("priority_score") is not None
                else None
            ),
            "workload_class": row.get("workload_class") or "general",
            "resource_units": int(row.get("resource_units") or 1),
            "max_attempts": row["max_attempts"],
            "attempt": row["attempt"],
            "run_after": row["run_after"].isoformat(),
            "lease_owner": row.get("lease_owner"),
            "lease_expires_at": (
                row["lease_expires_at"].isoformat()
                if row.get("lease_expires_at")
                else None
            ),
            "heartbeat_at": (
                row["heartbeat_at"].isoformat() if row.get("heartbeat_at") else None
            ),
            "last_error": last_error,
            "created_at": row["created_at"].isoformat(),
            "updated_at": row["updated_at"].isoformat(),
        }

    def _defer_for_resource_allocation(
        self,
        connection: Connection,
        project_id: str,
        job_id: str,
        work_item_id: Optional[str],
        reason: str,
    ) -> None:
        run_after = now_utc() + timedelta(seconds=30)
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status='queued', run_after=:run_after,
                    last_error=CAST(:last_error AS JSONB), updated_at=now()
                WHERE id=:job_id
                """
            ),
            {
                "job_id": job_id,
                "run_after": run_after,
                "last_error": json.dumps(
                    {
                        "code": reason,
                        "message": "Job is waiting for tracked quota allocation.",
                    }
                ),
            },
        )
        emit_event(
            connection,
            project_id,
            "job.allocation_deferred",
            "job_allocator",
            "job",
            job_id,
            {
                "work_item_id": work_item_id,
                "reason": reason,
                "run_after": run_after.isoformat(),
            },
        )

    def _autonomous_must_yield(self, connection: Connection, candidate,
                               capabilities: list[str]) -> bool:
        """True when `candidate` is autonomous heavy work and a person's heavy work is waiting.

        "A person's work" is read from the job's priority, set when it was created from who
        started it (code_task_service.code_task_job_priority): anything above BACKGROUND. Only
        work that is due — or held only for room on this machine — counts, so a person's job
        parked for an hour on its budget does not starve the queue behind it.
        """
        from .workload_profiles import HEAVY_JOB_KINDS

        if int(candidate.get("priority") or JOB_PRIORITY_REQUESTED) < JOB_PRIORITY_BACKGROUND:
            return False
        heavy = sorted(k for k in capabilities if k in HEAVY_JOB_KINDS)
        if not heavy:
            return False
        waiting = connection.execute(
            text(
                """
                SELECT id FROM jobs
                WHERE kind = ANY(:heavy)
                  AND status IN ('queued', 'failed_retryable')
                  AND priority < :background
                  AND (run_after <= now() + interval '60 seconds'
                       OR last_error->>'code' = 'host_capacity')
                ORDER BY priority ASC, created_at ASC
                LIMIT 1
                """
            ),
            {"heavy": heavy, "background": JOB_PRIORITY_BACKGROUND},
        ).scalar()
        if not waiting:
            return False
        previous = candidate.get("last_error") or {}
        if isinstance(previous, str):
            try:
                previous = json.loads(previous)
            except ValueError:
                previous = {}
        if (previous or {}).get("code") != "yielded_to_operator":
            connection.execute(
                text(
                    "UPDATE jobs SET last_error = CAST(:e AS JSONB), updated_at = now() "
                    "WHERE id = :id"
                ),
                {"id": candidate["id"], "e": json.dumps({
                    "code": "yielded_to_operator", "deferred_reason": "yielded_to_operator",
                    "message": "Queued: an operator's build goes first; this automatic work "
                               "runs when no one is waiting.",
                    "waiting_for": waiting,
                })},
            )
            emit_event(connection, candidate["project_id"], "job.yielded_to_operator",
                       "admission", "job", candidate["id"],
                       {"kind": candidate["kind"], "waiting_for": waiting})
        return True

    def _defer_for_host_capacity(self, connection: Connection, candidate, verdict, *,
                                 seconds: int = 20, what: str = "builds") -> None:
        """Leave the job queued with WHY in the operator's words; the event once per wait,
        not once per poll (a poll every few seconds would otherwise flood the log). `what`:
        "builds" (a heavy job) or "agents" (a light agent, asked again sooner)."""
        previous = candidate.get("last_error") or {}
        if isinstance(previous, str):
            try:
                previous = json.loads(previous)
            except ValueError:
                previous = {}
        # A LIGHT AGENT'S WAIT BACKS OFF: 5, 10, 20, 40 s, then every 60 s while the room stays
        # short, instead of asking every 5 s under the admission lock for as long as it lasts.
        deferrals = (int(previous.get("deferrals") or 0) + 1
                     if previous.get("code") == "host_capacity" else 1)
        if what == "agents":
            seconds = min(60, seconds * 2 ** min(deferrals - 1, 4))
        run_after = now_utc() + timedelta(seconds=seconds)
        disk_low = bool(getattr(verdict, "disk_low", False))
        if disk_low:
            # THE DISK, NOT THE BUILD, IS THE PROBLEM (BOSSAPP-1150): say so on the run, and
            # that BOSS resumes by itself; `boss prune` and the backups directory are where
            # the space usually is.
            message = (f"Queued: {verdict.shortfall}. BOSS resumes on its own once space is "
                       "back; free some (boss prune; old backups) to resume sooner.")
        elif getattr(verdict, "code", None) in ("memory_critical", "memory_elevated"):
            # MEMORY PRESSURE (memory_pressure, Phase 0b-C): said as the resources view says
            # it, and that it starts by itself once memory eases.
            message = (f"Queued by admission control (back-pressure): {verdict.shortfall}. It "
                       "starts by itself when memory eases.")
        elif getattr(verdict, "code", None) == "max_concurrent_builds":
            # THE BUILD CAP (G18): said as the console shows it, and that it starts by itself.
            message = (f"Queued, {verdict.shortfall}. It starts by itself when a running build "
                       "finishes.")
        else:
            message = f"Queued: waiting for room on this machine ({verdict.shortfall})."
        capacity = verdict.capacity or {}
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status='queued', run_after=:run_after,
                    last_error=CAST(:last_error AS JSONB), updated_at=now()
                WHERE id=:job_id
                """
            ),
            {
                "job_id": candidate["id"],
                "run_after": run_after,
                "last_error": json.dumps({
                    "code": "host_capacity", "deferred_reason": "host_capacity",
                    # When THIS wait began (the first deferral since it was last queued): a
                    # job retried after hours is not "waiting for hours" (capacity_steward).
                    "deferred_since": (previous.get("deferred_since")
                                       if previous.get("code") == "host_capacity"
                                       and previous.get("deferred_since")
                                       else now_utc().isoformat()),
                    "message": message, "shortfall": verdict.shortfall,
                    "slots": verdict.slots, "in_flight": verdict.in_flight,
                    "disk_low": disk_low, "admission": what, "deferrals": deferrals,
                    "pressure": getattr(verdict, "pressure", "ok"),
                    "hold": getattr(verdict, "code", None),
                    "retry_in_seconds": seconds,
                }),
            },
        )
        if (previous or {}).get("code") != "host_capacity":
            emit_event(connection, candidate["project_id"], "job.capacity_deferred",
                       "admission", "job", candidate["id"],
                       {"kind": candidate["kind"], "shortfall": verdict.shortfall,
                        "slots": verdict.slots, "in_flight": verdict.in_flight,
                        "level": verdict.level, "disk_low": disk_low,
                        "pressure": getattr(verdict, "pressure", "ok"),
                        "hold": getattr(verdict, "code", None)})
        if disk_low and not (previous or {}).get("disk_low"):
            # Once per episode: the first poll that finds the disk below the floor.
            emit_event(connection, candidate["project_id"], "host.disk_low",
                       "admission", "job", candidate["id"],
                       {"kind": candidate["kind"], "reason": verdict.shortfall,
                        "free_gb": capacity.get("disk_free_gb"),
                        "used_pct": capacity.get("disk_used_pct"),
                        "floor_gb": _disk_floor_gb(), "resumes": "automatically"})

    def _note_memory_warning(self, connection: Connection, candidate, verdict) -> None:
        """A build admitted alone under elevated memory pressure: the warning goes on its
        card (the run's state `admission_warning`) and its activity, once per lease."""
        payload = candidate.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        run_id = payload.get("run_id") if isinstance(payload, dict) else None
        try:
            with connection.begin_nested():
                if run_id:
                    connection.execute(text(
                        "UPDATE code_task_runs SET state = jsonb_set(COALESCE(state, '{}'::jsonb), "
                        "'{admission_warning}', CAST(:w AS JSONB)), updated_at = now() "
                        "WHERE id = :id"),
                        {"id": str(run_id), "w": json.dumps({
                            "pressure": verdict.pressure, "message": verdict.warning,
                            "at": now_utc().isoformat()})})
                emit_event(connection, candidate["project_id"], "job.memory_pressure_warning",
                           "admission", "code_task_run" if run_id else "job",
                           str(run_id or candidate["id"]),
                           {"kind": candidate["kind"], "job_id": candidate["id"],
                            "pressure": verdict.pressure, "message": verdict.warning})
        except Exception:  # noqa: BLE001 — a note, never a reason to hold the lease
            pass

    def _note_disk_recovered(self, connection: Connection, candidate, verdict) -> None:
        """A job held for low disk is about to be leased: the disk is back above the floor.
        Recorded once, on the job that waited, so the episode has an end as well as a start."""
        previous = candidate.get("last_error") or {}
        if isinstance(previous, str):
            try:
                previous = json.loads(previous)
            except ValueError:
                previous = {}
        if not (isinstance(previous, dict) and previous.get("disk_low")):
            return
        capacity = getattr(verdict, "capacity", None) or {}
        try:
            emit_event(connection, candidate["project_id"], "host.disk_recovered",
                       "admission", "job", candidate["id"],
                       {"kind": candidate["kind"], "free_gb": capacity.get("disk_free_gb"),
                        "floor_gb": _disk_floor_gb()})
        except Exception:  # noqa: BLE001 — a note, never a reason to hold the lease
            pass

    def _hash_token(self, token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _prefer_value_under_budget_pressure(
        self,
        connection: Connection,
        candidates: list[Any],
    ) -> list[Any]:
        """G3 — when any candidate project is under yellow+ pressure, rank by value/$.

        Stable within a claim batch: jobs from green projects keep relative order;
        under pressure, value density wins. Lease still fails closed on budget
        freezes via ``_budget_state_policy_for_job``.
        """
        if len(candidates) <= 1:
            return candidates

        # Budget state is project-scoped; compute once per distinct project.
        state_by_project: dict[str, str] = {}
        for row in candidates:
            project_id = str(row["project_id"])
            if project_id in state_by_project:
                continue
            try:
                snapshot = self.budget.status_for_project(connection, project_id)
                state_by_project[project_id] = str(
                    snapshot.get("budget_state") or "green"
                ).lower()
            except Exception:  # noqa: BLE001 — never block claim on status read
                state_by_project[project_id] = "green"

        pressure_present = any(
            state in {"yellow", "orange", "red"}
            for state in state_by_project.values()
        )
        if not pressure_present:
            return candidates

        rank_input: list[dict[str, Any]] = []
        for index, row in enumerate(candidates):
            payload = row["payload"] or {}
            if not isinstance(payload, dict):
                payload = {}
            score = row.get("priority_score")
            if score is None:
                score = 0
            cost = payload.get("estimated_cost_usd_micros")
            if cost is None:
                # resource_units as a crude cost proxy (1 unit ≈ $0.01).
                cost = max(1, int(row.get("resource_units") or 1)) * 10_000
            rank_input.append(
                {
                    "id": row["id"],
                    "_index": index,
                    "priority_score": float(score),
                    "estimated_cost_usd_micros": int(cost),
                    "project_id": str(row["project_id"]),
                    "budget_state": state_by_project.get(
                        str(row["project_id"]), "green"
                    ),
                }
            )

        # Prefer value density for pressure projects; green projects trail them
        # only when the batch mixes states (rare). Within mode, pure rank applies.
        pressure_rows = [
            item
            for item in rank_input
            if item["budget_state"] in {"yellow", "orange", "red"}
        ]
        green_rows = [
            item for item in rank_input if item["budget_state"] not in {
                "yellow", "orange", "red"
            }
        ]
        ordered_ids: list[str] = []
        if pressure_rows:
            ranked = self.work_orchestration.schedule_preference(
                pressure_rows,
                budget_state="orange",
            )
            ordered_ids.extend(item["id"] for item in ranked["items"])
        if green_rows:
            ranked_green = self.work_orchestration.schedule_preference(
                green_rows,
                budget_state="green",
            )
            ordered_ids.extend(item["id"] for item in ranked_green["items"])

        by_id = {row["id"]: row for row in candidates}
        return [by_id[job_id] for job_id in ordered_ids if job_id in by_id]

    def _requires_reservation(self, kind: str, payload: dict[str, Any]) -> bool:
        spendy_kinds = {
            "openai.plan",
            "github.pull_request",
            "software_factory.propose_pr",
            "comms.outbox.deliver",
            "infra.droplet.create",
        }
        return bool(payload.get("requires_reservation")) or kind in spendy_kinds

    def _reservation_id_from_payload(self, payload: dict[str, Any]) -> Optional[str]:
        reservation_id = payload.get("reservation_id") or payload.get(
            "budget_reservation_id"
        )
        return str(reservation_id) if reservation_id else None

    def _renew_own_reservations(self, connection: Connection, project_id: str, job_id: str,
                                current_time) -> int:
        """A LIVE JOB KEEPS ITS HOLDS (BOSSAPP-1452). A build renewed its budget hold only at
        its stage boundaries, so one long stage on a small host outlived the hold's 45 minutes
        and the build ran on a lapsed reservation. The lease heartbeat is the proof the job is
        alive, so every heartbeat renews the job's own active holds to a full window from now
        (never shortening one, never reviving a settled, released or expired one). A job that
        died stops heartbeating, and its holds lapse as before. Never fails a heartbeat."""
        held = self._own_reservations(connection, project_id, job_id)
        if not held:
            return 0
        from .build_budget import RESERVATION_MINUTES

        try:
            with connection.begin_nested():
                renewed = connection.execute(
                    text("UPDATE budget_reservations SET expires_at = GREATEST(expires_at, :at) "
                         "WHERE id = ANY(:ids) AND project_id = :p AND status = 'active' "
                         "AND expires_at > :now"),
                    {"ids": held, "p": project_id, "now": current_time,
                     "at": current_time + timedelta(minutes=RESERVATION_MINUTES)})
                return int(getattr(renewed, "rowcount", 0) or 0)
        except Exception:  # noqa: BLE001 — a hold not renewed lapses as it did before
            return 0

    @staticmethod
    def _own_reservations(connection: Connection, project_id: str, job_id: str) -> list[str]:
        """The active holds made FOR this job: reserved under its id, or — for the build job
        itself (`code.task`) — the reservation of the build it carries (code_task_runs.
        reservation_id, the run named in its payload). Any other job that merely names a build
        run in its payload still counts that hold."""
        try:
            with connection.begin_nested():
                rows = connection.execute(
                    text(
                        """
                        SELECT r.id FROM budget_reservations r
                        WHERE r.project_id = :p AND r.status = 'active'
                          AND (r.job_id = :j OR r.id IN (
                                SELECT c.reservation_id FROM jobs j
                                JOIN code_task_runs c ON c.id = j.payload->>'run_id'
                                WHERE j.id = :j AND j.kind = 'code.task'
                                  AND c.reservation_id IS NOT NULL))
                        """
                    ),
                    {"p": project_id, "j": job_id},
                ).scalars().all()
        except Exception:  # noqa: BLE001 — unread: the job is judged as before
            return []
        return [str(r) for r in rows]

    def _budget_state_policy_for_job(
        self,
        connection: Connection,
        project_id: str,
        task_id: Optional[str],
        job_id: str,
        kind: str,
    ) -> Optional[dict[str, Any]]:
        # A RESERVATION NEVER BLOCKS THE JOB IT WAS MADE FOR (stranger test r3, 2026-11-18): an
        # Easy Mode launch reserved the whole $10 cap for its build, the state went red on that
        # hold alone, and the build's own job was deferred "cap reached" at $0.00 spent. This
        # job is admitted against the money OTHER work holds; every other job still counts its
        # hold as committed.
        own = self._own_reservations(connection, project_id, job_id)
        snapshot = self.budget.status_for_project(connection, project_id,
                                                  exclude_reservations=own)
        budget_state = snapshot["budget_state"]
        if budget_state not in {"orange", "red"}:
            return None

        task_priority = "p2"
        risk_tier = 0
        if task_id:
            task_row = connection.execute(
                text(
                    """
                    SELECT priority, risk_tier
                    FROM tasks
                    WHERE id = :task_id
                    """
                ),
                {"task_id": task_id},
            ).mappings().first()
            if task_row:
                task_priority = str(task_row["priority"] or "p2").lower()
                risk_tier = int(task_row["risk_tier"] or 0)

        # BOSSAPP-777: honour the job's OWN priority, not only task priority, so a task-less
        # P0/urgent self-fix or priority-raised job runs in orange (and P0 in red) budget.
        job_priority_val = None
        if job_id:
            try:
                job_priority_val = connection.execute(
                    text("SELECT priority FROM jobs WHERE id = :job_id"),
                    {"job_id": job_id},
                ).scalar()
            except Exception:  # noqa: BLE001
                job_priority_val = None
        if job_priority_val is not None:
            jprio = int(job_priority_val)
            job_band = (
                "p0"
                if jprio <= JOB_PRIORITY_URGENT
                else ("p1" if jprio <= JOB_PRIORITY_INTERACTIVE else "p2")
            )
            prio_rank = {"p0": 0, "p1": 1, "p2": 2, "p3": 3}
            if prio_rank.get(job_band, 2) < prio_rank.get(task_priority, 2):
                task_priority = job_band

        # What holds it, in the budget's own period: the hold sentence names the period and
        # when it resets, and the job is not deferred past that reset.
        held_by = {
            "budget_state": budget_state,
            "utilization_ratio": snapshot.get("utilization_ratio"),
            "cap_usd_micros": snapshot.get("cap_usd_micros"),
            "committed_usd_micros": snapshot.get("committed_usd_micros"),
            "period": snapshot.get("period"),
            "whose": snapshot.get("whose"),
            "cap_name": snapshot.get("cap_name"),
            "resets_at": snapshot.get("resets_at"),
            "resets_at_label": snapshot.get("resets_at_label"),
        }
        if budget_state == "orange" and task_priority not in {"p0", "p1"}:
            return {
                **held_by,
                "task_priority": task_priority,
                "risk_tier": risk_tier,
                "defer_seconds": 300,
                "reason": "orange_defers_non_critical_work",
            }

        high_impact_effects = {
            "github.pull_request.merge",
            "github.deployment.create",
            "comms.outbox.deliver",
        }
        if budget_state == "red":
            if kind == "infra.droplet.create":
                return {
                    **held_by,
                    "task_priority": task_priority,
                    "risk_tier": risk_tier,
                    "defer_seconds": 900,
                    "reason": "red_freezes_infra_provisioning",
                }
            if task_priority != "p0":
                return {
                    **held_by,
                    "task_priority": task_priority,
                    "risk_tier": risk_tier,
                    "defer_seconds": 900,
                    "reason": "red_halts_non_p0_work",
                }
            if kind in high_impact_effects and risk_tier >= 2:
                return {
                    **held_by,
                    "task_priority": task_priority,
                    "risk_tier": risk_tier,
                    "defer_seconds": 900,
                    "reason": "red_freezes_tier2_effects",
                }
        return None

    def _defer_for_budget_state(
        self,
        connection: Connection,
        project_id: str,
        task_id: Optional[str],
        job_id: str,
        kind: str,
        policy: dict[str, Any],
    ) -> None:
        deferred_until = now_utc() + timedelta(seconds=int(policy["defer_seconds"]))
        # Not past the moment the budget's period resets: the cap is measured per period, so
        # a job held at 23:55 UTC is runnable at 00:00, not at 00:10.
        if policy.get("resets_at"):
            resets_at = datetime.fromisoformat(str(policy["resets_at"]))
            deferred_until = max(min(deferred_until, resets_at), now_utc())
        # SAID AS WHAT IT IS, WHEREVER IT SHOWS (model_failures.budget_hold_sentence). The job
        # stays queued with a later run_after and no lease, which every surface used to read as
        # "no worker has picked it up" — on boss-1 three research runs said that while the
        # budget held them.
        from .model_failures import budget_hold_sentence

        held = budget_hold_sentence(policy["budget_state"], policy.get("utilization_ratio"),
                                    policy.get("cap_usd_micros"), policy)
        message = (
            f"{held} "
            f"(job {kind}, priority {policy['task_priority']}, risk {policy['risk_tier']}; "
            f"{policy['reason']})"
        )
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'queued',
                    run_after = :run_after,
                    last_error = CAST(:last_error AS JSONB),
                    updated_at = :updated_at
                WHERE id = :job_id
                """
            ),
            {
                "job_id": job_id,
                "run_after": deferred_until,
                "last_error": json.dumps(
                    {
                        "message": message,
                        "kind": "budget_hold",
                        "budget_state": policy["budget_state"],
                        "reason": policy["reason"],
                    }
                ),
                "updated_at": now_utc(),
            },
        )
        decision_id = self._create_or_reuse_budget_policy_decision(
            connection,
            project_id,
            task_id,
            job_id,
            kind,
            policy,
        )
        emit_event(
            connection,
            project_id,
            "job.deferred_budget_policy",
            "budget_governor",
            "job",
            job_id,
            {
                "decision_id": decision_id,
                "budget_state": policy["budget_state"],
                "deferred_until": deferred_until.isoformat(),
                "reason": policy["reason"],
            },
        )

    def _create_or_reuse_budget_policy_decision(
        self,
        connection: Connection,
        project_id: str,
        task_id: Optional[str],
        job_id: str,
        kind: str,
        policy: dict[str, Any],
    ) -> str:
        existing_id = connection.execute(
            text(
                """
                SELECT id
                FROM decisions
                WHERE project_id = :project_id
                  AND task_id IS NOT DISTINCT FROM :task_id
                  AND status IN ('pending', 'delegated', 'approved')
                  AND recommendation->>'action' = 'review_budget_policy'
                  AND cost_summary->>'job_id' = :job_id
                  AND cost_summary->>'budget_state' = :budget_state
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {
                "project_id": project_id,
                "task_id": task_id,
                "job_id": job_id,
                "budget_state": policy["budget_state"],
            },
        ).scalar_one_or_none()
        if existing_id:
            return str(existing_id)

        return create_blocking_decision(
            connection,
            project_id,
            task_id,
            f"Budget state {policy['budget_state']} deferred a job: {_key_words(kind)}",
            {
                "action": "review_budget_policy",
                "job_id": job_id,
                "job_kind": kind,
                "budget_state": policy["budget_state"],
                "reason": policy["reason"],
            },
            {
                "job_id": job_id,
                "job_kind": kind,
                "budget_state": policy["budget_state"],
                "task_priority": policy["task_priority"],
                "risk_tier": policy["risk_tier"],
            },
            "budget_state_deferred_job",
        )

    def _cancel_budget_blocked_job(
        self,
        connection: Connection,
        project_id: str,
        job_id: str,
        task_id: Optional[str],
        kind: str,
        reservation_id: Optional[str],
    ) -> None:
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'cancelled',
                    last_error = CAST(:last_error AS JSONB),
                    updated_at = :updated_at
                WHERE id = :job_id
                """
            ),
            {
                "job_id": job_id,
                "last_error": json.dumps(
                    {
                        "message": "Missing active reservation for spend-gated job.",
                        "reservation_id": reservation_id,
                    }
                ),
                "updated_at": now_utc(),
            },
        )
        decision_id = create_blocking_decision(
            connection,
            project_id,
            task_id,
            f"Budget blocked a spend-gated job: {_key_words(kind)}",
            {"action": "create_budget_reservation"},
            {"reservation_id": reservation_id},
            "budget_missing_for_job",
        )
        emit_event(
            connection,
            project_id,
            "job.cancelled_budget_blocked",
            "budget_governor",
            "job",
            job_id,
            {"decision_id": decision_id, "reservation_id": reservation_id},
        )
        if kind == "comms.outbox.deliver":
            payload = connection.execute(
                text("SELECT payload FROM jobs WHERE id = :job_id"),
                {"job_id": job_id},
            ).scalar_one_or_none() or {}
            outbox_message_id = payload.get("outbox_message_id")
            if outbox_message_id:
                self.comms.mark_outbox_deadlettered(
                    connection,
                    project_id,
                    str(outbox_message_id),
                    decision_id,
                )

    def _mark_related_message_retrying(
        self, connection: Connection, row, retry_delay_seconds: int
    ) -> None:
        if row["kind"] == "webhook.outbound.deliver":
            delivery_id = (row["payload"] or {}).get("delivery_id")
            if delivery_id:
                connection.execute(
                    text(
                        """
                        UPDATE webhook_deliveries
                        SET status = 'retrying',
                            next_attempt_at = :next_attempt_at,
                            updated_at = :updated_at
                        WHERE id = :delivery_id AND project_id = :project_id
                        """
                    ),
                    {
                        "delivery_id": str(delivery_id),
                        "project_id": row["project_id"],
                        "next_attempt_at": now_utc()
                        + timedelta(seconds=retry_delay_seconds),
                        "updated_at": now_utc(),
                    },
                )
            return
        if row["kind"] != "comms.outbox.deliver":
            return
        payload = row["payload"] or {}
        outbox_message_id = payload.get("outbox_message_id")
        if not outbox_message_id:
            return
        self.comms.mark_outbox_retrying(
            connection,
            row["project_id"],
            str(outbox_message_id),
            retry_delay_seconds,
        )

    def _mark_related_message_deadlettered(
        self, connection: Connection, row, deadletter_id: str
    ) -> None:
        if row["kind"] == "webhook.outbound.deliver":
            delivery_id = (row["payload"] or {}).get("delivery_id")
            if delivery_id:
                connection.execute(
                    text(
                        """
                        UPDATE webhook_deliveries
                        SET status = 'deadlettered', next_attempt_at = NULL,
                            last_error = COALESCE(last_error, '{}'::jsonb)
                                || CAST(:deadletter AS JSONB),
                            updated_at = :updated_at
                        WHERE id = :delivery_id AND project_id = :project_id
                        """
                    ),
                    {
                        "delivery_id": str(delivery_id),
                        "project_id": row["project_id"],
                        "deadletter": json.dumps({"deadletter_id": deadletter_id}),
                        "updated_at": now_utc(),
                    },
                )
            return
        if row["kind"] != "comms.outbox.deliver":
            return
        payload = row["payload"] or {}
        outbox_message_id = payload.get("outbox_message_id")
        if not outbox_message_id:
            return
        self.comms.mark_outbox_deadlettered(
            connection,
            row["project_id"],
            str(outbox_message_id),
            deadletter_id,
        )


def _key_words(value):
    from .decision_words import key_words

    return key_words(value)


def _disk_floor_gb() -> float:
    """The build disk floor the admission gate applied (BOSS_BUILD_DISK_FLOOR_GB)."""
    from .admission import build_disk_floor_gb

    return build_disk_floor_gb()
