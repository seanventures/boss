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
    has = lambda row: "Authorization" in mcp_auth.seeded_row_headers(row, {})  # noqa: E731
    assert has(_row(source="builtin"))
    assert has(_row(source="builtin_edited", seeded_url=URL))           # only Reviewed was edited
    assert not has(_row())                                             # a person's row
    assert not has(_row(source="claimed", claimed_source="builtin"))   # a claim, rewritten
    assert not has(_row("https://mcp.example.com/mcp", source="builtin"))
    assert not has(_row("http://evil.example/mcp", source="builtin_edited", seeded_url=URL))
    assert not has(_row("http://mcp-tools:9999/mcp", source="builtin"))
    # A row's own sign-in is never replaced.
    kept = mcp_auth.seeded_row_headers(_row(source="builtin"), {"Authorization": "Bearer theirs"})
    assert kept == {"Authorization": "Bearer theirs"}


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
        assert "Authorization" in reg.auth_headers(c, None, project, seeded)
        # An imported bundle claiming "builtin" at an outside URL is stored as a claim, and a
        # person cannot put a row at mcp-tools at all.
        claimed = reg.register_mcp_server(c, project, "outside", "https://mcp.example.com/mcp",
                                          actor="op", provenance={"source": "builtin"})
        assert claimed["provenance"]["source"] == "claimed"
        assert "Authorization" not in reg.auth_headers(c, None, project, claimed)
        with pytest.raises(reg.McpServerError):
            reg.register_mcp_server(c, project, "mine", URL, actor="op")
        # A person who re-points the seeded row takes it over: no token at the new address.
        moved = reg.update_mcp_server(c, project, seeded["id"], actor="op",
                                      url="http://other.example/mcp")
        assert "Authorization" not in reg.auth_headers(c, None, project, moved)
