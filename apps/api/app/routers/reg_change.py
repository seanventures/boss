"""/v1/reg-change: Regulatory change → controls, gap analysis and remediation (docs/packs/REG-CHANGE.md).

    POST /v1/reg-change/analyses                  {project_id, register, from_version, to_version,
                                                  budget_usd?}: the gap list of a version change
                                                  (the same inputs return the stored analysis)
    GET  /v1/reg-change/analyses?project_id=      the project's analyses, newest first
    GET  /v1/reg-change/analyses/{id}?project_id= one analysis with every result
    GET  /v1/reg-change/gaps?project_id=&obligation_id=&analysis_id=&gaps_only=
    POST /v1/reg-change/gaps/{gap_id}/remediate   {project_id, repository?, test_commands?,
                                                  profile?}: the gap's governed build (on the
                                                  project's bound branch, as the pipeline picks)
    POST /v1/reg-change/evidence/sync             {project_id}: record evidence of merged builds
                                                  whose merge was recorded without it
    GET  /v1/reg-change/chain?project_id=&obligation_id=|gap_id=|run_id=
                                                  obligation → gap → task → PR → approval → evidence

An analysis reads and writes knowledge (knowledge:manage, as adding a rulebook document does) and
may spend on the Control Assessor within ``budget_usd``; remediation starts a build
(code_task:create, as POST /v1/code-tasks does); every read is knowledge:read. The register is
the obligation/control/mapping interface of services/reg_change/model.py, given inline until the
KG-backed register (rulebook ingestion and mapping) is the project's source.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["reg-change"])


class AnalysisBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    project_id: str
    #: "register" on the wire; BaseModel has an attribute of that name.
    register_document: dict[str, Any] = Field(alias="register")
    from_version: str
    to_version: str
    budget_usd: Optional[float] = Field(default=None, ge=0, le=50)


class RemediateBody(BaseModel):
    project_id: str
    repository: Optional[str] = None
    test_commands: list[str] = Field(default_factory=list, max_length=20)
    profile: Optional[str] = None


class SyncBody(BaseModel):
    project_id: str


def _engine() -> Any:
    from boss_engine.db import get_engine

    return get_engine()


def _settings() -> Any:
    from boss_engine.config import get_settings

    return get_settings()


def _actor(request: Request) -> str:
    try:
        from apps.api.app import identity_guard

        ctx = identity_guard.request_auth(request)
    except Exception:  # noqa: BLE001 — a bare test app has no identity middleware
        ctx = None
    if ctx is None:
        return "operator"
    try:
        return identity_guard.actor_for(ctx)
    except Exception:  # noqa: BLE001
        return str(ctx.principal.id)


def _project(connection: Any, project_id: str) -> Optional[str]:
    """The project as the database has it: downstream code (event logs, build paths) gets the id
    read from `projects`, never the request's string (CodeQL py/log-injection, py/path-injection
    flows from the body into shared sinks). None when there is no such project."""
    from sqlalchemy import text

    row = connection.execute(text("SELECT id FROM projects WHERE id = :p"),
                             {"p": project_id}).first()
    return str(row[0]) if row else None


def _commands(values: list[str]) -> Optional[list[str]]:
    """Test commands with no control characters (a newline would forge a log line), or None."""
    out = []
    for value in values:
        if any(not ch.isprintable() for ch in value):
            return None
        out.append(value.replace("\r", "").replace("\n", ""))
    return out


def _refuse(status: int, error: str) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status)


@router.post("/v1/reg-change/analyses", status_code=201)
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def create_analysis(request: Request, body: AnalysisBody) -> Any:
    from boss_engine.db import begin
    from boss_engine.services.reg_change import gaps

    try:
        with begin(_engine()) as connection:
            project_id = _project(connection, body.project_id)
            if project_id is None:
                return _refuse(404, "project not found")
            return gaps.run_analysis(connection, _settings(), project_id, body.register_document,
                                     from_version=body.from_version,
                                     to_version=body.to_version, actor=_actor(request),
                                     budget_usd=body.budget_usd)
    except gaps.AnalysisRefused as refused:
        return _refuse(422, refused.reason)


@router.get("/v1/reg-change/analyses")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def list_analyses(project_id: str, limit: int = 25) -> Any:
    from boss_engine.db import begin
    from boss_engine.services.reg_change import gaps

    with begin(_engine()) as connection:
        return {"project_id": project_id, "items": gaps.list_analyses(connection, project_id,
                                                                      limit=limit)}


@router.get("/v1/reg-change/analyses/{analysis_id}")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def get_analysis(analysis_id: str, project_id: str) -> Any:
    from boss_engine.db import begin
    from boss_engine.services.reg_change import gaps

    with begin(_engine()) as connection:
        found = gaps.stored(connection, project_id, analysis_id)
    return found if found is not None else _refuse(404, "analysis not found")


@router.get("/v1/reg-change/gaps")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def list_gaps(project_id: str, obligation_id: Optional[str] = None,
              analysis_id: Optional[str] = None, gaps_only: bool = False) -> Any:
    from boss_engine.db import begin
    from boss_engine.services.reg_change import gaps

    with begin(_engine()) as connection:
        items = gaps.list_results(connection, project_id, analysis_id=analysis_id,
                                  obligation_id=obligation_id, gaps_only=gaps_only)
    return {"project_id": project_id, "items": items}


@router.post("/v1/reg-change/gaps/{gap_id}/remediate", status_code=201)
@permit(P.CODE_TASK_CREATE, scope=Scope.project(body="project_id"))
def remediate_gap(gap_id: str, request: Request, body: RemediateBody) -> Any:
    from apps.api.app.main import jobs
    from boss_engine.db import begin
    from boss_engine.services.reg_change import remediation

    commands = _commands(body.test_commands)
    if commands is None:
        return _refuse(422, "A test command may not hold a control character (a newline, a tab).")
    try:
        with begin(_engine()) as connection:
            project_id = _project(connection, body.project_id)
            if project_id is None:
                return _refuse(404, "project not found")
            return remediation.remediate(connection, _settings(), jobs, project_id, gap_id,
                                         actor=_actor(request), repository=body.repository,
                                         test_commands=commands,
                                         profile=body.profile)
    except remediation.RemediationRefused as refused:
        return _refuse(422, refused.reason)
    except ValueError:   # start_code_task's preflight (test commands, archived project)
        return _refuse(422, "The build could not start: each test command must be one "
                            "allowlisted executable with its arguments, and the project must "
                            "not be archived.")


@router.post("/v1/reg-change/evidence/sync")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def sync_evidence(body: SyncBody) -> Any:
    from boss_engine.db import begin
    from boss_engine.services.reg_change import evidence

    with begin(_engine()) as connection:
        project_id = _project(connection, body.project_id)
        if project_id is None:
            return _refuse(404, "project not found")
        recorded = evidence.sync(connection, project_id)
    return {"project_id": project_id, "recorded": recorded}


@router.get("/v1/reg-change/chain")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def chain(project_id: str, obligation_id: Optional[str] = None, gap_id: Optional[str] = None,
          run_id: Optional[str] = None) -> Any:
    from boss_engine.db import begin
    from boss_engine.services.reg_change import evidence

    if not (obligation_id or gap_id or run_id):
        return _refuse(422, "Name an obligation_id, a gap_id or a run_id.")
    with begin(_engine()) as connection:
        return {"project_id": project_id,
                **evidence.chain(connection, project_id, obligation_id=obligation_id,
                                 gap_id=gap_id, run_id=run_id)}
