"""A client cannot claim BOSS's own seed when it registers an MCP server (#509 re-review).

The internal-host refusal (mcp-tools, kg-mcp: BOSS presents its service token there) once let a
server through when its provenance said source "builtin" or its actor was "bootstrap" — both
values from the request body. A project admin could register http://mcp-tools:8770/mcp as
"builtin" and BOSS would send its token there. The only exemption is now the seed's code path.
"""
from __future__ import annotations

import uuid

PROJECT = "boss-dogfood"


def _post(client, **body):
    name = f"forged_{uuid.uuid4().hex[:8]}"
    out = client.post("/v1/mcp/servers", json={"project_id": PROJECT, "actor": "ceo",
                                                "name": name, **body})
    return name, out


def _listed(client, name):
    items = client.get("/v1/mcp/servers", params={"project_id": PROJECT}).json()["items"]
    return [s for s in items if s["name"] == name]


def test_a_forged_builtin_provenance_is_refused(client):
    for source in ("builtin", "BUILTIN", "builtin_edited"):
        name, out = _post(client, url="http://mcp-tools:8770/mcp",
                          provenance={"source": source, "trusted": True})
        assert out.status_code == 422, out.text
        assert "reserved" in out.json()["detail"]
        assert _listed(client, name) == []


def test_a_forged_seed_actor_is_refused(client):
    name, out = _post(client, url="http://mcp-tools:8770/mcp", actor="bootstrap")
    assert out.status_code == 422, out.text
    assert _listed(client, name) == []


def test_a_plain_registration_at_mcp_tools_is_refused(client):
    name, out = _post(client, url="http://mcp-tools:8770/mcp")
    assert out.status_code == 422, out.text
    assert "built-in tool servers" in out.json()["detail"]
    assert _listed(client, name) == []
