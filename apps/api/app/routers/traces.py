"""Run traces and agent health over HTTP (AP-P4, BOSSAPP-1055; AGENT_PLATFORM §4.8).

The data the console's Run trace (wireframe A6) and Health (A5) screens draw:

  GET /v1/runs/{run_id}/trace               the run as a tree of act-parented spans, each with its
                                            place on the timeline (offset_pct/width_pct), cost and
                                            tokens (from llm_calls: the spans sum to the run's
                                            llm_calls total, `totals.reconciled`), child runs
  GET /v1/decisions/{decision_id}/trace     the run behind a Decision card, and its tree — the
                                            "open the trace from the decision" path (two hops)
  GET /v1/spans/{span_id}                   one span with its redacted input and output
  GET /v1/observability/agent-health        per agent: runs, ok rate, p95, cost, last run, the
                                            last failed run to open; online evaluators' week;
                                            per deployment and the system services (AP-P3)

Reads only; `observability:read` at the project.
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit


def build_traces_router(*, engine, require_reader: Callable[..., None]) -> APIRouter:
    from boss_engine.services import online_evaluators, traces

    router = APIRouter(tags=["observability"])

    @router.get("/v1/runs/{run_id}/trace")
    @permit(P.OBSERVABILITY_READ, scope=Scope.project(query="project_id"))
    def run_trace(run_id: str, project_id: str, depth: int = 2) -> dict[str, Any]:
        """The run's span tree (see the module docstring), child runs to `depth` levels."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            got = traces.run_trace(connection, project_id, run_id, depth=max(1, min(depth, 4)))
        if got is None:
            raise HTTPException(status_code=404, detail="BOSS has no trace of that run.")
        return got

    @router.get("/v1/decisions/{decision_id}/trace")
    @permit(P.OBSERVABILITY_READ, scope=Scope.project(query="project_id"))
    def decision_trace(decision_id: str, project_id: str, depth: int = 2) -> dict[str, Any]:
        """The run that produced this Decision, and its tree: decision → run → spans."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            decision = connection.execute(text(
                "SELECT id, question, status, created_at FROM decisions "
                "WHERE id = :d AND project_id = :p"),
                {"d": decision_id, "p": project_id}).mappings().first()
            if decision is None:
                raise HTTPException(status_code=404, detail="Decision not found.")
            found = traces.run_for_decision(connection, project_id, decision_id)
            tree = traces.run_trace(connection, project_id, found["run_id"],
                                    depth=max(1, min(depth, 4))) if found else None
        out = {"decision": {"id": decision["id"], "question": decision["question"],
                            "status": decision["status"],
                            "created_at": decision["created_at"].isoformat()},
               "run_id": (found or {}).get("run_id"), "found_by": (found or {}).get("found_by"),
               "trace": tree}
        if tree is None:
            out["note"] = ("No run is linked to this Decision (a person raised it, or it "
                           "predates traces).") if found is None else \
                "The run is known but BOSS holds no trace of it."
        return out

    @router.get("/v1/spans/{span_id}")
    @permit(P.OBSERVABILITY_READ, scope=Scope.project(query="project_id"))
    def span(span_id: str, project_id: str) -> dict[str, Any]:
        """One span with its redacted input and output (hot from the database, cold from the
        payload store; an expired payload says so)."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            got = traces.span_detail(connection, project_id, span_id)
            if got is not None:
                _gate_sealed_payloads(connection, project_id, got)
        if got is None:
            raise HTTPException(status_code=404, detail="Span not found.")
        return got

    @router.get("/v1/observability/agent-health")
    @permit(P.OBSERVABILITY_READ, scope=Scope.project(query="project_id"))
    def agent_health(project_id: str, hours: int = 24) -> dict[str, Any]:
        """Is every agent alive, fast and within budget? Per agent over the window, and each
        online evaluator's week (paused at its cap or not)."""
        hours = max(1, min(int(hours), 24 * 30))
        with begin(engine) as connection:
            require_reader(connection, project_id)
            # AP-P3: per DEPLOYMENT too (state, ok rate, p95, cost, last failure in plain
            # words, paused), and the system services that are not agents (D7).
            from boss_engine.services import agent_health as deployed, system_services

            rows = deployed.deployments(connection, project_id, hours=hours)
            return {"hours": hours,
                    "agents": traces.agent_health(connection, project_id, hours=hours),
                    "evaluators": online_evaluators.weeks(connection, project_id),
                    "deployments": rows, "alerts": deployed.alerts(rows),
                    "system_services": system_services.listing(connection)}

    return router


__all__ = ["build_traces_router"]


def _gate_sealed_payloads(connection: Any, project_id: str, span: dict) -> None:
    """A payload sealed at rest (BOSSAPP-1522) is shown only to a caller holding run_content:read,
    and every opening is audited (run_data.decrypted, coalesced). Without it the span keeps its
    metadata and says why the body is hidden. A plaintext (legacy) payload is unchanged."""
    from boss_engine.identity import run_content

    sealed = [d for d in ("input", "output") if isinstance(span.get(d), dict) and span[d].get("sealed")]
    if not sealed:
        return
    from boss_engine.identity.run_data_keys import RunDataKeyError

    allowed, actor = run_content.caller_may_read(connection, project_id)
    note = "Sealed at rest. Opening it needs Read run content."
    if allowed:
        try:
            run_content.record_read(connection, actor_principal_id=actor, scope_kind="agent_run",
                                    scope_id=str(span.get("run_id") or ""), project_id=project_id,
                                    table="trace_payloads", column="body", count=len(sealed))
        except RunDataKeyError:   # FAIL CLOSED: a read that cannot be audited is not shown
            allowed, note = False, "Sealed at rest; this read could not be audited, so it is not shown."
    for direction in sealed:
        if not allowed:
            span[direction] = {**span[direction], "body": None, "note": note}

