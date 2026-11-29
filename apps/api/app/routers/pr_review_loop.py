"""Interactive ``@boss`` PR-review loop HTTP API (BOSSAPP-1546).

Routes:
- ``POST /v1/pr-review-loop/events`` — ingests a raw or normalized GitHub, GitLab,
  or Azure DevOps inline review comment event and runs the governed Quick Lane
  ``@boss`` fix loop (idempotent receipt, budget reservation, strict file-scope
  confinement, transitive regression verification, and policy-guarded VCS reply).
- ``GET  /v1/pr-review-loop/runs``   — lists recent ``@boss`` PR-review loop
  receipts/runs scoped strictly to ``project_id``.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.identity import P, Scope, permit
from boss_engine.services.pr_review_loop import (
    DEFAULT_QUICK_LANE_CAP_USD_MICROS,
    ReviewCommentParseError,
    handle_pr_review_event,
    list_pr_review_loop_runs,
)

from ..config import get_settings
from ..db import begin, get_engine

router = APIRouter(tags=["pr-review-loop"])


class PrReviewLoopEventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["github", "gitlab", "azure_devops"]
    project_id: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]
    dry_run: bool = False
    budget_cap_usd_micros: int = Field(
        default=DEFAULT_QUICK_LANE_CAP_USD_MICROS, ge=0
    )
    allowed_sibling_tests: list[str] = Field(default_factory=list)
    actor: Optional[str] = Field(default=None, max_length=200)


@router.post("/v1/pr-review-loop/events")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(body="project_id"))
def post_pr_review_loop_event(body: PrReviewLoopEventBody) -> dict[str, Any]:
    """Ingest a GitHub, GitLab, or Azure DevOps inline PR-review event for ``@boss``."""
    settings = get_settings()
    engine = get_engine(settings)
    actor = (body.actor or "").strip() or "pr_review_loop_api"
    try:
        with begin(engine) as connection:
            result = handle_pr_review_event(
                connection,
                project_id=body.project_id.strip(),
                provider=body.provider,
                payload=body.payload,
                budget_cap_usd_micros=body.budget_cap_usd_micros,
                allowed_sibling_tests=body.allowed_sibling_tests,
                dry_run=body.dry_run,
                actor=actor,
            )
    except ReviewCommentParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.to_dict()


@router.get("/v1/pr-review-loop/runs")
@permit(P.WORKFLOW_RUN_READ, scope=Scope.project(query="project_id"))
def get_pr_review_loop_runs(
    project_id: str = Query(..., min_length=1),
    provider: Optional[Literal["github", "gitlab", "azure_devops"]] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """List recent ``@boss`` PR-review loop receipts/runs for a project."""
    settings = get_settings()
    engine = get_engine(settings)
    with begin(engine) as connection:
        items = list_pr_review_loop_runs(
            connection,
            project_id=project_id.strip(),
            limit=limit,
            provider=provider,
        )
    return {"project_id": project_id.strip(), "items": items, "total": len(items)}
