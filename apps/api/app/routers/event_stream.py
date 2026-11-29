"""GET /v1/events/stream — realtime event push, authorized per event (BOSSAPP-835).

The route's declaration checks the viewer may read activity where they asked (the project named,
or the org). That is only the door: every event is then checked against THIS viewer's permissions
at THAT event's project, for THAT event's kind (boss_engine.services.event_stream), before a byte
of it is written to the connection.

    ?project_id=   only this project's events
    ?kinds=        comma list: exact kinds ("decision.created") or prefixes ("decision.", "code_task*")
    Last-Event-ID  (header, or ?last_event_id=) replay the durable events after that one first
    ?max_seconds=  close after this long (1..1800, default 600); EventSource reconnects with
                   Last-Event-ID, so nothing is lost across the reconnect
    ?sources=      comma list of event,turn,step,meeting,output (default event): the live
                   transcript, step state, meeting state and step output (BOSSAPP-1510), each
                   with its payload and authorized per row as its polling read is
    ?run_id=       comma list (at most 8): the runs a live source is streamed for; required for
                   turn and output, which are never streamed project-wide

Overflow (a slow reader) and a listener gap send ``event: resync``: refetch what you show.
``event: ready`` says the stream is subscribed and caught up: read your snapshot now.

GET/POST /v1/workflow-runs/{run_id}/steps/{step_id}/output — a step's own output stream
(services/step_output.py): read it from a cursor, or append a chunk to it.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text

from boss_engine.identity import P, Scope, permit
from boss_engine.services import event_stream as es

from ..db import get_engine

router = APIRouter(tags=["events"])


def viewer_for(request: Request, engine) -> object:
    """Who is reading, captured NOW (the stream outlives the request's context variables): the
    verified identity context when there is one, else the legacy member rule's principal."""
    from boss_engine.identity import lineage

    ctx = getattr(request.state, "identity", None) or lineage.current_context()
    if ctx is not None:
        return es.IdentityViewer(ctx, engine)
    from apps.api.app import identity_guard
    from apps.api.app.main import current_api_principal, current_transport_authenticated

    return es.LegacyViewer(current_api_principal.get(), bool(current_transport_authenticated.get()),
                           engine, enforced=identity_guard.identity_enforced())


@router.get("/v1/events/stream")
@permit(P.ACTIVITY_READ, scope=Scope.project_or_org(query="project_id"))
async def stream_events(
    request: Request,
    project_id: Optional[str] = Query(default=None),
    kinds: Optional[str] = Query(default=None, max_length=1000),
    last_event_id: Optional[str] = Query(default=None, max_length=200),
    max_seconds: int = Query(default=600, ge=1, le=1800),
    sources: Optional[str] = Query(default=None, max_length=200),
    run_id: Optional[str] = Query(default=None, max_length=2000),
):
    """Server-sent events: one `data:` JSON object per event (or live row) the viewer may see."""
    engine = get_engine()
    viewer = viewer_for(request, engine)
    interest = es.Interest.parse(kinds, project_id, sources, run_id)
    if interest.sources & es.RUN_SCOPED and not interest.run_ids:
        raise HTTPException(status_code=400,
                            detail="sources turn and output stream named runs only: add run_id")
    anchor = (request.headers.get("last-event-id") or last_event_id or "").strip() or None
    hub = es.get_hub(engine)
    return StreamingResponse(
        es.stream(engine, hub, viewer, interest, last_event_id=anchor,
                  max_seconds=float(max_seconds)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


def _workflow_run_project(connection, run_id: str) -> str:
    from apps.api.app.main import require_project_reader

    project = connection.execute(text("SELECT project_id FROM workflow_runs WHERE id = :r"),
                                 {"r": run_id}).scalar()
    if project is None:
        raise HTTPException(status_code=404, detail="workflow run not found")
    require_project_reader(connection, project)
    return str(project)


@router.get("/v1/workflow-runs/{run_id}/steps/{step_id}/output")
@permit(P.WORKFLOW_RUN_READ, scope=Scope.of("workflow_run", path="run_id"))
def read_step_output(run_id: str, step_id: str, after: int = Query(default=0, ge=0),
                     limit: int = Query(default=200, ge=1, le=500)) -> dict:
    """A step's output stream from `after` (a seq), oldest first. Live chunks after the last one
    arrive on GET /v1/events/stream?sources=output&run_id=<run>."""
    from boss_engine.services import step_output

    with get_engine().begin() as connection:
        _workflow_run_project(connection, run_id)
        return step_output.read(connection, run_id=run_id, step_id=step_id, after=after,
                                limit=limit)


@router.post("/v1/workflow-runs/{run_id}/steps/{step_id}/output")
@permit(P.WORKFLOW_RUN_CONTROL, scope=Scope.of("workflow_run", path="run_id"))
def write_step_output(run_id: str, step_id: str, request: Request,
                      payload: dict[str, Any] = Body(...)) -> dict:
    """Append to a step's output stream, as THAT STEP'S RUNNING ATTEMPT:
    `{"attempt": <the step's current attempt>, "chunk": "text" | {...}, "stream": "default",
    "end": false}`. Refused (409) unless the step is working and `attempt` is its current one,
    the stream is one of step_output.STREAMS and not ended, and the step's output is under its
    cap. Redacted, then clipped; the writer (this principal, and the attempt) is recorded."""
    from boss_engine.services import step_output

    try:
        attempt = int(payload.get("attempt"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422,
                            detail="attempt: the step's current attempt is required") from None
    stream = str(payload.get("stream") or "default")
    chunk = payload.get("chunk")
    engine = get_engine()
    kept = False
    try:
        with engine.begin() as connection:
            project = _workflow_run_project(connection, run_id)
            writer = f"{_principal_of(request)}:step:{step_id}#{attempt}"
            if chunk is not None:
                kind = "text" if isinstance(chunk, str) else "json"
                raw = chunk if kind == "text" else json.dumps(chunk, default=str)
                kept = step_output.append(
                    connection, project_id=project, run_kind="workflow_run", run_id=run_id,
                    step_id=step_id, stream=stream, kind=kind,
                    chunk=step_output.redact_chunk(raw), writer=writer, attempt=attempt) is not None
            if payload.get("end"):
                step_output.append(connection, project_id=project, run_kind="workflow_run",
                                   run_id=run_id, step_id=step_id, stream=stream, kind="end",
                                   chunk="", writer=writer, attempt=attempt)
    except step_output.StepOutputRefused as refused:
        raise HTTPException(status_code=409, detail=str(refused)) from None
    return {"kept": kept, "run_id": run_id, "step_id": step_id, "stream": stream}


def _principal_of(request: Request) -> str:
    """Who is writing: the verified identity's principal, else the legacy key's principal."""
    from boss_engine.identity import lineage

    ctx = getattr(request.state, "identity", None) or lineage.current_context()
    if ctx is not None:
        return str(ctx.principal.id)
    from apps.api.app.main import current_api_principal

    return str(current_api_principal.get() or "local")


__all__ = ["read_step_output", "router", "viewer_for", "write_step_output"]
