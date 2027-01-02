"""A PRD IS DISCUSSED, REDRAFTED AND APPROVED BY VERSION, over the API (feat/prd-iteration).

A panel finishes (meeting_service._finalize_meeting, the real path) and raises its PRD card. The
person then talks it through on the PRD's thread (/v1/decisions/{id}/prd-iteration): the author
agent answers a question, redrafts on "Request changes" (the card's own /revise), and on "update
it" in the thread; every version is listed and any two compare section by section; approving a
version is refused unless it is the newest, and the build then starts from exactly that version.

The author speaks through the scripted conformance engine (no model). Its turns run as a
worker's `prd.turn` job runs them — POST /v1/prd-turns/{id}/run — and, to show nothing lives in
one process, a turn is also run through a SECOND engine (another instance) and read back here.
"""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.services import prd_iteration
from boss_engine.services.scripted_engine import ScriptedChatAdapter

PRD = ("# PRD: Club Sign-up\n\n## Summary\n\nStudents sign up for clubs online.\n\n"
       "## Functional Requirements\n\n- A student picks a club and submits their name.\n"
       "- The organiser sees the list of sign-ups.\n\n"
       "## Acceptance Criteria\n\n- Submitting the form adds the student to the list.\n\n"
       "BUILD READINESS: READY\n")


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("prd-iter-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _scripted_author(monkeypatch):
    """The author's voice is the scripted engine (the route and governance are the real ones)."""
    monkeypatch.setattr(prd_iteration, "_chat_seat",
                        lambda *_a, **_k: ScriptedChatAdapter())


def _project(world, client) -> str:
    slug = f"clubs-{uuid.uuid4().hex[:6]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": "Clubs", "slug": slug})
    assert made.status_code == 201, made.text
    return slug


def _panel(engine, pid: str, monkeypatch) -> tuple[str, str]:
    from boss_engine.services import meeting_service

    settings = get_settings()
    monkeypatch.setattr(settings, "meeting_prd_auto_approve", False, raising=False)
    run_id = f"mrun_{uuid.uuid4().hex[:12]}"
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO meeting_runs (id, project_id, status, phase, directive, title, role_keys, "
            "state) VALUES (:i, :p, 'running', 'finalize', :d, 'Club Sign-up', "
            "CAST(:rk AS JSONB), CAST(:s AS JSONB))"),
            {"i": run_id, "p": pid, "d": "A club sign-up page for my school",
             "rk": json.dumps(["product_manager"]),
             "s": json.dumps({"round1": {}, "synthesis": "Agreed.", "prd_markdown": PRD})})
        done = meeting_service._finalize_meeting(db, settings, run_id)
    assert done["decision_id"], done
    return run_id, done["decision_id"]


def _as_owner(world, client, method: str, path: str, **kw):
    with world.acting_as(world.ctx(world.owner)):
        return getattr(client, method)(path, **kw)


def _view(world, client, decision_id: str) -> dict:
    r = _as_owner(world, client, "get", f"/v1/decisions/{decision_id}/prd-iteration")
    assert r.status_code == 200, r.text
    return r.json()


def _run_turns(client, engine, view: dict) -> list[dict]:
    """Run every queued turn the way the worker's prd.turn job does."""
    out = []
    for m in view["messages"]:
        if m["author_kind"] == "agent" and m["status"] == "pending":
            r = client.post(f"/v1/prd-turns/{m['id']}/run", json={})
            if r.status_code == 403:  # a test stack without the worker bridge: the same call
                out.append(prd_iteration.run_turn(engine, get_settings(), m["id"]))
            else:
                assert r.status_code == 200, r.text
                out.append(r.json())
    return out


def test_discuss_redraft_compare_and_approve_a_version(world, client, engine, monkeypatch):
    pid = _project(world, client)
    _run_id, card1 = _panel(engine, pid, monkeypatch)
    v = _view(world, client, card1)
    assert v["current_version"] == 1 and v["versions"][0]["markdown"] == PRD
    assert v["messages"] == [] and v["prd"]["card"]["id"] == card1

    # 1. A question is answered on the thread; no new version.
    r = _as_owner(world, client, "post", f"/v1/decisions/{card1}/prd-iteration/messages",
                  json={"body": "Why does the organiser need a list?", "wants": "discuss"})
    assert r.status_code == 202, r.text
    assert _view(world, client, card1)["busy"] is True
    # ... and a second message while BOSS is answering is refused in words.
    busy = _as_owner(world, client, "post", f"/v1/decisions/{card1}/prd-iteration/messages",
                     json={"body": "hello?"})
    assert busy.status_code == 409 and "still answering" in busy.json()["detail"]
    [turn] = _run_turns(client, engine, _view(world, client, card1))
    assert turn["kind"] == "reply"
    v = _view(world, client, card1)
    assert [m["author_kind"] for m in v["messages"]] == ["person", "agent"]
    assert v["current_version"] == 1

    # 2. Request changes on the card: the same version stays approvable on a fresh card while
    #    the author redrafts; then version 2 arrives on its own card.
    r = _as_owner(world, client, "post", f"/v1/decisions/{card1}/revise",
                  json={"note": "Add a cap of 30 students per club and show spots left"})
    assert r.status_code == 200, r.text
    v = _view(world, client, card1)
    held = v["prd"]["card"]
    assert held["id"] != card1 and held["version"] == 1 and held["status"] == "pending"
    _run_turns(client, engine, v)
    v = _view(world, client, card1)
    assert v["current_version"] == 2
    assert "- Add a cap of 30 students per club and show spots left" in v["versions"][1]["markdown"]
    assert v["versions"][1]["change_note"]
    card2 = v["prd"]["card"]["id"]
    assert card2 != held["id"] and v["prd"]["card"]["version"] == 2

    # 3. "update it" in the thread (redraft) -> version 3, the thread carried from any card.
    r = _as_owner(world, client, "post", f"/v1/decisions/{card1}/prd-iteration/messages",
                  json={"body": "update it: let organisers email everyone on the list",
                        "wants": "redraft"})
    assert r.status_code == 202, r.text
    # THE SECOND INSTANCE: another engine (another API process) runs the turn ...
    other = create_engine(str(engine.url.render_as_string(hide_password=False)), future=True)
    try:
        turn_id = r.json()["turn_id"]
        got = prd_iteration.run_turn(other, get_settings(), turn_id)
    finally:
        other.dispose()
    assert got["version"] == 3
    # ... and this one reads it.
    v = _view(world, client, card2)
    assert [x["version"] for x in v["versions"]] == [1, 2, 3]

    # 4. Compare any two versions, section by section.
    d = _as_owner(world, client, "get", f"/v1/decisions/{card1}/prd-iteration/diff",
                  params={"from_version": 1, "to_version": 3})
    assert d.status_code == 200, d.text
    changed = [s for s in d.json()["sections"] if s["status"] == "changed"]
    assert [s["heading"] for s in changed] == ["Functional Requirements"]
    assert d.json()["lines_added"] == 2
    missing = _as_owner(world, client, "get", f"/v1/decisions/{card1}/prd-iteration/diff",
                        params={"from_version": 1, "to_version": 9})
    assert missing.status_code == 404

    # 5. Approve pins the version: an older one is refused; the superseded cards cannot be
    #    approved; the newest one's approval starts the build from exactly its markdown.
    old = _as_owner(world, client, "post", f"/v1/decisions/{card1}/prd-iteration/approve",
                    json={"version": 2})
    assert old.status_code == 409 and "Version 3 is the newest" in old.json()["detail"]
    stale = _as_owner(world, client, "post", f"/v1/decisions/{card2}/approve", json={})
    assert stale.status_code == 409, stale.text
    ok = _as_owner(world, client, "post", f"/v1/decisions/{card1}/prd-iteration/approve",
                   json={"version": 3})
    assert ok.status_code == 200, ok.text
    assert ok.json()["approved_version"] == 3
    v = _view(world, client, card1)
    assert v["prd"]["status"] == "approved" and v["can_redraft"] is False
    with engine.begin() as db:
        rec = db.execute(text("SELECT recommendation FROM decisions WHERE id = :d"),
                         {"d": ok.json()["decision_id"]}).scalar()
        events = db.execute(text("SELECT data FROM events WHERE event_type = 'prd.approved' "
                                 "AND project_id = :p"), {"p": pid}).scalars().all()
    assert rec["args"]["markdown"] == v["versions"][2]["markdown"], \
        "the build reads exactly the approved version"
    assert events and events[0]["version"] == 3
    again = _as_owner(world, client, "post", f"/v1/decisions/{card1}/prd-iteration/messages",
                      json={"body": "one more change please", "wants": "redraft"})
    assert again.status_code == 409 and "approved" in again.json()["detail"]


def test_a_decision_that_is_not_a_prd_has_no_thread(world, client, engine):
    pid = _project(world, client)
    from boss_engine.services.core import create_blocking_decision

    with engine.begin() as db:
        did = create_blocking_decision(db, pid, None, "Restart the preview?",
                                       {"action": "restart_preview"}, {}, "test", risk_tier=1)
    r = _as_owner(world, client, "get", f"/v1/decisions/{did}/prd-iteration")
    assert r.status_code == 404
