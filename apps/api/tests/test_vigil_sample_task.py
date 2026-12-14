"""The built-in sample task (BOSSAPP-1689): "Sample: weekly health from a dashboard". Read-only
over GET; "Use this sample" makes a real task, adding only what the org lacks, and never a
restricted group; asked again, it returns the same task."""
from __future__ import annotations

from apps.api.tests.test_vigil_tasks_api import _no_model, org, store  # noqa: F401 — shared fixtures


def test_the_sample_is_read_only_and_says_what_it_runs(client, org):
    got = client.get("/v1/vigil/sample-task")
    assert got.status_code == 200, got.text
    s = got.json()["sample"]
    assert s["read_only"] and s["built_in"] and s["name"] == "Sample: weekly health from a dashboard"
    d = s["definition"]
    assert d["region_selector"] == {"groups": ["Highest traffic", "Newest regions", "All other regions"]}
    assert d["settings"] == {"noise": {"profile": "balanced"}}
    assert d["schedule"]["cadence"] == "weekly" and d["outputs"] == {"internal": True, "confluence": None}
    assert s["workflow"]["key"] == "vigil_health_anomaly_report"
    assert [x["id"] for x in s["workflow"]["steps"]][:3] == ["scope", "regions", "collect_region"]
    assert any("eu-central-1" in x and "Sev2" in x for x in s["expected"]["threshold_breaches"])
    assert s["doc"] == "docs/product/VIGIL_SAMPLE_TASK.md"


def test_use_this_sample_makes_one_real_task_and_adds_only_what_is_missing(client, org, store):
    # An org that already has one of the groups and one region: both are kept as they are.
    assert client.post("/v1/vigil/groups", json={"name": "Highest traffic", "tier": 0}).status_code == 201
    assert client.post("/v1/vigil/regions", json={"key": "na-east-1", "tier": 1, "display_name": "Mine",
                                                  "groups": ["Highest traffic"]}).status_code == 201
    made = client.post("/v1/vigil/sample-task/use")
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["created"] is True
    task = body["task"]
    assert task["name"] == "Sample: weekly health from a dashboard"
    assert "Highest traffic" not in body["made"]["groups"]
    assert set(body["made"]["groups"]) == {"Newest regions", "All other regions"}
    assert "na-east-1" not in body["made"]["regions"] and len(body["made"]["regions"]) == 11
    groups = {g["name"]: g for g in client.get("/v1/vigil/groups").json()["groups"]}
    assert not any(g.get("restricted") for g in groups.values())
    mine = next(r for r in client.get("/v1/vigil/regions").json()["regions"] if r["key"] == "na-east-1")
    assert mine["display_name"] == "Mine" and mine["tier"] == 1
    full = client.get(f"/v1/vigil/tasks/{task['id']}").json()["task"]
    d = full["definition"]
    assert d["region_selector"] == {"groups": ["Highest traffic", "Newest regions", "All other regions"]}
    assert d["settings"]["noise"] == {"profile": "balanced"}
    assert full["schedule"] is not None
    again = client.post("/v1/vigil/sample-task/use")
    assert again.status_code == 201 and again.json()["created"] is False
    assert again.json()["task"]["id"] == task["id"]
    # The task's runs link to their workflow runs (BOSSAPP-1689): a dry run names its id.
    run = client.post(f"/v1/vigil/tasks/{task['id']}/dry-run", json={"sample": 1}).json()["run"]
    runs = client.get(f"/v1/vigil/tasks/{task['id']}/runs").json()["runs"]
    assert runs[0]["workflow_run_id"] == run["workflow_run_id"]

