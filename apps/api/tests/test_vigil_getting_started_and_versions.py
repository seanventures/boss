"""Operation Vigil acceptance round (BOSSAPP-1679): the console's empty state has an API
(GET /v1/vigil/getting-started, POST /v1/vigil/demo-fleet, owner/admin only), and every report
version a run holds can be listed and opened (GET /v1/vigil/reports/{run}/versions, GET
/v1/vigil/reports/{run}/{fmt}?version=N), under the same run-content permission as the report."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.vigil import runs
from boss_engine.vigil.store import LocalStore

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    for role in ("owner", "operator", "viewer"):
        person = w.person(f"vigil-start-{role}")
        w.bind(person, role)
        setattr(w, role, person)
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    from apps.api.app import main as api_main

    for s in {id(get_settings()): get_settings(), id(api_main.settings): api_main.settings
              }.values():
        monkeypatch.setattr(s, "vigil_store", "local")
        monkeypatch.setattr(s, "vigil_root", str(tmp_path / "vigil"))
    return LocalStore(get_settings().vigil_root_path)


def _call(world, who, client, method, url, **kw):
    with world.acting_as(world.ctx(who, mfa=True)):
        return client.request(method, url, **kw)


def test_every_report_version_can_be_listed_and_opened(engine, world, client, store):
    tid = f"vt_{uuid.uuid4().hex[:16]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by) "
                       "VALUES (:o, :i, :p, 'Weekly', 'test')"),
                  {"o": world.org, "i": tid, "p": world.project_a})
        folder = runs.open_run(c, store, org_id=world.org, project_id=world.project_a,
                               task_id=tid, period_start=NOW - timedelta(days=7),
                               period_end=NOW)
        rid = folder.manifest.run_id
        for v in (1, 2, 3):
            folder.put(f"report/v{v}.json", json.dumps({"version": v}).encode())
            folder.put(f"report/v{v}.html", f"<h1>v{v}</h1>".encode())
        folder.put("report/v1.md", b"# v1")
        runs.bump_version(c, rid)
        runs.bump_version(c, rid)
        runs.complete(c, folder, counts={"findings": 1})
    got = _call(world, world.owner, client, "GET", f"/v1/vigil/reports/{rid}/versions")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["current"] == 3
    assert [v["version"] for v in body["versions"]] == [3, 2, 1]
    assert [v["current"] for v in body["versions"]] == [True, False, False]
    assert set(body["versions"][2]["formats"]) == {"json", "html", "markdown"}
    old = body["versions"][2]["formats"]["html"]["url"]
    assert old == f"/v1/vigil/reports/{rid}/html?version=1"
    page = _call(world, world.owner, client, "GET", old)
    assert page.status_code == 200 and page.content == b"<h1>v1</h1>"
    # No version: the current one. A version the run does not hold: 404, said in words.
    assert _call(world, world.owner, client, "GET",
                 f"/v1/vigil/reports/{rid}/html").content == b"<h1>v3</h1>"
    missing = _call(world, world.owner, client, "GET", f"/v1/vigil/reports/{rid}/html?version=9")
    assert missing.status_code == 404 and "1 to 3" in missing.text
    # The same permission as the report: a viewer never reads a report's content, and is
    # answered exactly as the report itself answers it.
    as_report = _call(world, world.viewer, client, "GET", old).status_code
    assert as_report in (403, 404)
    assert _call(world, world.viewer, client, "GET",
                 f"/v1/vigil/reports/{rid}/versions").status_code == as_report


def test_getting_started_says_what_is_set_up_and_only_a_manager_loads_the_demo(
        engine, world, client, monkeypatch):
    from boss_engine.vigil import operations

    seen = _call(world, world.viewer, client, "GET", "/v1/vigil/getting-started")
    assert seen.status_code == 200, seen.text
    first = seen.json()
    assert first["can_manage"] is False
    assert {"regions", "sources", "signal_sets", "tasks", "skills", "reports"} <= set(first["counts"])
    assert first["demo"]["loaded"] is False
    # Never null: no project is {exists: false}; every step has a status and the next thing to do.
    assert first["project"]["exists"] in (True, False) and first["demo"]["load_run"] is not None
    assert [s["key"] for s in first["steps"]] == ["sources", "regions", "signals", "skills",
                                                 "task", "first_run"]
    assert all(s["status"] in ("done", "todo", "optional") for s in first["steps"])
    assert first["next"] and all(isinstance(x, str) and x for x in first["next"])
    assert "null" not in json.dumps(first)
    # A viewer and an operator may not set Vigil up (vigil:manage is owner/admin).
    for who in (world.viewer, world.operator):
        assert _call(world, who, client, "POST", "/v1/vigil/demo-fleet",
                     json={}).status_code == 403
    assert _call(world, world.owner, client, "POST", "/v1/vigil/demo-fleet",
                 json={"weeks": 0}).status_code == 422
    # The owner starts it: the Operations project is made, the load is a workflow run (the
    # worker does it); a second press returns the same run instead of loading twice.
    started = _call(world, world.owner, client, "POST", "/v1/vigil/demo-fleet", json={"weeks": 2})
    assert started.status_code == 200, started.text
    one = started.json()
    assert one["project"]["project_type"] == "operations" and one["duplicate"] is False
    again = _call(world, world.owner, client, "POST", "/v1/vigil/demo-fleet", json={}).json()
    assert again["duplicate"] is True and again["workflow_run_id"] == one["workflow_run_id"]
    with engine.begin() as c:
        run = c.execute(text("SELECT r.input, d.workflow_key FROM workflow_runs r JOIN "
                             "workflow_definitions d ON d.id = r.workflow_definition_id "
                             "WHERE r.id = :r"), {"r": one["workflow_run_id"]}).mappings().first()
        assert run["workflow_key"] == operations.DEMO_KEY and run["input"]["weeks"] == 2
    now = _call(world, world.owner, client, "GET", "/v1/vigil/getting-started").json()
    assert now["can_manage"] is True
    assert now["project"]["project_id"] == one["project"]["project_id"]
    assert now["demo"]["load_run"]["workflow_run_id"] == one["workflow_run_id"]
    with engine.begin() as c:
        c.execute(text("UPDATE workflow_runs SET status = 'cancelled' WHERE id = :r"),
                  {"r": one["workflow_run_id"]})


def test_getting_started_stays_useful_once_tasks_exist_and_ignores_archived_ones(
        engine, world, client):
    from boss_engine.vigil import operations

    with engine.begin() as c:
        ops = operations.ensure(c, get_settings(), world.org, actor="test")["project_id"]
        c.execute(text("INSERT INTO vigil_sources (org_id, id, name, kind, config, created_by) "
                       "VALUES (:o, :i, 'Floor', 'boss_floor', CAST(:c AS jsonb), 'test') "
                       "ON CONFLICT DO NOTHING"),
                  {"o": world.org, "i": f"vs_{uuid.uuid4().hex[:12]}",
                   "c": json.dumps({"project_id": ops})})
    before = _call(world, world.owner, client, "GET", "/v1/vigil/getting-started").json()
    with engine.begin() as c:
        tid = f"vt_{uuid.uuid4().hex[:16]}"
        c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by, "
                       "status) VALUES (:o, :i, :p, 'Old', 'test', 'archived')"),
                  {"o": world.org, "i": tid, "p": ops})
    got = _call(world, world.owner, client, "GET", "/v1/vigil/getting-started").json()
    steps = {s["key"]: s for s in got["steps"]}
    assert got["project"]["exists"] is True
    assert steps["sources"]["status"] == "done" and got["counts"]["sources"] >= 1
    # An archived task changes nothing but its own count.
    assert got["counts"]["tasks"] == before["counts"]["tasks"]
    assert got["counts"]["tasks_archived"] == before["counts"]["tasks_archived"] + 1
    assert got["steps"] == before["steps"] and got["next"] == before["next"]
    assert got["progress"]["of"] == 5 and isinstance(got["complete"], bool)
    with engine.begin() as c:
        # With only archived tasks, the task step is still to do (and says so).
        c.execute(text("UPDATE vigil_tasks SET status = 'archived' WHERE org_id = :o"),
                  {"o": world.org})
    none = _call(world, world.owner, client, "GET", "/v1/vigil/getting-started").json()
    task = next(s for s in none["steps"] if s["key"] == "task")
    assert none["counts"]["tasks"] == 0 and task["status"] == "todo"
    assert task["next"] in none["next"] and none["complete"] is False
