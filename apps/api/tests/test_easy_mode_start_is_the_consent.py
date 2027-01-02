"""EASY MODE: STARTING YOUR OWN WORK IS THE CONSENT (identity/consent_by_creation.py).

Easy Mode's launch kept the project and answered 409 consent_required, so the project page showed
a separate "Waiting for your consent" card. Now a person launching their own work consents by
doing it: the grant for exactly what the build asked is recorded (audited as
`delegation.consent_by_creation`) and the kept launch resumes at once, so no card. A kept launch
from before resumes on one press for its maker or an Owner. Only a member starting someone else's
project on a multi-person install still gets the 409, which the page asks inline.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity import consent_by_creation
from boss_engine.identity.consent import ConsentRequired


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("em-owner")
    w.bind(w.owner, "owner")
    w.owner2 = w.person("em-owner-two")
    w.bind(w.owner2, "owner")
    w.member = w.person("em-member")
    w.bind(w.member, "operator")
    w.forge = w.agent("em-forge", ceiling=("workflow_run:start",))
    return w


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _as(world, who):
    return world.acting_as(world.ctx(who, mfa=True))


def _covered(engine, person_id: str, pid: str) -> bool:
    with engine.connect() as db:
        return db.execute(text(
            "SELECT count(*) FROM identity_delegation_grants WHERE user_principal_id = :u "
            "AND :p = ANY(project_ids) AND status = 'active'"), {"u": person_id, "p": pid}).scalar() > 0


@pytest.fixture
def build(world, engine, monkeypatch, tmp_path):
    """The build start: asks for consent until the launcher's grant covers the project."""
    from apps.api.app.routers import factory_launch as route
    from boss_engine.services import model_readiness

    monkeypatch.setattr("boss_engine.services.factory_launch.TEMPLATE_DIR", tmp_path / "absent")
    monkeypatch.setattr(model_readiness, "usable_model", lambda *a, **kw: True)   # a stand-in builder
    monkeypatch.setattr(route._settings, "local_repo_root", str(tmp_path / "repos"))
    calls: list = []

    def start(connection, *, project_id, spec, actor, settings, jobs, reservation_id):
        from boss_engine.identity import lineage

        who = lineage.current_context().principal.id
        if not _covered(engine, who, project_id):
            raise ConsentRequired({
                "error": "consent_required", "task": spec["title"], "task_run_id": "pending:x",
                "agents": [{"id": world.forge.id, "name": "Software Engineer"}],
                "permissions": ["workflow_run:start"], "projects": [project_id],
                "durations": [{"kind": "standing", "label": "For 30 days", "days": 30}], "max_days": 90})
        run_id = f"crun_{uuid.uuid4().hex[:8]}"
        calls.append({"project_id": project_id, "who": who})
        connection.execute(text("INSERT INTO code_task_runs (id, project_id, title, status) "
                                "VALUES (:i, :p, 'Build', 'running')"), {"i": run_id, "p": project_id})
        return {"project_id": project_id, "run_id": run_id}

    monkeypatch.setattr("boss_engine.services.factory_launch.build_run", start)
    return calls


def _launch(client, world, who):
    with _as(world, who):
        return client.post("/v1/factory/launch",
                           json={"prompt": f"Build a reading tracker {uuid.uuid4().hex[:6]}.", "mode": "build"})


def _kept(client, world, monkeypatch, who) -> str:
    """A launch kept for consent, as before this rule."""
    with monkeypatch.context() as m:
        m.setattr(consent_by_creation, "may_consent_by_creating", lambda *a, **k: False)
        r = _launch(client, world, who)
    assert r.status_code == 409 and r.json()["error"] == "consent_required", r.text
    return r.json()["project_id"]


def test_your_own_launch_builds_straight_away_and_the_consent_is_audited(client, world, engine, build):
    r = _launch(client, world, world.owner)
    assert r.status_code == 201, r.text
    pid = r.json()["project_id"]
    assert r.json()["run_id"].startswith("crun_")
    assert _covered(engine, world.owner.id, pid)
    with engine.connect() as db:
        event = db.execute(text(
            "SELECT actor_principal_id, details FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'delegation.consent_by_creation' AND details->>'project' = :p"),
            {"o": world.org, "p": pid}).mappings().one()
        overview_kept = db.execute(text(
            "SELECT count(*) FROM receipts WHERE project_id = :p AND status = 'in_progress' "
            "AND result->>'awaiting' = 'consent'"), {"p": pid}).scalar()
    assert event["actor_principal_id"] == world.owner.id
    assert event["details"]["reason"] == "Consent given by creating the project"
    assert overview_kept == 0                                   # nothing waits: no consent card


def test_a_kept_launch_resumes_on_one_press_for_its_maker_and_for_an_owner(client, world, engine,
                                                                           build, monkeypatch):
    mine = _kept(client, world, monkeypatch, world.owner)
    with _as(world, world.owner):
        r = client.post(f"/v1/projects/{mine}/factory/resume", json={})
    assert r.status_code == 201, r.text

    theirs = _kept(client, world, monkeypatch, world.owner)
    with _as(world, world.owner2):
        r = client.post(f"/v1/projects/{theirs}/factory/resume", json={})
    assert r.status_code == 201, r.text
    assert _covered(engine, world.owner2.id, theirs)            # their own consent


def test_a_member_starting_someone_elses_project_is_asked(client, world, engine, build, monkeypatch):
    pid = _kept(client, world, monkeypatch, world.owner)
    with _as(world, world.member):
        r = client.post(f"/v1/projects/{pid}/factory/resume", json={})
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "consent_required" and r.json()["project_id"] == pid
    assert not _covered(engine, world.member.id, pid)
