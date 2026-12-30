"""Portable workflow export / import (G2, services/workflow_io.py).

    GET  /v1/projects/{project_id}/workflows/{workflow_key}/export
         the workflow as a boss-workflow.v1 document (secrets as vault ref names, roles by key)
    POST /v1/projects/{project_id}/workflows/import/preview
         what the target is missing (skills, MCP servers and grants, role keys, secrets) and
         whether the publish would go through — NOTHING is written
    POST /v1/projects/{project_id}/workflows/import
         apply. Idempotent: the same document twice is one workflow, unchanged. A document the
         target cannot take is refused with the preview attached (409), nothing written.

Thin: every rule lives in ``boss_engine.services.workflow_io``. A tampered document (checksum
mismatch) is 422; a workflow or project that does not exist is 404; a blocked import is 409.
"""
from __future__ import annotations

from typing import Any

from boss_engine.identity import P, Scope, permit
from boss_engine.services import workflow_io
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..db import begin, get_engine

router = APIRouter(tags=["workflows"])


class ImportBody(BaseModel):
    actor: str = Field(default="console", max_length=120)
    document: dict[str, Any]


def _refused(error: workflow_io.WorkflowIOError) -> HTTPException:
    # `said` is the refusal sentence the service composed, carried as data: no exception text
    # (nothing shaped like a traceback) is ever put in a response.
    if isinstance(error, workflow_io.WorkflowIONotFound):
        return HTTPException(status_code=404, detail=error.said)
    if isinstance(error, workflow_io.WorkflowIOBlocked):
        return HTTPException(status_code=409,
                             detail={"error": error.said, "preview": error.preview})
    return HTTPException(status_code=422, detail=error.said)


@router.get("/v1/projects/{project_id}/workflows/{workflow_key}/export")
@permit(P.WORKFLOW_READ, scope=Scope.project(path="project_id"))
def export_workflow(project_id: str, workflow_key: str,
                    actor: str = Query(default="console")) -> dict[str, Any]:
    """The workflow as a portable document. Never a secret value, never a user id."""
    try:
        with begin(get_engine()) as connection:
            return workflow_io.export_workflow(connection, project_id=project_id,
                                               workflow_key=workflow_key, actor=actor)
    except workflow_io.WorkflowIOError as error:
        raise _refused(error) from error


@router.post("/v1/projects/{project_id}/workflows/import/preview")
@permit(P.WORKFLOW_READ, scope=Scope.project(path="project_id"), readonly_post=True)
def preview_workflow_import(project_id: str, payload: ImportBody) -> dict[str, Any]:
    """What this install is missing for the document, before anything is written."""
    try:
        with begin(get_engine()) as connection:
            return workflow_io.preview_import(connection, project_id=project_id,
                                              document=payload.document)
    except workflow_io.WorkflowIOError as error:
        raise _refused(error) from error


@router.post("/v1/projects/{project_id}/workflows/import")
@permit(P.WORKFLOW_PUBLISH, scope=Scope.project(path="project_id"))
def import_workflow(project_id: str, payload: ImportBody) -> dict[str, Any]:
    """Apply the document. Importing the same document twice yields one workflow, unchanged."""
    try:
        with begin(get_engine()) as connection:
            return workflow_io.import_workflow(connection, project_id=project_id,
                                               document=payload.document, actor=payload.actor)
    except workflow_io.WorkflowIOError as error:
        raise _refused(error) from error
