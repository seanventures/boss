"""THE BUILD CONVERSATION ROW (stream build-chat) of the engines gate. No model is called.

A scripted build is started as the API starts one; through BOSS's real API app, in process, a
person asks it a question while it waits to run and gets an answer in the build's conversation,
then gives it guidance and gets "I'll apply this at <stage>". The build then runs on the scripted
conformance engine as the worker runs it, and the stage that reads the guidance answers
"Applied", naming what changed. The one agent turn answers on the scripted engine
(ScriptedChatAdapter), at the router's model seam — the only stand-in.

    python3 tests/e2e/gate/engines.py --out results.json --scenario build_chat
"""
from __future__ import annotations

import os
import time
from typing import Any

from engines import OWNER, CheckFailed, World, check, run_build  # noqa: F401 — the engines world

ACTOR = "ceo"


def _client(world: World):
    os.environ.setdefault("BOSS_REQUIRE_API_AUTH", "false")
    from fastapi.testclient import TestClient

    from apps.api.app import main
    from boss_engine.config import get_settings
    from boss_engine.services.intent_router import IntentRouter
    from boss_engine.services.members import MemberDirectoryService
    from boss_engine.services.scripted_engine import ScriptedChatAdapter

    with world.engine.begin() as c:
        MemberDirectoryService(get_settings()).seed_default_members(c, world.project, "gate")
    # The scripted engine plays the model the one agent turn asks.
    IntentRouter._first_answer_adapter = lambda self: ScriptedChatAdapter()  # type: ignore[method-assign]
    IntentRouter._a_model_can_answer = lambda self, c, p: True  # type: ignore[method-assign]
    return TestClient(main.app, raise_server_exceptions=False)


def _thread(http, run_id: str) -> dict[str, Any]:
    r = http.get(f"/v1/code-tasks/{run_id}/conversation")
    if r.status_code != 200:
        raise CheckFailed(f"GET conversation answered {r.status_code}: {r.text[:300]}")
    return r.json()


def _settled(http, run_id: str, seconds: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    t = _thread(http, run_id)
    while t["thinking"] and time.monotonic() < deadline:
        time.sleep(0.5)
        t = _thread(http, run_id)
    if t["thinking"]:
        raise CheckFailed(f"the agent was still thinking after {seconds:.0f}s")
    return t


def build_chat_row(world: World) -> None:
    @check("build chat: a question is answered, guidance is acknowledged and then applied")
    def row() -> str:
        from boss_engine.services import code_task_service

        http = _client(world)
        holder: dict[str, Any] = {}
        real_run = code_task_service.run_code_task

        def talk_then_run(engine, settings, jobs, run_id, *a, **kw):
            try:
                talk(run_id)
            except CheckFailed as failed:
                holder["failed"] = failed
                raise
            return real_run(engine, settings, jobs, run_id, *a, **kw)

        def talk(run_id):
            # The build is queued and live: ask it, then guide it, through the API.
            asked = http.post(f"/v1/code-tasks/{run_id}/conversation",
                              json={"actor": ACTOR, "kind": "question",
                                    "body": "What are you doing right now?"})
            if asked.status_code != 201:
                raise CheckFailed(f"the question answered {asked.status_code}: {asked.text[:300]}")
            t = _settled(http, run_id)
            answer = t["messages"][-1]
            if answer["intent"] != "answer" or answer["status"] != "done" or "Right now" not in answer["body"]:
                raise CheckFailed(f"no answer to the question: {answer}")
            guided = http.post(f"/v1/code-tasks/{run_id}/conversation",
                               json={"actor": ACTOR, "kind": "guidance",
                                     "body": "Keep slug() in src/slug.js and export it by name"})
            if guided.status_code != 201:
                raise CheckFailed(f"the guidance answered {guided.status_code}: {guided.text[:300]}")
            t = _settled(http, run_id)
            ack = t["messages"][-1]
            if ack["intent"] != "will_apply" or not ack["body"].startswith("I'll apply this at "):
                raise CheckFailed(f"the guidance was not acknowledged with intent: {ack}")
            holder["answer"], holder["ack"] = answer["body"], ack["body"]

        code_task_service.run_code_task = talk_then_run
        try:
            b = run_build(world, faults="", caps="", tag="build-chat")
        finally:
            code_task_service.run_code_task = real_run
        if holder.get("failed"):
            raise holder["failed"]
        if b["run"].get("status") != "completed":
            raise CheckFailed(f"the build did not complete: {b['run'].get('status')} "
                              f"{str(b['run'].get('error') or '')[:200]}")
        t = _settled(http, b["run_id"])
        applied = [m for m in t["messages"] if m["intent"] == "applied"]
        if not applied or applied[0]["status"] != "done" or not applied[0]["body"].startswith("Applied in the `"):
            raise CheckFailed(f"the guidance was never reported applied: {applied}")
        return (f"answered ({holder['answer'][:60]}…); acknowledged ({holder['ack'][:60]}…); "
                f"{applied[0]['body'][:80]}")

    row()
