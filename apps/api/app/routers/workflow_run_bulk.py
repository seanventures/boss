"""HTTP surface for run tags, run search and bulk stop / run-again / purge (BOSSAPP-1519).

Thin: the rules live in ``boss_engine.services.run_tags`` and ``run_bulk``.

* ``GET  /v1/delivery-workflows/runs/search`` — lean runs of one project by tag, status and
  workflow, newest first, with a stable cursor (`boss runs list`).
* ``POST /v1/delivery-workflows/runs/{run_id}/tags`` — set or remove a run's tags.
* ``POST /v1/delivery-workflows/runs/bulk/preview`` — what a bulk action would do (the count to
  confirm, and why the rest are left out). Nothing changes.
* ``POST /v1/delivery-workflows/runs/bulk/{cancel,rerun,purge}`` — do it, for the count the
  preview showed (`expect`); a different count is a 409 carrying the new preview.

Each action has its own permission, the one its single-run button needs: stop
``workflow_run:control``, run again ``workflow_run:start``, purge ``workflow_run:delete``. Every
route names ONE project and the engine only selects runs inside it.
"""
from __future__ import annotations

from typing import Any, Optional

from boss_engine.identity import P, Scope, permit
from boss_engine.services import run_bulk, run_tags
from boss_engine.services import workflows as workflow_runtime
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from ..db import begin, get_engine

router = APIRouter(tags=["workflows"])


class RunTagsBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    #: Tags to add or change, `{key: value}`.
    set: dict[str, Any] = Field(default_factory=dict)
    #: Keys to remove.
    remove: list[str] = Field(default_factory=list)


class BulkBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    #: Preview only: which action to preview — cancel, rerun or purge.
    action: Optional[str] = None
    #: `k=v` terms (a bare `k` is "has k"), or `{k: v}`.
    tag: Any = None
    status: list[str] = Field(default_factory=list)
    workflow: list[str] = Field(default_factory=list)
    #: Only these runs (the console's selection); still narrowed by the rest of the filter.
    run_ids: list[str] = Field(default_factory=list)
    include_test: bool = False
    #: At most this many runs in this call (capped at 100; 20 for rerun).
    limit: Optional[int] = None
    #: The count the preview showed: the confirmation. Required to act.
    expect: Optional[int] = None
    #: Why: kept on each stopped run, and in the purge's audit record (required for purge).
    reason: Optional[str] = None


def _actor(connection, project_id: str, claimed: Optional[str]) -> str:
    from apps.api.app.main import _delivery_workflow_actor, require_project_actor

    actor = _delivery_workflow_actor(actor=claimed)
    require_project_actor(connection, project_id, actor, "workflow_execute")
    return actor


def _hidden(connection, project_id: str) -> list[str]:
    """The work items with runs here that this viewer may not read (BOSSAPP-876)."""
    from apps.api.app.main import _hidden_work_items

    ids = [row[0] for row in connection.execute(
        text("SELECT DISTINCT work_item_id FROM workflow_runs "
             "WHERE project_id = :p AND work_item_id IS NOT NULL"), {"p": project_id}).all()]
    return sorted(_hidden_work_items(connection, project_id, ids)) if ids else []


def _filter(connection, project_id: str, *, tag: Any, status: Any, workflow: Any,
            run_ids: Any = None, include_test: bool = False) -> run_tags.RunFilter:
    try:
        f = run_tags.parse_filter(tag=tag, status=status, workflow=workflow, run_ids=run_ids,
                                  include_test=include_test)
    except run_tags.RunTagError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    f.hidden_work_items = _hidden(connection, project_id)
    return f


def _body_filter(connection, payload: BulkBody) -> run_tags.RunFilter:
    return _filter(connection, payload.project_id, tag=payload.tag, status=payload.status,
                   workflow=payload.workflow, run_ids=payload.run_ids,
                   include_test=payload.include_test)


@router.get("/v1/delivery-workflows/runs/search")
@permit(P.WORKFLOW_RUN_READ, scope=Scope.project(query="project_id"))
def search_runs(
    project_id: str = Query(...),
    tag: Optional[list[str]] = Query(default=None),
    status: Optional[list[str]] = Query(default=None),
    workflow: Optional[list[str]] = Query(default=None),
    run_id: Optional[list[str]] = Query(default=None),
    include_test: bool = False,
    limit: int = 50,
    cursor: Optional[str] = None,
) -> dict:
    """Runs of this project matching the filter, newest first, without their steps: id, status,
    workflow, title, tags and times. `next_cursor` pages on; `total` counts every match."""
    with begin(get_engine()) as connection:
        f = _filter(connection, project_id, tag=tag, status=status, workflow=workflow,
                    run_ids=run_id, include_test=include_test)
        try:
            return run_tags.search(connection, project_id, f, limit=limit, cursor=cursor)
        except run_tags.RunTagError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/v1/delivery-workflows/runs/{run_id}/tags")
@permit(P.WORKFLOW_RUN_CONTROL, scope=Scope.project(body="project_id"))
def set_run_tags(run_id: str, payload: RunTagsBody) -> dict:
    """Add, change or remove this run's tags. Returns the run's tags afterwards."""
    with begin(get_engine()) as connection:
        actor = _actor(connection, payload.project_id, payload.actor)
        try:
            tags = run_tags.set_tags(connection, payload.project_id, run_id, actor=actor,
                                     tags=payload.set, remove=payload.remove)
        except run_tags.RunTagError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except workflow_runtime.WorkflowNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
    return {"run_id": run_id, "tags": tags}


def _refused(error: Exception) -> JSONResponse:
    if isinstance(error, run_bulk.SelectionChanged):
        return JSONResponse(status_code=409, content={
            "error": "selection_changed", "detail": str(error), "preview": error.plan})
    return JSONResponse(status_code=422, content={"error": "bulk_refused", "detail": str(error)})


@router.post("/v1/delivery-workflows/runs/bulk/preview")
@permit(P.WORKFLOW_RUN_READ, scope=Scope.project(body="project_id"))
def preview_bulk(payload: BulkBody) -> Any:
    """What `action` would do to the runs the filter selects: `count` (send it back as
    `expect`), `run_ids`, `matched`, `remaining`, and the runs left out with why."""
    with begin(get_engine()) as connection:
        f = _body_filter(connection, payload)
        try:
            return run_bulk.plan(connection, payload.project_id, f, str(payload.action or ""),
                                 limit=payload.limit)
        except run_bulk.BulkRefused as error:
            return _refused(error)


@router.post("/v1/delivery-workflows/runs/bulk/cancel")
@permit(P.WORKFLOW_RUN_CONTROL, scope=Scope.project(body="project_id"))
def cancel_bulk(payload: BulkBody) -> Any:
    """Stop every run the confirmed preview named; each stops the work it started too."""
    with begin(get_engine()) as connection:
        actor = _actor(connection, payload.project_id, payload.actor)
        f = _body_filter(connection, payload)
        try:
            return run_bulk.cancel(connection, payload.project_id, f, actor=actor,
                                   reason=payload.reason or "", expect=payload.expect,
                                   limit=payload.limit)
        except (run_bulk.BulkRefused, run_bulk.SelectionChanged) as error:
            return _refused(error)


@router.post("/v1/delivery-workflows/runs/bulk/purge")
@permit(P.WORKFLOW_RUN_DELETE, scope=Scope.project(body="project_id"))
def purge_bulk(payload: BulkBody, request: Request) -> Any:
    """Delete every finished run the confirmed preview named, and record the purge (ids, counts,
    filter, reason, who) in the organisation's audit log in the same transaction."""
    from apps.api.app import identity_guard

    auth = identity_guard.REQUEST_IDENTITY.get()
    with begin(get_engine()) as connection:
        actor = _actor(connection, payload.project_id, payload.actor)
        f = _body_filter(connection, payload)
        try:
            return run_bulk.purge(connection, payload.project_id, f, actor=actor,
                                  reason=payload.reason or "", expect=payload.expect,
                                  auth=auth, limit=payload.limit)
        except (run_bulk.BulkRefused, run_bulk.SelectionChanged) as error:
            # Nothing is deleted on a refusal: the purge's own checks run before any delete.
            return _refused(error)


@router.post("/v1/delivery-workflows/runs/bulk/rerun")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(body="project_id"))
def rerun_bulk(payload: BulkBody) -> Any:
    """Run each finished run of the confirmed preview again, through THE start door (readiness,
    consent, pre-check — each run checked exactly as its own Run again is). Each start is its own
    transaction: a refused one is reported, and the others still start. Tags carry over."""
    from apps.api.app.main import start_delivery_workflow
    from apps.api.app.request_bodies import WorkflowStartBody

    with begin(get_engine()) as connection:
        actor = _actor(connection, payload.project_id, payload.actor)
        f = _body_filter(connection, payload)
        try:
            current = run_bulk.plan(connection, payload.project_id, f, "rerun",
                                    limit=payload.limit)
            if payload.expect is None:
                raise run_bulk.BulkRefused("Confirm the count first: send `expect` with the "
                                           "count the preview showed.")
            if int(payload.expect) != current["count"]:
                raise run_bulk.SelectionChanged(current, int(payload.expect))
        except (run_bulk.BulkRefused, run_bulk.SelectionChanged) as error:
            return _refused(error)
        sources = {row["id"]: row for row in connection.execute(
            text("SELECT r.id, r.input, r.tags, d.workflow_key FROM workflow_runs r "
                 "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
                 "WHERE r.project_id = :p AND r.id = ANY(:ids)"),
            {"p": payload.project_id, "ids": current["run_ids"]}).mappings().all()}
    started: list[dict[str, str]] = []
    refused: list[dict[str, str]] = []
    for run_id in current["run_ids"]:
        source = sources.get(run_id)
        if source is None:
            refused.append({"id": run_id, "reason": "it is gone"})
            continue
        run_input = {k: v for k, v in (source["input"] or {}).items()
                     if not str(k).startswith("adopt_")}
        try:
            out = start_delivery_workflow(WorkflowStartBody(
                project_id=payload.project_id, actor=actor,
                workflow_key=source["workflow_key"], input=run_input, rerun_of=run_id,
                tags=run_tags.tags_of(source["tags"]) or None,
                # One re-run per source run, however often the batch is sent.
                dedupe_key=f"bulk-rerun:{run_id}"))
            started.append({"id": run_id, "new_run_id": str((out.get("run") or {}).get("id") or "")})
        except HTTPException as error:
            detail = error.detail if isinstance(error.detail, str) else (
                (error.detail or {}).get("message") or (error.detail or {}).get("error")
                if isinstance(error.detail, dict) else str(error.detail))
            refused.append({"id": run_id, "reason": str(detail or error.status_code)})
    return {"action": "rerun", "started": started, "count": len(started), "refused": refused,
            "remaining": current["remaining"], "filter": current["filter"]}
