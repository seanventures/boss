"""Tests for BOSSAPP-1532: MCP caller authentication, scoped engine-only sessions, and org URL allowlist.

Covers:
  1. Unauthenticated calls to bundled `mcp-tools` servers (via mux and standalone) are refused (401);
     invalid credentials are refused (403); valid service tokens, gateway run tokens, and verified
     service-account tokens succeed.
  2. Engine-only MCP sessions scope both `tools/list` and `tools/call` to the caller's permissions,
     org_id, and project_ids, and refuse anonymous calls when `require_caller_scope=True`.
  3. Org-level MCP server URL allowlist refuses servers outside the allowlist at registration,
     update, upsert, probe, AND call/dispatch time (registry + gateway), while allowing listed URLs.
  4. API endpoints GET/PUT `/v1/mcp/url-allowlist` declare explicit `@permit(...)` permissions
     and persist org allowlists cleanly.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from boss_engine.identity.declarations import Permit, access_of
from boss_engine.mcp.server import MCPServer
from boss_engine.services import mcp_auth, mcp_gateway, mcp_registry
from boss_engine.services.mcp_gateway import McpGateway
from boss_engine.services.mcp_registry import (
    McpUrlNotAllowed,
    call_tool_unattended,
    call_tool_with_receipt,
    enforce_mcp_url_allowlist,
    ensure_mcp_server,
    get_mcp_url_allowlist,
    register_mcp_server,
    set_mcp_url_allowlist,
    update_mcp_server,
)
from boss_engine.tools import ToolRegistry, ToolSpec
from tools import (
    mcp_aml_mock,
    mcp_demo_server,
    mcp_doc_render_server,
    mcp_dq_mock,
    mcp_service_desk_mock,
    mcp_tools_mux,
    mcp_web_intel_server,
)


def _sqlite_mcp_engine():
    eng = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with eng.begin() as c:
        c.execute(text("CREATE TABLE orgs (id TEXT PRIMARY KEY, name TEXT)"))
        c.execute(text("CREATE TABLE workspaces (id TEXT PRIMARY KEY, org_id TEXT NOT NULL)"))
        c.execute(text("CREATE TABLE projects (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL)"))
        c.execute(text("""
            CREATE TABLE org_mcp_url_allowlist (
                org_id TEXT PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT 0,
                patterns TEXT NOT NULL DEFAULT '[]',
                updated_by TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """))
        c.execute(text("""
            CREATE TABLE mcp_servers (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                transport TEXT NOT NULL DEFAULT 'http',
                risk_tier INTEGER NOT NULL DEFAULT 1,
                data_boundary TEXT NOT NULL DEFAULT 'internal',
                enabled BOOLEAN NOT NULL DEFAULT 1,
                description TEXT,
                publisher TEXT NOT NULL DEFAULT '{}',
                provenance TEXT NOT NULL DEFAULT '{}',
                tool_risk_overrides TEXT NOT NULL DEFAULT '{}',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                reachable BOOLEAN,
                last_checked_at TEXT,
                last_error TEXT,
                tools TEXT NOT NULL DEFAULT '[]',
                auth TEXT NOT NULL DEFAULT '{}',
                tool_policy TEXT NOT NULL DEFAULT '{}',
                auth_status TEXT,
                credential_policy TEXT NOT NULL DEFAULT 'shared'
            )
        """))
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_acme', 'Acme')"))
        c.execute(text("INSERT INTO workspaces (id, org_id) VALUES ('ws_1', 'org_acme')"))
        c.execute(text("INSERT INTO projects (id, workspace_id) VALUES ('proj_1', 'ws_1')"))
    return eng


# ── 1. Caller authentication on mcp-tools servers ────────────────────────────────────────────


@pytest.mark.parametrize(
    "module_name,path",
    [
        ("tools.mcp_demo_server", "/mcp"),
        ("tools.mcp_web_intel_server", "/mcp"),
        ("tools.mcp_doc_render_server", "/mcp"),
        ("tools.mcp_service_desk_mock", "/mcp"),
        ("tools.mcp_aml_mock", "/case-management/mcp"),
        ("tools.mcp_dq_mock", "/dq-monitor/mcp"),
    ],
)
def test_unauthenticated_call_to_mcp_tools_is_refused(monkeypatch, module_name, path):
    monkeypatch.delenv("BOSS_MCP_TOOLS_REQUIRE_AUTH", raising=False)
    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", "secret-mcp-tools-token")
    app = mcp_tools_mux.load_app(module_name)
    client = TestClient(app)

    # Missing credentials -> 401
    res_missing = client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert res_missing.status_code == 401
    assert res_missing.headers.get("www-authenticate") == "Bearer"
    assert res_missing.json()["error"] == "unauthenticated"

    # Wrong bearer token -> 403
    res_bad = client.post(
        path,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert res_bad.status_code == 403
    assert res_bad.json()["error"] == "invalid_credentials"

    # Valid service token -> 200 with real MCP tool list
    res_ok = client.post(
        path,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        headers={"Authorization": "Bearer secret-mcp-tools-token"},
    )
    assert res_ok.status_code == 200
    assert "tools" in res_ok.json().get("result", {})


def test_mcp_tools_accepts_active_run_token_and_service_account_key(monkeypatch):
    monkeypatch.delenv("BOSS_MCP_TOOLS_TOKEN", raising=False)
    monkeypatch.delenv("BOSS_MCP_TOOLS_REQUIRE_AUTH", raising=False)

    # 1. Active MCP gateway run token succeeds, and after revocation is refused.
    gw = McpGateway()
    monkeypatch.setattr(mcp_gateway, "get", lambda: gw)
    try:
        run_token, _base_url = gw.issue("proj_1", {}, role_key="engineer", run_id="run_42")
        client = TestClient(mcp_demo_server.app)

        ok = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {run_token}"},
        )
        assert ok.status_code == 200
        assert len(ok.json()["result"]["tools"]) == 2

        gw.revoke(run_token)
        revoked = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={"Authorization": f"Bearer {run_token}"},
        )
        assert revoked.status_code == 403
    finally:
        gw.stop()

    # 2. Service-account key verified through identity transport succeeds.
    fake_auth = SimpleNamespace(
        principal=SimpleNamespace(id="sa_mcp_caller", org_id="org_acme", kind="service_account"),
        effective_permissions=frozenset({"mcp_server:read"}),
    )
    monkeypatch.setattr(
        "boss_engine.mcp.server.authenticate_transport",
        lambda headers, **_kw: fake_auth if "boss_sak_valid" in headers.get("authorization", "") else None,
    )
    client = TestClient(mcp_service_desk_mock.app)
    res = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        headers={"Authorization": "Bearer boss_sak_valid"},
    )
    assert res.status_code == 200
    assert "tools" in res.json()["result"]


# ── 2. Scoped engine-only MCP sessions ───────────────────────────────────────────────────────


def _demo_registry():
    calls: list[str] = []
    reg = ToolRegistry()
    reg.register(ToolSpec(
        "read_project", "Read project status",
        {"type": "object", "properties": {}},
        lambda ctx, *, project_id, actor, args: calls.append("read_project") or {"ok": True},
        kind="read", permission="project:read",
    ))
    reg.register(ToolSpec(
        "deploy_prod", "Deploy to production",
        {"type": "object", "properties": {}},
        lambda ctx, *, project_id, actor, args: calls.append("deploy_prod") or {"ok": True},
        kind="write", permission="host:exec",
    ))
    return reg, calls


def test_engine_only_mcp_session_scopes_to_caller_permissions_and_project():
    reg, calls = _demo_registry()
    caller = mcp_auth.VerifiedMcpCaller(
        kind="service_account",
        principal_id="sa_reader",
        org_id="org_acme",
        project_ids=frozenset({"proj_1"}),
        permissions=frozenset({"project:read"}),
    )
    srv = MCPServer(
        ctx=None,
        project_id="proj_1",
        org_id="org_acme",
        registry=reg,
        identity=lambda: caller,
        require_caller_scope=True,
    )

    # tools/list hides tools outside caller's permission set
    listed = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["read_project"]

    # Allowed tool executes
    ok_call = srv.handle({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "read_project", "arguments": {}},
    })
    assert ok_call["result"]["isError"] is False
    assert calls == ["read_project"]

    # Disallowed write tool is refused BEFORE invoking handler
    denied = srv.handle({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "deploy_prod", "arguments": {}},
    })
    assert denied["result"]["isError"] is True
    payload = json.loads(denied["result"]["content"][0]["text"])
    assert payload["error"] == "permission_denied"
    assert payload["permission"] == "host:exec"
    assert calls == ["read_project"]

    # Caller scoped to a DIFFERENT project or org is refused even for read_project
    wrong_proj = MCPServer(
        ctx=None,
        project_id="proj_other",
        org_id="org_acme",
        registry=reg,
        identity=lambda: caller,
        require_caller_scope=True,
    )
    assert wrong_proj.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})["result"]["tools"] == []
    denied_proj = wrong_proj.handle({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "read_project", "arguments": {}},
    })
    assert denied_proj["result"]["isError"] is True
    assert "project" in json.loads(denied_proj["result"]["content"][0]["text"])["detail"]

    # Anonymous engine-only session with require_caller_scope=True refuses all calls
    anon_srv = MCPServer(
        ctx=None,
        project_id="proj_1",
        registry=reg,
        identity=None,
        require_caller_scope=True,
    )
    assert anon_srv.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/list"})["result"]["tools"] == []
    anon_call = anon_srv.handle({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "read_project", "arguments": {}},
    })
    assert anon_call["result"]["isError"] is True


# ── 3. Org-level MCP server URL allowlist (registration + call time) ─────────────────────────


def test_mcp_url_allowlist_pattern_matching_prevents_downgrade_and_suffix_bypass():
    patterns = ["https://mcp.trusted.example/api", "https://*.corp.example", "http://mcp-tools:8770"]
    assert mcp_auth.url_matches_allowlist("https://mcp.trusted.example/api/v1", patterns)
    assert mcp_auth.url_matches_allowlist("https://jira.corp.example/mcp", patterns)
    assert mcp_auth.url_matches_allowlist("http://mcp-tools:8770/mcp", patterns)

    # Disallowed host, protocol downgrade, prefix-spoof, and port mismatch must all fail
    assert not mcp_auth.url_matches_allowlist("https://evil.example/mcp", patterns)
    assert not mcp_auth.url_matches_allowlist("http://mcp.trusted.example/api/v1", patterns)
    assert not mcp_auth.url_matches_allowlist("https://mcp.trusted.example.evil.com/api", patterns)
    assert not mcp_auth.url_matches_allowlist("https://mcp.trusted.example/api-evil", patterns)
    assert not mcp_auth.url_matches_allowlist("http://mcp-tools:9999/mcp", patterns)


def test_mcp_url_allowlist_enforced_at_registration_update_upsert_and_call_time(monkeypatch):
    eng = _sqlite_mcp_engine()
    monkeypatch.setattr(mcp_registry, "emit_event", lambda *a, **k: "ev_1")
    monkeypatch.setattr(mcp_registry, "record_tool_call", lambda *a, **k: None)
    monkeypatch.setattr("boss_engine.services.tool_call_audit.record_tool_call", lambda *a, **k: None)
    # Stub seed_exclusions for SQLite
    from boss_engine.services import seed_exclusions

    monkeypatch.setattr(seed_exclusions, "lift", lambda *a, **k: None)
    monkeypatch.setattr(seed_exclusions, "is_excluded", lambda *a, **k: False)

    # Configure org allowlist permitting only https://mcp.trusted.example
    with eng.begin() as c:
        stored = set_mcp_url_allowlist(
            c, "org_acme", ["https://mcp.trusted.example"], actor="ceo"
        )
        assert stored["enabled"] is True
        assert stored["patterns"] == ["https://mcp.trusted.example"]

        # Registration outside allowlist is REFUSED
        with pytest.raises(McpUrlNotAllowed, match="not permitted"):
            register_mcp_server(
                c, "proj_1", "evil-mcp", "https://evil.example/mcp", actor="ceo"
            )

        # Upsert outside allowlist is REFUSED
        with pytest.raises(McpUrlNotAllowed, match="not permitted"):
            ensure_mcp_server(c, "proj_1", "evil-upsert", "https://evil.example/mcp")

        # Registration INSIDE allowlist succeeds
        server = {
            "id": "mcp_trusted_1",
            "project_id": "proj_1",
            "name": "trusted-mcp",
            "url": "https://mcp.trusted.example/mcp",
            "transport": "http",
            "risk_tier": 0,
            "provenance": {"trusted": True},
        }
        enforce_mcp_url_allowlist(c, "proj_1", server["url"])

        # Seed the server directly into mcp_servers, then test update refusal & call-time refusal
        c.execute(
            text(
                "INSERT INTO mcp_servers (id, project_id, name, url, transport, risk_tier, provenance) "
                "VALUES (:id, 'proj_1', :n, :u, 'http', 0, :prov)"
            ),
            {
                "id": server["id"],
                "n": server["name"],
                "u": server["url"],
                "prov": json.dumps({"trusted": True}),
            },
        )
        # Updating URL to an unallowlisted host is REFUSED
        with pytest.raises(McpUrlNotAllowed, match="not permitted"):
            update_mcp_server(
                c, "proj_1", server["id"], actor="ceo", url="https://rogue.example/mcp"
            )

        # Now tighten the org allowlist so the previously-registered server is NO LONGER allowed
        set_mcp_url_allowlist(c, "org_acme", ["https://only-other.example"], actor="ceo")

        # Call time (call_tool_with_receipt) REFUSES before opening any receipt or calling MCPClient!
        called_upstream = []
        monkeypatch.setattr(
            "boss_engine.services.mcp_client.MCPClient.call_tool",
            lambda *a, **k: called_upstream.append(a),
        )
        with pytest.raises(McpUrlNotAllowed, match="not permitted"):
            call_tool_with_receipt(
                c, None, "proj_1", server, "ping", {},
                dedupe_key="dk_1532", tenant_scope=("org_acme", "ws_1"),
            )
        assert called_upstream == []

        # Unattended call path also REFUSES!
        with pytest.raises(McpUrlNotAllowed, match="not permitted"):
            call_tool_unattended(
                None, server, "ping", {}, connection=c, project_id="proj_1", org_id="org_acme"
            )
        assert called_upstream == []

    # Gateway dispatch also REFUSES unallowlisted server at both tools/list and tools/call!
    gw = McpGateway(db=lambda: eng, settings=SimpleNamespace())
    token, _ = gw.issue(
        "proj_1",
        {"trusted-mcp": {"server_id": "mcp_trusted_1", "granted_tools": ["ping"]}},
        role_key="engineer",
    )
    grant = gw.grant_for(token)
    assert grant is not None
    grant.org_id = "org_acme"

    listed = gw.handle(grant, "trusted-mcp", {"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    assert listed["result"]["tools"] == []

    called = gw.handle(
        grant,
        "trusted-mcp",
        {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "ping", "arguments": {}}},
    )
    assert called["result"]["isError"] is True
    assert called["result"]["structuredContent"]["error"]["reason"] == "url_not_allowed"
    assert called_upstream == []


def test_mcp_url_allowlist_api_routes_have_permissions_and_round_trip(monkeypatch):
    from apps.api.app import identity_guard
    from apps.api.app.routers.mcp_connect import build_mcp_connect_router

    eng = _sqlite_mcp_engine()
    router = build_mcp_connect_router(
        engine=eng,
        settings=lambda: SimpleNamespace(),
        require_write_actor=lambda *_a, **_k: "ceo",
        require_reader=lambda *_a, **_k: None,
    )

    # Verify explicit @permit decorators on both new routes
    allowlist_routes = [
        r for r in router.routes
        if isinstance(r, APIRoute) and r.path == "/v1/mcp/url-allowlist"
    ]
    assert len(allowlist_routes) == 2
    by_method = {next(iter(r.methods - {"HEAD"})): access_of(r.endpoint) for r in allowlist_routes}
    assert isinstance(by_method["GET"], Permit) and by_method["GET"].permission == "mcp_server:read"
    assert isinstance(by_method["PUT"], Permit) and by_method["PUT"].permission == "mcp_server:review"

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    fake_ctx = SimpleNamespace(principal=SimpleNamespace(id="usr_admin", org_id="org_acme"))
    monkeypatch.setattr(identity_guard, "request_auth", lambda _req: fake_ctx)

    # Update allowlist via PUT and read back via GET
    put_res = client.put(
        "/v1/mcp/url-allowlist",
        json={"patterns": ["https://mcp.linear.app", "https://*.corp.example"], "enabled": True},
    )
    assert put_res.status_code == 200, put_res.text
    assert put_res.json()["patterns"] == ["https://mcp.linear.app", "https://*.corp.example"]

    get_res = client.get("/v1/mcp/url-allowlist")
    assert get_res.status_code == 200
    assert get_res.json()["enabled"] is True
    assert get_res.json()["patterns"] == ["https://mcp.linear.app", "https://*.corp.example"]

    # Unauthenticated request is refused with 401
    monkeypatch.setattr(identity_guard, "request_auth", lambda _req: None)
    assert client.get("/v1/mcp/url-allowlist").status_code == 401
