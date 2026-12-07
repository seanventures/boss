"""The Library's BOSS packs over HTTP (sample setup wireframes A–F, BOSSAPP-1589/1590), as the
console drives every control, under identity enforcement:

  * GET …/marketplace lists every pack BOSS ships with its state, and the org's BOSS samples
    switch (Setup › Features: PUT /v1/settings/boss_samples) turns `boss_samples` off and on;
  * Add's confirm is POST …/install {dry_run}: what it adds, nothing written;
  * Add is POST …/install; a locked pack's "Load sample & add" sends with_samples; "Use my
    connectors" adds it Waiting; Undo is POST …/uninstall {undo: created}; Remove is …/uninstall;
  * a name clash is 409, then Keep both / Replace mine (on_clash); an unknown sample is 422;
  * without workflow:install (a viewer) Add is 403.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import workflow_marketplace as market
from boss_engine.services import workflows

INSTALL = "/v1/delivery-workflows/marketplace/install"
UNINSTALL = "/v1/delivery-workflows/marketplace/uninstall"


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    return IdentityWorld.create(engine)


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture()
def owner(world):
    person = world.person(f"pk-owner-{uuid4().hex[:4]}")
    world.bind(person, "owner")
    return person


def _project(world, engine) -> str:
    """A fresh project of the world's org (each test its own, so states start clean)."""
    pid = f"pk-{uuid4().hex[:10]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, :w, :p, :p)"),
                  {"p": pid, "w": world.workspace})
    return pid


def _items(client, project) -> tuple[dict, bool]:
    r = client.get("/v1/delivery-workflows/marketplace", params={"project_id": project})
    assert r.status_code == 200, r.text
    body = r.json()
    return {p["id"]: p for p in body["items"]}, body["boss_samples"]


def test_every_pack_is_listed_and_the_dry_run_writes_nothing(world, client, engine, owner):
    project = _project(world, engine)
    with world.acting_as(world.ctx(owner)):
        items, enabled = _items(client, project)
        assert enabled is True
        assert set(market.SHIPPED_PACKS) <= set(items)
        assert items["banking-aml"]["state"] == "needs" and items["sre-helpdesk"]["state"] == "ready"
        r = client.post(INSTALL, json={"project_id": project, "pack_id": "api-gateway-onboarding",
                                       "dry_run": True})
        assert r.status_code == 200, r.text
        seen = r.json()
    assert seen["dry_run"] is True and seen["adds"]["rules"]["count"] == 20
    assert seen["adds"]["workflows"][0]["steps"]
    with engine.begin() as c:
        assert not c.execute(text("SELECT count(*) FROM workflow_definitions WHERE project_id = :p"),
                             {"p": project}).scalar()


def test_add_then_undo_removes_only_what_it_added(world, client, engine, owner):
    project = _project(world, engine)
    with world.acting_as(world.ctx(owner)):
        added = client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk"})
        assert added.status_code == 200, added.text
        body = added.json()
        assert body["state"] == "added" and body["created"]["definitions"]
        assert _items(client, project)[0]["sre-helpdesk"]["state"] == "added"
        assert body["add_id"]
        undone = client.post(UNINSTALL, json={"project_id": project, "pack_id": "sre-helpdesk",
                                              "add_id": body["add_id"]})
        assert undone.status_code == 200, undone.text
        assert _items(client, project)[0]["sre-helpdesk"]["state"] == "ready"
        # Remove from project: the ordinary uninstall.
        assert client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk"}).status_code == 200
        removed = client.post(UNINSTALL, json={"project_id": project, "pack_id": "sre-helpdesk"})
        assert removed.status_code == 200, removed.text
        assert _items(client, project)[0]["sre-helpdesk"]["state"] == "ready"


def test_a_locked_pack_loads_its_sample_and_adds_or_waits_on_connectors(world, client, engine, owner):
    project = _project(world, engine)
    other = _project(world, engine)
    with world.acting_as(world.ctx(owner)):
        bad = client.post(INSTALL, json={"project_id": project, "pack_id": "banking-aml",
                                         "with_samples": ["nope"]})
        assert bad.status_code == 422, bad.text
        r = client.post(INSTALL, json={"project_id": project, "pack_id": "banking-aml",
                                       "with_samples": ["aml"]})
        assert r.status_code == 200, r.text
        assert [s["sample"] for s in r.json()["samples"]] == ["aml"]
        assert _items(client, project)[0]["banking-aml"]["state"] == "added"
        waiting = client.post(INSTALL, json={"project_id": other, "pack_id": "banking-aml"})
        assert waiting.status_code == 200, waiting.text
        assert waiting.json()["state"] == "waiting"
        assert _items(client, other)[0]["banking-aml"]["state"] == "waiting"


def test_a_name_clash_is_refused_then_kept_both(world, client, engine, owner):
    project = _project(world, engine)
    with engine.begin() as c:
        workflows.create_definition(c, project_id=project, workflow_key="incident_response",
                                    name="Our incidents", description="", actor="ceo",
                                    namespace=workflows.PRODUCT_NAMESPACE)
    with world.acting_as(world.ctx(owner)):
        seen = client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk",
                                          "dry_run": True}).json()
        assert [x["key"] for x in seen["clash"]] == ["incident_response"]
        refused = client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk"})
        assert refused.status_code == 409, refused.text
        kept = client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk",
                                          "on_clash": "keep_both"})
        assert kept.status_code == 200, kept.text
        assert [i["key"] for i in kept.json()["installed"]] == ["incident_response_2"]


def test_a_viewer_cannot_add(world, client, engine):
    project = _project(world, engine)
    viewer = world.person(f"pk-viewer-{uuid4().hex[:4]}")
    world.bind(viewer, "viewer", project=project)
    with world.acting_as(world.ctx(viewer)):
        assert client.get("/v1/delivery-workflows/marketplace",
                          params={"project_id": project}).status_code == 200
        r = client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk"})
    assert r.status_code == 403, r.text


def test_the_boss_samples_switch_turns_the_library_packs_off_and_on(world, client, engine, owner):
    project = _project(world, engine)
    with world.acting_as(world.ctx(owner)):
        off = client.put("/v1/settings/boss_samples", json={"project_id": project, "value": "off"})
        assert off.status_code == 200, off.text
        assert _items(client, project)[1] is False
        on = client.put("/v1/settings/boss_samples", json={"project_id": project, "value": "on"})
        assert on.status_code == 200, on.text
        assert _items(client, project)[1] is True


def _operator(world, project):
    person = world.person(f"pk-op-{uuid4().hex[:4]}")
    world.bind(person, "operator", project=project)
    return person


def test_an_operator_cannot_turn_skills_on_by_adding_a_pack(world, client, engine):
    """workflow:install is not skill:manage: an Operator's Add of the everyday pack turns no skill
    on and gives none to an agent; the workflows needing them wait for an Owner."""
    project = _project(world, engine)
    operator = _operator(world, project)
    with engine.begin() as c:
        before = {str(k) for k in c.execute(text(
            "SELECT skill_id FROM project_skills WHERE project_id = :p AND enabled"),
            {"p": project}).scalars()}
        from boss_engine.services import workflow_pack_manifests as manifests

        wanted = {(r, k) for item in manifests.items("everyday_team_workflows")
                  for r, ks in (item.get("grants") or {}).items() for k in ks}
        held_before = manifests.held_grants(c, project)
    with world.acting_as(world.ctx(operator)):
        seen = client.post(INSTALL, json={"project_id": project, "pack_id": "everyday-team-workflows",
                                          "dry_run": True})
        assert seen.status_code == 200, seen.text
        assert any(k["owner"] for k in seen.json()["adds"]["skills"])
        r = client.post(INSTALL, json={"project_id": project, "pack_id": "everyday-team-workflows"})
        assert r.status_code == 200, r.text
        assert r.json()["owner_needs"] and r.json()["state"] == "waiting"
    with engine.begin() as c:
        after = {str(k) for k in c.execute(text(
            "SELECT skill_id FROM project_skills WHERE project_id = :p AND enabled"),
            {"p": project}).scalars()}
        assert after == before
        # None of the pack's own grants was given (an agent's shipped spec may still hold some).
        given = (manifests.held_grants(c, project) - held_before) & wanted
        assert not {g for g in given if g[1] not in before}, given


def test_replace_mine_needs_workflow_delete_and_a_sample_needs_knowledge_manage(world, client, engine):
    project = _project(world, engine)
    operator = _operator(world, project)
    with engine.begin() as c:
        workflows.create_definition(c, project_id=project, workflow_key="incident_response",
                                    name="Our incidents", description="", actor="ceo",
                                    namespace=workflows.PRODUCT_NAMESPACE)
    with world.acting_as(world.ctx(operator)):
        r = client.post(INSTALL, json={"project_id": project, "pack_id": "sre-helpdesk",
                                       "on_clash": "replace"})
        assert r.status_code == 403, r.text
        assert "workflow:delete" in r.text
        s = client.post(INSTALL, json={"project_id": project, "pack_id": "banking-aml",
                                       "with_samples": ["aml"]})
        assert s.status_code == 403, s.text
    with engine.begin() as c:
        assert c.execute(text("SELECT status FROM workflow_definitions WHERE project_id = :p "
                              "AND workflow_key = 'incident_response'"), {"p": project}).scalar() == "active"


def test_undo_takes_only_an_add_id_the_server_recorded(world, client, engine, owner):
    project = _project(world, engine)
    with world.acting_as(world.ctx(owner)):
        r = client.post(UNINSTALL, json={"project_id": project, "pack_id": "sre-helpdesk",
                                         "add_id": "padd_made_up"})
    assert r.status_code == 404, r.text


def test_an_add_of_one_project_cannot_be_undone_through_another(world, client, engine, owner):
    """add_id names a project's own Add (object kind workflow_pack_add): sent with another
    project's id it is refused, and the Add stays."""
    project_a = _project(world, engine)
    project_b = _project(world, engine)
    with world.acting_as(world.ctx(owner)):
        added = client.post(INSTALL, json={"project_id": project_a, "pack_id": "sre-helpdesk"})
        assert added.status_code == 200, added.text
        add_id = added.json()["add_id"]
        across = client.post(UNINSTALL, json={"project_id": project_b, "pack_id": "sre-helpdesk",
                                              "add_id": add_id})
        assert across.status_code in (403, 404), across.text
        assert _items(client, project_a)[0]["sre-helpdesk"]["state"] == "added"
        own = client.post(UNINSTALL, json={"project_id": project_a, "pack_id": "sre-helpdesk",
                                           "add_id": add_id})
        assert own.status_code == 200, own.text
