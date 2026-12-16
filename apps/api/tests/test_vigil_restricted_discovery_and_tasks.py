"""#565 review: a caller who may manage Vigil but not see restricted regions
(vigil:manage without vigil:restricted_read) meets a restricted group as if it did not exist,
in region discovery (preview and write) and in a task's region selector (create and edit):
the same 404 as a missing group, and a new group named like a hidden one is refused (409)
without saying why. A task save also needs the version it was read at (428 without it)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("vigil-rd-owner")
    w.bind(w.owner, "owner")
    w.manager = w.person("vigil-rd-manager")
    w.bind(w.manager, w.custom_role("vigil-manage-only", ("vigil:read", "vigil:manage")))
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def seeded(world, client, engine):
    def wipe():
        with engine.begin() as c:
            c.execute(text("DELETE FROM workflow_schedules WHERE id IN (SELECT schedule_id FROM "
                           "vigil_tasks WHERE org_id = :o)"), {"o": world.org})
            for t in ("vigil_tasks", "vigil_signal_sets", "vigil_sources", "vigil_regions",
                      "vigil_region_groups"):
                c.execute(text(f"DELETE FROM {t} WHERE org_id = :o"), {"o": world.org})
    wipe()
    from boss_engine.vigil.demo import demo_dashboard

    with world.acting_as(world.ctx(world.owner)):
        ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
        for g in ({"name": "Restricted", "restricted": True, "tier": 1},
                  {"name": "Open", "tier": 0}):
            assert client.post("/v1/vigil/groups", json=g).status_code == 201
        assert client.post("/v1/vigil/regions", json={"key": "gov-1", "groups": ["Restricted"]}).status_code == 201
        assert client.post("/v1/vigil/regions", json={"key": "na-east-1", "groups": ["Open"]}).status_code == 201
        src = client.post("/v1/vigil/sources", json={"name": "Floor", "kind": "boss_floor",
                                                     "config": {"project_id": ops}}).json()["source"]
        sset = client.post("/v1/vigil/signal-sets/import", json={"dashboard": demo_dashboard(),
                                                                 "name": "Demo"}).json()["signal_set"]
    yield src, sset
    wipe()


def test_discovery_never_reveals_or_writes_into_a_hidden_group(world, client, seeded):
    with world.acting_as(world.ctx(world.manager)):
        for preview in (True, False):
            body = {"values": ["xx-new-1"], "preview": preview}
            hidden = client.post("/v1/vigil/regions/discover", json={**body, "into": {"group": "Restricted"}})
            missing = client.post("/v1/vigil/regions/discover", json={**body, "into": {"group": "Nope"}})
            assert hidden.status_code == missing.status_code == 404, (hidden.text, missing.text)
            assert hidden.json()["detail"] == missing.json()["detail"] == "no such group"
            named = client.post("/v1/vigil/regions/discover", json={**body, "into": {"new_group": "Restricted"}})
            assert named.status_code == 409 and "Restricted" not in named.json()["detail"]
        ok = client.post("/v1/vigil/regions/discover", json={"values": ["xx-new-1"], "into": {"group": "Open"},
                                                             "preview": True})
        assert ok.status_code == 200 and "restricted" not in ok.json()["into"]
        written = client.post("/v1/vigil/regions/discover", json={"values": ["xx-new-1"], "into": {"group": "Open"}})
        assert written.status_code == 200 and written.json()["added"] == ["xx-new-1"]
        assert "restricted" not in written.json()["into"]
    with world.acting_as(world.ctx(world.owner)):
        regs = {r["key"]: r for r in client.get("/v1/vigil/regions").json()["regions"]}
        assert regs["xx-new-1"]["groups"] == ["Open"]
        # The owner may see it: the restricted flag is said, and the group can be picked.
        mine = client.post("/v1/vigil/regions/discover", json={"values": ["xx-new-2"], "preview": True,
                                                               "into": {"group": "Restricted"}})
        assert mine.status_code == 200 and mine.json()["into"]["restricted"] is True


def test_a_task_cannot_name_a_hidden_group_or_region_and_a_save_names_its_version(world, client, seeded):
    src, sset = seeded
    base = {"name": "Weekly", "signal_set_id": sset["id"], "source_id": src["id"]}
    with world.acting_as(world.ctx(world.manager)):
        hidden = client.post("/v1/vigil/tasks", json={"definition": {**base, "region_selector": {"groups": ["Restricted"]}}})
        missing = client.post("/v1/vigil/tasks", json={"definition": {**base, "region_selector": {"groups": ["Nope"]}}})
        assert hidden.status_code == missing.status_code == 404
        assert hidden.json()["detail"] == missing.json()["detail"] == "no such group"
        by_key = client.post("/v1/vigil/tasks", json={"definition": {**base, "region_selector": {"include": ["gov-1"]}}})
        assert by_key.status_code == 404
        made = client.post("/v1/vigil/tasks", json={"definition": {**base, "region_selector": {"groups": ["Open"]}}})
        assert made.status_code == 201, made.text
        task = made.json()["task"]
        edit = {**task["definition"], "region_selector": {"groups": ["Open", "Restricted"]}}
        refused = client.put(f"/v1/vigil/tasks/{task['id']}", json={"definition": edit, "expected_version": 1})
        assert refused.status_code == 404 and refused.json()["detail"] == "no such group"
        unversioned = client.put(f"/v1/vigil/tasks/{task['id']}", json={"definition": task["definition"]})
        assert unversioned.status_code == 428 and "expected_version" in unversioned.json()["detail"]
    with world.acting_as(world.ctx(world.owner)):
        ok = client.put(f"/v1/vigil/tasks/{task['id']}", json={"definition": edit, "expected_version": 1})
        assert ok.status_code == 200, ok.text
