"""A person-typed MCP URL at BOSS's own tool hosts is refused, on every road, before step-up (R5-2).

The round-5 walk typed http://mcp-tools:8770/mcp into Add MCP server: Test connection answered
"Connected · 4 tools" — BOSS's probe carried its service token there — and Add server asked
"Confirm it's you" before saying anything was wrong. Now Test refuses the host (422) and sends no
request, the token is bound to seeded rows only, and register / edit / test answer the refusal
to a signed-in, permitted caller BEFORE step-up; step-up still guards every valid host.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.identity_fxd_support import STEP_UP_MINUTES, place_objects, session_ctx

STALE = timedelta(minutes=STEP_UP_MINUTES + 1)
INTERNAL = "http://mcp-tools:8770/mcp"
OUTSIDE = "https://mcp.example.com/mcp"
HEADERS = {"sec-fetch-site": "same-origin"}


@pytest.fixture(scope="module")
def real():
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    return IdentityWorld.create(engine)


@pytest.fixture(scope="module")
def owner(world):
    person = world.person("internal-host-owner")
    world.bind(person, "owner")
    return person


@pytest.fixture
def placed(monkeypatch, world):
    place_objects(monkeypatch, world.org, world.project_a)


@pytest.fixture
def no_network(monkeypatch):
    sent = []

    def refuse(*args, **kwargs):
        sent.append((args, kwargs))
        raise AssertionError("an MCP request left BOSS for a refused host")

    monkeypatch.setattr("boss_engine.services.mcp_client.httpx.post", refuse)
    monkeypatch.setattr("boss_engine.services.mcp_client.httpx.stream", refuse, raising=False)
    return sent


def _register(client, world, url):
    return client.post("/v1/mcp/servers", headers=HEADERS,
                       json={"project_id": world.project_a, "name": "mine", "url": url})


def test_register_refuses_an_internal_host_before_step_up(real, world, owner, placed, no_network):
    with world.acting_as(session_ctx(owner, mfa_age=STALE)):
        refused = _register(real, world, INTERNAL)
        asked = _register(real, world, OUTSIDE)
    assert refused.status_code == 422, refused.text
    assert "BOSS's own built-in tool servers" in refused.json()["detail"]
    # A valid host still meets step-up: the refusal moved forward, the check did not move away.
    assert asked.status_code == 401 and asked.json().get("error") == "step_up_required"
    assert no_network == []


def test_an_edit_to_an_internal_host_is_refused_before_step_up(real, world, owner, placed):
    with world.acting_as(session_ctx(owner, mfa_age=STALE)):
        refused = real.patch("/v1/mcp/servers/mcp_x", headers=HEADERS,
                             params={"project_id": world.project_a}, json={"url": INTERNAL})
    assert refused.status_code == 422, refused.text
    assert "BOSS's own built-in tool servers" in refused.json()["detail"]


def test_testing_an_internal_host_is_refused_and_sends_nothing(real, world, owner, placed,
                                                              no_network, monkeypatch):
    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", "fixture-token")
    with world.acting_as(session_ctx(owner, mfa_age=STALE)):
        got = real.post("/v1/mcp/servers/test", headers=HEADERS,
                        json={"project_id": world.project_a, "url": INTERNAL,
                              "auth": {"type": "none"}})
    assert got.status_code == 422, got.text
    assert "BOSS's own built-in tool servers" in got.json()["detail"]
    assert no_network == []


def test_the_routes_that_take_a_person_url_all_check_first():
    from apps.api.app.identity_guard import before_step_up_check

    wanted = {("POST", "/v1/mcp/servers"), ("PATCH", "/v1/mcp/servers/{server_id}"),
              ("POST", "/v1/mcp/servers/test")}
    found = set()
    for route in app.routes:
        for method in getattr(route, "methods", None) or ():
            if (method, getattr(route, "path", "")) in wanted and before_step_up_check(route.endpoint):
                found.add((method, route.path))
    assert found == wanted


def test_saving_a_builtins_sign_in_at_its_own_url_meets_step_up_not_the_refusal(
        real, world, owner, placed, engine):
    """#514 review: the drawer sent a built-in's unchanged mcp-tools URL with its sign-in, and
    the edit got the internal-host refusal. Only a URL that CHANGES is refused."""
    from boss_engine.bootstrap import builtin_provenance
    from boss_engine.services.mcp_registry import ensure_mcp_server

    with engine.begin() as c:
        row = ensure_mcp_server(c, world.project_a, "web-intel-own-url", INTERNAL,
                                provenance=builtin_provenance(), respect_operator=True, _seed=True)
    with world.acting_as(session_ctx(owner, mfa_age=STALE)):
        same = real.patch(f"/v1/mcp/servers/{row['id']}", headers=HEADERS,
                          params={"project_id": world.project_a},
                          json={"url": INTERNAL, "auth": {"type": "none"}})
        moved = real.patch(f"/v1/mcp/servers/{row['id']}", headers=HEADERS,
                           params={"project_id": world.project_a},
                           json={"url": "http://kg-mcp:8790/mcp"})
    assert same.status_code == 401 and same.json().get("error") == "step_up_required", same.text
    assert moved.status_code == 422, moved.text
