"""CREATING A PROJECT IS THE CONSENT; STARTING IT AGAIN IS DECIDED BY PRINCIPAL AND PERMISSION.

The regression (2027-01-01, a laptop install with two Owner accounts): a project made through Add
project waited "for your consent to the agents", and its Start, pressed by the Owner signed into the
console, answered "That project was not made here" — the route compared the seed's raw
`created_by` string with the caller's actor string, and the browser's Owner was a different
principal from the one that made it.

  * Create and start records the person's consent from the create (a grant for exactly what the
    start asked, audited as `delegation.consent_by_creation`) and starts with no prompt.
  * A made-but-not-started project starts again for its creator (the same PRINCIPAL), and for an
    Owner who is not its creator — with no prompt when both are Owners or Admins.
  * A member who may start work but whose Start is not their own consent (someone else's project
    on a multi-person install) gets the consent inline (409 consent_required), never "not made here".
  * Someone with no access to the project is refused.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.app.routers import add_project as route
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity import consent_by_creation

WORDS = "A reading list: people save articles and tick them off."


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("cr-owner")
    w.bind(w.owner, "owner")
    w.owner2 = w.person("cr-owner-two")          # the operator's browser account: another Owner
    w.bind(w.owner2, "owner")
    w.member = w.person("cr-member")
    w.bind(w.member, "operator")
    w.outsider = w.person("cr-outsider")          # active, but holds nothing here
    w.agent_pm = w.agent("cr-pm", ceiling=("workflow_run:start",))
    return w


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _as(world, who):
    return world.acting_as(world.ctx(who, mfa=True))


def _grant_for(engine, person_id: str, pid: str) -> bool:
    with engine.connect() as db:
        return db.execute(text(
            "SELECT count(*) FROM identity_delegation_grants WHERE user_principal_id = :u "
            "AND :p = ANY(project_ids) AND status = 'active'"), {"u": person_id, "p": pid}).scalar() > 0


def _consent_then_run(world, engine, sent: list):
    """A start that asks for consent until the caller's grant covers the project, then runs."""
    def start(request, body, pid, _org, run_input, _actor):
        from apps.api.app import identity_guard

        who = identity_guard.request_auth(request).principal.id
        sent.append({"pid": pid, "who": who})
        if not _grant_for(engine, who, pid):
            raise HTTPException(status_code=409, detail={
                "error": "consent_required", "task": "Plan the reading list", "task_run_id": "pending:x",
                "agents": [{"id": world.agent_pm.id, "name": "PM"}],
                "permissions": ["workflow_run:start"], "projects": [pid],
                "durations": [{"kind": "standing", "label": "30 days", "days": 30}]})
        return {"run_id": f"wfr_{uuid.uuid4().hex[:8]}"}
    return start


def _create(client, world, who, *, body_extra=None):
    body = {"context_project_id": world.project_a, "kind": "idea",
            "name": f"List {uuid.uuid4().hex[:6]}", "words": WORDS, **(body_extra or {})}
    with _as(world, who):
        r = client.post("/v1/add-project", json=body)
    if r.json().get("error") == "not_ready":
        body["start_anyway"] = [m["key"] for m in (r.json().get("readiness") or {}).get("missing") or []]
        with _as(world, who):
            r = client.post("/v1/add-project", json=body)
    return r


def _stuck_project(client, world, engine, monkeypatch, creator) -> str:
    """A project made before this rule: its start refused for consent, kept for one Start."""
    sent: list = []
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, sent))
    monkeypatch.setattr(consent_by_creation, "may_consent_by_creating", lambda *a, **k: False)
    r = _create(client, world, creator)
    assert r.status_code == 409 and r.json()["error"] == "consent_required", r.text
    monkeypatch.undo()
    return r.json()["project_id"]


def test_create_starts_straight_away_and_the_consent_is_audited(client, world, engine, monkeypatch):
    sent: list = []
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, sent))
    r = _create(client, world, world.owner)
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    assert r.json()["started"]["run_id"].startswith("wfr_")
    assert _grant_for(engine, world.owner.id, pid)
    with engine.connect() as db:
        grant = db.execute(text(
            "SELECT id, purpose, project_ids FROM identity_delegation_grants WHERE user_principal_id = :u "
            "AND :p = ANY(project_ids)"), {"u": world.owner.id, "p": pid}).mappings().one()
        event = db.execute(text(
            "SELECT actor_principal_id, details FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'delegation.consent_by_creation' AND target_id = :g"),
            {"o": world.org, "g": grant["id"]}).mappings().one()
    assert grant["project_ids"] == [pid]                      # this project only
    assert grant["purpose"].startswith("Consent given by creating the project")
    assert event["actor_principal_id"] == world.owner.id
    assert event["details"]["project"] == pid
    assert event["details"]["reason"] == "Consent given by creating the project"


def test_the_same_owner_restarts_the_project_they_made(client, world, engine, monkeypatch):
    pid = _stuck_project(client, world, engine, monkeypatch, world.owner)
    sent: list = []
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, sent))
    with _as(world, world.owner):
        r = client.post(f"/v1/projects/{pid}/add-project/start", json={})
    assert r.status_code == 200, r.text
    assert r.json()["project_id"] == pid and r.json()["started"]["run_id"]


def test_the_creator_is_recognised_whatever_string_was_stored(client, world, engine, monkeypatch):
    pid = _stuck_project(client, world, engine, monkeypatch, world.owner)
    with engine.begin() as db:      # an older writer stored the work graph's spelling
        db.execute(text("UPDATE project_seeds SET created_by = :c WHERE project_id = :p"),
                   {"c": f"person:{world.owner.id}", "p": pid})
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, []))
    with _as(world, world.owner):
        r = client.post(f"/v1/projects/{pid}/add-project/start", json={})
    assert r.status_code == 200, r.text


def test_an_owner_who_did_not_make_it_starts_it_with_no_prompt(client, world, engine, monkeypatch):
    pid = _stuck_project(client, world, engine, monkeypatch, world.owner)
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, []))
    with _as(world, world.owner2):
        r = client.post(f"/v1/projects/{pid}/add-project/start", json={})
    assert r.status_code == 200, r.text
    assert _grant_for(engine, world.owner2.id, pid)           # their OWN consent, not the creator's


def test_a_member_starting_someone_elses_project_is_asked_inline(client, world, engine, monkeypatch):
    pid = _stuck_project(client, world, engine, monkeypatch, world.owner)
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, []))
    with _as(world, world.member):
        r = client.post(f"/v1/projects/{pid}/add-project/start", json={})
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "consent_required"            # the consent, never "not made here"
    assert not _grant_for(engine, world.member.id, pid)


def test_someone_with_no_access_is_refused(client, world, engine, monkeypatch):
    pid = _stuck_project(client, world, engine, monkeypatch, world.owner)
    monkeypatch.setattr(route, "_start", _consent_then_run(world, engine, []))
    with _as(world, world.outsider):
        r = client.post(f"/v1/projects/{pid}/add-project/start", json={})
    assert r.status_code in (403, 404), r.text
    assert not _grant_for(engine, world.outsider.id, pid)
