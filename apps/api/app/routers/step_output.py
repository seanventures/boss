"""Workflow step output chunks API with step run-token authorization (BOSSAPP-1541).

* ``POST /v1/workflow-runs/{run_id}/steps/{step_id}/output`` — appends one chunk to a
  running step attempt. Requires BOTH ``workflow_run:control`` permission AND a valid
  ``X-Step-Run-Token`` header cryptographically bound to ``(run_id, step_id, current_attempt)``
  (otherwise HTTP 403). Writes to finished steps or stale attempts are refused (HTTP 409).
* ``GET  /v1/workflow-runs/{run_id}/steps/{step_id}/output`` — lists chunks with
  ``writer_provenance`` (``principal:step:id#attempt``) and ``writer_principal``.
"""
from __future__ import annotations

from typing import Optional

from boss_engine.identity import P, Scope, permit
from boss_engine.services import step_output_auth
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from ..db import begin, get_engine

router = APIRouter(tags=["workflows"])


class StepOutputWriteBody(BaseModel):
    project_id: str
    content: str
    stream: str = Field(default="stdout")
    attempt: Optional[int] = Field(default=None, ge=1)


@router.post("/v1/workflow-runs/{run_id}/steps/{step_id}/output", status_code=201)
@permit(P.WORKFLOW_RUN_CONTROL, scope=Scope.project(body="project_id"))
def post_workflow_step_output(
    run_id: str,
    step_id: str,
    body: StepOutputWriteBody,
    x_step_run_token: Optional[str] = Header(
        default=None, alias=step_output_auth.STEP_RUN_TOKEN_HEADER
    ),
) -> dict:
    """Append an output chunk to a running workflow step.

    Refuses callers holding ``workflow_run:control`` without the step's own
    ``X-Step-Run-Token`` (HTTP 403).
    """
    with begin(get_engine()) as connection:
        try:
            chunk = step_output_auth.append_step_output_chunk(
                connection,
                project_id=body.project_id,
                run_id=run_id,
                step_id=step_id,
                content=body.content,
                stream=body.stream,
                attempt=body.attempt,
                token=x_step_run_token,
            )
        except step_output_auth.StepOutputAuthError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except step_output_auth.StepOutputNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except step_output_auth.StepOutputConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except step_output_auth.StepOutputValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return chunk


@router.get("/v1/workflow-runs/{run_id}/steps/{step_id}/output")
@permit(P.WORKFLOW_READ, scope=Scope.project(query="project_id"))
def get_workflow_step_output(
    run_id: str,
    step_id: str,
    project_id: str = Query(...),
    attempt: Optional[int] = Query(default=None, ge=1),
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=2000),
) -> dict:
    """List output chunks for a workflow step with writer provenance."""
    with begin(get_engine()) as connection:
        chunks = step_output_auth.list_step_output_chunks(
            connection,
            project_id=project_id,
            run_id=run_id,
            step_id=step_id,
            attempt=attempt,
            after_seq=after_seq,
            limit=limit,
        )
    return {
        "project_id": project_id,
        "run_id": run_id,
        "step_id": step_id,
        "chunks": chunks,
    }
