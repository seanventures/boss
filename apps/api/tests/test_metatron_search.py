"""MT-9 (BOSSAPP-1378): POST /v1/metatron/search, Metatron's `web_search` fallback.

The route runs the project's configured search provider through the registered web-intel MCP
server. These tests pin: permission (viewers refused), a clear 409 when search is not set up,
the SSRF guard before any call, provider errors as 502, domain filtering and the limit, the
provider + key reaching web-intel as headers, and an audit row for every outcome.
"""
from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import kit_connections, mcp_registry

PUBLIC_SERVER = {"id": "mcp_websearch_test", "name": "web-intel", "enabled": True,
                 # A public literal address: the SSRF guard passes it without DNS.
                 "url": "http://93.184.216.34/mcp", "transport": "http"}


def _audit_rows(engine, project_id: str) -> list[dict[str, Any]]:
    with engine.connect() as c:
        rows = c.execute(
            text("SELECT decision, status, domain, bytes, argv_redacted FROM metatron_audit_events "
                 "WHERE project_id = :p AND tool = 'web_search' ORDER BY ts"),
            {"p": project_id},
        ).mappings().all()
    return [dict(r) for r in rows]


def _setup(monkeypatch, server: dict[str, Any] | None, reply: Any = None) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_registry, "find_mcp_server", lambda c, p, ref: server)
    monkeypatch.setattr(kit_connections, "search_settings",
                        lambda c, s, p, shared_only=False: {"provider": "tavily", "key": "tv-key"})

    def fake_call(settings, srv, tool, inputs, **kw):
        calls.append({"server": srv, "tool": tool, "inputs": inputs, **kw})
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(mcp_registry, "call_tool_unattended", fake_call)
    return calls


def test_search_runs_the_configured_provider_filters_domains_and_audits(
    client: TestClient, engine, monkeypatch
):
    monkeypatch.setenv("BOSS_AUTHZ_MODE", "enforce")
    world = IdentityWorld.create(engine)
    operator = world.person("search-op")
    world.bind(operator, "operator", project=world.project_a)
    calls = _setup(monkeypatch, PUBLIC_SERVER, {
        "provider": "tavily",
        "results": [
            {"title": "Docs", "url": "https://docs.example.com/a", "snippet": "one"},
            {"title": "Other", "url": "https://evil.test/b", "snippet": "two"},
            {"title": "Root", "url": "https://example.com/c", "text": "three"},
            {"title": "Spoof", "url": "https://notexample.com/d", "snippet": "four"},
        ],
    })

    with world.acting_as(world.ctx(operator)):
        resp = client.post("/v1/metatron/search", json={
            "project_id": world.project_a, "query": "rust landlock", "limit": 5,
            "allowed_domains": ["example.com"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["provider"] == "tavily"
    assert [r["url"] for r in body["results"]] == ["https://docs.example.com/a",
                                                    "https://example.com/c"]
    assert body["results"][1]["snippet"] == "three"

    assert len(calls) == 1
    call = calls[0]
    assert call["tool"] == "search_web"
    assert call["inputs"] == {"query": "rust landlock", "n": 5}
    assert call["headers"]["X-Search-Provider"] == "tavily"
    assert call["headers"]["Authorization"] == "Bearer tv-key"
    assert call["project_id"] == world.project_a and call["connection"] is not None

    rows = _audit_rows(engine, world.project_a)
    assert [(r["decision"], r["status"], r["domain"], r["bytes"]) for r in rows] == [
        ("allow", 200, "tavily", 2)]
    assert rows[0]["argv_redacted"]["query"] == "rust landlock"


def test_search_limit_is_capped_and_honoured(client: TestClient, engine, monkeypatch):
    monkeypatch.setenv("BOSS_AUTHZ_MODE", "enforce")
    world = IdentityWorld.create(engine)
    operator = world.person("search-lim")
    world.bind(operator, "operator", project=world.project_a)
    many = [{"title": f"t{i}", "url": f"https://e{i}.example/", "snippet": ""} for i in range(15)]
    calls = _setup(monkeypatch, PUBLIC_SERVER, {"provider": "exa", "results": many})
    with world.acting_as(world.ctx(operator)):
        resp = client.post("/v1/metatron/search",
                           json={"project_id": world.project_a, "query": "q", "limit": 20})
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["results"]) == 10      # web-intel's own maximum
    assert calls[0]["inputs"]["n"] == 10


def test_search_not_configured_is_a_clear_409_and_audited(client: TestClient, engine, monkeypatch):
    monkeypatch.setenv("BOSS_AUTHZ_MODE", "enforce")
    world = IdentityWorld.create(engine)
    operator = world.person("search-none")
    world.bind(operator, "operator", project=world.project_a)
    calls = _setup(monkeypatch, None)
    with world.acting_as(world.ctx(operator)):
        resp = client.post("/v1/metatron/search",
                           json={"project_id": world.project_a, "query": "anything"})
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "search_not_configured"
    assert "Web search" in err["message"]
    assert calls == []
    assert [r["decision"] for r in _audit_rows(engine, world.project_a)] == ["refused"]


def test_search_ssrf_guard_refuses_metadata_before_any_call(client: TestClient, engine, monkeypatch):
    monkeypatch.setenv("BOSS_AUTHZ_MODE", "enforce")
    world = IdentityWorld.create(engine)
    operator = world.person("search-ssrf")
    world.bind(operator, "operator", project=world.project_a)
    evil = {**PUBLIC_SERVER, "url": "http://169.254.169.254/latest/meta-data/"}
    calls = _setup(monkeypatch, evil, {"results": []})
    with world.acting_as(world.ctx(operator)):
        resp = client.post("/v1/metatron/search",
                           json={"project_id": world.project_a, "query": "x"})
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "search_blocked"
    assert calls == []
    assert [(r["decision"], r["status"]) for r in _audit_rows(engine, world.project_a)] == [
        ("refused", 403)]


def test_search_provider_error_and_unreviewed_server(client: TestClient, engine, monkeypatch):
    monkeypatch.setenv("BOSS_AUTHZ_MODE", "enforce")
    world = IdentityWorld.create(engine)
    operator = world.person("search-err")
    world.bind(operator, "operator", project=world.project_a)

    _setup(monkeypatch, PUBLIC_SERVER, {"error": "401 from tavily", "provider": "tavily"})
    with world.acting_as(world.ctx(operator)):
        resp = client.post("/v1/metatron/search",
                           json={"project_id": world.project_a, "query": "x"})
    assert resp.status_code == 502, resp.text
    assert resp.json()["error"] == {"code": "search_failed", "message": "401 from tavily",
                                    "retryable": True}

    _setup(monkeypatch, PUBLIC_SERVER, mcp_registry.McpServerUnreviewed("not reviewed yet"))
    with world.acting_as(world.ctx(operator)):
        resp = client.post("/v1/metatron/search",
                           json={"project_id": world.project_a, "query": "x"})
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "search_refused"
    assert [r["decision"] for r in _audit_rows(engine, world.project_a)] == ["error", "refused"]


def test_search_needs_assistant_chat_on_the_project(client: TestClient, engine, monkeypatch):
    monkeypatch.setenv("BOSS_AUTHZ_MODE", "enforce")
    world = IdentityWorld.create(engine)
    viewer = world.person("search-viewer")
    world.bind(viewer, "viewer", project=world.project_a)
    calls = _setup(monkeypatch, PUBLIC_SERVER, {"results": []})
    with world.acting_as(world.ctx(viewer)):
        resp = client.post("/v1/metatron/search",
                           json={"project_id": world.project_a, "query": "x"})
    assert resp.status_code == 403, resp.text
    assert calls == []
