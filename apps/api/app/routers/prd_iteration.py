"""Talking a PRD through with its author until you approve it (services/prd_iteration.py).

    GET  /v1/decisions/{decision_id}/prd-iteration              the PRD, every version, the thread
    GET  /v1/decisions/{decision_id}/prd-iteration/diff?from_version=&to_version=
                                                                a section-level diff of two versions
    POST /v1/decisions/{decision_id}/prd-iteration/messages     {body, wants: discuss|redraft}: the
                                                                person's message; the author's
                                                                answer is queued (202)
    POST /v1/decisions/{decision_id}/prd-iteration/approve      {version}: approve THAT version
                                                                (refused unless it is the newest and
                                                                its card is open) — the build reads it
    POST /v1/prd-turns/{turn_id}/run                            worker only: run one queued turn

Any card of a PRD's chain addresses it (a superseded card still opens its PRD). Reads are
decision:read, writes decision:approve — the same as Request changes and Approve on the card.
All state is in Postgres: a turn is a row a worker's `prd.turn` job answers.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["prd-iteration"])


class PrdMessageBody(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    wants: Literal["discuss", "redraft"] = "discuss"
    actor: Optional[str] = None


class PrdApproveBody(BaseModel):
    version: int = Field(ge=1)
    note: Optional[str] = None
    actor: Optional[str] = None


def _engine() -> Any:
    from boss_engine.db import get_engine

    return get_engine()


def _refused(error: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=getattr(error, "status", 409))


def _person(connection: Any, decision_id: str, claimed: Optional[str]) -> str:
    from apps.api.app import main

    actor = main._decision_route_actor(connection, decision_id, claimed)
    main.require_decision_actor_binding(connection, decision_id, actor)
    return actor


@router.get("/v1/decisions/{decision_id}/prd-iteration")
@permit(P.DECISION_READ, scope=Scope.of("decision", path="decision_id"))
def prd_iteration_view(decision_id: str) -> Any:
    from boss_engine.db import begin
    from boss_engine.services import prd_iteration

    with begin(_engine()) as connection:
        try:
            return prd_iteration.view(connection, decision_id)
        except prd_iteration.PrdIterationError as error:
            return _refused(error)


@router.get("/v1/decisions/{decision_id}/prd-iteration/diff")
@permit(P.DECISION_READ, scope=Scope.of("decision", path="decision_id"))
def prd_iteration_diff(decision_id: str, from_version: int = Query(ge=1),
                       to_version: int = Query(ge=1)) -> Any:
    from boss_engine.db import begin
    from boss_engine.services import prd_iteration

    with begin(_engine()) as connection:
        try:
            return prd_iteration.diff(connection, decision_id, from_version, to_version)
        except prd_iteration.PrdIterationError as error:
            return _refused(error)


@router.post("/v1/decisions/{decision_id}/prd-iteration/messages", status_code=202)
@permit(P.DECISION_APPROVE, scope=Scope.of("decision", path="decision_id"))
def prd_iteration_message(decision_id: str, payload: PrdMessageBody) -> Any:
    from boss_engine.db import begin
    from boss_engine.services import prd_iteration

    with begin(_engine()) as connection:
        actor = _person(connection, decision_id, payload.actor)
        try:
            return prd_iteration.post_message(connection, decision_id, actor=actor,
                                              body=payload.body, wants=payload.wants)
        except prd_iteration.PrdIterationError as error:
            return _refused(error)


@router.post("/v1/decisions/{decision_id}/prd-iteration/approve")
@permit(P.DECISION_APPROVE, scope=Scope.of("decision", path="decision_id"))
def prd_iteration_approve(decision_id: str, payload: PrdApproveBody) -> Any:
    """Approve one version: only the newest, on its own open card. The card's approval is the
    ordinary one (approve_decision_in: step-up, two-person rules, the build it starts)."""
    from apps.api.app import main
    from boss_engine.db import begin
    from boss_engine.identity.approvals import ApprovalPending
    from boss_engine.services import prd_iteration

    with begin(_engine()) as connection:
        try:
            card_id = prd_iteration.card_for_version(connection, decision_id, payload.version)
        except prd_iteration.PrdIterationError as error:
            return _refused(error)
        body = main.DecisionActionRequest(actor=payload.actor or "executive_console",
                                          note=payload.note)
        try:
            row = main.approve_decision_in(connection, card_id, body)
        except ApprovalPending as pending:
            return JSONResponse(status_code=202, content=pending.body())
        view = prd_iteration.view(connection, card_id)
    return {"decision_id": card_id, "status": row.get("status"),
            "approved_version": view["prd"]["approved_version"], "prd": view["prd"]}


@router.post("/v1/prd-turns/{turn_id}/run")
@permit(P.WORKER_LEASE)
def prd_turn_run(turn_id: str) -> Any:
    """Worker-invoked (the `prd.turn` job): the author answers one queued message. The model is
    called with no transaction open; the answer, and any new version and card, in one commit."""
    from apps.api.app import main
    from boss_engine.config import get_settings
    from boss_engine.services import prd_iteration

    main.require_worker_principal()
    if not turn_id.startswith("prdm_"):
        raise HTTPException(status_code=422, detail="not a PRD turn")
    return prd_iteration.run_turn(_engine(), get_settings(), turn_id)
