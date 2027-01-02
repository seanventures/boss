"""THE BUILD CONVERSATION (stream build-chat): ask the building agent, steer it, hear back.

While a build runs, a person asks it questions and gets real answers with references, and gives
it guidance and gets back "I'll apply this at <stage>: <how>", then "Applied: <what changed>".
These pin the engine half (services/build_conversation.py): the thread, the live record a
question is answered from (turn_subject, subject_answer — the one agent turn's first answer, on
the scripted engine here), guidance acknowledged, read and applied through the pipeline's own
functions, the Ask BOSS handoff, and replies finished by whoever reads the thread next.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import build_conversation as bc

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="no database configured")


@pytest.fixture()
def db():
    engine = create_engine(DATABASE_URL, future=True)
    project = f"p_bc_{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_bc', 'bc') ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('ws_bc', 'org_bc', 'bc') "
                       "ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, 'ws_bc', "
                       "'bc', :p)"), {"p": project})
    try:
        yield engine, project
    finally:
        engine.dispose()


def _run(engine, project, *, status="running", phase="implement", state=None, fctx=None):
    run_id = f"crun_{uuid.uuid4().hex[:12]}"
    state = state if state is not None else {
        "design": {"plan": "1. Put slug() in `src/slug.js` because the brief asks for a pure "
                           "function.\n2. Serve it from `src/server.js`."},
        "impl_files": ["src/slug.js", "src/server.js"]}
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, state, finalize_ctx) "
            "VALUES (:i, :p, :s, :ph, 'Slug service', CAST(:st AS JSONB), CAST(:f AS JSONB))"),
            {"i": run_id, "p": project, "s": status, "ph": phase, "st": json.dumps(state),
             "f": json.dumps(fctx or {})})
    return run_id


# ── a question is answered from the build's live record ─────────────────────────────────────

def test_a_running_build_is_answered_from_its_live_record(db):
    engine, project = db
    run_id = _run(engine, project)
    from boss_engine.services import subject_answer
    from boss_engine.services.scripted_engine import ScriptedChatAdapter
    from boss_engine.services.turn_subject import parse_subject, resolve_subject

    with engine.begin() as c:
        ev = resolve_subject(c, project, parse_subject(f"{bc.SUBJECT_PREFIX}{run_id}"))
    assert ev.found and ev.live
    assert "implement" in ev.facts["now"] and "`src/slug.js`" in ev.facts["changed files"]
    assert "pure function" in ev.facts["plan"]
    # A question about what it is doing is answered in the one first call, not the long loop —
    # "right now" included; the machine's logs still go to the loop.
    assert subject_answer.wants_first_answer("What are you doing right now?", ev, None)
    assert subject_answer.wants_first_answer("Why did you choose a pure function?", ev, None)
    assert not subject_answer.wants_first_answer("show me the docker logs", ev, None)
    system, _prompt = subject_answer.first_answer_prompt(ev, "What are you doing right now?")
    assert "watching the build" in system and "Cause:" not in system
    quick = subject_answer.answer_first(ScriptedChatAdapter(), ev, "What are you doing right now?",
                                        seconds=10)
    assert quick.by_model and "writing the code" in quick.reply
    assert "`src/slug.js`" in quick.reply


def test_a_finished_build_keeps_its_ordinary_record(db):
    engine, project = db
    run_id = _run(engine, project, status="completed", phase="done")
    with engine.begin() as c:
        assert bc.live_facts(c, project, run_id) == {}
        assert bc.live_facts(c, "another_project", run_id) == {}


def test_a_question_and_its_answer_are_one_thread_with_references(db):
    engine, project = db
    run_id = _run(engine, project)
    with engine.begin() as c:
        asked = bc.ask(c, project_id=project, run_id=run_id, question="  Why  slug.js? ",
                       actor="student")
        assert asked["question"]["body"] == "Why slug.js?"
        assert asked["reply"]["status"] == "thinking" and asked["reply"]["intent"] == "answer"
        assert bc.thread(c, project, run_id)["thinking"] is True
        # The one agent turn's answer lands where the build conversation asked it to.
        landed = bc.after_agent_turn(
            c, project_id=project, actor="student", external_ref=f"code_task:{run_id}",
            context={"build_chat_reply_id": asked["reply"]["id"]}, question="Why slug.js?",
            reply="I kept slug() in `src/slug.js` so the `implement` stage can test it alone.")
        assert landed == {"run_id": run_id, "message_id": asked["reply"]["id"]}
        t = bc.thread(c, project, run_id)
    assert not t["thinking"] and t["live"] and t["reads_guidance_at"]["stage"] == "implement"
    q, a = t["messages"]
    assert (q["kind"], a["kind"], a["reply_to"]) == ("question", "agent_reply", q["id"])
    assert a["status"] == "done" and a["author_kind"] == "agent"
    assert {"kind": "file", "path": "src/slug.js", "changed": True} in a["refs"]
    assert {"kind": "stage", "name": "implement"} in a["refs"]


def test_references_never_invent_a_file():
    refs = bc.references("Look at `src/ghost.js` and `src/slug.js`.", files=["src/slug.js"],
                         plan="")
    assert refs == [{"kind": "file", "path": "src/slug.js", "changed": True}]


# ── guidance: acknowledged with intent, read, applied ───────────────────────────────────────

def test_guidance_is_acknowledged_read_and_applied(db):
    engine, project = db
    run_id = _run(engine, project, phase="design")
    from boss_engine.services import governed_code_task_service as g
    from boss_engine.services.change_review import queue_guidance

    with engine.begin() as c:
        entry = queue_guidance(c, run_id, "Use a regex, not split()", "student", via="build_chat")
        assert entry["conversation_id"]
        t = bc.thread(c, project, run_id)
    guidance, ack = t["messages"]
    assert guidance["kind"] == "guidance" and guidance["via"] == "build_chat"
    assert ack["intent"] == "will_apply" and ack["reply_to"] == guidance["id"]
    assert ack["body"].startswith("I'll apply this at the `implement` stage")
    # The agent's plan of how replaces the words once its turn answers.
    with engine.begin() as c:
        bc.start_thinking(c, ack["id"], None)
        bc.land(c, ack["id"], "I'll swap the split in `src/slug.js` for a regex.")
        ack = bc.ack_reply(c, guidance["id"])
    assert ack["status"] == "done"
    assert ack["body"] == ("I'll apply this at the `implement` stage, when I start writing the "
                           "code: I'll swap the split in `src/slug.js` for a regex.")

    # The implement stage reads it (the pipeline's own function) …
    items = g.take_pending_guidance(engine, run_id, stage="implement")
    assert [i["conversation_id"] for i in items] == [guidance["id"]]
    with engine.begin() as c:
        applied = bc._reply(c, guidance["id"], "applied")
    assert applied["status"] == "thinking" and "`implement`" in applied["body"]
    # … and when its pass ends, the agent says what changed.
    g.report_guidance_applied(engine, run_id, items, "implement", ["src/slug.js", "test/slug.test.js"])
    with engine.begin() as c:
        applied = bc._reply(c, guidance["id"], "applied")
        t = bc.thread(c, project, run_id)
    assert applied["status"] == "done"
    assert applied["body"] == ("Applied in the `implement` stage. The change now touches "
                               "`src/slug.js`, `test/slug.test.js`.")
    assert applied["meta"]["files"] == ["src/slug.js", "test/slug.test.js"]
    assert [m["intent"] for m in t["messages"]] == [None, "will_apply", "applied"]


def test_guidance_after_the_last_stage_says_no_stage_will_read_it(db):
    engine, project = db
    run_id = _run(engine, project, phase="opening_pr", fctx={"past_last_stage_boundary": True})
    with engine.begin() as c:
        entry = bc.guidance_queued(c, project_id=project, run_id=run_id,
                                   entry={"text": "rename it", "actor": "student"})
        ack = bc.ack_reply(c, entry["conversation_id"])
    assert "will not read it" in ack["body"] and "fix note" in ack["body"]
    assert ack["meta"]["reads_at"] is None


def test_a_finished_build_says_which_guidance_it_never_read(db):
    engine, project = db
    run_id = _run(engine, project)
    with engine.begin() as c:
        entry = bc.guidance_queued(c, project_id=project, run_id=run_id,
                                   entry={"text": "add a README", "actor": "student"})
        c.execute(text("UPDATE code_task_runs SET status = 'failed' WHERE id = :r"), {"r": run_id})
        first = bc.thread(c, project, run_id)
        again = bc.thread(c, project, run_id)
    applied = [m for m in first["messages"] if m["intent"] == "applied"]
    assert len(applied) == 1 and applied[0]["reply_to"] == entry["conversation_id"]
    assert applied[0]["status"] == "failed" and "Retry it" in applied[0]["body"]
    assert len(again["messages"]) == len(first["messages"])     # idempotent


# ── replies are finished by whoever reads the thread ────────────────────────────────────────

def _turn_row(c, project, status, result=None, error=None):
    tid = f"athr_{uuid.uuid4().hex[:10]}"
    turn_id = f"aturn_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO agent_chat_turns (id, project_id, thread_id, actor, status, error, result, "
        "user_message_id, finished_at) VALUES (:i, :p, :t, 'student', :s, :e, CAST(:r AS JSONB), "
        ":m, now())"),
        {"i": turn_id, "p": project, "t": tid, "s": status, "e": error,
         "r": json.dumps(result) if result is not None else None, "m": f"amsg_{tid}"})
    return turn_id


def test_a_reply_another_instance_started_is_finished_on_read(db):
    engine, project = db
    run_id = _run(engine, project)
    with engine.begin() as c:
        done = bc.ask(c, project_id=project, run_id=run_id, question="what now?", actor="student")
        failed = bc.ask(c, project_id=project, run_id=run_id, question="and?", actor="student")
        bc.note_turn(c, done["reply"]["id"],
                     _turn_row(c, project, "done", {"reply": "Writing `src/server.js`."}))
        bc.note_turn(c, failed["reply"]["id"],
                     _turn_row(c, project, "failed", error="the model was unreachable"))
    # A second engine: another API instance, reading the same rows.
    other = create_engine(DATABASE_URL, future=True)
    try:
        with other.begin() as c:
            t = bc.thread(c, project, run_id)
    finally:
        other.dispose()
    replies = {m["reply_to"]: m for m in t["messages"] if m["kind"] == "agent_reply"}
    assert replies[done["question"]["id"]]["status"] == "done"
    assert replies[done["question"]["id"]]["refs"] == [
        {"kind": "file", "path": "src/server.js", "changed": True}]
    assert replies[failed["question"]["id"]]["status"] == "failed"
    assert "unreachable" in replies[failed["question"]["id"]]["body"]
    assert not t["thinking"]


def test_two_instances_finishing_one_reply_write_it_once(db):
    engine, project = db
    run_id = _run(engine, project)
    with engine.begin() as c:
        g = bc.post(c, project_id=project, run_id=run_id, kind="guidance", body="x",
                    author="student")
        first = bc.post(c, project_id=project, run_id=run_id, kind="agent_reply",
                        intent="applied", body="one", author="agent", author_kind="agent",
                        reply_to=g["id"])
        second = bc.post(c, project_id=project, run_id=run_id, kind="agent_reply",
                         intent="applied", body="two", author="agent", author_kind="agent",
                         reply_to=g["id"])
    assert first is not None and second is None


# ── Ask BOSS about a running build posts into its conversation ──────────────────────────────

def test_ask_boss_about_a_running_build_lands_in_its_conversation(db):
    engine, project = db
    live = _run(engine, project)
    done = _run(engine, project, status="completed", phase="done")
    with engine.begin() as c:
        linked = bc.after_agent_turn(c, project_id=project, actor="owner", external_ref=live,
                                     context=None, question="Is it close?",
                                     reply="Nearly: `src/server.js` is next.")
        assert bc.after_agent_turn(c, project_id=project, actor="owner", external_ref=done,
                                   context=None, question="Is it close?", reply="It is done.") is None
        t = bc.thread(c, project, live)
    assert linked["run_id"] == live
    q, a = t["messages"]
    assert (q["via"], q["author"], q["body"]) == ("ask_boss", "owner", "Is it close?")
    assert a["status"] == "done" and a["body"] == "Nearly: `src/server.js` is next."
