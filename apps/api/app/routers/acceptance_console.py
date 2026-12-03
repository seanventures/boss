"""The acceptance console's routes (BOSSAPP-1224 AA-I, BOSSAPP-1226 AA-K; LLD §8).

A run's acceptance verdict and its flow, one check's commands for the exec drawer, "Check again",
the project's findings ledger, one finding's life, waive / re-open (a person), file a ticket, file
every open gap, and "Send back" on a not-accepted card. Every route is a thin client of
boss_engine.services.acceptance.console — the MCP tools call the same functions.
"""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from boss_engine.db import begin
from boss_engine.identity import P, Scope, lineage, permit
from boss_engine.identity.principal import PrincipalKind, PrincipalStatus
from boss_engine.services.acceptance import console


class AcceptanceJobLease(BaseModel):
    """A worker's lease of one `acceptance.check` job: all it may say. Nothing else is read."""
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(min_length=1, max_length=100)
    worker_id: str = Field(min_length=1, max_length=200)
    lease_token: str = Field(min_length=1, max_length=500)


class FindingMove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["waived", "wont_fix", "open"]
    reason: Optional[str] = Field(default=None, max_length=2000)


class FileOpen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pr: Optional[str] = Field(default=None, max_length=500)
    lineage: Optional[str] = Field(default=None, max_length=100)


def _person() -> str:
    """The signed-in PERSON making this request (a waiver is a person's word)."""
    ctx, acting = lineage.current_context(), lineage.current()
    if (ctx is None or ctx.principal.kind != PrincipalKind.USER
            or ctx.principal.status != PrincipalStatus.ACTIVE or ctx.run_token is not None
            or (acting is not None and (acting.run_id or acting.chain or acting.system))):
        raise HTTPException(403, "Sign in as a person to waive or re-open a finding.")
    return ctx.principal.id


def build_acceptance_console_router(*, engine, settings, require_reader,
                                    require_write_actor) -> APIRouter:
    router = APIRouter(tags=["acceptance"])

    def project_of(connection, table: str, object_id: str) -> str:
        pid = connection.execute(text(f"SELECT project_id FROM {table} WHERE id = :i"),
                                 {"i": object_id}).scalar()
        if pid is None:
            raise HTTPException(404, "not found")
        return str(pid)

    @router.post("/v1/acceptance-checks/run")
    @permit(P.WORKER_LEASE)
    def run_acceptance_check(body: AcceptanceJobLease):
        """The worker hands its LEASED `acceptance.check` job here (acceptance-sandbox-on-install,
        2026-12-03): only this container runs the sandbox entrypoint with NET_ADMIN, so only here
        is the Acceptance Agent's sandbox sealed. The body names the lease and nothing else; the
        payload — the build, the run's target, the policy's limits — is read from the job row
        BOSS wrote, once the lease is proven this worker's and live (409 otherwise, nothing
        runs). At most API_SLOTS run at once; past that the job is handed back to the queue."""
        from apps.api.app.main import require_worker_principal
        from boss_engine.db import background
        from boss_engine.services.acceptance import session as acc_session

        require_worker_principal()
        try:
            with background():
                return acc_session.execute_leased_job(
                    engine, settings(), job_id=body.job_id, worker_id=body.worker_id,
                    lease_token=body.lease_token)
        except acc_session.LeaseRefused as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @router.get("/v1/workflow-runs/{run_id}/acceptance")
    @permit(P.WORKFLOW_RUN_READ, scope=Scope.of("workflow_run", path="run_id"))
    def run_acceptance(run_id: str):
        with begin(engine) as connection:
            pid = project_of(connection, "workflow_runs", run_id)
            require_reader(connection, pid)
            try:
                return console.run_view(connection, pid, run_id)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc

    @router.post("/v1/workflow-runs/{run_id}/acceptance/recheck")
    @permit(P.WORKFLOW_RUN_CONTROL, scope=Scope.of("workflow_run", path="run_id"))
    def recheck_acceptance(run_id: str):
        with begin(engine) as connection:
            pid = project_of(connection, "workflow_runs", run_id)
            actor = require_write_actor(connection, pid, None, "workflow_execute")
            try:
                return console.recheck(connection, settings(), run_id, actor=actor,
                                       project_id=pid)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc

    @router.get("/v1/acceptance-checks/{check_id}")
    @permit(P.WORKFLOW_RUN_READ, scope=Scope.of("acceptance_check", path="check_id"))
    def acceptance_check(check_id: str, command: Optional[str] = None):
        with begin(engine) as connection:
            pid = project_of(connection, "acceptance_checks", check_id)
            require_reader(connection, pid)
            try:
                return console.check_detail(connection, check_id, command or None)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc

    @router.get("/v1/projects/{project_id}/findings")
    @permit(P.WORK_ITEM_READ, scope=Scope.project(path="project_id"))
    def list_findings(project_id: str, status: str = "live", severity: str = "minor",
                      pr: Optional[str] = None, lineage: Optional[str] = None,
                      kind: Optional[str] = None, finder: Optional[str] = None,
                      q: Optional[str] = None, limit: int = 50, offset: int = 0):
        with begin(engine) as connection:
            require_reader(connection, project_id)
            return console.list_findings(connection, project_id, status=status,
                                         severity=severity or "minor", pr=pr or None,
                                         lineage=lineage or None, kind=kind or None,
                                         finder=finder or None, q=q or None, limit=limit,
                                         offset=offset)

    @router.get("/v1/findings/{finding_id}")
    @permit(P.WORK_ITEM_READ, scope=Scope.of("acceptance_finding", path="finding_id"))
    def get_finding(finding_id: str):
        with begin(engine) as connection:
            pid = project_of(connection, "findings", finding_id)
            require_reader(connection, pid)
            return console.finding_detail(connection, finding_id, project_id=pid)

    @router.patch("/v1/findings/{finding_id}")
    @permit(P.WORK_ITEM_MANAGE, scope=Scope.of("acceptance_finding", path="finding_id"))
    def move_finding(finding_id: str, payload: FindingMove):
        person = _person()
        with begin(engine) as connection:
            pid = project_of(connection, "findings", finding_id)
            require_write_actor(connection, pid, person, "decision_resolve")
            try:
                if payload.status == "open":
                    return console.reopen(connection, finding_id, actor=person, project_id=pid)
                if not str(payload.reason or "").strip():
                    raise HTTPException(422, "A waiver needs a reason.")
                return console.waive(connection, finding_id, actor=person,
                                     reason=str(payload.reason), to=payload.status,
                                     project_id=pid)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from exc
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

    @router.post("/v1/findings/{finding_id}/file")
    @permit(P.WORK_TRACKER_WRITE, scope=Scope.of("acceptance_finding", path="finding_id"))
    def file_finding(finding_id: str):
        with begin(engine) as connection:
            pid = project_of(connection, "findings", finding_id)
            actor = require_write_actor(connection, pid, None, "workflow_execute")
            try:
                return console.file_one(connection, settings(), finding_id, actor=actor,
                                        project_id=pid)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

    @router.post("/v1/projects/{project_id}/findings/file-open")
    @permit(P.WORK_TRACKER_WRITE, scope=Scope.project(path="project_id"))
    def file_open_findings(project_id: str, payload: Optional[FileOpen] = None):
        body = payload or FileOpen()
        with begin(engine) as connection:
            actor = require_write_actor(connection, project_id, None, "workflow_execute")
            return console.file_open(connection, settings(), project_id, actor=actor,
                                     pr=body.pr or None, lineage=body.lineage or None)

    @router.post("/v1/decisions/{decision_id}/acceptance/send-back")
    @permit(P.DECISION_APPROVE, scope=Scope.of("decision", path="decision_id"))
    def send_back(decision_id: str):
        with begin(engine) as connection:
            pid = project_of(connection, "decisions", decision_id)
            actor = require_write_actor(connection, pid, None, "decision_resolve")
            try:
                return console.send_back(connection, decision_id, actor=actor, project_id=pid)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except console.SendBackRefused as exc:
                raise HTTPException(409, str(exc)) from exc

    return router
