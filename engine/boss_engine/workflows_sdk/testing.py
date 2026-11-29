"""Fast, deterministic local WorkflowTestHarness (BOSSAPP-1517).

Executes any ``@workflow`` (or canonical workflow spec) in milliseconds with
zero network or LLM calls. Records every step attempt, retry backoff,
wait/hook pause & resume, approval gate, receipt, provenance, and cost in
micro-dollars — with zero user-code replay: completed steps are never re-run
when resuming from a hook or approval gate.

Optionally mirrors run and step records into a SQLAlchemy ``Connection`` (SQLite
or Postgres) when ``connection`` is passed so tests can also verify database
projections such as ``run_inspector.inspect_run``.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import time
from typing import Any, Callable, Mapping, Optional, Union
from uuid import uuid4

from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.engine import Connection

from ..services import run_hooks
from ..services.workflows import (
    ERROR_PATH_TAKEN,
    evaluate_expression,
    loop_body,
    retry_backoff_seconds,
)
from .dsl import StepContext, StepHandler, StepResult, WorkflowDefinition, from_spec


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _preview(value: Any, limit: int = 160) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        for key in ("summary", "headline", "message", "status", "answer", "decision"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()[:limit]
        rendered = json.dumps(dict(value), sort_keys=True, default=str)
        return rendered[:limit]
    return str(value).strip()[:limit]


@dataclass
class StepAttemptRecord:
    """One recorded attempt of a workflow step."""

    attempt: int
    status: str  # succeeded | failed
    started_at: str
    completed_at: str
    duration_ms: int
    error: Optional[str] = None
    backoff_seconds: int = 0
    cost_usd_micros: int = 0
    provenance: str = ""
    output_preview: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "backoff_seconds": self.backoff_seconds,
            "cost_usd_micros": self.cost_usd_micros,
            "provenance": self.provenance,
            "output_preview": self.output_preview,
        }


@dataclass
class WaitRecord:
    """One recorded wait (hook, approval gate, timer, or manual step approval)."""

    wait_id: str
    wait_kind: str  # hook | approval | timer
    step_id: str
    status: str  # waiting | received | approved | rejected | expired | completed
    reason: str = ""
    waiting_on: str = ""
    started_at: str = ""
    resolved_at: Optional[str] = None
    expires_at: Optional[str] = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wait_id": self.wait_id,
            "wait_kind": self.wait_kind,
            "step_id": self.step_id,
            "status": self.status,
            "reason": self.reason,
            "waiting_on": self.waiting_on,
            "started_at": self.started_at,
            "resolved_at": self.resolved_at,
            "expires_at": self.expires_at,
            "detail": copy.deepcopy(self.detail),
        }


@dataclass
class StepExecutionRecord:
    """Aggregated durable record for a single step in a harness run."""

    step_id: str
    step_name: str
    kind: str
    status: str  # pending | running | waiting | succeeded | failed | skipped
    max_attempts: int = 3
    attempts: list[StepAttemptRecord] = field(default_factory=list)
    waits: list[WaitRecord] = field(default_factory=list)
    output: dict[str, Any] = field(default_factory=dict)
    cost_usd_micros: int = 0
    provenance: str = ""
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    duration_ms: int = 0
    error: Optional[str] = None

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def retries(self) -> int:
        return max(0, len(self.attempts) - 1)

    def to_inspector_step(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "step_name": self.step_name,
            "kind": self.kind,
            "status": self.status,
            "attempt": self.attempt_count,
            "max_attempts": self.max_attempts,
            "retries": self.retries,
            "attempts": [a.to_dict() for a in self.attempts],
            "waits": [w.to_dict() for w in self.waits],
            "provenance": self.provenance,
            "output_preview": _preview(self.output),
            "cost_usd_micros": self.cost_usd_micros,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


@dataclass
class HarnessRunResult:
    """Snapshot of a local workflow execution run."""

    run_id: str
    project_id: str
    workflow_key: str
    title: str
    status: str  # running | waiting | completed | failed | blocked
    steps: dict[str, StepExecutionRecord]
    step_order: list[str]
    waits: list[WaitRecord]
    receipts: list[dict[str, Any]]
    cost_usd_micros: int
    duration_ms: int
    started_at: str
    completed_at: Optional[str] = None
    waiting_step_id: Optional[str] = None
    waiting_kind: Optional[str] = None
    error: Optional[str] = None

    @property
    def outputs(self) -> dict[str, dict[str, Any]]:
        return {sid: copy.deepcopy(rec.output) for sid, rec in self.steps.items()}

    def to_inspector_payload(self) -> dict[str, Any]:
        """Return the exact Unified Run Inspector shape for this harness run."""
        ordered_steps = [self.steps[sid].to_inspector_step() for sid in self.step_order]
        waits_out = [w.to_dict() for w in self.waits]
        total_retries = sum(s["retries"] for s in ordered_steps)
        active_waits = sum(1 for w in waits_out if w["status"] == "waiting")
        return {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "run_kind": "workflow",
            "title": self.title,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": self.duration_ms,
            "cost_usd_micros": self.cost_usd_micros,
            "steps": ordered_steps,
            "waits": waits_out,
            "receipts": copy.deepcopy(self.receipts),
            "summary": {
                "total_steps": len(ordered_steps),
                "completed_steps": sum(1 for s in ordered_steps if s["status"] == "succeeded"),
                "failed_steps": sum(1 for s in ordered_steps if s["status"] == "failed"),
                "waiting_steps": sum(1 for s in ordered_steps if s["status"] == "waiting"),
                "total_retries": total_retries,
                "active_waits": active_waits,
                "receipt_count": len(self.receipts),
            },
        }


class WorkflowTestHarness:
    """In-memory (plus optional DB-backed) execution harness for ``@workflow`` tests."""

    def __init__(
        self,
        workflow: Union[WorkflowDefinition, Mapping[str, Any]],
        *,
        handlers: Optional[Mapping[str, StepHandler]] = None,
        typed_decisions: Optional[Mapping[str, Union[str, Mapping[str, Any]]]] = None,
        default_handler: Optional[StepHandler] = None,
        connection: Optional[Connection] = None,
        project_id: str = "proj_local",
        run_id: Optional[str] = None,
        check_agents: bool = False,
    ) -> None:
        if isinstance(workflow, WorkflowDefinition):
            self.workflow = workflow
        else:
            self.workflow = from_spec(workflow, check_agents=check_agents)
        self.spec = self.workflow.to_spec(validate=True, check_agents=check_agents)
        self._step_defs: dict[str, dict[str, Any]] = {
            str(s["id"]): s for s in self.spec["steps"]
        }
        self._handlers: dict[str, StepHandler] = {
            **self.workflow.handlers,
            **dict(handlers or {}),
        }
        self._typed_decisions: dict[str, Union[str, Mapping[str, Any]]] = dict(
            typed_decisions or {}
        )
        self._default_handler = default_handler
        self._connection = connection
        self.project_id = project_id
        self.run_id = run_id or f"wfr_test_{uuid4().hex[:12]}"

        self._input: dict[str, Any] = {}
        self._context: dict[str, Any] = {}
        self._records: dict[str, StepExecutionRecord] = {}
        self._order: list[str] = []
        self._waits: list[WaitRecord] = []
        self._receipts: list[dict[str, Any]] = []
        self._seen_dedupe_keys: set[str] = set()
        self._hook_payloads: dict[str, dict[str, Any]] = {}
        self._approvals: dict[str, dict[str, Any]] = {}
        self._pending_queue: list[str] = []
        self._status: str = "pending"
        self._waiting_step_id: Optional[str] = None
        self._waiting_kind: Optional[str] = None
        self._error: Optional[str] = None
        self._started_at: str = _utcnow_iso()
        self._started_mono: float = time.monotonic()
        self._completed_at: Optional[str] = None
        self._total_cost_usd_micros: int = 0
        self._call_counts: dict[str, int] = {}

    @property
    def call_counts(self) -> dict[str, int]:
        """Exact handler invocation count per step id (proves no replay on resume)."""
        return dict(self._call_counts)

    def run(
        self,
        input_data: Optional[Mapping[str, Any]] = None,
        *,
        hook_payloads: Optional[Mapping[str, Mapping[str, Any]]] = None,
        approvals: Optional[Mapping[str, Union[str, Mapping[str, Any]]]] = None,
        context: Optional[Mapping[str, Any]] = None,
    ) -> HarnessRunResult:
        """Start execution from ``entry_step`` until completion, failure, or wait."""
        self._input = copy.deepcopy(dict(input_data or {}))
        self._context = copy.deepcopy(dict(context or {}))
        self._records = {}
        self._order = []
        self._waits = []
        self._receipts = []
        self._seen_dedupe_keys = set()
        self._hook_payloads = {
            k: copy.deepcopy(dict(v)) for k, v in (hook_payloads or {}).items()
        }
        self._approvals = {}
        for k, v in (approvals or {}).items():
            if isinstance(v, str):
                self._approvals[k] = {"decision": v, "actor": "tester", "note": ""}
            else:
                self._approvals[k] = copy.deepcopy(dict(v))
        self._pending_queue = [str(self.spec["entry_step"])]
        self._status = "running"
        self._waiting_step_id = None
        self._waiting_kind = None
        self._error = None
        self._started_at = _utcnow_iso()
        self._started_mono = time.monotonic()
        self._completed_at = None
        self._total_cost_usd_micros = 0
        self._call_counts = {}
        self._advance()
        return self._snapshot()

    def resume_hook(
        self,
        step_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str = "webhook",
        delivery_id: Optional[str] = None,
    ) -> HarnessRunResult:
        """Deliver a hook payload to a waiting ``hook`` step and continue execution."""
        if self._status != "waiting" or self._waiting_step_id != step_id:
            raise RuntimeError(
                f"Run is not waiting on hook step '{step_id}' "
                f"(status={self._status!r}, waiting_step={self._waiting_step_id!r})."
            )
        step_def = self._step_defs[step_id]
        if step_def["kind"] != "hook":
            raise ValueError(f"Step '{step_id}' is not a hook step.")
        payload_dict = copy.deepcopy(dict(payload))
        schema = step_def.get("payload_schema")
        problems = run_hooks.payload_problems(schema, payload_dict)
        if problems:
            raise ValueError("; ".join(problems))

        rec = self._records[step_id]
        now = _utcnow_iso()
        for wait in reversed(rec.waits):
            if wait.status == "waiting":
                wait.status = "received"
                wait.resolved_at = now
                wait.detail = {
                    **wait.detail,
                    "received_by": actor,
                    **({"delivery_id": delivery_id} if delivery_id else {}),
                }
                break
        rec.status = "succeeded"
        rec.output = payload_dict
        rec.provenance = f"hook:{actor}:step:{step_id}#1"
        rec.completed_at = now
        self._waiting_step_id = None
        self._waiting_kind = None
        self._status = "running"
        self._enqueue_next(step_def.get("next") or [])
        self._advance()
        return self._snapshot()

    def expire_hook(self, step_id: str) -> HarnessRunResult:
        """Simulate hook expiry according to the step's ``on_expiry`` policy."""
        if self._status != "waiting" or self._waiting_step_id != step_id:
            raise RuntimeError(f"Run is not waiting on hook step '{step_id}'.")
        step_def = self._step_defs[step_id]
        on_expiry = str(step_def.get("on_expiry") or "block").lower()
        rec = self._records[step_id]
        now = _utcnow_iso()
        if on_expiry == "escalate":
            for wait in reversed(rec.waits):
                if wait.status == "waiting":
                    wait.detail = {**wait.detail, "escalated_at": now}
                    break
            return self._snapshot()
        for wait in reversed(rec.waits):
            if wait.status == "waiting":
                wait.status = "expired"
                wait.resolved_at = now
                break
        if on_expiry == "default":
            default_payload = copy.deepcopy(step_def.get("default_payload") or {})
            rec.status = "succeeded"
            rec.output = {**default_payload, "_expired_default": True}
            rec.provenance = f"hook:default:step:{step_id}#1"
            rec.completed_at = now
            self._waiting_step_id = None
            self._waiting_kind = None
            self._status = "running"
            self._enqueue_next(step_def.get("next") or [])
            self._advance()
            return self._snapshot()
        # block
        rec.status = "failed"
        rec.error = "hook_expired"
        rec.completed_at = now
        self._waiting_step_id = None
        self._waiting_kind = None
        self._status = "blocked"
        self._error = f"Hook step '{step_id}' expired."
        self._completed_at = now
        self._persist_to_db()
        return self._snapshot()

    def resume_approval(
        self,
        step_id: str,
        *,
        decision: str = "approved",
        actor: str = "operator",
        note: str = "",
    ) -> HarnessRunResult:
        """Resolve a waiting approval gate or manual-approval work step and resume."""
        if self._status != "waiting" or self._waiting_step_id != step_id:
            raise RuntimeError(
                f"Run is not waiting on approval for step '{step_id}' "
                f"(status={self._status!r}, waiting_step={self._waiting_step_id!r})."
            )
        normalized = str(decision).strip().lower()
        if normalized not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'.")
        step_def = self._step_defs[step_id]
        rec = self._records[step_id]
        now = _utcnow_iso()
        for wait in reversed(rec.waits):
            if wait.status == "waiting":
                wait.status = normalized
                wait.resolved_at = now
                wait.detail = {**wait.detail, "actor": actor, "note": note}
                break
        self._approvals[step_id] = {"decision": normalized, "actor": actor, "note": note}
        self._waiting_step_id = None
        self._waiting_kind = None

        if normalized == "rejected":
            rec.status = "failed"
            rec.output = {"decision": "rejected", "actor": actor, "note": note}
            rec.error = note or f"Rejected by {actor}"
            rec.completed_at = now
            self._status = "failed"
            self._error = f"Step '{step_id}' rejected by {actor}."
            self._completed_at = now
            self._persist_to_db()
            return self._snapshot()

        self._status = "running"
        if step_def["kind"] == "decision":
            rec.status = "succeeded"
            rec.output = {"decision": "approved", "actor": actor, "note": note}
            rec.provenance = f"person:{actor}:step:{step_id}#1"
            rec.completed_at = now
            self._enqueue_next(step_def.get("next") or [])
        else:
            # Manual approval on a work step: now execute the step itself.
            self._pending_queue.insert(0, step_id)
        self._advance()
        return self._snapshot()

    def _get_or_create_record(self, step_def: dict[str, Any]) -> StepExecutionRecord:
        sid = str(step_def["id"])
        rec = self._records.get(sid)
        if rec is None:
            rec = StepExecutionRecord(
                step_id=sid,
                step_name=str(step_def.get("title") or sid),
                kind=str(step_def["kind"]),
                status="pending",
                max_attempts=int(step_def.get("max_attempts", 3)),
            )
            self._records[sid] = rec
            self._order.append(sid)
        return rec

    def _enqueue_next(self, targets: list[str]) -> None:
        for target in targets:
            if target and target not in self._pending_queue:
                self._pending_queue.append(target)

    def _eval_payload(self) -> dict[str, Any]:
        return {
            "input": self._input,
            "context": self._context,
            "steps": {
                sid: {
                    "status": rec.status,
                    "output": rec.output,
                    "attempt": rec.attempt_count,
                }
                for sid, rec in self._records.items()
            },
        }

    def _advance(self) -> None:
        guard = 0
        while self._pending_queue and self._status == "running":
            guard += 1
            if guard > 500:
                self._status = "failed"
                self._error = "Harness step execution guard exceeded (possible cycle)."
                self._completed_at = _utcnow_iso()
                break
            step_id = self._pending_queue.pop(0)
            step_def = self._step_defs[step_id]
            kind = str(step_def["kind"])

            if kind == "condition":
                self._run_condition(step_def)
            elif kind == "decision":
                self._run_decision_gate(step_def)
            elif kind == "hook":
                self._run_hook(step_def)
            elif kind == "timer":
                self._run_timer(step_def)
            elif kind == "parallel":
                self._run_parallel(step_def)
            elif kind == "join":
                self._run_join(step_def)
            elif kind == "bounded_loop":
                self._run_bounded_loop(step_def)
            else:
                self._run_work_step(step_def)

        if self._status == "running" and not self._pending_queue:
            self._status = "completed"
            self._completed_at = _utcnow_iso()
        self._persist_to_db()

    def _run_condition(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        now = _utcnow_iso()
        rec.started_at = rec.started_at or now
        matched = bool(evaluate_expression(step_def["expression"], self._eval_payload()))
        target = str(step_def["on_true"] if matched else step_def["on_false"])
        rec.status = "succeeded"
        rec.output = {"matched": matched, "branch": target}
        rec.provenance = f"engine:condition:step:{rec.step_id}#1"
        rec.completed_at = _utcnow_iso()
        self._enqueue_next([target])

    def _run_decision_gate(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        sid = rec.step_id
        now = _utcnow_iso()
        rec.started_at = rec.started_at or now
        pre = self._approvals.get(sid)
        if pre is not None:
            decision = str(pre.get("decision", "approved")).lower()
            actor = str(pre.get("actor", "tester"))
            note = str(pre.get("note", ""))
            wait = WaitRecord(
                wait_id=f"wait_{uuid4().hex[:10]}",
                wait_kind="approval",
                step_id=sid,
                status=decision,
                reason=str(step_def.get("question") or "Approval required"),
                waiting_on="person",
                started_at=now,
                resolved_at=now,
                detail={"actor": actor, "note": note},
            )
            rec.waits.append(wait)
            self._waits.append(wait)
            if decision == "rejected":
                rec.status = "failed"
                rec.output = {"decision": "rejected", "actor": actor, "note": note}
                rec.error = note or f"Rejected by {actor}"
                rec.completed_at = now
                self._status = "failed"
                self._error = f"Approval step '{sid}' rejected by {actor}."
                self._completed_at = now
                return
            rec.status = "succeeded"
            rec.output = {"decision": "approved", "actor": actor, "note": note}
            rec.provenance = f"person:{actor}:step:{sid}#1"
            rec.completed_at = now
            self._enqueue_next(step_def.get("next") or [])
            return

        wait = WaitRecord(
            wait_id=f"wait_{uuid4().hex[:10]}",
            wait_kind="approval",
            step_id=sid,
            status="waiting",
            reason=str(step_def.get("question") or "Approval required"),
            waiting_on="person",
            started_at=now,
            detail={"guidance": str(step_def.get("guidance") or "")},
        )
        rec.waits.append(wait)
        self._waits.append(wait)
        rec.status = "waiting"
        self._status = "waiting"
        self._waiting_step_id = sid
        self._waiting_kind = "approval"

    def _run_hook(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        sid = rec.step_id
        now = _utcnow_iso()
        rec.started_at = rec.started_at or now
        caller = step_def.get("caller") or {}
        policy = str(caller.get("policy") or "hook")
        if sid in self._hook_payloads:
            payload = self._hook_payloads.pop(sid)
            problems = run_hooks.payload_problems(step_def.get("payload_schema"), payload)
            if problems:
                raise ValueError("; ".join(problems))
            wait = WaitRecord(
                wait_id=f"hook_{uuid4().hex[:10]}",
                wait_kind="hook",
                step_id=sid,
                status="received",
                reason=f"Waiting for {policy} hook",
                waiting_on=policy,
                started_at=now,
                resolved_at=now,
                detail={"caller": caller},
            )
            rec.waits.append(wait)
            self._waits.append(wait)
            rec.status = "succeeded"
            rec.output = payload
            rec.provenance = f"hook:{policy}:step:{sid}#1"
            rec.completed_at = now
            self._enqueue_next(step_def.get("next") or [])
            return

        wait = WaitRecord(
            wait_id=f"hook_{uuid4().hex[:10]}",
            wait_kind="hook",
            step_id=sid,
            status="waiting",
            reason=f"Waiting for {policy} hook",
            waiting_on=policy,
            started_at=now,
            detail={"caller": caller, "token": step_def.get("token")},
        )
        rec.waits.append(wait)
        self._waits.append(wait)
        rec.status = "waiting"
        self._status = "waiting"
        self._waiting_step_id = sid
        self._waiting_kind = "hook"

    def _run_timer(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        sid = rec.step_id
        now = _utcnow_iso()
        wait_seconds = int(step_def.get("wait_seconds", 0))
        rec.started_at = rec.started_at or now
        wait = WaitRecord(
            wait_id=f"timer_{uuid4().hex[:10]}",
            wait_kind="timer",
            step_id=sid,
            status="completed",
            reason=f"Timer ({wait_seconds}s)",
            waiting_on="timer",
            started_at=now,
            resolved_at=now,
            detail={"wait_seconds": wait_seconds},
        )
        rec.waits.append(wait)
        self._waits.append(wait)
        rec.status = "succeeded"
        rec.output = {"waited_seconds": wait_seconds}
        rec.provenance = f"engine:timer:step:{sid}#1"
        rec.completed_at = now
        self._enqueue_next(step_def.get("next") or [])

    def _run_parallel(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        now = _utcnow_iso()
        rec.started_at = rec.started_at or now
        rec.status = "succeeded"
        rec.output = {"branches": list(step_def.get("branches") or [])}
        rec.provenance = f"engine:parallel:step:{rec.step_id}#1"
        rec.completed_at = now
        branches = [str(b) for b in step_def.get("branches") or []]
        join_id = str(step_def.get("join") or "")
        self._enqueue_next(branches + ([join_id] if join_id else []))

    def _run_join(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        now = _utcnow_iso()
        rec.started_at = rec.started_at or now
        wait_for = [str(x) for x in step_def.get("wait_for") or []]
        policy = str(step_def.get("success_policy") or "all")
        statuses = {sid: (self._records[sid].status if sid in self._records else "pending") for sid in wait_for}
        ok = (
            all(st == "succeeded" for st in statuses.values())
            if policy == "all"
            else any(st == "succeeded" for st in statuses.values())
        )
        rec.output = {"wait_for": statuses, "success_policy": policy}
        rec.provenance = f"engine:join:step:{rec.step_id}#1"
        rec.completed_at = _utcnow_iso()
        if ok:
            rec.status = "succeeded"
            self._enqueue_next(step_def.get("next") or [])
        else:
            rec.status = "failed"
            rec.error = f"Join '{rec.step_id}' failed ({policy})."
            self._status = "failed"
            self._error = rec.error
            self._completed_at = rec.completed_at

    def _run_bounded_loop(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        now = _utcnow_iso()
        rec.started_at = rec.started_at or now
        members = loop_body(step_def)
        max_iter = int(step_def.get("max_iterations", 1))
        on_exhausted = str(step_def.get("on_exhausted") or "block").lower()
        rounds = 0
        while rounds < max_iter:
            rounds += 1
            for member_id in members:
                self._run_work_step(self._step_defs[member_id])
                if self._status != "running":
                    return
            should_continue = bool(
                evaluate_expression(step_def["expression"], self._eval_payload())
            )
            if not should_continue:
                rec.status = "succeeded"
                rec.output = {"iterations": rounds, "exhausted": False}
                rec.provenance = f"engine:bounded_loop:step:{rec.step_id}#1"
                rec.completed_at = _utcnow_iso()
                self._enqueue_next(step_def.get("next") or [])
                return
        if on_exhausted == "continue":
            rec.status = "succeeded"
            rec.output = {"iterations": rounds, "exhausted": True}
            rec.provenance = f"engine:bounded_loop:step:{rec.step_id}#1"
            rec.completed_at = _utcnow_iso()
            self._enqueue_next(step_def.get("next") or [])
        else:
            rec.status = "failed"
            rec.error = f"Bounded loop '{rec.step_id}' exhausted after {rounds} iterations."
            rec.completed_at = _utcnow_iso()
            self._status = "blocked"
            self._error = rec.error
            self._completed_at = rec.completed_at

    def _resolve_typed_decision_stub(
        self, step_def: dict[str, Any], ctx: StepContext
    ) -> Optional[StepResult]:
        td = (step_def.get("binding") or {}).get("typed_decision")
        if not isinstance(td, Mapping):
            return None
        sid = str(step_def["id"])
        stub = self._typed_decisions.get(sid)
        if stub is None:
            return None
        options = td.get("options") or {}
        if isinstance(stub, str):
            answer = stub
            confidence = 0.99
            reason = "stubbed decision"
            cost = 0
        else:
            answer = str(stub.get("answer") or "")
            confidence = float(stub.get("confidence", 0.99))
            reason = str(stub.get("reason") or "stubbed decision")
            cost = int(stub.get("cost_usd_micros", 0))
        if answer not in options:
            raise ValueError(
                f"Stubbed answer {answer!r} for typed_decision '{sid}' is not in options {sorted(options)}."
            )
        floor = td.get("min_confidence")
        confident = floor is None or confidence >= float(floor)
        return StepResult(
            output={
                "kind": "typed_decision",
                "answer": answer,
                "confidence": confidence,
                "confident": confident,
                "reason": reason,
                "backend": "harness_stub",
                "model": "stub",
                "cost_usd_micros": cost,
            },
            cost_usd_micros=cost,
            writer_provenance=f"typed_decision:stub:step:{sid}#{ctx.attempt}",
        )

    def _run_work_step(self, step_def: dict[str, Any]) -> None:
        rec = self._get_or_create_record(step_def)
        sid = rec.step_id
        # Step-level manual approval check before execution.
        approval_cfg = step_def.get("approval")
        if (
            isinstance(approval_cfg, Mapping)
            and str(approval_cfg.get("mode", "auto")).lower() == "manual"
            and sid not in self._approvals
        ):
            now = _utcnow_iso()
            rec.started_at = rec.started_at or now
            wait = WaitRecord(
                wait_id=f"wait_{uuid4().hex[:10]}",
                wait_kind="approval",
                step_id=sid,
                status="waiting",
                reason=f"Manual approval required for step '{sid}'",
                waiting_on="person",
                started_at=now,
            )
            rec.waits.append(wait)
            self._waits.append(wait)
            rec.status = "waiting"
            self._status = "waiting"
            self._waiting_step_id = sid
            self._waiting_kind = "approval"
            return

        rec.started_at = rec.started_at or _utcnow_iso()
        rec.status = "running"
        max_attempts = int(step_def.get("max_attempts", 3))
        handler = self._handlers.get(sid) or self._default_handler
        last_error: Optional[str] = None
        step_mono_start = time.monotonic()

        for attempt_num in range(1, max_attempts + 1):
            att_start_iso = _utcnow_iso()
            att_mono = time.monotonic()
            ctx = StepContext(
                run_id=self.run_id,
                project_id=self.project_id,
                step_id=sid,
                attempt=attempt_num,
                input=copy.deepcopy(self._input),
                steps={
                    k: {"status": v.status, "output": copy.deepcopy(v.output)}
                    for k, v in self._records.items()
                    if k != sid
                },
                context=copy.deepcopy(self._context),
                workflow_key=self.workflow.key,
            )
            try:
                self._call_counts[sid] = self._call_counts.get(sid, 0) + 1
                raw_result: Any
                if handler is not None:
                    raw_result = handler(ctx)
                else:
                    td_stub = self._resolve_typed_decision_stub(step_def, ctx)
                    if td_stub is not None:
                        raw_result = td_stub
                    else:
                        raise RuntimeError(
                            f"No handler or stub registered for step '{sid}'."
                        )

                if isinstance(raw_result, StepResult):
                    output = copy.deepcopy(dict(raw_result.output))
                    cost = int(raw_result.cost_usd_micros)
                    receipts = list(raw_result.receipts)
                    provenance = (
                        raw_result.writer_provenance
                        or f"harness:step:{sid}#{attempt_num}"
                    )
                elif isinstance(raw_result, Mapping):
                    output = copy.deepcopy(dict(raw_result))
                    cost = int(output.get("cost_usd_micros") or 0)
                    receipts = []
                    provenance = f"harness:step:{sid}#{attempt_num}"
                else:
                    output = {"value": raw_result}
                    cost = 0
                    receipts = []
                    provenance = f"harness:step:{sid}#{attempt_num}"

                dur_ms = max(0, int((time.monotonic() - att_mono) * 1000))
                att_end_iso = _utcnow_iso()
                rec.attempts.append(
                    StepAttemptRecord(
                        attempt=attempt_num,
                        status="succeeded",
                        started_at=att_start_iso,
                        completed_at=att_end_iso,
                        duration_ms=dur_ms,
                        cost_usd_micros=cost,
                        provenance=provenance,
                        output_preview=_preview(output),
                    )
                )
                rec.status = "succeeded"
                rec.output = output
                rec.cost_usd_micros += cost
                self._total_cost_usd_micros += cost
                rec.provenance = provenance
                rec.error = None
                rec.completed_at = att_end_iso
                rec.duration_ms = max(0, int((time.monotonic() - step_mono_start) * 1000))
                for rcpt in receipts:
                    self._record_receipt(rcpt, step_id=sid)
                self._enqueue_next(step_def.get("next") or [])
                return
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc) or exc.__class__.__name__
                dur_ms = max(0, int((time.monotonic() - att_mono) * 1000))
                att_end_iso = _utcnow_iso()
                backoff = (
                    retry_backoff_seconds(step_def, attempt_num)
                    if attempt_num < max_attempts
                    else 0
                )
                rec.attempts.append(
                    StepAttemptRecord(
                        attempt=attempt_num,
                        status="failed",
                        started_at=att_start_iso,
                        completed_at=att_end_iso,
                        duration_ms=dur_ms,
                        error=last_error,
                        backoff_seconds=backoff,
                        provenance=f"harness:step:{sid}#{attempt_num}",
                    )
                )

        # All attempts exhausted
        rec.status = "failed"
        rec.error = last_error
        rec.completed_at = _utcnow_iso()
        rec.duration_ms = max(0, int((time.monotonic() - step_mono_start) * 1000))
        on_error = step_def.get("on_error")
        if on_error:
            rec.output = {
                **rec.output,
                ERROR_PATH_TAKEN: True,
                "last_error": last_error,
            }
            self._enqueue_next([str(on_error)])
            return

        self._status = "failed"
        self._error = f"Step '{sid}' failed after {max_attempts} attempt(s): {last_error}"
        self._completed_at = rec.completed_at

    def _record_receipt(self, rcpt: Mapping[str, Any], *, step_id: str) -> None:
        dedupe_key = str(rcpt.get("dedupe_key") or f"{self.run_id}:{step_id}:{len(self._receipts)}")
        if dedupe_key in self._seen_dedupe_keys:
            return
        self._seen_dedupe_keys.add(dedupe_key)
        self._receipts.append(
            {
                "receipt_id": str(rcpt.get("receipt_id") or f"rcpt_{uuid4().hex[:10]}"),
                "kind": str(rcpt.get("kind") or "effect"),
                "dedupe_key": dedupe_key,
                "effect_kind": str(rcpt.get("effect_kind") or "step.effect"),
                "status": str(rcpt.get("status") or "succeeded"),
                "provider_ref": rcpt.get("provider_ref"),
                "cost_usd_micros": rcpt.get("cost_usd_micros"),
                "created_at": str(rcpt.get("created_at") or _utcnow_iso()),
            }
        )

    def _persist_to_db(self) -> None:
        """Optionally mirror run and step states into a SQLAlchemy Connection."""
        if self._connection is None:
            return
        try:
            tables = set(sa_inspect(self._connection).get_table_names())
        except Exception:  # noqa: BLE001
            return
        if "workflow_runs" not in tables:
            return
        now = _utcnow_iso()
        existing = self._connection.execute(
            text("SELECT id FROM workflow_runs WHERE id = :id"),
            {"id": self.run_id},
        ).scalar()
        if existing is None:
            # Determine which columns exist so minimal SQLite test tables work seamlessly.
            cols = {c["name"] for c in sa_inspect(self._connection).get_columns("workflow_runs")}
            row_values: dict[str, Any] = {
                "id": self.run_id,
                "project_id": self.project_id,
                "status": self._status,
                "input": json.dumps(self._input),
                "output": json.dumps({k: v.output for k, v in self._records.items()}),
                "context": json.dumps({"title": self.workflow.name, "workflow_key": self.workflow.key}),
                "error": self._error,
                "created_at": self._started_at,
                "updated_at": now,
                "completed_at": self._completed_at,
                "actor": "harness",
                "workflow_definition_id": f"wfd_{self.workflow.key}",
                "workflow_version_id": f"wfv_{self.workflow.key}",
            }
            use_cols = [c for c in row_values if c in cols]
            col_sql = ", ".join(use_cols)
            param_sql = ", ".join(f":{c}" for c in use_cols)
            self._connection.execute(
                text(f"INSERT INTO workflow_runs ({col_sql}) VALUES ({param_sql})"),
                {c: row_values[c] for c in use_cols},
            )
        else:
            self._connection.execute(
                text(
                    "UPDATE workflow_runs SET status = :status, error = :error, "
                    "completed_at = :completed_at, updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "id": self.run_id,
                    "status": self._status,
                    "error": self._error,
                    "completed_at": self._completed_at,
                    "updated_at": now,
                },
            )

        if "workflow_step_runs" not in tables:
            return
        step_cols = {c["name"] for c in sa_inspect(self._connection).get_columns("workflow_step_runs")}
        for sid in self._order:
            rec = self._records[sid]
            sr_id = f"wfsr_{self.run_id}_{sid}"
            payload_out = {
                **rec.output,
                **({"cost_usd_micros": rec.cost_usd_micros} if rec.cost_usd_micros else {}),
                **({"writer_provenance": rec.provenance} if rec.provenance else {}),
            }
            exists = self._connection.execute(
                text("SELECT id FROM workflow_step_runs WHERE id = :id"),
                {"id": sr_id},
            ).scalar()
            if exists is None:
                sr_values: dict[str, Any] = {
                    "id": sr_id,
                    "project_id": self.project_id,
                    "workflow_run_id": self.run_id,
                    "step_id": sid,
                    "step_kind": rec.kind,
                    "iteration": 0,
                    "status": rec.status,
                    "output": json.dumps(payload_out),
                    "attempt": max(rec.attempt_count, 1 if rec.status != "pending" else 0),
                    "max_attempts": rec.max_attempts,
                    "last_error": rec.error,
                    "started_at": rec.started_at,
                    "completed_at": rec.completed_at,
                    "created_at": rec.started_at or now,
                    "updated_at": now,
                }
                use_cols = [c for c in sr_values if c in step_cols]
                self._connection.execute(
                    text(
                        f"INSERT INTO workflow_step_runs ({', '.join(use_cols)}) "
                        f"VALUES ({', '.join(f':{c}' for c in use_cols)})"
                    ),
                    {c: sr_values[c] for c in use_cols},
                )
            else:
                self._connection.execute(
                    text(
                        "UPDATE workflow_step_runs SET status = :status, output = :output, "
                        "attempt = :attempt, last_error = :last_error, completed_at = :completed_at, "
                        "updated_at = :updated_at WHERE id = :id"
                    ),
                    {
                        "id": sr_id,
                        "status": rec.status,
                        "output": json.dumps(payload_out),
                        "attempt": max(rec.attempt_count, 1 if rec.status != "pending" else 0),
                        "last_error": rec.error,
                        "completed_at": rec.completed_at,
                        "updated_at": now,
                    },
                )

    def _snapshot(self) -> HarnessRunResult:
        duration_ms = max(0, int((time.monotonic() - self._started_mono) * 1000))
        return HarnessRunResult(
            run_id=self.run_id,
            project_id=self.project_id,
            workflow_key=self.workflow.key,
            title=self.workflow.name,
            status=self._status,
            steps=copy.deepcopy(self._records),
            step_order=list(self._order),
            waits=copy.deepcopy(self._waits),
            receipts=copy.deepcopy(self._receipts),
            cost_usd_micros=self._total_cost_usd_micros,
            duration_ms=duration_ms,
            started_at=self._started_at,
            completed_at=self._completed_at,
            waiting_step_id=self._waiting_step_id,
            waiting_kind=self._waiting_kind,
            error=self._error,
        )
