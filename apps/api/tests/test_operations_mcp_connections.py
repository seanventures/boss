"""The Operations project's MCP connections (urgent: an operator could not sign in to Atlassian).
Vigil's MCP servers live in the org's internal Operations project. A person who can read that
project lists its servers and starts "Use my own account" there (the OAuth redirect comes back to
BOSS's callback); a person who cannot read it gets nothing, and the project feed the console opens
it from (GET /v1/projects) never offers it to them."""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.test_mcp_credentials_api import provider  # noqa: F401 — the stub provider


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("ops-mcp-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def ops(world, client, engine):
    from boss_engine.services import mcp_registry as reg

    with world.acting_as(world.ctx(world.owner)):
        pid = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    with engine.begin() as c:
        server = reg.register_mcp_server(c, pid, "atlassian-ops-t", "https://mcp.atlassian.test/mcp",
                                         risk_tier=0, actor="test", auth={"type": "oauth"})
    with world.acting_as(world.ctx(world.owner)):
        assert client.post(f"/v1/mcp/servers/{server['id']}/credential-policy",
                           json={"project_id": pid, "actor": "test", "policy": "per_user"}).status_code == 200
    reader = world.person(f"ops-reader-{server['id'][-6:]}")
    world.bind(reader, "operator", project=pid)
    outsider = world.person(f"ops-outsider-{server['id'][-6:]}")
    world.bind(outsider, "operator", project=world.project_a)
    yield pid, server["id"], reader, outsider
    with engine.begin() as c:
        reg.delete_mcp_server(c, pid, server["id"], "test", release_grants=True)
        c.execute(text("SELECT 1"))


def test_a_reader_of_operations_lists_its_servers_and_starts_their_own_sign_in(world, client, provider, ops):
    pid, sid, reader, _outsider = ops
    with world.acting_as(world.ctx(reader)):
        listed = client.get("/v1/mcp/servers", params={"project_id": pid})
        assert listed.status_code == 200, listed.text
        assert sid in [s["id"] for s in listed.json()["items"]]
        creds = client.get(f"/v1/mcp/servers/{sid}/credentials", params={"project_id": pid})
        assert creds.status_code == 200 and creds.json()["credential_policy"] == "per_user"
        started = client.post(f"/v1/mcp/servers/{sid}/oauth/mine", json={"project_id": pid, "actor": "reader"})
        assert started.status_code == 200, started.text
        query = parse_qs(urlsplit(started.json()["redirect"]).query)
        assert query["redirect_uri"] == ["https://boss.example.test/v1/mcp/oauth/callback"]
        # The feed the console opens a project from offers Operations to this reader.
        assert pid in [p["id"] for p in client.get("/v1/projects").json()["items"]]


def test_a_non_reader_is_refused_and_never_offered_the_project(world, client, provider, ops):
    pid, sid, _reader, outsider = ops
    with world.acting_as(world.ctx(outsider)):
        assert client.get("/v1/mcp/servers", params={"project_id": pid}).status_code in (403, 404)
        assert client.get(f"/v1/mcp/servers/{sid}/credentials", params={"project_id": pid}).status_code in (403, 404)
        refused = client.post(f"/v1/mcp/servers/{sid}/oauth/mine", json={"project_id": pid, "actor": "outsider"})
        assert refused.status_code in (403, 404)
        assert pid not in [p["id"] for p in client.get("/v1/projects").json()["items"]]
