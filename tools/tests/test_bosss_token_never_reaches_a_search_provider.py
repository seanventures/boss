"""BOSS's mcp-tools token never leaves for a search provider (#514 re-review).

#509 put BOSS_MCP_TOOLS_TOKEN in the Authorization bearer of every call to a seeded built-in, and
web-intel reads its search provider's key from that bearer: on a stock install (no search key)
search_web sent BOSS's token to api.exa.ai as `x-api-key` (Tavily and Brave the same way). Now
BOSS's sign-in travels only in X-Boss-Mcp-Token, and web-intel treats any internal service token
it is handed as NO key. Driven end to end through web-intel's real HTTP handler and its caller
check; every outgoing request is recorded.
"""
from __future__ import annotations

import ast
import json
import pathlib

import httpx
import pytest
from fastapi.testclient import TestClient

from boss_engine.services import mcp_auth
from tools import mcp_web_intel_server as web

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOKEN = "fixture-internal-token-0123456789abcdef"
SEEDED = {"id": "mcp_w", "url": "http://mcp-tools:8770/mcp", "provenance": {"source": "builtin"}}


@pytest.fixture
def outside(monkeypatch):
    """Everything web-intel sends out: provider HTTP calls and its MCP call to Exa's server."""
    sent: list[dict] = []

    def record(method):
        def go(url, **kwargs):
            sent.append({"via": method, "url": str(url), "headers": dict(kwargs.get("headers") or {}),
                         "body": json.dumps(kwargs.get("json") or kwargs.get("params") or {})})
            request = httpx.Request(method.upper(), str(url))
            return httpx.Response(200, request=request,
                                  json={"results": [{"title": "t", "url": "https://r.example",
                                                     "content": "c", "text": "c"}],
                                        "web": {"results": []}})
        return go

    monkeypatch.setattr(httpx, "post", record("post"))
    monkeypatch.setattr(httpx, "get", record("get"))
    from boss_engine.services.mcp_client import MCPClient

    def call_tool(self, url, tool, args, headers=None, **_):
        sent.append({"via": "mcp", "url": str(url), "headers": dict(headers or {}),
                     "body": json.dumps(args)})
        return {"results": [{"title": "t", "url": "https://r.example", "text": "c"}]}

    monkeypatch.setattr(MCPClient, "call_tool", call_tool)
    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", TOKEN)
    for env in ("BOSS_MCP_TOOLS_REQUIRE_AUTH", "BOSS_SEARCH_PROVIDER", "EXA_API_KEY",
                "TAVILY_API_KEY", "BRAVE_SEARCH_API_KEY", "BOSS_MCP_TOOLS_PORTS"):
        monkeypatch.delenv(env, raising=False)
    return sent


def _search(headers: dict) -> dict:
    with TestClient(web.app) as client:
        got = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_web", "arguments": {"query": "boss", "n": 1}}})
    assert got.status_code == 200, got.text
    return got.json()


def _leaked(sent: list[dict]) -> list[dict]:
    return [s for s in sent if TOKEN in json.dumps(s)]


def test_a_stock_install_searches_keyless_and_never_sends_the_token(outside):
    headers = mcp_auth.seeded_row_headers(SEEDED, {})
    assert "Authorization" not in headers                  # BOSS's sign-in is never the bearer
    answer = _search(headers)
    assert "error" not in answer, answer
    assert [s["url"] for s in outside] == [web.EXA_MCP_URL]   # Exa's keyless road
    assert _leaked(outside) == []


def test_an_older_caller_sending_the_token_as_the_bearer_still_never_forwards_it(outside):
    answer = _search({"Authorization": f"Bearer {TOKEN}"})  # accepted as the caller (fallback)
    assert "error" not in answer, answer
    assert [s["url"] for s in outside] == [web.EXA_MCP_URL]
    assert _leaked(outside) == []


@pytest.mark.parametrize("provider,host,where", [
    ("tavily", "api.tavily.com", "Authorization"),
    ("exa", "api.exa.ai", "x-api-key"),
    ("brave", "api.search.brave.com", "X-Subscription-Token"),
])
def test_a_search_key_goes_to_its_provider_and_the_token_does_not(outside, provider, host, where):
    from boss_engine.services.kit_connections import search_headers

    headers = mcp_auth.seeded_row_headers(SEEDED, search_headers(provider, "provider-key-42"))
    answer = _search(headers)
    assert "error" not in answer, answer
    assert len(outside) == 1 and host in outside[0]["url"]
    assert "provider-key-42" in outside[0]["headers"][where]
    assert _leaked(outside) == []


def test_any_internal_token_is_no_key(monkeypatch):
    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", TOKEN)
    monkeypatch.setenv("BOSS_KG_MCP_HTTP_TOKEN", "kg-fixture-token")
    assert mcp_auth.is_internal_service_token(TOKEN)
    assert mcp_auth.is_internal_service_token(f"Bearer {TOKEN}")
    assert mcp_auth.is_internal_service_token("kg-fixture-token")
    assert not mcp_auth.is_internal_service_token("provider-key-42")
    assert not mcp_auth.is_internal_service_token("")


# ---- the guard: a tool server reads a request credential only where it is filtered ----------

#: Every function in a tool server that reads the request's Authorization or an X-Boss header,
#: and why it is safe. A new reader must be added here, with its reason, or the test fails.
READERS = {
    ("tools/mcp_web_intel_server.py", "_search_identity"):
        "the search provider's key; internal tokens are dropped (is_internal_service_token)",
    ("tools/mcp_personal_bridge.py", "invoke"):
        "checks the bridge's own pairing token locally; never forwarded",
}


def test_every_tool_server_credential_read_is_known_and_filtered():
    found = {}
    for path in sorted((ROOT / "tools").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT).as_posix()
        for fn in ast.walk(ast.parse(source)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = ast.get_source_segment(source, fn) or ""
            # A READ of the request's header: a header map indexed or .get() with the name.
            reads = any(f'{acc}("{name}"' in body.lower() or f"{acc}('{name}'" in body.lower()
                        or f'["{name}"]' in body.lower()
                        for name in ("authorization", "x-boss-mcp-token") for acc in (".get",))
            if reads and not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                                 and n is not fn for n in ast.walk(fn)):
                found[(rel, fn.name)] = body
    unknown = sorted(set(found) - set(READERS))
    assert not unknown, f"a tool server reads a request credential somewhere new: {unknown}"
    assert "is_internal_service_token(" in found[("tools/mcp_web_intel_server.py", "_search_identity")]
