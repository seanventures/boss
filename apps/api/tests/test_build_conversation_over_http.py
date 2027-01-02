"""Talk to the building agent over HTTP (stream build-chat): /v1/code-tasks/{id}/conversation.

A person watching a running build asks it a question and gets an answer in the build's thread,
from the one agent turn (AgentService.chat_durably → the router's first answer, on the scripted
engine here), citing the files it changed. Guidance, given in the thread or through POST …/steer,
is acknowledged with the stage that reads it and the agent's plan of how. A finished build refuses
guidance with the way to give it (a retry's fix note). And the thread is the install's: a second
API process reads what the first wrote. Real Postgres.
"""
from __future__ import annotations

import multiprocessing as mp
import time

import pytest

from apps.api.tests import _factory_support as fx
from apps.api.tests import build_conversation_child

STATE = {"impl_files": ["src/slug.js", "src/server.js"],
         "design": {"plan": "Keep slug() pure in `src/slug.js`; serve it from `src/server.js`."}}


@pytest.fixture()
def scripted_agent(monkeypatch):
    """The one agent turn answers on the scripted engine: the router's model seam, nothing else."""
    from apps.api.app import main
    from boss_engine.services.intent_router import IntentRouter
    from boss_engine.services.scripted_engine import ScriptedChatAdapter

    router = main.orchestration_agent.router
    monkeypatch.setattr(IntentRouter, "_first_answer_adapter", lambda self: ScriptedChatAdapter())
    monkeypatch.setattr(IntentRouter, "_a_model_can_answer", lambda self, c, p: True)
    return router


def _thread(client, run_id):
    said = client.get(f"/v1/code-tasks/{run_id}/conversation")
    assert said.status_code == 200, said.text
    return said.json()


def _settled(client, run_id, seconds=30.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        t = _thread(client, run_id)
        if not t["thinking"]:
            return t
        time.sleep(0.2)
    raise AssertionError(f"the agent never answered: {_thread(client, run_id)}")


def test_a_question_is_answered_in_the_thread_with_the_files(client, engine, scripted_agent):
    run_id = fx.new_run(engine, title="Slug service", phase="implement", state=STATE)
    said = client.post(f"/v1/code-tasks/{run_id}/conversation",
                       json={"actor": fx.ACTOR, "kind": "question",
                             "body": "What are you doing right now?"})
    assert said.status_code == 201, said.text
    assert said.json()["message"]["kind"] == "question"
    t = _settled(client, run_id)
    question, answer = t["messages"]
    assert answer["reply_to"] == question["id"] and answer["intent"] == "answer"
    assert answer["status"] == "done", answer
    assert "writing the code" in answer["body"]
    assert {"kind": "file", "path": "src/slug.js", "changed": True} in answer["refs"]
    # It went through the one agent turn, on the build's own subject.
    from sqlalchemy import text

    with engine.begin() as c:
        ref = c.execute(text("SELECT t.external_ref FROM agent_chat_turns ct JOIN agent_threads t "
                             "ON t.id = ct.thread_id WHERE ct.project_id = :p ORDER BY "
                             "ct.created_at DESC LIMIT 1"), {"p": fx.PROJECT}).scalar()
    assert ref == f"code_task:{run_id}"


def test_guidance_is_acknowledged_with_the_stage_and_the_plan(client, engine, scripted_agent):
    run_id = fx.new_run(engine, title="Slug service", phase="design", state=STATE)
    said = client.post(f"/v1/code-tasks/{run_id}/conversation",
                       json={"actor": fx.ACTOR, "kind": "guidance",
                             "body": "Use a regex instead of split()"})
    assert said.status_code == 201, said.text
    t = _settled(client, run_id)
    guidance, ack = t["messages"]
    assert guidance["kind"] == "guidance" and ack["intent"] == "will_apply"
    assert ack["body"].startswith("I'll apply this at the `implement` stage, when I start "
                                  "writing the code: ")
    assert "`src/slug.js`" in ack["body"], ack["body"]
    # The steer endpoint is the same path: queued, in the thread, answered.
    steered = client.post(f"/v1/code-tasks/{run_id}/steer",
                          json={"actor": fx.ACTOR, "guidance": "Also trim whitespace"})
    assert steered.status_code == 200, steered.text
    assert steered.json()["conversation_id"]
    t = _settled(client, run_id)
    assert [m["kind"] for m in t["messages"]] == ["guidance", "agent_reply"] * 2
    assert t["messages"][2]["via"] == "steer"


def test_a_finished_build_refuses_guidance_with_the_retry(client, engine):
    run_id = fx.new_run(engine, status="completed", phase="done", state=STATE)
    said = client.post(f"/v1/code-tasks/{run_id}/conversation",
                       json={"actor": fx.ACTOR, "kind": "guidance", "body": "Rename it"})
    assert said.status_code == 409, said.text
    assert said.json()["detail"]["retry"]["body"]["fix_note"] == "Rename it"


def test_unknown_fields_and_kinds_are_refused(client, engine):
    run_id = fx.new_run(engine, state=STATE)
    for body in ({"actor": fx.ACTOR, "kind": "order", "body": "x"},
                 {"actor": fx.ACTOR, "kind": "question", "body": "x", "extra": 1}):
        assert client.post(f"/v1/code-tasks/{run_id}/conversation", json=body).status_code == 422


def test_a_second_api_process_reads_the_thread_the_first_wrote(client, engine, scripted_agent):
    run_id = fx.new_run(engine, title="Slug service", phase="implement", state=STATE)
    said = client.post(f"/v1/code-tasks/{run_id}/conversation",
                       json={"actor": fx.ACTOR, "kind": "question", "body": "Why slug.js?"})
    assert said.status_code == 201, said.text
    _settled(client, run_id)
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    proc = ctx.Process(target=build_conversation_child.read, args=(run_id, out), daemon=True)
    proc.start()
    kind, value = out.get(timeout=240)
    proc.join(timeout=30)
    assert kind == "ok", value
    status, body = value
    assert status == 200, body
    assert [m["kind"] for m in body["messages"]] == ["question", "agent_reply"]
    assert body["messages"][1]["status"] == "done"
