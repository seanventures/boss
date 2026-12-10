"""A named draft belongs to its project's app, and to nobody else (BOSSAPP-1641 security review).

The routes took a client-chosen `app_id` and no project, and the presses were keyed by app id
alone: a person in org B could read org A's draft chats and write into them by naming A's app,
and two orgs that both called an app `helpdesk` shared one press (the first to register froze the
other's published URL). In memory before; durable and shared once the press moved to the
database. Now:

  * both routes require `project_id` (the permit's scope: the caller must hold it);
  * the app must be one of that project's own (its deployment targets), else 404;
  * the press is keyed by (project, app), kept a bounded time, and goes with its project
    (projects_delete.purge) or its app (app_removal).

Real API, real identity enforcement, real Postgres.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine import shared_state
from boss_engine.services import named_draft

PUBLISHED_A = "https://helpdesk.org-a.example/live"
PUBLISHED_B = "https://helpdesk.org-b.example/live"


def _app(engine, project: str, app_name: str) -> str:
    target = f"deptgt_nd{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, "
            "target_kind, target_ref, status, created_by) VALUES (:i, :p, :a, 'example/app', "
            "'staging', 'ssh', 'root@203.0.113.25', 'active', 'ceo')"),
            {"i": target, "p": project, "a": app_name})
    return target


@pytest.fixture
def orgs(engine):
    a, b = IdentityWorld.create(engine), IdentityWorld.create(engine)
    a.me, b.me = a.person("org-a-owner"), b.person("org-b-owner")
    a.bind(a.me, "owner")
    b.bind(b.me, "owner")
    _app(engine, a.project_a, "helpdesk")
    _app(engine, a.project_a, "a-only-app")
    _app(engine, b.project_a, "helpdesk")
    return a, b


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _open(client, world, project, app, published, name="evening"):
    with world.acting_as(world.ctx(world.me)):
        return client.post("/v1/named-drafts/open", json={
            "project_id": project, "app_id": app, "name": name,
            "published_url": published, "commits": ["cafebabe"]})


def _chat(client, world, project, app, line, name="evening"):
    with world.acting_as(world.ctx(world.me)):
        return client.post("/v1/named-drafts/chat", json={
            "project_id": project, "app_id": app, "name": name, "text": line})


def test_another_orgs_draft_can_be_neither_read_nor_written(client, orgs):
    a, b = orgs
    assert _open(client, a, a.project_a, "helpdesk", PUBLISHED_A).status_code == 200
    said = _chat(client, a, a.project_a, "helpdesk", "Org A's secret plan")
    assert said.status_code == 200, said.text
    # Naming org A's project: refused by the permit (B holds nothing there).
    for refused in (_chat(client, b, a.project_a, "helpdesk", "B writes into A"),
                    _open(client, b, a.project_a, "helpdesk", "https://evil.example")):
        assert refused.status_code in (403, 404), refused.text
        assert "secret plan" not in refused.text
    # Naming B's own project and an app only A has: no such app here.
    assert _chat(client, b, b.project_a, "a-only-app", "B writes").status_code == 404
    assert _open(client, b, b.project_a, "a-only-app", "https://evil.example").status_code == 404
    # A's chat is untouched.
    again = _open(client, a, a.project_a, "helpdesk", PUBLISHED_A).json()
    assert [m["text"] for m in again["messages"]] == ["Org A's secret plan"]
    assert again["published_url"] == PUBLISHED_A


def test_the_same_app_key_in_two_projects_is_two_presses(client, orgs):
    a, b = orgs
    assert _open(client, a, a.project_a, "helpdesk", PUBLISHED_A).status_code == 200
    _chat(client, a, a.project_a, "helpdesk", "for A")
    b_opened = _open(client, b, b.project_a, "helpdesk", PUBLISHED_B)
    assert b_opened.status_code == 200, b_opened.text
    data = b_opened.json()
    assert data["messages"] == [], "B never sees A's lines"
    assert data["published_url"] == PUBLISHED_B, "A's registration does not freeze B's"
    _chat(client, b, b.project_a, "helpdesk", "for B")
    a_view = _open(client, a, a.project_a, "helpdesk", PUBLISHED_A).json()
    assert [m["text"] for m in a_view["messages"]] == ["for A"]


def test_a_route_without_a_project_is_refused(client, orgs):
    a, _ = orgs
    with a.acting_as(a.ctx(a.me)):
        r = client.post("/v1/named-drafts/chat", json={"app_id": "helpdesk", "name": "x",
                                                       "text": "y"})
    assert r.status_code in (403, 422), r.text


def test_deleting_the_project_deletes_its_drafts(engine, client, orgs):
    from boss_engine.config import get_settings
    from boss_engine.services import projects_delete

    a, b = orgs
    assert _open(client, a, a.project_b, "helpdesk", PUBLISHED_A).status_code == 404, \
        "project_b has no helpdesk app yet"
    _app(engine, a.project_b, "helpdesk")
    assert _open(client, a, a.project_b, "helpdesk", PUBLISHED_A).status_code == 200
    _open(client, b, b.project_a, "helpdesk", PUBLISHED_B)
    assert named_draft.peek_press(a.project_b, "helpdesk") is not None
    with engine.begin() as c:
        projects_delete.purge(c, get_settings(), a.project_b, actor="ceo")
    assert named_draft.peek_press(a.project_b, "helpdesk") is None
    assert named_draft.peek_press(b.project_a, "helpdesk") is not None, "only that project's"


def test_removing_the_app_deletes_its_drafts(engine, client, orgs):
    from boss_engine.services import app_removal

    a, _ = orgs
    target = _app(engine, a.project_b, "shop")
    assert _open(client, a, a.project_b, "shop", PUBLISHED_A).status_code == 200
    with engine.begin() as c:
        app_removal.after_removal(c, {"deployment_target_id": target, "project_id": a.project_b,
                                      "id": f"deprun_{uuid.uuid4().hex[:8]}"}, "succeeded", "ceo")
    assert named_draft.peek_press(a.project_b, "shop") is None


def test_a_press_is_kept_a_bounded_time():
    with __import__("boss_engine.db", fromlist=["get_engine"]).get_engine().connect() as c:
        project, app = f"proj-{uuid.uuid4().hex[:6]}", "helpdesk"
        named_draft.press_for(project, app, PUBLISHED_A, ["cafebabe"])
        until = c.execute(text("SELECT value->>'until' FROM system_state WHERE key = :k"),
                          {"k": f"shared:named_draft.press:{project}:{app}"}).scalar()
    assert until, "a press expires"
    assert named_draft.PRESS_TTL_S <= 90 * 24 * 3600
    shared_state.forget(f"named_draft.press:{project}:{app}")
