"""The person who asked takes part in the panel (services/meeting_discussion.py), end to end.

An existing app; "Add a feature" convenes its panel in "Discuss with me"; the panel pauses after
its opening views; the person pushes back and asks a question; the seat each point is about
answers it; Continue; the next phase responds to every point by name; the synthesis marks the
decisions that came from the person; the PRD and the minutes say what they said; the PRD decision
builds onto that app. Everything through the HTTP API on the real database, the panel's seats on
the scripted conformance engine through the one governed seat path (meeting_service._ask), so no
model is called. Also: "Run it" never pauses, switching pacing continues, refusals are words, and
a second API instance reads what the first wrote (the stateless rule).
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from apps.api.app.config import get_settings
from apps.api.tests.test_a_feature_builds_onto_its_app import APP_RUN, _the_app

ROLES = ["product_manager", "engineer", "ux_designer"]


def _project() -> str:
    return get_settings().default_project_id


@pytest.fixture
def scripted(monkeypatch):
    """The project's panel speaks through the scripted conformance engine."""
    from boss_engine.services import model_routing
    from boss_engine.services.scripted_engine import ScriptedChatAdapter

    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    monkeypatch.setattr(model_routing, "project_chat_adapter",
                        lambda *a, **k: ScriptedChatAdapter())


def _convene(client, directive, **constraints):
    got = client.post("/v1/meetings/prd", json={
        "project_id": _project(), "actor": "ceo", "directive": directive, "roles": ROLES,
        "constraints": {"meeting_type": "prd_panel", **constraints}})
    assert got.status_code == 201, got.text
    return got.json()["meeting_run_id"]


def _step(engine, run_id: str) -> dict:
    """What the worker's meeting.step does (POST /v1/meetings/step): one phase."""
    from apps.api.app.main import jobs, settings
    from boss_engine.services.meeting_service import advance_meeting_run

    return advance_meeting_run(engine, settings, jobs, run_id)


def _room(client, run_id: str) -> dict:
    got = client.get(f"/v1/meeting-rooms/{run_id}", params={"project_id": _project()})
    assert got.status_code == 200, got.text
    return got.json()


def _say(client, run_id: str, body: str, kind: str | None = None):
    return client.post(f"/v1/meeting-rooms/{run_id}/messages", json={
        "project_id": _project(), "actor": "ceo", "body": body,
        **({"kind": kind} if kind else {})})


def _continue(client, run_id: str):
    return client.post(f"/v1/meeting-rooms/{run_id}/continue",
                       json={"project_id": _project(), "actor": "ceo"})


def _queued_steps(engine, run_id: str) -> int:
    with engine.begin() as c:
        return int(c.execute(text(
            "SELECT count(*) FROM jobs WHERE kind = 'meeting.step' AND status = 'queued' "
            "AND payload->>'run_id' = :r"), {"r": run_id}).scalar())


def test_add_a_feature_discuss_push_back_the_panel_adjusts_and_the_prd_says_so(
        client, engine, scripted, monkeypatch):
    from apps.api.app import main as api_main

    monkeypatch.setattr(api_main.decisions.settings, "auto_code_task_after_prd", False)
    monkeypatch.setattr(api_main.settings, "meeting_prd_auto_approve", False)
    _the_app(engine)
    run_id = _convene(client, "Add a weekly summary of each candidate's scores.",
                      extends_run_id=APP_RUN, pacing="discuss")

    assert _step(engine, run_id)["phase"] == "round1"          # research
    paused = _step(engine, run_id)                             # round 1, then it waits
    assert paused["status"] == "awaiting_person" and paused["phase"] == "round2"
    room = _room(client, run_id)
    assert room["status"] == "awaiting_person" and room["prd_state"] == "running"
    assert room["discussion"]["pacing"] == "discuss"
    assert room["discussion"]["awaiting_person"] is True and room["discussion"]["can_speak"] is True
    assert room["discussion"]["turns"] == []
    waiting_jobs = _queued_steps(engine, run_id)

    # The person pushes back: stored in the transcript as theirs, and a step is queued to answer.
    pushed = _say(client, run_id, "Drop the PDF export, a plain on-screen summary is enough.",
                  "pushback")
    assert pushed.status_code == 201, pushed.text
    turn = pushed.json()["turn"]
    assert (turn["label"], turn["actor"], turn["kind"], turn["status"]) == ("P1", "ceo", "pushback", "pending")
    assert _queued_steps(engine, run_id) == waiting_jobs + 1
    answered = _step(engine, run_id)
    assert answered["status"] == "awaiting_person" and answered["answered"] == 1

    # A direct question gets a direct answer from the seat it is about.
    assert _say(client, run_id, "Is this technically risky for the architecture?",
                "question").status_code == 201
    _step(engine, run_id)
    turns = _room(client, run_id)["discussion"]["turns"]
    assert [t["status"] for t in turns] == ["answered", "answered"]
    assert "PDF export" in turns[0]["reply_body"] and "agree" in turns[0]["reply_body"]
    assert turns[1]["reply_seat"] == "Engineer / Architect"
    assert turns[1]["reply_body"].startswith("Direct answer:")
    assert _room(client, run_id)["status"] == "awaiting_person"   # answering never continues it

    # Continue: once. A second press changes nothing and queues nothing.
    went = _continue(client, run_id)
    assert went.status_code == 200 and went.json()["already"] is False
    queued = _queued_steps(engine, run_id)
    again = _continue(client, run_id)
    assert again.status_code == 200 and again.json()["already"] is True
    assert _queued_steps(engine, run_id) == queued

    # Round 2 responds to each of the person's points by name.
    assert _step(engine, run_id)["status"] == "awaiting_person"
    room = _room(client, run_id)
    assert all("On P1 (Drop the PDF export" in reply and "On P2" in reply
               for reply in room["round2"].values()), room["round2"]
    assert _continue(client, run_id).status_code == 200

    # The synthesis marks the decisions that came from the person.
    assert _step(engine, run_id)["status"] == "awaiting_person"
    room = _room(client, run_id)
    assert "[from you: P1]" in room["synthesis"]
    assert room["discussion"]["can_speak"] is True                # paused before the draft
    assert _continue(client, run_id).status_code == 200

    assert _step(engine, run_id)["phase"] == "finalize"          # the draft never pauses
    assert _say(client, run_id, "one more thing").status_code == 409   # the PRD is being written
    done = _step(engine, run_id)
    assert done["status"] == "completed"

    room = _room(client, run_id)
    prd = room["prd_markdown"]
    assert "## What you said in the meeting" in prd and "Drop the PDF export" in prd
    assert "[from you]" in prd and "## Decisions from you" in prd
    assert "BUILD READINESS: ASK" not in prd
    with engine.begin() as c:
        minutes = c.execute(text(
            "SELECT a.content FROM artifacts a JOIN meeting_runs m ON m.minutes_artifact_id = a.id "
            "WHERE m.id = :r"), {"r": run_id}).scalar()
        rec = c.execute(text("SELECT recommendation FROM decisions WHERE id = "
                             "(SELECT decision_id FROM meeting_runs WHERE id = :r)"),
                        {"r": run_id}).scalar()
    person = minutes["person_turns"]
    assert [(p["label"], p["from"], p["kind"]) for p in person] == [
        ("P1", "person", "pushback"), ("P2", "person", "question")]
    assert person[1]["answered_by"] == "Engineer / Architect"
    # Then the PRD review: its decision carries the person's part and builds onto the app.
    assert rec["extends_run_id"] == APP_RUN
    assert "Drop the PDF export" in rec["args"]["markdown"]
    refused = _say(client, run_id, "too late")
    assert refused.status_code == 409 and "PRD in its review" in refused.json()["detail"]


def test_run_it_never_waits_and_switching_a_waiting_panel_to_run_it_continues(
        client, engine, scripted):
    plain = _convene(client, "Build a reading list tracker for a class.")
    _step(engine, plain)
    assert _step(engine, plain)["status"] == "running"          # no pacing: today's behaviour
    assert _room(client, plain)["discussion"]["pacing"] == "run"

    run_id = _convene(client, "Build a study timer for students.", pacing="discuss")
    _step(engine, run_id)
    assert _step(engine, run_id)["status"] == "awaiting_person"
    switched = client.post(f"/v1/meeting-rooms/{run_id}/pacing",
                           json={"project_id": _project(), "actor": "ceo", "pacing": "run"})
    assert switched.status_code == 200, switched.text
    assert switched.json()["status"] == "running"
    assert _step(engine, run_id)["status"] == "running"         # round 2 no longer waits


def test_messages_are_refused_in_words(client, engine, scripted):
    run_id = _convene(client, "Build a homework planner.", pacing="discuss")
    assert _say(client, "mrun_nowhere", "hello").status_code == 404
    assert _say(client, run_id, "   ").status_code == 422
    assert _say(client, run_id, "x" * 2001).status_code == 422
    # A running panel answers Continue as already running: nothing queued twice.
    got = _continue(client, run_id)
    assert got.status_code == 200 and got.json()["already"] is True
    bad = client.post(f"/v1/meeting-rooms/{run_id}/pacing",
                      json={"project_id": _project(), "actor": "ceo", "pacing": "later"})
    assert bad.status_code == 422


def test_nothing_the_request_sent_goes_past_the_boundary(client, engine, scripted):
    """CodeQL traced flows from these bodies into the event log and the job path: the ids are
    held to their shapes and re-read from Postgres, the actor is the signed-in principal (never
    a name in the body), the words lose their control characters and stay bounded."""
    run_id = _convene(client, "Build a reading log.", pacing="discuss")
    for project, run in (("../../etc/passwd", run_id), (_project(), "mrun_../x"),
                         (_project(), "crun_notapanel"), ("x" * 300, run_id)):
        got = client.post(f"/v1/meeting-rooms/{run}/messages",
                          json={"project_id": project, "body": "hello"})
        assert got.status_code in (404, 422), (project, run, got.text)
    said = client.post(f"/v1/meeting-rooms/{run_id}/messages", json={
        "project_id": _project(), "actor": "mallory", "kind": "<script>",
        "body": "Keep\x00 it\x07 short\r\n\x1b[31mplease"})
    assert said.status_code == 201, said.text
    turn = said.json()["turn"]
    assert turn["actor"] == "ceo"                      # the principal, not the body's name
    assert turn["kind"] == "note"                      # not on the list: the default
    assert turn["body"] == "Keep it short\n[31mplease"
    with engine.begin() as c:
        events = c.execute(text(
            "SELECT actor, data::text FROM events WHERE entity_id = :r "
            "AND event_type = 'meeting.person_spoke'"), {"r": run_id}).all()
    assert [e[0] for e in events] == ["ceo"]
    assert "short" not in events[0][1]                 # the event carries ids, never the words


def test_a_second_api_instance_reads_what_the_first_wrote(client, engine, scripted):
    """STATELESS: the turn is in Postgres, not this process — another engine on the same
    database (another API instance) reads it, and the room it builds says the same."""
    from boss_engine.services import meeting_discussion as discussion

    run_id = _convene(client, "Build a lab sign-up sheet.", pacing="discuss")
    _step(engine, run_id)
    _step(engine, run_id)
    assert _say(client, run_id, "Only the teacher can delete a slot.", "constraint").status_code == 201
    other = create_engine(engine.url.render_as_string(hide_password=False))
    try:
        with other.begin() as c:
            run = c.execute(text("SELECT id, status, phase, constraints FROM meeting_runs WHERE id = :r"),
                            {"r": run_id}).mappings().one()
            seen = discussion.room(c, dict(run))
    finally:
        other.dispose()
    assert seen["awaiting_person"] is True and seen["pacing"] == "discuss"
    assert [(t["label"], t["kind"], t["body"]) for t in seen["turns"]] == [
        ("P1", "constraint", "Only the teacher can delete a slot.")]
