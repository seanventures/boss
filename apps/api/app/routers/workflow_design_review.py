"""Workflows BOSS designed, waiting for a person (BOSSAPP-1572, T9;
services/workflow_design_review.py).

Two reads — a project's design drafts, and one draft as the review screen shows it (its steps,
the meeting's transcript and minutes, the fit score and its reasons) — and two answers:

* APPROVE publishes the draft into the project's library (optionally after a person's edit,
  which may never drop a mandatory gate, and optionally starting a run on it);
* REJECT records the reason; the project keeps running its standard workflow.

Both answer the draft's ONE decision card through the decision machinery every approval uses
(`approve_decision_in` / DecisionService.transition), so the card on Approvals, MCP and this
route all reach the one place that refuses an agent. The actor is the request's authenticated
principal — never a field of the body (the bodies have no `actor`, and refuse unknown fields) —
and it needs the workflow-manage permission (workflow:publish under enforced identity).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit


class DesignApproveBody(BaseModel):
    """Approve a design draft. No `actor`: who approves is the signed-in person."""
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=200)
    # The person's edit of the meeting's draft, approved instead of it. Checked like every
    # publish, and may never drop a gate the draft had; the diff is kept on the version.
    spec: Optional[dict[str, Any]] = None
    # Start a run on the approved version now. A refused start never undoes the approval.
    start_run: bool = False
    note: Optional[str] = Field(default=None, max_length=2000)


class DesignRejectBody(BaseModel):
    """Reject a design draft, saying why. No `actor`: who rejects is the signed-in person."""
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)


def build_workflow_design_review_router(
    *, engine, settings: Callable[[], Any], require_reader: Callable[..., None],
    write_actor: Callable[..., str], approve_in: Callable[..., dict],
    decision_service: Any, action_request: Callable[..., Any],
) -> APIRouter:
    """`write_actor(connection, project_id, None, permission)` is the signed-in actor holding
    `permission` (main.require_project_write_actor: the claimed actor is always None here);
    `approve_in(connection, decision_id, request)` approves a card inside the caller's
    transaction (main.approve_decision_in)."""
    from boss_engine.services import workflow_design, workflow_design_review as review
    from boss_engine.services.decisions import (DecisionNotFoundError,
                                                InvalidDecisionTransitionError)
    from boss_engine.services.members import (ProjectMemberNotFoundError,
                                              ProjectMemberPermissionError)

    router = APIRouter(tags=["workflows"])

    def _waiting(connection, project_id: str, draft_id: str) -> dict:
        """The draft, locked for this answer (a second answer waits here, then finds it done).

        ONE LOCK ORDER: the card's decision row first, then the draft — the order the card's own
        Approve on the Approvals screen takes (DecisionService.transition locks the decision,
        then on_approved the draft). Locking the draft first here deadlocked against it."""
        peek = review.draft_row(connection, project_id, draft_id)
        if peek is not None and peek.get("decision_id"):
            connection.execute(text("SELECT 1 FROM decisions WHERE id = :d FOR UPDATE"),
                               {"d": str(peek["decision_id"])})
        row = review.draft_row(connection, project_id, draft_id, for_update=True)
        if row is None:
            raise HTTPException(status_code=404, detail="Design draft not found.")
        return row

    def _card(connection, project_id: str, row: dict) -> str:
        decision_id = review.raise_card(connection, settings(), project_id, str(row["id"]))
        if not decision_id:
            if not workflow_design.enabled(connection, project_id, settings()):
                raise HTTPException(status_code=409, detail=(
                    "Dynamic workflow design is off for this project (Setup › Advanced › Each "
                    "new project); turn it on to approve a designed workflow."))
            raise HTTPException(status_code=409, detail="This draft has nothing to approve.")
        return decision_id

    @router.get("/v1/workflow-designs")
    @permit(P.WORKFLOW_READ, scope=Scope.project(query="project_id"))
    def list_workflow_designs(project_id: str, status: Optional[str] = None,
                              limit: int = 50) -> dict[str, Any]:
        """A project's design drafts, newest first: waiting, approved, rejected or fallen back."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            return {"items": review.list_drafts(connection, project_id, status=status,
                                                limit=limit),
                    "enabled": workflow_design.enabled(connection, project_id, settings())}

    @router.get("/v1/workflow-designs/{draft_id}")
    @permit(P.WORKFLOW_READ, scope=Scope.project(query="project_id"))
    def get_workflow_design(draft_id: str, project_id: str) -> dict[str, Any]:
        """One draft: its steps (who proposed each and why), the meeting's transcript and
        minutes, the fit score with its reasons, the diff against the nearest standard, the
        dissent, the missing grants, the estimate, and the card with its buttons."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            found = review.get_draft(connection, project_id, draft_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Design draft not found.")
        return found

    @router.post("/v1/workflow-designs/{draft_id}/approve")
    @permit(P.WORKFLOW_PUBLISH, scope=Scope.project(body="project_id"))
    def approve_workflow_design(draft_id: str, body: DesignApproveBody):
        """Approve it into the library, once. A second approve returns the first one's result
        (`already: true`) and publishes nothing. An edit that drops a gate is refused (422, with
        every problem); an agent is refused (403)."""
        project_id = body.project_id
        with begin(engine) as connection:
            actor = write_actor(connection, project_id, None, review.MANAGE_PERMISSION)
            row = _waiting(connection, project_id, draft_id)
            if row["status"] == review.APPROVED:
                return {**review.already(row),
                        "draft": review.get_draft(connection, project_id, draft_id)}
            if row["status"] != review.PENDING:
                raise HTTPException(status_code=409, detail=(
                    f"This draft is {row['status']}; it can no longer be approved."))
            try:
                review.require_approver(connection, project_id, actor)
            except review.NotAPerson as refused:
                raise HTTPException(status_code=403, detail=str(refused)) from refused
            if body.spec is not None:
                checked = review.check_edit(connection, project_id, row, body.spec)
                if checked["problems"]:
                    return JSONResponse(status_code=422, content={
                        "detail": "Your edit cannot be approved.",
                        "problems": checked["problems"], "diff": checked["diff"]})
            decision_id = _card(connection, project_id, row)
            with review.approving_with(draft_id, actor=actor, spec=body.spec,
                                       start_run=body.start_run):
                answered = approve_in(connection, decision_id,
                                      action_request(actor=actor, note=body.note))
            if answered.get("status") != "approved":
                raise HTTPException(status_code=409, detail=str(
                    answered.get("resolution_note") or "The approval was not recorded."))
            return {"already": False, "decision_id": decision_id,
                    "draft": review.get_draft(connection, project_id, draft_id)}

    @router.post("/v1/workflow-designs/{draft_id}/reject")
    @permit(P.WORKFLOW_PUBLISH, scope=Scope.project(body="project_id"))
    def reject_workflow_design(draft_id: str, body: DesignRejectBody) -> dict[str, Any]:
        """Reject it, with the reason. The project keeps running its standard workflow. A second
        reject returns the first one's result."""
        project_id = body.project_id
        reason = " ".join(body.reason.split())
        if not reason:
            raise HTTPException(status_code=422, detail="Say why you reject it.")
        with begin(engine) as connection:
            actor = write_actor(connection, project_id, None, review.MANAGE_PERMISSION)
            row = _waiting(connection, project_id, draft_id)
            if row["status"] == review.REJECTED:
                return {**review.already(row),
                        "draft": review.get_draft(connection, project_id, draft_id)}
            if row["status"] != review.PENDING:
                raise HTTPException(status_code=409, detail=(
                    f"This draft is {row['status']}; it can no longer be rejected."))
            # The draft's LIVE card (raise_card returns the open one, or raises a new one when the
            # last was withdrawn): a stale card id would refuse the rejection and wedge the draft.
            decision_id = review.raise_card(connection, settings(), project_id, draft_id)
            if decision_id:
                try:
                    decision_service.transition(connection, str(decision_id), action="reject",
                                                actor=actor, note=reason)
                except DecisionNotFoundError as error:
                    raise HTTPException(status_code=404, detail=str(error)) from error
                except InvalidDecisionTransitionError as error:
                    raise HTTPException(status_code=409, detail=str(error)) from error
                except (ProjectMemberNotFoundError, ProjectMemberPermissionError) as error:
                    raise HTTPException(status_code=403, detail=str(error)) from error
            else:
                # The switch is off, so no card was ever raised: the draft is closed directly.
                review.reject(connection, project_id, draft_id, actor=actor, reason=reason)
            return {"already": False, "decision_id": decision_id,
                    "draft": review.get_draft(connection, project_id, draft_id)}

    return router
