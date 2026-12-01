"""Curated Agency Department Crew Bundles HTTP API (BOSSAPP-1548).

Routes:
- ``GET  /v1/agency-crews``                    — list curated Department Crew Bundles.
- ``GET  /v1/agency-crews/{bundle_id}``        — get full bundle detail (members,
  ``SKILL.md`` playbooks, pre-wired handoff workflow, and governance defaults).
- ``POST /v1/agency-crews/{bundle_id}/install`` — one-click idempotent install of a
  Department Crew Bundle into a project with canonical ``Receipt`` idempotency.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import ProgrammingError

from boss_engine.identity import P, Scope, permit
from boss_engine.services.agency_crews import (
    CrewBundleNotFoundError,
    CrewBundleValidationError,
    get_crew_bundle,
    install_agency_crew_bundle,
    list_crew_bundles,
)
from boss_engine.services.agent_studio import AgentStudioSchemaMissingError

from ..config import get_settings
from ..db import begin, get_engine

router = APIRouter(tags=["agency-crews"])


class AgencyCrewInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    actor: Optional[str] = Field(default=None, max_length=200)


@router.get("/v1/agency-crews")
@permit(P.AGENT_READ, scope=Scope.org())
def get_agency_crews(
    division: Optional[str] = Query(default=None, max_length=80),
) -> dict[str, Any]:
    """List curated Agency Department Crew Bundles with members, skills, and workflows."""
    settings = get_settings()
    items = list_crew_bundles(settings)
    if division:
        clean_div = division.strip().lower()
        items = [item for item in items if str(item.get("division") or "").lower() == clean_div]
    return {
        "items": items,
        "total": len(items),
        "divisions": sorted({str(item["division"]) for item in items}),
    }


@router.get("/v1/agency-crews/{bundle_id}")
@permit(P.AGENT_READ, scope=Scope.org())
def get_agency_crew_detail(bundle_id: str) -> dict[str, Any]:
    """Return full detail for one curated Agency Department Crew Bundle."""
    settings = get_settings()
    try:
        return get_crew_bundle(bundle_id, settings)
    except CrewBundleNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/v1/agency-crews/{bundle_id}/install")
@permit(P.AGENT_PUBLISH, scope=Scope.project(body="project_id"))
def post_install_agency_crew(
    bundle_id: str,
    body: AgencyCrewInstallRequest,
) -> dict[str, Any]:
    """One-click install a curated Agency Department Crew Bundle into a project."""
    settings = get_settings()
    engine = get_engine(settings)
    actor = (body.actor or "").strip() or "vp_agents"
    try:
        with begin(engine) as connection:
            return install_agency_crew_bundle(
                connection,
                project_id=body.project_id.strip(),
                bundle_id=bundle_id,
                actor=actor,
                settings=settings,
            )
    except CrewBundleNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentStudioSchemaMissingError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ProgrammingError as exc:
        orig = getattr(exc, "orig", None)
        name = type(orig).__name__ if orig is not None else type(exc).__name__
        if name == "UndefinedTable" or "does not exist" in str(orig or exc).lower():
            raise HTTPException(status_code=503, detail="Agent Studio schema is not applied.") from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (CrewBundleValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
