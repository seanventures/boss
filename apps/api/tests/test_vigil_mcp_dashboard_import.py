"""A dashboard imported through an existing MCP source (enterprise patch 2 review, blocker 1):
the import route called sources_config.prepare_validator, which did not exist, so every MCP
dashboard import with a source_id raised AttributeError. It now gives the source's server to
Vigil's read agents before the dashboard is read, and the import succeeds."""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from apps.api.tests.test_vigil_tasks_api import _no_model, org, store  # noqa: F401


def _mcp_server(engine, ops):
    from boss_engine.services import mcp_registry

    with engine.begin() as c:
        server = mcp_registry.register_mcp_server(
            c, ops, f"grafana-{uuid.uuid4().hex[:6]}", "https://grafana.example.com/mcp",
            actor="bootstrap", risk_tier=0, provenance={"trusted": True},
            tool_risk_overrides={"query_prometheus": 0, "get_dashboard_by_uid": 0})
        c.execute(text("UPDATE mcp_servers SET tools = CAST(:t AS jsonb) WHERE id = :i"),
                  {"i": server["id"], "t": json.dumps([
                      {"name": "query_prometheus", "inputSchema": {"type": "object"}},
                      {"name": "get_dashboard_by_uid", "inputSchema": {"type": "object"}}])})
    return server["id"]


def test_a_dashboard_imports_through_an_existing_mcp_source(client, engine, org, store):
    from boss_engine.vigil.demo import demo_dashboard

    ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    server_id = _mcp_server(engine, ops)
    # The source was registered before the agents held its server (an older install).
    with engine.begin() as c:
        c.execute(text("DELETE FROM role_mcp_servers WHERE project_id = :p AND mcp_server_id = :s"),
                  {"p": ops, "s": server_id})
    made = client.post("/v1/vigil/sources", json={"name": "Grafana MCP", "kind": "mcp", "config": {
        "server_id": server_id, "profile": "grafana_mcp",
        "profile_options": {"datasource_uid": "vm"}}})
    assert made.status_code == 201, made.text
    got = client.post("/v1/vigil/signal-sets/import", json={
        "dashboard": demo_dashboard(), "source_id": made.json()["source"]["id"],
        "name": "Demo through MCP"})
    assert got.status_code == 201, got.text
    assert got.json()["signal_set"]["signal_count"] > 0
    with engine.begin() as c:
        held = set(c.execute(text(
            "SELECT role_key FROM role_mcp_servers WHERE project_id = :p AND mcp_server_id = :s"),
            {"p": ops, "s": server_id}).scalars())
    assert {"vigil_validator", "vigil_root_cause"} <= held


def test_a_server_taken_off_an_agent_stays_off_through_an_import(client, engine, org, store):
    """prepare_validator never re-widens: a server a person took off an agent is not given
    back by the import."""
    from boss_engine.services import agents, seed_exclusions
    from boss_engine.vigil.demo import demo_dashboard

    ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    server_id = _mcp_server(engine, ops)
    with engine.begin() as c:
        name = c.execute(text("SELECT name FROM mcp_servers WHERE id = :s"), {"s": server_id}).scalar()
        c.execute(text("DELETE FROM role_mcp_servers WHERE project_id = :p AND mcp_server_id = :s"),
                  {"p": ops, "s": server_id})
        seed_exclusions.exclude(c, ops, "role_skill",
                                agents.role_mcp_subject("vigil_validator", name),
                                actor="usr_person")
    made = client.post("/v1/vigil/sources", json={"name": "Grafana MCP 2", "kind": "mcp", "config": {
        "server_id": server_id, "profile": "grafana_mcp",
        "profile_options": {"datasource_uid": "vm"}}}).json()["source"]
    got = client.post("/v1/vigil/signal-sets/import", json={
        "dashboard": demo_dashboard(), "source_id": made["id"], "name": "Demo 2"})
    assert got.status_code == 201, got.text
    with engine.begin() as c:
        held = set(c.execute(text(
            "SELECT role_key FROM role_mcp_servers WHERE project_id = :p AND mcp_server_id = :s"),
            {"p": ops, "s": server_id}).scalars())
    assert "vigil_validator" not in held and "vigil_root_cause" in held


def test_a_regrant_keeps_who_first_assigned_it_and_records_the_change(client, engine, org, store):
    from boss_engine.services import agents

    ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    server_id = _mcp_server(engine, ops)
    with engine.begin() as c:
        c.execute(text("DELETE FROM role_mcp_servers WHERE project_id = :p AND mcp_server_id = :s"),
                  {"p": ops, "s": server_id})
        agents.grant_mcp(c, ops, actor="usr_first", role_key="vigil_validator",
                         mcp_server_id=server_id, tools=["query_prometheus"])
        agents.grant_mcp(c, ops, actor="usr_second", role_key="vigil_validator",
                         mcp_server_id=server_id, tools=["get_dashboard_by_uid", "query_prometheus"])
        row = c.execute(text(
            "SELECT assigned_by, tools FROM role_mcp_servers WHERE project_id = :p "
            "AND mcp_server_id = :s AND role_key = 'vigil_validator'"),
            {"p": ops, "s": server_id}).mappings().one()
        actors = c.execute(text(
            "SELECT actor FROM events WHERE project_id = :p AND event_type = 'mcp.assigned_to_agent' "
            "AND data->>'mcp_server_id' = :s ORDER BY created_at"),
            {"p": ops, "s": server_id}).scalars().all()
    assert row["assigned_by"] == "usr_first"
    assert sorted(row["tools"]) == ["get_dashboard_by_uid", "query_prometheus"]
    assert actors[-2:] == ["usr_first", "usr_second"]
