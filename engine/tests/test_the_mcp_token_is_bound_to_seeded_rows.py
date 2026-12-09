"""BOSS's service token goes only to a server row BOSS seeded (R5-2), never by URL.

Test connection on a person-typed http://mcp-tools:8770/mcp answered "Connected · 4 tools":
mcp_client attached BOSS_MCP_TOOLS_TOKEN to any URL that looked like mcp-tools. The token is now
attached in one place (mcp_auth.seeded_row_headers), from one caller (mcp_registry.auth_headers,
which every saved-server road uses), and only for a row whose provenance only the seed writes.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from boss_engine.services import mcp_auth

ROOT = pathlib.Path(__file__).resolve().parents[2]
URL = "http://mcp-tools:8770/mcp"


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", "fixture-token")
    for env in ("BOSS_MCP_TOOLS_PORTS", "BOSS_MCP_TOOLS_HOST", "BOSS_MCP_TOOLS_REQUIRE_AUTH"):
        monkeypatch.delenv(env, raising=False)


def _row(url=URL, **provenance):
    return {"id": "mcp_1", "url": url, "provenance": provenance}


def test_only_a_seeded_row_at_an_mcp_tools_listener_gets_the_token(token):
    has = lambda row: mcp_auth.MCP_TOOLS_TOKEN_HEADER in mcp_auth.seeded_row_headers(row, {})  # noqa: E731
    assert has(_row(source="builtin"))
    assert has(_row(source="builtin_edited", seeded_url=URL))           # only Reviewed was edited
    assert not has(_row())                                             # a person's row
    assert not has(_row(source="claimed", claimed_source="builtin"))   # a claim, rewritten
    assert not has(_row("https://mcp.example.com/mcp", source="builtin"))
    assert not has(_row("http://evil.example/mcp", source="builtin_edited", seeded_url=URL))
    assert not has(_row("http://mcp-tools:9999/mcp", source="builtin"))
    # A call's own bearer (web-intel's search key) is never replaced: BOSS's sign-in goes beside
    # it, and mcp-tools reads that one as the caller.
    kept = mcp_auth.seeded_row_headers(_row(source="builtin"), {"Authorization": "Bearer theirs"})
    assert kept["Authorization"] == "Bearer theirs"
    assert mcp_auth.verify_mcp_tools_caller(kept).kind == "service_token"


def test_the_client_never_adds_the_token_by_url(token, monkeypatch):
    from boss_engine.services.mcp_client import MCPClient, forget_sessions

    sent = []

    def capture(url, **kwargs):
        sent.append({k.lower(): v for k, v in (kwargs.get("headers") or {}).items()})
        raise RuntimeError("stop after the first request")

    forget_sessions()
    monkeypatch.setattr("boss_engine.services.mcp_client.httpx.post", capture)
    with pytest.raises(Exception):
        MCPClient(None).list_tools(URL)
    assert sent and all("authorization" not in h for h in sent)
    forget_sessions()


def test_a_typed_url_is_refused_before_any_request(token, monkeypatch):
    from boss_engine.services.mcp_registry import McpServerError, test_entered

    monkeypatch.setattr("boss_engine.services.mcp_client.httpx.post",
                        lambda *a, **k: pytest.fail("a request was sent"))
    with pytest.raises(McpServerError, match="BOSS's own built-in tool servers"):
        test_entered(None, None, "p", URL, {"type": "none"})


def test_the_token_is_attached_in_one_place_from_one_caller():
    """The guard for the next road: whoever sends an MCP request with BOSS's token must go
    through seeded_row_headers, which takes the ROW."""
    import inspect

    assert list(inspect.signature(mcp_auth.seeded_row_headers).parameters)[0] == "server"
    assert not hasattr(mcp_auth, "mcp_tools_client_headers")
    callers, readers = set(), set()
    for base in ("engine/boss_engine", "apps", "tools"):
        for path in (ROOT / base).rglob("*.py"):
            if {"tests", "node_modules", "node_modules.off"} & set(path.parts):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            rel = path.relative_to(ROOT).as_posix()
            if re.search(r"\bseeded_row_headers\(", text) and rel != "engine/boss_engine/services/mcp_auth.py":
                callers.add(rel)
            if re.search(r"MCP_TOOLS_TOKEN_ENV|['\"]BOSS_MCP_TOOLS_TOKEN['\"]", text):
                readers.add(rel)
    assert callers == {"engine/boss_engine/services/mcp_registry.py"}
    src = (ROOT / "engine/boss_engine/services/mcp_registry.py").read_text(encoding="utf-8")
    body = src[src.index("def auth_headers("):]
    body = body[:body.index("\ndef ", 1)]
    assert "seeded_row_headers(server, headers)" in body
    # Who reads the token at all: the verifier + the one attach point, the install registry, and
    # the missing-token message (which reads whether it is set, never sends it).
    assert readers <= {"engine/boss_engine/services/mcp_auth.py",
                       "engine/boss_engine/services/internal_tokens.py",
                       "engine/boss_engine/services/mcp_client.py"}, readers


def test_only_the_seed_writes_a_builtin_provenance():
    from boss_engine.services.mcp_registry import _unclaimed_seed

    claimed = _unclaimed_seed({"source": "builtin", "trusted": True, "seeded_url": URL})
    assert claimed["source"] == "claimed" and claimed["claimed_source"] == "builtin"
    assert "seeded_url" not in claimed
    assert _unclaimed_seed({"source": "import"}) == {"source": "import"}


# ---- every road to a saved row builds its headers through the row (#514 review) -------------

import ast  # noqa: E402

#: Calls whose URL is not a registry row: a URL a person typed (probe / test_entered), and the
#: repository-host adapter configured in settings (mcp_repo_host). Each one is named here.
NOT_A_ROW = {
    ("engine/boss_engine/services/mcp_registry.py", "probe"),
    ("engine/boss_engine/services/mcp_registry.py", "test_entered"),
    ("engine/boss_engine/services/mcp_repo_host.py", "_tool"),
    ("engine/boss_engine/services/mcp_repo_host.py", "_call"),
}


def _row_calls():
    """(file, function, call, row-bound?) for every list_tools / call_tool / probe call in
    shipping code. A call is ROW-BOUND when its function builds headers through
    auth_headers or seeded_row_headers."""
    out = []
    for base in ("engine/boss_engine", "apps/api/app", "apps/worker", "tools"):
        for path in (ROOT / base).rglob("*.py"):
            if {"tests", "node_modules", "node_modules.off"} & set(path.parts):
                continue
            source = path.read_text(encoding="utf-8", errors="replace")
            if not any(n in source for n in (".call_tool(", ".list_tools(", "probe(")):
                continue
            rel = path.relative_to(ROOT).as_posix()
            for fn in ast.walk(ast.parse(source)):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                body = ast.get_source_segment(source, fn) or ""
                bound = "auth_headers(" in body or "seeded_row_headers(" in body
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Call):
                        continue
                    name = node.func.attr if isinstance(node.func, ast.Attribute) else \
                        getattr(node.func, "id", "")
                    if name in ("call_tool", "list_tools") and node.args:
                        target = ast.unparse(node.args[0])
                    elif name == "probe" and len(node.args) > 1:
                        target = ast.unparse(node.args[1])
                    else:
                        continue
                    if re.search(r"(?<![a-z])url\b", target):
                        out.append((rel, fn.name, f"{name}({target})", bound))
    return out


def test_every_call_to_a_saved_server_row_goes_through_the_row():
    calls = _row_calls()
    assert len(calls) >= 10, "the scan found too little: it is not looking where the code is"
    unbound = sorted({(f, fn, call) for f, fn, call, bound in calls
                      if not bound and (f, fn) not in NOT_A_ROW})
    assert not unbound, (
        "these call a saved MCP server row without building headers through the row "
        f"(mcp_registry.auth_headers or mcp_auth.seeded_row_headers): {unbound}")
    # The scan sees the road the review found.
    assert any(fn == "call_tool_unattended" and bound for _f, fn, _c, bound in calls)


@pytest.fixture
def mcp_tools(monkeypatch):
    """A fake mcp-tools that checks the caller exactly as the real one does
    (mcp_auth.verify_mcp_tools_caller): a call without BOSS's sign-in is refused."""
    import httpx

    from boss_engine.services.mcp_client import MCPClient

    seen = []

    def call_tool(self, url, tool, args, headers=None, **_):
        try:
            mcp_auth.verify_mcp_tools_caller(headers or {})
        except mcp_auth.McpAuthError as error:
            request = httpx.Request("POST", url)
            raise httpx.HTTPStatusError(error.detail, request=request,
                                        response=httpx.Response(error.status_code, request=request))
        seen.append((tool, dict(headers or {})))
        return {"ok": True, "results": [{"title": "x"}], "pages": [{"url": "https://example.com"}]}

    monkeypatch.setattr(MCPClient, "call_tool", call_tool)
    return seen


def test_the_unattended_road_carries_the_token_to_a_seeded_row(token, mcp_tools):
    from boss_engine.services import mcp_registry as reg

    seeded = {"id": "mcp_w", "name": "web-intel", "url": URL, "trusted": True, "risk_tier": 0,
              "provenance": {"source": "builtin", "trusted": True,
                             "reviewed_by": "boss (first-party)"},
              "tool_policy": {}, "tool_risk_overrides": {}, "tools": [{"name": "study_site"}]}
    assert reg.call_tool_unattended(None, seeded, "study_site", {"url": "https://example.com"})
    assert mcp_tools and mcp_auth.MCP_TOOLS_TOKEN_HEADER in mcp_tools[-1][1]
    assert "Authorization" not in mcp_tools[-1][1]    # BOSS's sign-in is never the bearer

    # A real caller: the web-search key test sends the provider key as its own bearer.
    from boss_engine.services import kit_connections

    found = kit_connections._search_call(None, seeded,
                                         kit_connections.search_headers("tavily", "tvly-fixture"),
                                         "BOSS test")
    assert found["ok"] is True
    sent = mcp_tools[-1][1]
    assert sent["Authorization"] == "Bearer tvly-fixture"             # the tool's own key, intact
    assert sent[mcp_auth.MCP_TOOLS_TOKEN_HEADER] == "fixture-token"   # BOSS's sign-in beside it


# ---- on the real registry ----------------------------------------------------------------------

import os  # noqa: E402
import uuid  # noqa: E402

from sqlalchemy import create_engine, text  # noqa: E402

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"),
)


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT provenance FROM mcp_servers LIMIT 1"))
    except Exception as error:  # pragma: no cover
        pytest.skip(f"test database unavailable or not migrated: {error}")
    return engine


@pytest.fixture
def project(eng):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("test database has no workspace")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'mcp token test', :s)"), {"i": pid, "w": wid, "s": pid})
    yield pid
    with eng.begin() as c:
        for table in ("seed_exclusions", "mcp_servers", "events"):
            c.execute(text(f"DELETE FROM {table} WHERE project_id=:p"), {"p": pid})
        c.execute(text("DELETE FROM projects WHERE id=:p"), {"p": pid})


def test_a_seeded_builtin_still_carries_the_token_and_a_claim_does_not(eng, project, token):
    from boss_engine.bootstrap import builtin_provenance
    from boss_engine.services import mcp_registry as reg

    with eng.begin() as c:
        seeded = reg.ensure_mcp_server(c, project, "web-intel", URL, provenance=builtin_provenance(),
                                       respect_operator=True, _seed=True)
        assert "X-Boss-Mcp-Token" in reg.auth_headers(c, None, project, seeded)
        # An imported bundle claiming "builtin" at an outside URL is stored as a claim, and a
        # person cannot put a row at mcp-tools at all.
        claimed = reg.register_mcp_server(c, project, "outside", "https://mcp.example.com/mcp",
                                          actor="op", provenance={"source": "builtin"})
        assert claimed["provenance"]["source"] == "claimed"
        assert "X-Boss-Mcp-Token" not in reg.auth_headers(c, None, project, claimed)
        with pytest.raises(reg.McpServerError):
            reg.register_mcp_server(c, project, "mine", URL, actor="op")
        # A person who re-points the seeded row takes it over: no token at the new address.
        moved = reg.update_mcp_server(c, project, seeded["id"], actor="op",
                                      url="http://other.example/mcp")
        assert "X-Boss-Mcp-Token" not in reg.auth_headers(c, None, project, moved)


def test_a_meeting_researches_through_the_seeded_web_intel(eng, project, token, mcp_tools):
    """The PRD meeting's study_site crawl (meeting_service._gather_research) rides the
    unattended road; against an mcp-tools that requires BOSS's sign-in it still answers."""
    from boss_engine.bootstrap import builtin_provenance
    from boss_engine.config import Settings
    from boss_engine.services import meeting_service
    from boss_engine.services import mcp_registry as reg

    with eng.begin() as c:
        reg.ensure_mcp_server(c, project, "web-intel", URL, risk_tier=0,
                              provenance=builtin_provenance(), respect_operator=True, _seed=True)
        got = meeting_service._gather_research(
            c, Settings().model_copy(update={"boss_edition": "community"}), project,
            "https://example.com")
    assert [tool for tool, _ in mcp_tools] == ["study_site"], got
    assert "research skipped" not in str(got.get("note"))
