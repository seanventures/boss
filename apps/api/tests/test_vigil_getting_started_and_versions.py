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


def test_operations_setup_exposes_vigil_read_roles_before_first_import(engine, world, client):
    project = _call(world, world.owner, client, "POST", "/v1/vigil/operations-project").json()["project"]
    again = _call(world, world.owner, client, "POST", "/v1/vigil/operations-project").json()["project"]
    assert project["project_id"] == again["project_id"]
    with engine.connect() as connection:
        keys = connection.execute(text("SELECT role_key FROM roles WHERE project_id = :p "
                                       "AND role_key IN ('vigil_validator','vigil_root_cause')"),
                                  {"p": project["project_id"]}).scalars().all()
        assert sorted(keys) == ["vigil_root_cause", "vigil_validator"]


def test_connector_background_reads_are_scoped_and_reused(engine, world, client, monkeypatch):
    from boss_engine.identity import grants
    from boss_engine.services import connection_credentials as creds, mcp_read_access, mcp_registry
    from boss_engine.vigil import tasks

    project = _call(world, world.owner, client, "POST", "/v1/vigil/operations-project").json()["project"]["project_id"]
    with engine.begin() as db:
        server = mcp_registry.register_mcp_server(db, project, "metrics", "https://metrics.example.test/mcp",
                                                  risk_tier=0, actor="fixture")
        sid = server["id"]
        tools = [{"name": "dashboard"}, {"name": "update", "x-boss-access": "write"}]
        db.execute(text("UPDATE mcp_servers SET credential_policy='per_user', provenance=jsonb_build_object('trusted', true), "
                        "tools=CAST(:tools AS jsonb) WHERE id=:s"), {"s": sid, "tools": json.dumps(tools)})
    # Stand in for the external OAuth callback only. Both grants and the role assignments use the DB.
    monkeypatch.setattr(creds, "find", lambda *a, **kw: {"status": "active"} if kw["subject_id"] == world.owner.id else None)
    path = f"/v1/mcp/servers/{sid}/background-reads"
    with world.acting_as(world.ctx(world.owner, mfa=False)):
        assert client.get(path, params={"project_id": project}).status_code == 200
    roles = ["vigil_validator", "vigil_root_cause"]
    defaults_path = f"/v1/mcp/servers/{sid}/project-read-defaults"
    def apply_defaults():
        reply = _call(world, world.owner, client, "POST", defaults_path, json={"project_id": project, "actor": world.owner.id})
        assert reply.status_code == 200, reply.text
        return reply.json()["added"]
    from boss_engine.services import agents
    with engine.begin() as db:
        before = {r["role_key"]: r["tools"] for r in agents.list_role_mcp(db, project)
                  if r["mcp_server_id"] == sid}
    added = apply_defaults()
    assert added > 0
    assert apply_defaults() == 0
    review = _call(world, world.owner, client, "POST", f"/v1/mcp/servers/{sid}/review",
                   json={"project_id": project, "actor": world.owner.id, "apply_read_defaults": True})
    assert review.status_code == 200, review.text
    with engine.begin() as db:
        assigned = [r for r in agents.list_role_mcp(db, project) if r["mcp_server_id"] == sid]
        assert len(assigned) == len(before) + added
        assert all(r["tools"] == before.get(r["role_key"], ["dashboard"]) for r in assigned)
        agents.revoke_mcp(db, project, actor=world.owner.id, role_key=roles[1], mcp_server_id=sid)
    assert apply_defaults() == 0
    defaults = _call(world, world.owner, client, "GET", path, params={"project_id": project}).json()["default_roles"]
    assert roles[0] in defaults and roles[1] not in defaults
    body = {"project_id": project, "roles": roles, "tools": ["dashboard"]}
    def submit(data):
        return _call(world, world.owner, client, "POST", path, json=data)
    assert submit({**body, "tools": ["update"]}).status_code == 422
    # Current Vigil Passports include skill:invoke; no extra ceiling change is needed.
    initial = _call(world, world.owner, client, "GET", path, params={"project_id": project}).json()
    if set(roles).intersection(initial["needs_invocation"]):
        assert submit(body).status_code == 422
        body["enable_invocation"] = True
    made = submit(body)
    assert made.status_code == 200, made.text
    assert submit(body).json()["id"] == made.json()["id"]
    status = _call(world, world.owner, client, "GET", path, params={"project_id": project}).json()
    assert status["connected"] and status["tools"] == ["dashboard"]
    assert len(status["grants"]) == 1 and sorted(status["grants"][0]["roles"]) == sorted(roles)
    with engine.begin() as db:
        g = grants.load(made.json()["id"], db=db)
        assert tasks._standing_grant(db, project, world.ctx(world.owner), sid).id == g.id
        server = mcp_registry.get_mcp_server(db, project, sid)
        from boss_engine.identity.runs import agent_for_role
        who = creds.CredentialPrincipal(world.owner.id, roles[0], agent_for_role(db, project, roles[0]), g.id)
        mcp_read_access.check_call(db, g, who, project, server, "dashboard")
        # LISTING the server's tools (tools/list, no tool named) is allowed under the grant.
        mcp_read_access.check_call(db, g, who, project, server, None)
        for bad in ("update", "unknown"):
            with pytest.raises(creds.NoDelegation):
                mcp_read_access.check_call(db, g, who, project, server, bad)
        # ...but not for another server, nor an agent the grant does not name.
        with pytest.raises(creds.NoDelegation):
            mcp_read_access.check_call(db, g, who, project, {**server, "id": "mcp_other"}, None)
        stranger = creds.CredentialPrincipal(world.owner.id, "dev", "agt_stranger", g.id)
        with pytest.raises(creds.NoDelegation):
            mcp_read_access.check_call(db, g, stranger, project, server, None)
        server["tool_policy"] = {"dashboard": "off"}
        with pytest.raises(creds.NoDelegation):
            mcp_read_access.check_call(db, g, who, project, server, "dashboard")
    # A NEW AUTHORIZATION REPLACES THE EARLIER ONE: one agent now, so a different grant; the
    # superseded grant is revoked, never left live beside it.
    replaced = submit({**body, "roles": roles[:1]})
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["id"] != made.json()["id"]
    with engine.begin() as db:
        assert not grants.is_live(grants.load(made.json()["id"], db=db))
        assert grants.is_live(grants.load(replaced.json()["id"], db=db))
    status = _call(world, world.owner, client, "GET", path, params={"project_id": project}).json()
    assert len(status["grants"]) == 1 and status["grants"][0]["roles"] == roles[:1]
