"""The investigator's HTTP API, mounted by the pack app under ``/v1/packs/case-mgmt``.

    POST /cases/{case_id}/screenings              screen the subject (+ linked parties)
    GET  /cases/{case_id}/screenings              the current hits, weak hits and the guard
    POST /screening-hits/{hit_id}/disposition     {disposition, reason}
    GET  /cases/{case_id}/graph?depth=&max_nodes= the linked-entities graph
    POST /cases/{case_id}/narrative/draft         ask the assistant for a draft
    GET  /cases/{case_id}/narrative               the current version, history, editors
    PUT  /cases/{case_id}/narrative               a person's edit {based_on, sentences}
    POST /cases/{case_id}/narrative/accept        {version}

Who is calling is ``actor_dependency`` — case-core's session/role resolution (STUB SEAM: the
default reads ``X-Case-Actor`` / ``X-Case-Actor-Kind`` / ``X-Case-Roles`` headers and exists
for the unit tests only; the pack app replaces it with its SSO-mapped identity). A refusal
answers its status (403, 404, 409, 422) with ``{code, message, ...detail}``.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Body, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .common import Actor, Refused
from .graph import DEFAULT_DEPTH, DEFAULT_MAX_NODES


class ScreenBody(BaseModel):
    include_linked: bool = True
    depth: Optional[int] = None
    lists: Optional[list[str]] = None


class DispositionBody(BaseModel):
    disposition: str
    reason: str = Field(default="", max_length=2000)


class SentenceBody(BaseModel):
    text: str = Field(max_length=2000)
    refs: list[str] = Field(default_factory=list, max_length=20)


class EditBody(BaseModel):
    based_on: Optional[int] = None
    sentences: list[SentenceBody] = Field(max_length=200)


class AcceptBody(BaseModel):
    version: int


def header_actor(x_case_actor: str = Header(default=""),
                 x_case_actor_kind: str = Header(default="user"),
                 x_case_roles: str = Header(default="")) -> Actor:
    """TEST-ONLY identity (see the module docstring)."""
    if not x_case_actor:
        # No identity holds no role: every read answers 404 and every write 403.
        return Actor("anonymous", "anonymous", frozenset())
    return Actor(x_case_actor, x_case_actor_kind or "user",
                 frozenset(r.strip() for r in x_case_roles.split(",") if r.strip()))


def _answer(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except Refused as r:
        return JSONResponse(status_code=r.status,
                            content={"code": r.code, "message": str(r), **r.detail})


def make_router(investigator: Any, *, actor_dependency: Callable[..., Actor] = header_actor
                ) -> APIRouter:
    """``investigator`` is a :class:`case_investigator.Investigator`."""
    router = APIRouter()
    who = Depends(actor_dependency)

    @router.post("/cases/{case_id}/screenings")
    def screen(case_id: str, body: ScreenBody = Body(default_factory=ScreenBody),
               actor: Actor = who):
        return _answer(lambda: investigator.screening.screen_case(
            case_id, actor=actor, include_linked=body.include_linked, depth=body.depth,
            lists=body.lists))

    @router.get("/cases/{case_id}/screenings")
    def screenings(case_id: str, actor: Actor = who):
        return _answer(lambda: investigator.screening.view(case_id, actor=actor))

    @router.post("/screening-hits/{hit_id}/disposition")
    def disposition(hit_id: str, body: DispositionBody, actor: Actor = who):
        return _answer(lambda: investigator.screening.disposition(
            hit_id, actor=actor, disposition=body.disposition, reason=body.reason))

    @router.get("/cases/{case_id}/graph")
    def graph(case_id: str, depth: int = Query(DEFAULT_DEPTH),
              max_nodes: int = Query(DEFAULT_MAX_NODES), actor: Actor = who):
        return _answer(lambda: investigator.graph.graph(case_id, actor=actor, depth=depth,
                                                        max_nodes=max_nodes))

    @router.post("/cases/{case_id}/narrative/draft")
    def draft(case_id: str, actor: Actor = who):
        return _answer(lambda: investigator.narrative.draft(case_id, actor=actor))

    @router.get("/cases/{case_id}/narrative")
    def narrative(case_id: str, actor: Actor = who):
        return _answer(lambda: investigator.narrative.view(case_id, actor=actor))

    @router.put("/cases/{case_id}/narrative")
    def edit(case_id: str, body: EditBody, actor: Actor = who):
        return _answer(lambda: investigator.narrative.edit(
            case_id, actor=actor, based_on=body.based_on,
            sentences=[s.model_dump() for s in body.sentences]))

    @router.post("/cases/{case_id}/narrative/accept")
    def accept(case_id: str, body: AcceptBody, actor: Actor = who):
        return _answer(lambda: investigator.narrative.accept(case_id, actor=actor,
                                                             version=body.version))

    return router


__all__ = ["header_actor", "make_router"]
