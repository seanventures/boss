"""v1.5.3: metric sources edit in place and archive; tasks archive and restore (BOSSAPP-1688);
region discovery puts new regions where the person says, never a sample group's catch-all."""
from __future__ import annotations

from apps.api.tests.test_vigil_tasks_api import _no_model, _setup, org, store  # noqa: F401


def _task(client, src, sset, name="Weekly health"):
    made = client.post("/v1/vigil/tasks", json={"definition": {
        "name": name, "signal_set_id": sset["id"], "source_id": src["id"],
        "region_selector": {"groups": ["Highest traffic"]},
        "schedule": {"cadence": "weekly", "weekday": 0, "hour": 6, "minute": 0}}})
    assert made.status_code == 201, made.text
    return made.json()["task"]


def test_a_source_is_edited_in_place_and_its_kind_never_changes(client, org, store):
    ops, src, _sset = _setup(client)
    sid = src["id"]
    got = client.patch(f"/v1/vigil/sources/{sid}", json={"name": "Floor (renamed)",
                                                         "config": {"project_id": ops, "scrape_interval_s": 60}})
    assert got.status_code == 200, got.text
    s = got.json()["source"]
    assert s["name"] == "Floor (renamed)" and s["config"]["scrape_interval_s"] == 60 and s["id"] == sid
    assert client.patch(f"/v1/vigil/sources/{sid}", json={"kind": "prometheus"}).status_code == 422
    # The same checks as create: an unknown config field, a project of another org.
    assert client.patch(f"/v1/vigil/sources/{sid}", json={"config": {"base_url": "x"}}).status_code == 422
    assert client.patch(f"/v1/vigil/sources/{sid}",
                        json={"config": {"project_id": "no-such-project"}}).status_code == 404
    # Only what is sent changes.
    kept = client.patch(f"/v1/vigil/sources/{sid}", json={"name": "Floor"}).json()["source"]
    assert kept["config"]["scrape_interval_s"] == 60
    assert client.patch("/v1/vigil/sources/vs_nosuchsource0", json={"name": "x"}).status_code == 404


def test_an_archived_source_stays_with_its_tasks_and_no_new_task_picks_it(client, org, store):
    _ops, src, sset = _setup(client)
    task = _task(client, src, sset)
    archived = client.post(f"/v1/vigil/sources/{src['id']}/archive")
    assert archived.status_code == 200, archived.text
    s = archived.json()["source"]
    assert s["archived"] and [u["id"] for u in s["used_by"]] == [task["id"]]
    listed = {x["id"]: x for x in client.get("/v1/vigil/sources").json()["sources"]}
    assert listed[src["id"]]["archived"] is True
    # The task that reads it says so, and can still be changed while keeping it.
    t = client.get(f"/v1/vigil/tasks/{task['id']}").json()["task"]
    assert t["source"] == {"id": src["id"], "name": "Floor", "archived": True}
    d = {**t["definition"], "name": "Weekly health v2"}
    assert client.put(f"/v1/vigil/tasks/{task['id']}", json={"definition": d,
                                                            "expected_version": t["version"]}).status_code == 200
    # A new task cannot pick it.
    refused = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "New", "signal_set_id": sset["id"], "source_id": src["id"], "region_selector": {"all": True}}})
    assert refused.status_code == 409 and "archived" in refused.text
    # Delete is refused while a live task reads it, naming it; after the task is archived it goes.
    gone = client.delete(f"/v1/vigil/sources/{src['id']}")
    assert gone.status_code == 409 and "Weekly health v2" in gone.text
    restored = client.post(f"/v1/vigil/sources/{src['id']}/restore").json()["source"]
    assert restored["archived"] is False
    assert client.post(f"/v1/vigil/tasks/{task['id']}/archive").status_code == 200
    assert client.delete(f"/v1/vigil/sources/{src['id']}").status_code == 200


def test_a_task_is_archived_out_of_the_list_and_getting_started_and_restored_paused(client, org, store):
    _ops, src, sset = _setup(client)
    task = _task(client, src, sset)
    before = client.get("/v1/vigil/getting-started").json()["counts"]["tasks"]
    got = client.post(f"/v1/vigil/tasks/{task['id']}/archive")
    assert got.status_code == 200, got.text
    t = got.json()["task"]
    assert t["status"] == "archived" and t["schedule"]["enabled"] is False
    assert task["id"] not in [x["id"] for x in client.get("/v1/vigil/tasks").json()["tasks"]]
    assert task["id"] in [x["id"] for x in client.get("/v1/vigil/tasks?include_archived=true").json()["tasks"]]
    assert client.get("/v1/vigil/getting-started").json()["counts"]["tasks"] == before - 1
    # An archived task neither runs nor changes.
    assert client.post(f"/v1/vigil/tasks/{task['id']}/run", json={}).status_code == 409
    assert client.put(f"/v1/vigil/tasks/{task['id']}", json={"definition": t["definition"],
                                                            "expected_version": t["version"]}).status_code == 409
    back = client.post(f"/v1/vigil/tasks/{task['id']}/restore").json()["task"]
    assert back["status"] == "paused" and back["schedule"]["enabled"] is False
    assert client.get("/v1/vigil/getting-started").json()["counts"]["tasks"] == before


def test_discovery_never_drops_new_regions_into_a_catch_all(client, org, store):
    assert client.post("/v1/vigil/groups", json={"name": "All other regions", "tier": 2,
                                                 "rule": {"kind": "others"}}).status_code == 201
    assert client.post("/v1/vigil/regions", json={"key": "na-east-1", "tier": 0}).status_code == 201
    # Preview: what would happen, nothing written.
    plan = client.post("/v1/vigil/regions/discover", json={"values": ["na-east-1", "xx-new-1", "bad key!"],
                                                           "preview": True}).json()
    assert plan["preview"] and plan["added"] == ["xx-new-1"] and plan["seen"] == 1 and plan["invalid"] == 1
    assert plan["into"]["group"].startswith("Discovered ") and plan["into"]["create"] is True
    keys = {r["key"] for r in client.get("/v1/vigil/regions").json()["regions"]}
    assert "xx-new-1" not in keys
    # Default: a new group for the day, held there by hand; the catch-all never takes it.
    done = client.post("/v1/vigil/regions/discover", json={"values": ["na-east-1", "xx-new-1"]}).json()
    day = done["into"]["group"]
    regs = {r["key"]: r for r in client.get("/v1/vigil/regions").json()["regions"]}
    assert regs["xx-new-1"]["groups"] == [day]
    assert day in {g["name"] for g in client.get("/v1/vigil/groups").json()["groups"]}
    # The holding group, and a group the person picks (even the catch-all, on purpose).
    held = client.post("/v1/vigil/regions/discover", json={"values": ["xx-new-2"], "into": {"holding": True}}).json()
    assert held["into"]["group"] == "Newly discovered"
    picked = client.post("/v1/vigil/regions/discover", json={"values": ["xx-new-3"],
                                                             "into": {"group": "All other regions"}}).json()
    assert picked["into"] == {"group": "All other regions", "create": False, "rule": "others", "restricted": False}
    regs = {r["key"]: r for r in client.get("/v1/vigil/regions").json()["regions"]}
    assert regs["xx-new-2"]["groups"] == ["Newly discovered"]
    assert regs["xx-new-3"]["groups"] == ["All other regions"]
    assert client.post("/v1/vigil/regions/discover", json={"values": ["xx-new-4"],
                                                           "into": {"group": "Nope"}}).status_code == 404
