"""The Operations project's decisions need a person (re-test after #549): the projects summary keeps it
out of the cards but returns it as `internal_items` for the approval counts; and a task's schedule
says whether it can act, with Renew authority answering in words."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.vigil import operations


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    owner = w.person("vigil-ops-owner")
    w.bind(owner, "owner")
    w.owner = owner
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_the_operations_project_is_internal_but_its_approvals_are_counted(engine, world, client):
    with engine.begin() as c:
        ops = operations.ensure(c, get_settings(), world.org, actor=world.owner.id)
    with world.acting_as(world.ctx(world.owner, mfa=True)):
        got = client.get("/v1/projects/summary")
    assert got.status_code == 200, got.text
    body = got.json()
    assert ops["project_id"] not in [i["id"] for i in body["items"]]            # never a card
    internal = [i for i in body.get("internal_items") or [] if i["id"] == ops["project_id"]]
    assert internal and internal[0]["internal"] is True
    assert "needs_you" in internal[0]


def test_renewing_a_missing_tasks_authority_says_so(engine, world, client):
    with world.acting_as(world.ctx(world.owner, mfa=True)):
        got = client.post("/v1/vigil/tasks/vt_nosuchtask/schedule/authority", json={})
    assert got.status_code == 404
    assert "no such task" in got.text
