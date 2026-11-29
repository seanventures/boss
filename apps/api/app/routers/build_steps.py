"""Read-only progress inspection for recorded build steps (BOSSAPP-1515).

Exposes:
* ``GET /v1/code-tasks/{run_id}/steps`` — returns the durable step sequence
  (workspace -> design -> plan -> write -> test -> review -> repair -> pr),
  completed steps, checkpoints, and the exact next step a restart will resume at.

Tenant-scoped to ``project_id`` and guarded by ``P.CODE_TASK_READ``.
"""
from __future__ import annotations

from boss_engine.identity import P, Scope, permit
from boss_engine.services import build_steps as build_steps_service
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import text

from ..db import begin, get_engine

router = APIRouter(tags=["code-tasks"])


@router.get("/v1/code-tasks/{run_id}/steps")
@permit(P.CODE_TASK_READ, scope=Scope.project(query="project_id"))
def get_code_task_recorded_steps(
    run_id: str,
    project_id: str = Query(...),
) -> dict:
    """Return recorded build steps and resume state for a governed build run."""
    with begin(get_engine()) as connection:
        run_row = connection.execute(
            text(
                "SELECT id, project_id, status, phase, title "
                "FROM code_task_runs "
                "WHERE id = :run_id AND project_id = :project_id"
            ),
            {"run_id": run_id, "project_id": project_id},
        ).mappings().first()
        if run_row is None:
            raise HTTPException(
                status_code=404,
                detail=f"Code task run {run_id!r} was not found in project {project_id!r}.",
            )
        summary = build_steps_service.build_resume_summary(
            connection, run_id, project_id=project_id
        )
        summary["run_status"] = run_row["status"]
        summary["run_phase"] = run_row["phase"]
        summary["title"] = run_row["title"]
        return summary
