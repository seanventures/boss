"""Phase 3: the obligation register, over HTTP.

GET  /v1/regulatory/obligations              the register (latest version of each rulebook, or one version)
GET  /v1/regulatory/obligations/rulebooks    ingested rulebook versions
GET  /v1/regulatory/obligations/diff         added / changed / removed between two versions
GET  /v1/regulatory/obligations/{id}         one obligation
POST /v1/regulatory/obligations/ingest       ingest a PDF, HTML or text rulebook (a new version yields a diff)

Reads need knowledge:read, ingest needs knowledge:manage with step_up=confirmed in the body (the
same confirmation shape as routers/knowledge_documents.py). Every ingest is written to the
knowledge audit log. The scripted parser is the default; ``model_assist`` opts in to the governed
engine path (spend follows the existing knowledge budget).
"""
from __future__ import annotations

import base64
import binascii
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from boss_engine.config import get_settings
from boss_engine.db import begin, get_engine
from boss_engine.identity import P, Scope, permit
from boss_engine.services import regulatory
from boss_engine.services.knowledge.service import MANAGE, READ, require_confirmation

router = APIRouter(prefix="/v1/regulatory/obligations", tags=["regulatory"])
_settings = get_settings()
_engine = get_engine(_settings)


def _actor(connection, project_id: str, actor: str, permission: str) -> None:
    from apps.api.app.main import require_project_actor

    require_project_actor(connection, project_id, actor, permission)


def _http(error: Exception) -> HTTPException:
    if isinstance(error, HTTPException):
        return error
    if isinstance(error, PermissionError):
        return HTTPException(status_code=403, detail=str(error))
    if isinstance(error, LookupError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, ValueError):  # ObligationRefused, PackRefused, bad filters
        return HTTPException(status_code=422, detail=str(error))
    return HTTPException(status_code=500, detail=error.__class__.__name__)


class IngestBody(BaseModel):
    project_id: str
    actor: str
    step_up: Optional[str] = None
    filename: str
    content_base64: str
    version: Optional[str] = None
    rulebook_id: Optional[str] = None
    title: Optional[str] = None
    regulator: Optional[str] = None
    effective_date: Optional[str] = None
    source_url: Optional[str] = ""
    replace: bool = False
    model_assist: bool = False


@router.get("")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def list_obligations_route(
    project_id: str = Query(...), actor: str = Query(...), rulebook_id: Optional[str] = None,
    version: Optional[str] = None, status: Optional[str] = None, type: Optional[str] = None,  # noqa: A002
    data_class: Optional[str] = None, q: Optional[str] = None,
    limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    try:
        with begin(_engine) as connection:
            _actor(connection, project_id, actor, READ)
            return regulatory.list_obligations(
                connection, project_id=project_id, rulebook_id=rulebook_id, version=version,
                status=status, type=type, data_class=data_class, query=q, limit=limit, offset=offset)
    except Exception as error:  # noqa: BLE001
        raise _http(error) from error


@router.get("/rulebooks")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def list_rulebooks_route(project_id: str = Query(...), actor: str = Query(...)) -> dict[str, Any]:
    try:
        with begin(_engine) as connection:
            _actor(connection, project_id, actor, READ)
            return {"rulebooks": regulatory.list_rulebooks(connection, project_id=project_id)}
    except Exception as error:  # noqa: BLE001
        raise _http(error) from error


@router.get("/diff")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def diff_route(project_id: str = Query(...), actor: str = Query(...), rulebook_id: str = Query(...),
               from_version: str = Query(...), to_version: str = Query(...)) -> dict[str, Any]:
    try:
        with begin(_engine) as connection:
            _actor(connection, project_id, actor, READ)
            return regulatory.diff_versions(connection, project_id=project_id, rulebook_id=rulebook_id,
                                            from_version=from_version, to_version=to_version)
    except Exception as error:  # noqa: BLE001
        raise _http(error) from error


@router.get("/{obligation_id}")
@permit(P.KNOWLEDGE_READ, scope=Scope.project(query="project_id"))
def get_obligation_route(obligation_id: str, project_id: str = Query(...),
                         actor: str = Query(...)) -> dict[str, Any]:
    try:
        with begin(_engine) as connection:
            _actor(connection, project_id, actor, READ)
            return regulatory.get_obligation(connection, project_id=project_id, obligation_id=obligation_id)
    except Exception as error:  # noqa: BLE001
        raise _http(error) from error


@router.post("/ingest")
@permit(P.KNOWLEDGE_MANAGE, scope=Scope.project(body="project_id"))
def ingest_route(body: IngestBody) -> dict[str, Any]:
    try:
        require_confirmation(body.step_up)
    except PermissionError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        payload = base64.b64decode(body.content_base64 or "", validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=422, detail="The file did not arrive whole: send it again.") from error
    try:
        with begin(_engine) as connection:
            _actor(connection, body.project_id, body.actor, MANAGE)
            regulatory.ensure_pack(connection, project_id=body.project_id, set_by=body.actor)
            refiner = None
            if body.model_assist:
                from boss_engine.services.regulatory import refine

                refiner = refine.make_refiner(refine.engine_ask(connection, _settings, body.project_id))
            return regulatory.ingest_rulebook(
                connection, project_id=body.project_id, payload=payload, filename=body.filename,
                version=body.version, rulebook_id=body.rulebook_id, title=body.title,
                regulator=body.regulator, effective_date=body.effective_date,
                source_url=body.source_url or "", actor_kind="person", actor_ref=body.actor,
                replace=body.replace, refiner=refiner)
    except Exception as error:  # noqa: BLE001
        raise _http(error) from error
