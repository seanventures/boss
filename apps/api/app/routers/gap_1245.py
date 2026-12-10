"""Named drafts (BOSSAPP-1245).

Open a draft with its own chat and preview. The handler does not write a
commit and does not replace the published URL recorded for the app.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from boss_engine.identity import P, Scope, permit
from boss_engine.services.named_draft import (
    NamedDraftError,
    app_of_project,
    open_named_draft,
    peek_press,
    post_draft_chat,
    press_for,
)

router = APIRouter(prefix="/v1/named-drafts", tags=["named-drafts"])


class OpenDraftBody(BaseModel):
    #: The caller's project (the permit's scope): a press is only ever of an app of THIS project.
    project_id: str = Field(min_length=1)
    app_id: str
    name: str
    published_url: str = ""
    commits: list[str] = Field(default_factory=list)


class DraftChatBody(BaseModel):
    project_id: str = Field(min_length=1)
    app_id: str
    name: str
    text: str = ""


def _error(exc: NamedDraftError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=422)


def _not_this_projects_app() -> JSONResponse:
    return JSONResponse({"error": "unknown_app",
                         "message": "No such app in this project."}, status_code=404)


def _app_is_the_projects(project_id: str, app_id: str) -> bool:
    """The app is one of the project's own (its deployment targets). The permit has checked the
    caller may act in `project_id`; this ties the app to it, so an app key of another project
    (another org's `helpdesk`) is never reached (BOSSAPP-1641 security review)."""
    from boss_engine.db import begin

    with begin(None) as connection:
        return app_of_project(connection, project_id, app_id)


@router.post("/open")
@permit(P.PREVIEW_MANAGE, scope=Scope.project(body="project_id"))
def open_draft(body: OpenDraftBody) -> dict[str, Any]:
    if not _app_is_the_projects(body.project_id, body.app_id):
        return _not_this_projects_app()
    try:
        press = press_for(body.project_id, body.app_id, body.published_url, body.commits)
        return open_named_draft(press, body.name).as_dict()
    except NamedDraftError as exc:
        return _error(exc)


@router.post("/chat")
@permit(P.ASSISTANT_CHAT, scope=Scope.project(body="project_id"))
def draft_chat(body: DraftChatBody) -> dict[str, Any]:
    if not _app_is_the_projects(body.project_id, body.app_id):
        return _not_this_projects_app()
    press = peek_press(body.project_id, body.app_id)
    if press is None:
        return _error(NamedDraftError(
            "Open the draft before chatting.", "draft_not_open"))
    try:
        return post_draft_chat(press, body.name, body.text).as_dict()
    except NamedDraftError as exc:
        return _error(exc)
