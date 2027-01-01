"""The person takes part in a PRD panel (engine/boss_engine/services/meeting_discussion.py).

    POST /v1/meeting-rooms/{run_id}/messages   a question, pushback, idea or constraint, stored in
                                               the meeting's transcript as the person's; a waiting
                                               panel answers it at once
    POST /v1/meeting-rooms/{run_id}/continue   "Continue": the waiting panel runs its next phase
    POST /v1/meeting-rooms/{run_id}/pacing     "Discuss with me" / "Run it" for this panel

The discussion itself is read with the room: GET /v1/meeting-rooms/{id} carries `discussion`.
Mounted from platform.py. Every fact is in Postgres, so any API instance serves any call.

THE BOUNDARY (CodeQL flows, #708/#691's lesson): nothing the request sent goes deeper than this
file. The project and run ids are held to their shapes and looked up, and only the ids THE
DATABASE returns reach the service, the jobs and the events; the actor is the signed-in
principal, never a name in the body; the words are normalised and bounded; the kind and the
pacing are whitelisted.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["meeting-discussion"])


class MeetingMessageBody(BaseModel):
    project_id: str
    body: str
    kind: Optional[str] = None


class MeetingContinueBody(BaseModel):
    project_id: str


class MeetingPacingBody(BaseModel):
    project_id: str
    pacing: str


def _world() -> tuple[Any, Any]:
    from apps.api.app.main import database_is_reachable, engine, jobs

    if not database_is_reachable(engine):
        raise HTTPException(status_code=503, detail="Postgres is not reachable.")
    return engine, jobs


def _principal_actor() -> str:
    """The signed-in person: the guard's actor when identity is enforced, else the request's
    principal, else the install's default member. Never a name from the body."""
    from apps.api.app import identity_guard
    from apps.api.app.main import current_api_principal

    return str(identity_guard.request_actor() or current_api_principal.get() or "ceo").strip() or "ceo"


def _known(connection: Any, project_raw: Any, run_raw: Any) -> tuple[str, str, str]:
    """(project_id, run_id, actor): the ids as the database holds them, the actor bound to the
    principal and allowed to act in that project. 404 for a panel that is not there."""
    from apps.api.app.main import require_project_actor
    from boss_engine.services.meeting_discussion import known_run

    found = known_run(connection, project_raw, run_raw)
    if found is None:
        raise HTTPException(status_code=404, detail="meeting not found")
    project_id, run_id = found
    actor = _principal_actor()
    require_project_actor(connection, project_id, actor, "workflow_execute")
    return project_id, run_id, actor


def _refused(error: Exception) -> HTTPException:
    # The refusal's own fixed sentence (DiscussionRefused), never a request value.
    return HTTPException(status_code=getattr(error, "status", 409), detail=str(error))


@router.post("/v1/meeting-rooms/{run_id}/messages", status_code=201)
@permit(P.MEETING_CONVENE, scope=Scope.project(body="project_id"))
def post_meeting_message(run_id: str, payload: MeetingMessageBody) -> dict:
    """The person speaks in the panel. Answered by the seat the point is about."""
    from boss_engine.services import meeting_discussion as discussion

    engine, jobs = _world()
    try:
        with begin(engine) as connection:
            project_id, known_run_id, actor = _known(connection, payload.project_id, run_id)
            turn = discussion.post_message(
                connection, jobs, project_id=project_id, run_id=known_run_id, actor=actor,
                body=payload.body, kind=discussion.normalize_kind(payload.kind))
    except discussion.DiscussionRefused as error:
        raise _refused(error) from error
    return {"turn": turn}


@router.post("/v1/meeting-rooms/{run_id}/continue")
@permit(P.MEETING_CONVENE, scope=Scope.project(body="project_id"))
def continue_meeting(run_id: str, payload: MeetingContinueBody) -> dict:
    """The person's Continue: the waiting panel runs its next phase (idempotent)."""
    from boss_engine.services import meeting_discussion as discussion

    engine, jobs = _world()
    try:
        with begin(engine) as connection:
            project_id, known_run_id, actor = _known(connection, payload.project_id, run_id)
            return discussion.continue_meeting(connection, jobs, project_id=project_id,
                                               run_id=known_run_id, actor=actor)
    except discussion.DiscussionRefused as error:
        raise _refused(error) from error


@router.post("/v1/meeting-rooms/{run_id}/pacing")
@permit(P.MEETING_CONVENE, scope=Scope.project(body="project_id"))
def set_meeting_pacing(run_id: str, payload: MeetingPacingBody) -> dict:
    """"Discuss with me" or "Run it" for a panel in session."""
    from boss_engine.services import meeting_discussion as discussion

    pacing = discussion.normalize_pacing(payload.pacing)
    if pacing is None:
        raise HTTPException(status_code=422, detail="pacing is 'discuss' or 'run'")
    engine, jobs = _world()
    try:
        with begin(engine) as connection:
            project_id, known_run_id, actor = _known(connection, payload.project_id, run_id)
            return discussion.set_pacing(connection, jobs, project_id=project_id,
                                         run_id=known_run_id, pacing=pacing, actor=actor)
    except discussion.DiscussionRefused as error:
        raise _refused(error) from error
