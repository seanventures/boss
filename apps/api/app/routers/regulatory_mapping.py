"""Control library and obligation -> control -> code mapping over HTTP (Solution Pack 2, Phase 3).

GET    /v1/regulatory/controls                       the library (filters: status, domain, owner_role, q)
POST   /v1/regulatory/controls                       add a control
GET    /v1/regulatory/controls/export                the library as CSV or JSON
POST   /v1/regulatory/controls/import                import CSV or JSON (all or nothing; dry_run to preview)
GET    /v1/regulatory/controls/{control_id}          one control
PATCH  /v1/regulatory/controls/{control_id}          change fields
DELETE /v1/regulatory/controls/{control_id}          remove (refused while a confirmed mapping cites it)
GET    /v1/regulatory/controls/{control_id}/trace    control -> obligations and code
GET    /v1/regulatory/mappings                       mappings (filters: status, type, control_id, ...)
POST   /v1/regulatory/mappings                       a person maps by hand (confirmed at once)
POST   /v1/regulatory/mappings/propose               run the deterministic mapper; writes proposals
POST   /v1/regulatory/mappings/{id}/confirm          a person confirms a proposal (audited)
POST   /v1/regulatory/mappings/{id}/reject           a person rejects a proposal (audited)
GET    /v1/regulatory/trace/obligations/{obligation_id}   obligation -> controls -> code
GET    /v1/regulatory/trace/code                     code node -> controls -> obligations

Reads need knowledge:read; every write needs knowledge:manage and step_up=confirmed, the
convention of routers/knowledge.py. A decision is recorded with the verified actor (kg_audit).
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from boss_engine.config import get_settings
from boss_engine.db import begin, get_engine
from boss_engine.identity import P, Scope, permit
from boss_engine.services.knowledge.service import MANAGE, READ, require_confirmation
from boss_engine.services.regulatory.mapping import library, mappings, trace
from boss_engine.services.regulatory.mapping.model import MappingError, NotFound

router = APIRouter(prefix="/v1/regulatory", tags=["regulatory"])
_engine = get_engine(get_settings())


def _actor(connection, project_id: str, actor: str, permission: str) -> None:
    from apps.api.app.main import require_project_actor

    require_project_actor(connection, project_id, actor, permission)


def _http(error: Exception) -> HTTPException:
    if isinstance(error, HTTPException):
        return error
    if isinstance(error, PermissionError):
        return HTTPException(status_code=403, detail=str(error))
    if isinstance(error, NotFound):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, (MappingError, ValueError)):
        return HTTPException(status_code=422, detail=str(error))
    if isinstance(error, LookupError):
        return HTTPException(status_code=404, detail=str(error))
    return HTTPException(status_code=500, detail=error.__class__.__name__)


def _read(project_id: str, actor: str, action):
    try:
        with begin(_engine) as connection:
            _actor(connection, project_id, actor, READ)
            return action(connection)
    except Exception as error:  # noqa: BLE001 - mapped to HTTP
        raise _http(error) from error


def _write(project_id: str, actor: str, step_up: Optional[str], action):
    try:
        require_confirmation(step_up)
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    try:
        with begin(_engine) as connection:
            _actor(connection, project_id, actor, MANAGE)
            return action(connection)
    except Exception as error:  # noqa: BLE001
        raise _http(error) from error


class Manage(BaseModel):
    project_id: str
    actor: str
    step_up: Optional[str] = None


class ControlBody(Manage):
    control_id: str
    title: str
    description: str
    owner_role: str
    frequency: str
    type: str
    status: str = "active"
    data_class: str = "internal"
    domain: str = "other"


class ControlChange(Manage):
    title: Optional[str] = None
    description: Optional[str] = None
    owner_role: Optional[str] = None
    frequency: Optional[str] = None
    type: Optional[str] = None
    status: Optional[str] = None
    data_class: Optional[str] = None
    domain: Optional[str] = None


class ImportBody(Manage):
    format: str
    content: str
    dry_run: bool = False


@router.get("/controls")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def list_controls(project_id: str = Query(...), actor: str = Query(...), status: Optional[str] = None,
                  domain: Optional[str] = None, owner_role: Optional[str] = None, q: Optional[str] = None,
                  limit: int = Query(500, ge=1, le=5000)) -> dict[str, Any]:
    items = _read(project_id, actor, lambda c: library.list_controls(
        c, project_id=project_id, status=status, domain=domain, owner_role=owner_role, q=q, limit=limit))
    return {"items": items, "count": len(items)}


@router.post("/controls")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def create_control(body: ControlBody) -> dict[str, Any]:
    raw = body.model_dump(exclude={"project_id", "actor", "step_up"})
    return _write(body.project_id, body.actor, body.step_up, lambda c: library.create_control(
        c, project_id=body.project_id, control=raw, actor_ref=body.actor))


@router.get("/controls/export")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def export_controls(project_id: str = Query(...), actor: str = Query(...),
                    format: str = Query("json", pattern="^(json|csv)$")) -> dict[str, Any]:
    def run(c):
        items = library.list_controls(c, project_id=project_id, limit=5000)
        return {"format": format, "count": len(items), "content": library.export_controls(items, format)}
    return _read(project_id, actor, run)


@router.post("/controls/import")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def import_controls(body: ImportBody) -> dict[str, Any]:
    return _write(body.project_id, body.actor, body.step_up, lambda c: library.import_controls(
        c, project_id=body.project_id, content=body.content, fmt=body.format, actor_ref=body.actor,
        dry_run=body.dry_run))


@router.get("/controls/{control_id}")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def get_control(control_id: str, project_id: str = Query(...), actor: str = Query(...)) -> dict[str, Any]:
    return _read(project_id, actor, lambda c: library.get_control(c, project_id=project_id, control_id=control_id))


@router.patch("/controls/{control_id}")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def update_control(control_id: str, body: ControlChange) -> dict[str, Any]:
    changes = body.model_dump(exclude={"project_id", "actor", "step_up"}, exclude_none=True)
    return _write(body.project_id, body.actor, body.step_up, lambda c: library.update_control(
        c, project_id=body.project_id, control_id=control_id, changes=changes, actor_ref=body.actor))


@router.delete("/controls/{control_id}")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(query="project_id"))
def delete_control(control_id: str, project_id: str = Query(...), actor: str = Query(...),
                   step_up: Optional[str] = Query(None), force: bool = Query(False)) -> dict[str, Any]:
    return _write(project_id, actor, step_up, lambda c: library.delete_control(
        c, project_id=project_id, control_id=control_id, actor_ref=actor, force=force))


@router.get("/controls/{control_id}/trace")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def control_trace(control_id: str, project_id: str = Query(...), actor: str = Query(...),
                  include_proposed: bool = Query(False)) -> dict[str, Any]:
    return _read(project_id, actor, lambda c: trace.control_trace(
        c, project_id=project_id, control_id=control_id, include_proposed=include_proposed))


@router.get("/mappings")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def list_mappings(project_id: str = Query(...), actor: str = Query(...),
                  status: Optional[str] = Query(None, pattern="^(proposed|confirmed|rejected)$"),
                  type: Optional[str] = Query(None, pattern="^(obligation_control|control_code)$"),
                  control_id: Optional[str] = None, obligation_id: Optional[str] = None,
                  min_confidence: Optional[float] = Query(None, ge=0, le=1),
                  limit: int = Query(500, ge=1, le=5000)) -> dict[str, Any]:
    items = _read(project_id, actor, lambda c: mappings.list_mappings(
        c, project_id=project_id, status=status, mapping_type=type, control_id=control_id,
        obligation_id=obligation_id, min_confidence=min_confidence, limit=limit))
    return {"items": items, "count": len(items)}


class ObligationIn(BaseModel):
    id: str
    text: str
    section: str = ""
    version: str = ""
    scope: Any = None


class ProposeBody(Manage):
    obligations: list[ObligationIn] = Field(default_factory=list)
    code: bool = False
    repo: Optional[str] = None
    top_k: int = Field(3, ge=1, le=20)
    code_top_k: int = Field(5, ge=1, le=50)
    min_score: float = Field(0.15, ge=0, le=1)
    code_min_score: float = Field(0.2, ge=0, le=1)
    dry_run: bool = False


@router.post("/mappings/propose")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def propose(body: ProposeBody) -> dict[str, Any]:
    return _write(body.project_id, body.actor, body.step_up, lambda c: mappings.propose(
        c, project_id=body.project_id, obligations=[o.model_dump() for o in body.obligations],
        code=body.code, repo=body.repo, top_k=body.top_k, code_top_k=body.code_top_k,
        min_score=body.min_score, code_min_score=body.code_min_score, dry_run=body.dry_run,
        requested_by=body.actor))


class ManualMapping(Manage):
    control_id: str
    obligation: Optional[ObligationIn] = None
    code_key: Optional[str] = None
    rationale: str = ""
    actor_role: Optional[str] = None


@router.post("/mappings")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def add_mapping(body: ManualMapping) -> dict[str, Any]:
    return _write(body.project_id, body.actor, body.step_up, lambda c: mappings.add_mapping(
        c, project_id=body.project_id, control_id=body.control_id, actor_ref=body.actor,
        obligation=body.obligation.model_dump() if body.obligation else None, code_key=body.code_key,
        rationale=body.rationale, actor_role=body.actor_role))


class Decision(Manage):
    note: Optional[str] = None
    actor_role: Optional[str] = None
    rationale: Optional[str] = None


@router.post("/mappings/{mapping_id}/confirm")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def confirm(mapping_id: str, body: Decision) -> dict[str, Any]:
    return _write(body.project_id, body.actor, body.step_up, lambda c: mappings.confirm(
        c, project_id=body.project_id, mapping_id=mapping_id, actor_ref=body.actor,
        actor_role=body.actor_role, note=body.note, rationale=body.rationale))


@router.post("/mappings/{mapping_id}/reject")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def reject(mapping_id: str, body: Decision) -> dict[str, Any]:
    return _write(body.project_id, body.actor, body.step_up, lambda c: mappings.reject(
        c, project_id=body.project_id, mapping_id=mapping_id, actor_ref=body.actor,
        actor_role=body.actor_role, note=body.note))


@router.get("/trace/obligations/{obligation_id}")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def obligation_trace(obligation_id: str, project_id: str = Query(...), actor: str = Query(...),
                     include_proposed: bool = Query(False)) -> dict[str, Any]:
    return _read(project_id, actor, lambda c: trace.obligation_trace(
        c, project_id=project_id, obligation_id=obligation_id, include_proposed=include_proposed))


@router.get("/trace/code")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def code_trace(project_id: str = Query(...), actor: str = Query(...), key: str = Query(...),
               include_proposed: bool = Query(False)) -> dict[str, Any]:
    return _read(project_id, actor, lambda c: trace.code_trace(
        c, project_id=project_id, code_key=key, include_proposed=include_proposed))
