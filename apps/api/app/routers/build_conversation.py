"""/v1/code-tasks/{run_id}/conversation: talk to the agent while it builds (stream build-chat).

    GET  /v1/code-tasks/{run_id}/conversation?after=<id>   the build's thread, oldest first, with
                                                           `thinking` while the agent is answering
    POST /v1/code-tasks/{run_id}/conversation              {actor, kind: question|guidance, body}

A QUESTION is answered by the ONE AGENT TURN (AgentService.chat_durably, BOSSAPP-759) on the
build's subject, in `discuss` mode: one tool-less call from the build's live record (its stage,
plan, recent turns and changed files; turn_subject + subject_answer). The turn runs in the
background, as the console's Ask BOSS does, and its answer lands in the thread
(build_conversation.after_agent_turn); any instance reading the thread finishes a reply whose turn
another instance ran (build_conversation.reconcile).

GUIDANCE goes through the one steer path (change_review.queue_guidance, the same as POST …/steer),
which writes it into the thread with the agent's "I'll apply this at <stage>"; the agent is then
asked how it will apply it, and that plan becomes the reply's words.

Everything is in Postgres (build_conversation_messages, agent_chat_turns): no state in the process.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["build-conversation"])


class BuildConversationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: str = Field(min_length=1, max_length=200)
    kind: Literal["question", "guidance"]
    body: str = Field(min_length=1, max_length=4000)


def _main() -> Any:
    from apps.api.app import main

    return main


def _project_of(connection: Any, run_id: str) -> Optional[dict[str, Any]]:
    from sqlalchemy import text

    row = connection.execute(text("SELECT project_id, status FROM code_task_runs WHERE id = :r"),
                             {"r": run_id}).mappings().first()
    return dict(row) if row else None


def start_agent_turn(*, project_id: str, run_id: str, actor: str, message: str,
                     reply_id: int) -> Optional[str]:
    """Ask the building agent, through THE ONE AGENT TURN, and let the answer land in the reply.
    Returns the turn id; a turn that cannot start leaves the reply failed in words."""
    from boss_engine.db import begin
    from boss_engine.services import build_conversation

    main = _main()

    def started(opened: dict[str, Any]) -> None:
        with begin(main.engine) as c:
            build_conversation.note_turn(c, reply_id, opened.get("turn_id"))

    try:
        out = main.orchestration_agent.chat_durably(
            main.engine, background=True, on_started=started,
            project_id=project_id, actor=actor, message=message,
            surface="chat", external_ref=f"{build_conversation.SUBJECT_PREFIX}{run_id}",
            mode="discuss", context={"build_chat_reply_id": int(reply_id)})
    except Exception as error:  # noqa: BLE001 — the thread says it, in words
        main.LOGGER.warning("build conversation: the agent turn did not start for %s", run_id,
                            exc_info=True)
        with begin(main.engine) as c:
            build_conversation.land(c, reply_id, f"I could not start answering ({type(error).__name__}).",
                                    ok=False)
        return None
    return str(out.get("turn_id") or "") or None


def acknowledge_with_plan(*, project_id: str, run_id: str, actor: str,
                          entry: dict[str, Any]) -> Optional[dict[str, Any]]:
    """After guidance was queued: ask the agent how it will apply it. The reply already says which
    stage reads it; the plan replaces its words when the turn answers. Returns the reply."""
    from boss_engine.db import begin
    from boss_engine.services import build_conversation

    gid = entry.get("conversation_id")
    if not gid:
        return None
    main = _main()
    with begin(main.engine) as c:
        ack = build_conversation.ack_reply(c, int(gid))
        if ack is None or not (ack.get("meta") or {}).get("reads_at"):
            return ack
        build_conversation.start_thinking(c, ack["id"], None)
        reads_at = str((ack.get("meta") or {}).get("lead") or "").removeprefix(
            "I'll apply this at ")
    start_agent_turn(project_id=project_id, run_id=run_id, actor=actor,
                     message=build_conversation.plan_question(entry.get("text") or "", reads_at),
                     reply_id=ack["id"])
    with begin(main.engine) as c:
        return build_conversation.ack_reply(c, int(gid))


@router.get("/v1/code-tasks/{run_id}/conversation")
@permit(P.CODE_TASK_READ, scope=Scope.of("code_task", path="run_id"))
def build_conversation_read(run_id: str, after: int = 0) -> dict[str, Any]:
    """The build's conversation: what people asked and told it, and what the agent answered."""
    from boss_engine.db import begin
    from boss_engine.services import build_conversation

    main = _main()
    with begin(main.engine) as c:
        project_id = main.require_code_task_reader(c, run_id)
        try:
            return build_conversation.thread(c, project_id, run_id, after=after)
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/v1/code-tasks/{run_id}/conversation", status_code=201)
@permit(P.CODE_TASK_STEER, scope=Scope.of("code_task", path="run_id"))
def build_conversation_post(run_id: str, payload: BuildConversationBody,
                            request: Request) -> dict[str, Any]:
    """Ask the building agent a question, or give it guidance. The answer arrives in the thread
    (poll GET …/conversation while `thinking`)."""
    from boss_engine.db import begin
    from boss_engine.services import build_conversation
    from boss_engine.services.change_review import ChangeReviewError, queue_guidance

    main = _main()
    actor = payload.actor.strip()
    words = " ".join(payload.body.split())
    if not words:
        raise HTTPException(status_code=422, detail="Write something first.")
    with begin(main.engine) as c:
        run = _project_of(c, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"There is no build {run_id}.")
        project_id = str(run["project_id"])
    if payload.kind == "question":
        # A question costs a model call: the same limit as the chat's.
        main._enforce_high_cost_rate_limit(request, project_id, actor,
                                           endpoint="/v1/code-tasks/conversation")
        with begin(main.engine) as c:
            main.require_project_actor(c, project_id, actor, "agent_chat")
            asked = build_conversation.ask(c, project_id=project_id, run_id=run_id,
                                           question=words, actor=actor)
        start_agent_turn(project_id=project_id, run_id=run_id, actor=actor, message=words,
                         reply_id=asked["reply"]["id"])
        with begin(main.engine) as c:
            return {"kind": "question", "message": asked["question"],
                    "reply": build_conversation.thread(
                        c, project_id, run_id, after=asked["question"]["id"])["messages"][0]}
    # GUIDANCE: the steer endpoint's own bar and its own path.
    with begin(main.engine) as c:
        main.require_project_actor(c, project_id, actor, "task_create")
        try:
            entry = queue_guidance(c, run_id, words, actor, via="build_chat")
        except ChangeReviewError as error:
            detail: Any = error.body()
            if error.error == "not_running":
                detail = {**detail, "retry": {"method": "POST",
                                              "href": f"/v1/code-tasks/{run_id}/retry",
                                              "body": {"fix_note": words, "actor": actor}}}
            raise HTTPException(status_code=error.status, detail=detail) from error
    reply = acknowledge_with_plan(project_id=project_id, run_id=run_id, actor=actor, entry=entry)
    with begin(main.engine) as c:
        messages = build_conversation.thread(c, project_id, run_id)["messages"]
    guidance = next((m for m in messages if m["id"] == entry.get("conversation_id")), None)
    return {"kind": "guidance", "message": guidance, "reply": reply,
            "applies": "at the next stage boundary"}
