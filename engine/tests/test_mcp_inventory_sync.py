import os
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from boss_engine.services import mcp_inventory_sync as sync
from boss_engine.services import connection_credentials, mcp_registry


@pytest.fixture(scope="module", autouse=True)
def _workspace():
    """The tests' projects live in 'workspace_test'; a fresh test database has none."""
    url = os.environ.get("BOSS_TEST_DATABASE_URL")
    if not url:
        yield
        return
    from boss_engine.db import ensure_schema

    engine = create_engine(url)
    ensure_schema(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_test', 'test') ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('workspace_test', 'org_test', 'test') "
                       "ON CONFLICT DO NOTHING"))
    engine.dispose()
    yield


def test_snapshot_is_project_bound_and_rejects_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "SNAPSHOTS", tmp_path)
    path = tmp_path / "project--codex.json"
    path.write_text('{"project_id":"other","source":"codex","entries":[]}')
    with pytest.raises(ValueError):
        sync.published("project")
    assert sync.published("absent") == []
    for fields in ({"env": {"TOKEN": "private"}}, {"url": "https://example.test/mcp?secret=hidden"},
                   {"url": "https://name:password@example.test/mcp"}):
        with pytest.raises(ValidationError):
            sync.Entry.model_validate({"name": "test", "kind": "https", "auth": "oauth", **fields})


def test_template_requires_personal_credential_isolation():
    entry = sync.Entry(name="tracker", kind="stdio")
    recipe = {"url": "stdio://p/tracker", "reuse_key": "credential", "env_from_auth": "API_TOKEN"}
    assert sync._resolve(entry, [], {"tracker": recipe}, None)[2] == (recipe["url"], "bearer")
    assert sync._resolve(entry, [], {"tracker": {**recipe, "reuse_key": "shared"}}, None)[0] == "needs_runtime"


def test_repeat_sync_does_not_duplicate_grant_or_replace_existing_servers():
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    project = "sync-" + uuid.uuid4().hex
    with engine.connect() as conn:
        conn.begin()
        conn.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p": project})
        entries = [{"name":"wiki","kind":"https","url":"https://example.test/mcp","auth":"oauth"},
                   {"name":"tracker","kind":"stdio"}, {"name":"off","kind":"disabled"}]
        def apply(items):
            batch = sync.Inventory(project_id=project, source="codex", entries=items)
            return {r["name"]: r for r in sync.sync(conn, None, project, "operator", [batch])}
        first = apply(entries)
        assert [first[n]["state"] for n in ("wiki","tracker","off")] == ["created","needs_runtime","disabled"]
        second = apply(entries)
        assert second["wiki"]["server_id"] == first["wiki"]["server_id"]
        server, = mcp_registry.list_mcp_servers(conn, project)
        assert server["credential_policy"] == "per_user"
        assert not server["provenance"].get("trusted")
        assert apply([{**entries[0],"url":"https://another.test/mcp"}])["wiki"]["state"] == "conflict"
        assert apply([{**entries[1],"bind":"wiki"}])["tracker"]["server_id"] == server["id"]
        assert apply([entries[1]])["tracker"]["server_id"] == server["id"]
        assert apply([]) == {}
        assert len(mcp_registry.list_mcp_servers(conn, project)) == 1
        conn.rollback()
    engine.dispose()


def test_workstation_button_through_http(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from apps.api.app.routers.mcp_connect import build_mcp_connect_router

    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    project = "http-" + uuid.uuid4().hex
    with engine.begin() as c:
        c.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"),
                  {"p": project})
    monkeypatch.setattr(sync, "SNAPSHOTS", tmp_path)
    checked = []
    def writer(conn, pid, actor, permission):
        checked.append((pid, permission))
        return "test-person"
    app = FastAPI()
    app.include_router(build_mcp_connect_router(engine=engine, settings=lambda: None,
                       require_write_actor=writer, require_reader=lambda conn, pid: None))
    try:
        client = TestClient(app)
        assert client.post("/v1/mcp/sync/workstation", json={"project_id":project}).status_code == 409
        batch = sync.Inventory(project_id=project, source="claude", entries=[
            sync.Entry(name="docs",kind="https",url="https://knowledge.example/mcp",auth="oauth"),
            sync.Entry(name="local",kind="stdio")])
        (tmp_path / f"{project}--claude.json").write_text(batch.model_dump_json())
        result = client.post("/v1/mcp/sync/workstation", json={"project_id":project})
        assert result.status_code == 200, result.text
        assert [r["state"] for r in result.json()["items"]] == ["created","needs_runtime"]
        assert checked == [(project, "pack_manage")]*2
        assert client.get("/v1/mcp/sync", params={"project_id":project}).json() == result.json()
    finally:
        engine.dispose()


def test_workstation_endpoint_import_and_drawer_binding_survive_resync():
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    project = "mapped-" + uuid.uuid4().hex
    with engine.begin() as c:
        c.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p":project})
        mapped = sync.Entry(name="tickets", kind="stdio", launcher="uvx", url="https://tools.example/mcp",
                            auth="oauth", runtime_tools=["search"])
        batch = sync.Inventory(project_id=project, source="codex", entries=[mapped, sync.Entry(name="alias",kind="stdio")])
        alias, actual = sync.sync(c, None, project, "operator", [batch])
        assert actual["properties"]["runtime_tools"] == ["search"]
        server, = mcp_registry.list_mcp_servers(c, project)
        assert server["transport"] == "http" and server["credential_policy"] == "per_user"
        assert sync.configure(c, None, project, "operator", "codex", "alias", "tickets", None) == actual["server_id"]
        assert sync.sync(c, None, project, "operator", [batch])[0]["server_id"] == actual["server_id"]
    engine.dispose()


def test_binding_does_not_hide_changed_runtime_endpoint():
    entry = sync.Entry(name="a", kind="stdio", url="https://changed.example/mcp", auth="oauth")
    prior = {"name":"registered","url":"https://original.example/mcp","credential_policy":"per_user"}
    assert sync._resolve(entry, [prior], {}, {"binding":"registered"})[0] == "binding_required"


def test_personal_discovery_checks_only_the_signed_in_connector(monkeypatch):
    from types import SimpleNamespace
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    project = "probe-" + uuid.uuid4().hex
    batch = sync.Inventory(project_id=project, source="codex", entries=[
        sync.Entry(name=name,kind="https",url=f"https://{name}.example/mcp",auth="oauth")
        for name in ("wiki","tickets")])
    with engine.begin() as c:
        c.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p":project})
        tickets, _ = sync.sync(c, None, project, "operator", [batch])
    probes = []
    monkeypatch.setattr(mcp_registry, "auth_headers", lambda *args: {"Authorization":"fixture"})
    def probe(settings, url, **kwargs):
        probes.append((url,kwargs))
        return {"reachable":True,"tools":[],"error":None}
    monkeypatch.setattr(mcp_registry, "probe", probe)
    result = mcp_registry.servers_with_tools(engine.begin, SimpleNamespace(mcp_personal_read_timeout_seconds=180),
                                             project, server_id=tickets["server_id"], max_age_seconds=0)
    assert [r["id"] for r in result] == [tickets["server_id"]]
    assert probes == [("https://tickets.example/mcp", {"headers":{"Authorization":"fixture"},"timeout":180})]
    engine.dispose()


def test_workstation_activation_progresses_from_snapshot_to_a_scoped_agent_grant(tmp_path, monkeypatch):
    from boss_engine.services import agents
    from boss_engine.tools.mcp_read_tools import _available

    project = "activation-" + uuid.uuid4().hex
    role = "engineering_captain"
    entry = sync.Entry(name="tickets", kind="stdio", auth="oauth", url="https://tickets.example/mcp",
                       runtime_tools=["search"])
    published = sync.Inventory(project_id=project, source="codex", entries=[entry])
    monkeypatch.setattr(sync, "SNAPSHOTS", tmp_path)
    (tmp_path / f"{project}--codex.json").write_text(published.model_dump_json())
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p": project})
            c.execute(text("INSERT INTO roles (id,project_id,role_key,display_name) VALUES (:p,:p,:r,'Helm')"),
                      {"p":project,"r":role})
            # Yesterday's inventory only knew the process name.
            sync.sync(c, None, project, "admin", [sync.Inventory(project_id=project, source="codex",
                      entries=[sync.Entry(name="tickets", kind="stdio")])])
            row, = sync.workstation_view(c, project)
            assert (row["state"], row["properties"]["url"]) == ("available", entry.url)
            assert not mcp_registry.list_mcp_servers(c, project)
            def enable(tools):
                return sync.enable_workstation_reads(c, None, project, "admin", "codex", "tickets", entry.url, tools, role)
            with pytest.raises(ValueError, match="changed"):
                enable(["delete"])
            sid = enable(["search"])
            assert enable(["search"]) == sid
            server, = mcp_registry.list_mcp_servers(c, project)
            assert server["credential_policy"] == "per_user" and server["trusted"]
            assert server["tool_risk_overrides"] == {"search": 0}
            assert agents.list_role_mcp(c, project, role)[0]["tools"] == ["search"]
            for other in ("tester", "architect", "human"):
                c.execute(text("INSERT INTO roles (id,project_id,role_key,display_name) VALUES (:id,:p,:r,:r)"),
                          {"id": project + other, "p": project, "r": other})
            def defaults():
                return sync.enable_workstation_reads(c, None, project, "admin", "codex", "tickets",
                                                     entry.url, ["search"], all_agents=True)
            assert defaults() == sid
            assert {g["role_key"]: g["tools"] for g in agents.list_role_mcp(c, project)} == {
                role: ["search"], "tester": ["search"], "architect": ["search"]}
            agents.revoke_mcp(c, project, actor="admin", role_key="tester", mcp_server_id=sid)
            agents.grant_mcp(c, project, actor="admin", role_key="architect", mcp_server_id=sid, tools=["other_read"])
            sync.sync(c, None, project, "admin", [published])
            assert defaults() == sid
            assert {g["role_key"]: g["tools"] for g in agents.list_role_mcp(c, project)} == {
                role: ["search"], "architect": ["other_read"]}
            agents.grant_mcp(c, project, actor="admin", role_key="tester", mcp_server_id=sid, tools=["search"])
            assert defaults() == sid
            assert agents.list_role_mcp(c, project, "tester")[0]["tools"] == ["search"]
            # The real discovery gate consumes the cached result of personal tools/list.
            c.execute(text("""UPDATE mcp_servers SET tools='[{"name":"search"},{"name":"delete"}]'::jsonb
                              WHERE id=:id"""), {"id":sid})
            available, _ = _available(c, project, role)
            assert [t["name"] for _, t in available] == ["search"]
            mcp_registry.set_tool_policy(c, project, sid, "search", "off", actor="admin")
            with pytest.raises(ValueError, match="existing policy"):
                enable(["search"])
    finally:
        engine.dispose()


def test_setup_requires_agent_assignment_permission_before_writing(monkeypatch):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from apps.api.app.routers import identity_access, mcp_connect

    def deny(request, permission, project, *, label):
        assert permission == "agent_ability:assign" and project == "test"
        raise HTTPException(403, "Agent assignment permission required")

    monkeypatch.setattr(identity_access, "require_permission", deny)
    def unexpected(*args):
        pytest.fail("An unauthorized request reached the mutation")
    app = FastAPI()
    app.include_router(mcp_connect.build_mcp_connect_router(engine=None, settings=unexpected,
                                                            require_reader=unexpected, require_write_actor=unexpected))
    result = TestClient(app).post("/v1/mcp/sync/enable-reads", json={"project_id":"test", "source":"codex",
        "name":"tracker", "url":"https://tracker.example/mcp", "tools":["search"], "role":"engineering_captain"})
    assert result.status_code == 403


def test_console_sync_applies_crew_defaults_and_keeps_disabled_agents_off(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from apps.api.app.routers import identity_access, mcp_connect
    from boss_engine.services import agents

    project = "console-" + uuid.uuid4().hex
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    entry = sync.Entry(name="tracker", kind="stdio", auth="oauth", url="https://tracker.example/mcp",
                       runtime_tools=["search"])
    batch = sync.Inventory(project_id=project, source="codex", entries=[entry])
    monkeypatch.setattr(sync, "SNAPSHOTS", tmp_path)
    (tmp_path / f"{project}--codex.json").write_text(batch.model_dump_json())
    permissions = []
    monkeypatch.setattr(identity_access, "require_permission", lambda req, perm, pid, **kw: permissions.append(perm))
    app = FastAPI()
    app.include_router(mcp_connect.build_mcp_connect_router(engine=engine, settings=lambda: None,
        require_write_actor=lambda *args: "operator", require_reader=lambda *args: None))
    client = TestClient(app)
    profile = {"source": "codex", "name": entry.name, "url": entry.url, "tools": entry.runtime_tools}
    # Review of #409: a sync grants nobody unless it says one agent or, explicitly, every agent.
    unnamed = {"project_id": project, "agent_reads": [profile]}
    profile = dict(profile, all_agents=True)
    request = {"project_id": project, "agent_reads": [profile, dict(profile, name="stale")]}
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p": project})
            for role in ("dev", "qa"):
                c.execute(text("INSERT INTO roles (id,project_id,role_key,display_name) VALUES (:id,:p,:r,:r)"),
                          {"id": project + role, "p": project, "r": role})
        refused, = client.post("/v1/mcp/sync/workstation", json=unnamed).json()["agent_access"]
        assert "Choose one agent" in refused["error"]
        with engine.begin() as c:
            assert agents.list_role_mcp(c, project) == []
        result = client.post("/v1/mcp/sync/workstation", json=request)
        assert result.status_code == 200, result.text
        applied, stale = result.json()["agent_access"]
        sid = applied["server_id"]
        assert "profile changed" in stale["error"]
        with engine.begin() as c:
            assert {g["role_key"] for g in agents.list_role_mcp(c, project)} == {"dev", "qa"}
            agents.revoke_mcp(c, project, actor="operator", role_key="qa", mcp_server_id=sid)
        assert client.post("/v1/mcp/sync/workstation", json=request).status_code == 200
        assert permissions == ["agent_ability:assign"] * 3
        with engine.begin() as c:
            grant, = agents.list_role_mcp(c, project)
            assert (grant["role_key"], grant["tools"]) == ("dev", ["search"])
            c.execute(text("INSERT INTO roles (id,project_id,role_key,display_name) VALUES (:id,:p,'new_role','New')"),
                      {"id": project + "new_role", "p": project})
            c.execute(text("""UPDATE mcp_servers SET tools='[{"name":"search"},{"name":"mutate","x-boss-access":"write"}]'
                              WHERE id=:s"""), {"s": sid})
        response = client.post("/v1/mcp/sync/workstation", json={"project_id": project, "apply_read_defaults": True})
        assert response.status_code == 200, response.text
        with engine.begin() as c:
            assert {g["role_key"]: g["tools"] for g in agents.list_role_mcp(c, project)} == {
                "dev": ["search"], "new_role": ["search"]}
    finally:
        engine.dispose()


def test_a_workstation_endpoint_belongs_to_the_person_who_synced_it():
    # Review of #409: the companion behind a workstation endpoint serves one person's upstream
    # session, so its server records that person and only they may sign in (mcp_oauth).
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    project = "owner-" + uuid.uuid4().hex
    with engine.connect() as conn:
        conn.begin()
        conn.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p": project})
        batch = sync.Inventory(project_id=project, source="codex", entries=[
            sync.Entry(name="desk", kind="stdio", auth="oauth", url="https://localhost:8791/mcp", runtime_tools=["search"]),
            sync.Entry(name="docs", kind="https", auth="oauth", url="https://docs.example/mcp")])
        rows = {r["name"]: r for r in sync.sync(conn, None, project, "operator", [batch], owner="usr_owner_409")}
        servers = {s["id"]: s for s in mcp_registry.list_mcp_servers(conn, project)}
        assert servers[rows["desk"]["server_id"]]["provenance"]["owner_principal"] == "usr_owner_409"
        assert "owner_principal" not in servers[rows["docs"]["server_id"]]["provenance"]
        conn.rollback()
    engine.dispose()


def test_the_owner_is_the_published_workstation_person_and_old_endpoints_learn_it():
    # Review of #420: the owner is whoever the workstation published (its companion's boss_user),
    # never whoever pressed Sync; an endpoint registered before owners existed learns it on sync,
    # and an existing owner is never replaced.
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    project = "owner2-" + uuid.uuid4().hex
    with engine.connect() as conn:
        conn.begin()
        conn.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"), {"p": project})
        old = mcp_registry.register_mcp_server(conn, project, "desk", "https://localhost:8791/mcp", actor="admin",
                                               auth={"type": "oauth"}, provenance={"source": "client_sync"})
        connection_credentials.set_policy(conn, project, old["id"], "per_user", actor="admin")
        entries = [sync.Entry(name="desk", kind="stdio", auth="oauth", url="https://localhost:8791/mcp", runtime_tools=["s"]),
                   sync.Entry(name="wiki", kind="stdio", auth="oauth", url="https://localhost:8792/mcp", runtime_tools=["s"])]
        batch = sync.Inventory(project_id=project, source="codex", entries=entries, owner="usr_publisher_420")
        rows = {r["name"]: r for r in sync.sync(conn, None, project, "usr_admin_presses_sync", [batch])}
        owners = {s["name"]: s["provenance"].get("owner_principal") for s in mcp_registry.list_mcp_servers(conn, project)}
        assert rows["desk"]["server_id"] == old["id"]
        assert owners == {"desk": "usr_publisher_420", "wiki": "usr_publisher_420"}
        other = sync.Inventory(project_id=project, source="codex", entries=entries, owner="usr_someone_else")
        sync.sync(conn, None, project, "admin", [other])
        assert {s["provenance"].get("owner_principal") for s in mcp_registry.list_mcp_servers(conn, project)} == {"usr_publisher_420"}
        conn.rollback()
    engine.dispose()


def test_a_review_with_writes_adds_the_writes_and_keeps_a_removed_read_removed(tmp_path, monkeypatch):
    """ent review should-fix 2: an admin narrowed a role's reads; a later review that includes
    writes adds exactly the reviewed writes (current | writes) and never re-adds the read the
    admin removed (it used to grant current | every published tool)."""
    from boss_engine.services import agents

    project = "narrowed-" + uuid.uuid4().hex
    entry = sync.Entry(name="tickets", kind="stdio", auth="oauth", url="https://tickets.example/mcp",
                       runtime_tools=["search", "read_issue"], runtime_writes=["update_issue"])
    monkeypatch.setattr(sync, "SNAPSHOTS", tmp_path)
    (tmp_path / f"{project}--codex.json").write_text(
        sync.Inventory(project_id=project, source="codex", entries=[entry]).model_dump_json())
    engine = create_engine(os.environ["BOSS_TEST_DATABASE_URL"])
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO projects (id,workspace_id,name,slug) VALUES (:p,'workspace_test',:p,:p)"),
                      {"p": project})
            c.execute(text("INSERT INTO roles (id,project_id,role_key,display_name) VALUES (:id,:p,'dev','dev')"),
                      {"id": project + "dev", "p": project})

            def review(writes=()):
                return sync.enable_workstation_reads(c, None, project, "admin", "codex", "tickets", entry.url,
                                                     ["search", "read_issue"], all_agents=True, writes=writes)

            sid = review()
            assert agents.list_role_mcp(c, project, "dev")[0]["tools"] == ["read_issue", "search"]
            # The admin narrows the role: no more read_issue.
            agents.grant_mcp(c, project, actor="admin", role_key="dev", mcp_server_id=sid, tools=["search"])
            # A later review that includes the published writes.
            assert review(writes=["update_issue"]) == sid
            assert agents.list_role_mcp(c, project, "dev")[0]["tools"] == ["search", "update_issue"]
    finally:
        engine.dispose()
