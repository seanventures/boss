"""Regulatory gap analysis and governed remediation (Phase 3): /v1/regulatory/gaps.

Gaps are held per project in process memory (`GapStore`); remediation starts a task through the
same intake every governed build uses, at the risk tier `remediation.classify` picks.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from boss_engine.identity import P, Scope, permit
from boss_engine.services.core import emit_event
from boss_engine.services.intake import CommandIntakeService
from boss_engine.services.regulatory import gaps as gp
from boss_engine.services.regulatory.gaps import synthetic

from ..config import get_settings
from ..db import begin, get_engine

router = APIRouter(tags=["regulatory-gaps"])
_stores: dict[str, gp.GapStore] = {}


def _store(project_id: str) -> gp.GapStore:
    return _stores.setdefault(project_id, gp.GapStore())


def _starter(project_id: str) -> Callable[[dict[str, Any]], Any]:
    """Overridable in tests; production is the governed task intake."""
    return gp.TaskIntakeStarter(intake=CommandIntakeService(get_settings()),
                                begin_fn=lambda: begin(get_engine()), project_id=project_id)


def _audit(project_id: str, event: str, actor: str, gap_id: str, data: dict[str, Any]) -> None:
    with begin(get_engine()) as connection:
        emit_event(connection, project_id, event, actor, "regulatory_gap", gap_id, data)


class AnalyzeRequest(BaseModel):
    project_id: str
    actor: str = "executive_console"
    use_synthetic: bool = False
    obligations: list[dict[str, Any]] = Field(default_factory=list)
    diff: dict[str, Any] = Field(default_factory=dict)
    mappings: list[dict[str, Any]] = Field(default_factory=list)
    controls: list[dict[str, Any]] = Field(default_factory=list)
    code_links: list[dict[str, Any]] = Field(default_factory=list)


class RemediateRequest(BaseModel):
    project_id: str
    actor: str = "executive_console"
    change_kind: Optional[str] = None
    paths: list[str] = Field(default_factory=list)


class OutcomeRequest(BaseModel):
    project_id: str
    actor: str = "executive_console"
    build_id: str
    status: str
    pr_url: Optional[str] = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)


@router.post("/v1/regulatory/gaps/analyze")
@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(body="project_id"))
def analyze_gaps(payload: AnalyzeRequest) -> dict[str, Any]:
    data = synthetic.analysis_inputs() if payload.use_synthetic else payload.model_dump()
    found = gp.analyze(data["obligations"], data["diff"], data["mappings"],
                       data["controls"], data.get("code_links"))
    _store(payload.project_id).put_gaps(found)
    _audit(payload.project_id, "regulatory.gaps.analyzed", payload.actor, "analysis",
           gp.summarize(found))
    return {"project_id": payload.project_id, "summary": gp.summarize(found), "items": found}


@router.get("/v1/regulatory/gaps")
@permit(P.WORK_ITEM_READ, scope=Scope.project(query="project_id"))
def list_gaps(project_id: str = Query(...), kind: Optional[str] = None,
              severity: Optional[str] = None, status: Optional[str] = None) -> dict[str, Any]:
    items = _store(project_id).list(kind, severity, status)
    return {"project_id": project_id, "summary": gp.summarize(items), "items": items}


@router.get("/v1/regulatory/gaps/{gap_id}")
@permit(P.WORK_ITEM_READ, scope=Scope.project(query="project_id"))
def get_gap(gap_id: str, project_id: str = Query(...)) -> dict[str, Any]:
    store = _store(project_id)
    found = store.get(gap_id)
    if not found:
        raise HTTPException(status_code=404, detail="gap not found")
    return {**found, "chain": gp.chain(store, gap_id)}


@router.post("/v1/regulatory/gaps/{gap_id}/remediate", status_code=201)
@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(body="project_id"))
def remediate(gap_id: str, payload: RemediateRequest) -> dict[str, Any]:
    store = _store(payload.project_id)
    found = store.get(gap_id)
    if not found:
        raise HTTPException(status_code=404, detail="gap not found")
    try:
        link = gp.remediate_gap(found, starter=_starter(payload.project_id), store=store,
                                actor=payload.actor, change_kind=payload.change_kind,
                                paths=payload.paths)
    except ValueError as error:
        raise HTTPException(status_code=409 if "already exists" in str(error) else 422,
                            detail=str(error)) from error
    _audit(payload.project_id, "regulatory.gap.remediation_requested", payload.actor, gap_id,
           {"build_id": link["build_id"], "risk_tier": link["risk_tier"],
            "obligation_id": link["obligation_id"]})
    return link


@router.post("/v1/regulatory/gaps/outcome")
@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(body="project_id"))
def build_outcome(payload: OutcomeRequest) -> dict[str, Any]:
    try:
        link = gp.record_build_outcome(_store(payload.project_id), payload.build_id,
                                       status=payload.status, pr_url=payload.pr_url,
                                       evidence=payload.evidence)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if link is None:
        raise HTTPException(status_code=404, detail="no gap is linked to that build")
    _audit(payload.project_id, "regulatory.gap.build_outcome", payload.actor, link["gap_id"],
           {"build_id": payload.build_id, "status": payload.status})
    return link
