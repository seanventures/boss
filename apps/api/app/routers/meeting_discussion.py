"""The person takes part in a PRD panel (engine/boss_engine/services/meeting_discussion.py).

    POST /v1/meeting-rooms/{run_id}/messages   a question, pushback, idea or constraint, stored in
                                               the meeting's transcript as the person's; a waiting
                                               panel answers it at once
    POST /v1/meeting-rooms/{run_id}/continue   "Continue": the waiting panel runs its next phase
    POST /v1/meeting-rooms/{run_id}/pacing     "Discuss with me" / "Run it" for this panel

The discussion itself is read with the room: GET /v1/meeting-rooms/{id} carries `discussion`.
Mounted from platform.py. Every fact is in Postgres, so any API instance serves any call.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["meeting-discussion"])


class MeetingMessageBody(BaseModel):
    project_id: str
    actor: str = "ceo"
    body: str = Field(..., min_length=1, max_length=2000)
    kind: Optional[Literal["question", "pushback", "idea", "constraint", "note"]] = None


class MeetingContinueBody(BaseModel):
    project_id: str
    actor: str = "ceo"


class MeetingPacingBody(BaseModel):
    project_id: str
    actor: str = "ceo"
    pacing: Literal["discuss", "run"]


def _world() -> tuple[Any, Any]:
    from apps.api.app.main import database_is_reachable, engine, jobs

    if not database_is_reachable(engine):
        raise HTTPException(status_code=503, detail="Postgres is not reachable.")
    return engine, jobs


def _actor(connection: Any, project_id: str, actor: str) -> str:
    """The person speaking, bound to the request's principal (as convening the panel is)."""
    from apps.api.app.main import require_project_actor

    require_project_actor(connection, project_id, actor, "workflow_execute")
    return actor


def _refused(error: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(error, "status", 409), detail=str(error))


@router.post("/v1/meeting-rooms/{run_id}/messages", status_code=201)
@permit(P.MEETING_CONVENE, scope=Scope.project(body="project_id"))
def post_meeting_message(run_id: str, payload: MeetingMessageBody) -> dict:
    """The person speaks in the panel. Answered by the seat the point is about."""
    from boss_engine.services import meeting_discussion as discussion

    engine, jobs = _world()
    try:
        with begin(engine) as connection:
            actor = _actor(connection, payload.project_id, payload.actor)
            turn = discussion.post_message(connection, jobs, project_id=payload.project_id,
                                           run_id=run_id, actor=actor, body=payload.body,
                                           kind=payload.kind)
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
            actor = _actor(connection, payload.project_id, payload.actor)
            return discussion.continue_meeting(connection, jobs, project_id=payload.project_id,
                                               run_id=run_id, actor=actor)
    except discussion.DiscussionRefused as error:
        raise _refused(error) from error


@router.post("/v1/meeting-rooms/{run_id}/pacing")
@permit(P.MEETING_CONVENE, scope=Scope.project(body="project_id"))
def set_meeting_pacing(run_id: str, payload: MeetingPacingBody) -> dict:
    """"Discuss with me" or "Run it" for a panel in session."""
    from boss_engine.services import meeting_discussion as discussion

    engine, jobs = _world()
    try:
        with begin(engine) as connection:
            actor = _actor(connection, payload.project_id, payload.actor)
            return discussion.set_pacing(connection, jobs, project_id=payload.project_id,
                                         run_id=run_id, pacing=payload.pacing, actor=actor)
    except discussion.DiscussionRefused as error:
        raise _refused(error) from error
