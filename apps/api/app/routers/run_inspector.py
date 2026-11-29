"""Unified Run Inspector API router (BOSSAPP-1517).

Exposes:
* ``GET /v1/runs/{run_id}/inspect`` — returns a unified timeline inspection for
  any BOSS run kind (``workflow``, ``build``, ``meeting``, ``deploy``) scoped
  to ``project_id`` and guarded by ``P.WORKFLOW_RUN_READ``.
"""
from __future__ import annotations

from typing import Optional

from boss_engine.identity import P, Scope, permit
from boss_engine.services import run_inspector as run_inspector_service
from fastapi import APIRouter, HTTPException, Query

from ..db import begin, get_engine

router = APIRouter(tags=["runs"])


@router.get("/v1/runs/{run_id}/inspect")
@permit(P.WORKFLOW_RUN_READ, scope=Scope.project(query="project_id"))
def inspect_unified_run(
    run_id: str,
    project_id: str = Query(...),
    run_kind: Optional[str] = Query(default=None),
) -> dict:
    """Return the unified inspection timeline for any BOSS run kind."""
    with begin(get_engine()) as connection:
        try:
            return run_inspector_service.inspect_run(
                connection,
                run_id,
                project_id=project_id,
                run_kind=run_kind,
            )
        except run_inspector_service.InvalidRunKindError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except run_inspector_service.RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
