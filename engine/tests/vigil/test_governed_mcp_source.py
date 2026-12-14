from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from boss_engine.identity import grants, lineage, runs
from boss_engine.services import agent_loop, connection_credentials
from boss_engine.tools import mcp_read_tools
from boss_engine.vigil import jobs
from boss_engine.vigil.sources.base import SourceAuthError, SourceBadQuery
from boss_engine.vigil.sources.governed_mcp import GovernedSource
from boss_engine.vigil.sources.mcp import unwrap_tool_output


@pytest.fixture
def connector(monkeypatch):
    server = {"id": "metrics", "credential_policy": "per_user", "risk_tier": 0}
    tool = {"name": "dashboard"}
    db = Mock()
    db.execute.return_value.scalar.return_value = "vigil-run"
    monkeypatch.setattr(mcp_read_tools, "_available", lambda *a: ([(server, tool)], "vigil_validator"))
    acting = SimpleNamespace(principal_id="person", grant_id="grant", run_id=None)
    monkeypatch.setattr(jobs, "acting_for_run", lambda *a: acting)
    monkeypatch.setattr(runs, "agent_for_role", lambda *a: "validator")
    monkeypatch.setattr(grants, "load", lambda *a, **k: object())
    monkeypatch.setattr(grants, "covers", lambda *a, **k: True)
    invoke = Mock(return_value={"status": "succeeded", "result": {"output": {"uid": "weekly"}}})
    monkeypatch.setattr(agent_loop, "_invoke_mcp_skill", invoke)
    settings = SimpleNamespace(mcp_personal_read_timeout_seconds=30)
    return GovernedSource(db, settings, "ops", server,
                          {"query_tool": "series", "dashboard_tool": "dashboard"},
                          run_id="workflow"), invoke


def test_live_read_uses_workflow_person_and_project(connector, monkeypatch):
    source, invoke = connector
    may_lend = Mock(return_value=True)
    monkeypatch.setattr(connection_credentials, "may_lend", may_lend)
    assert source.fetch_dashboard("https://metrics.example/d/weekly/view") == {"uid": "weekly"}
    assert invoke.call_args.kwargs["transient_read"] is True
    who = invoke.call_args.kwargs["credential_principal"]
    assert (who.person_id, who.agent_id, who.grant_id) == ("person", "validator", "grant")
    assert may_lend.call_args.kwargs["target"] == "metrics"
    assert invoke.call_args.args[-1] == {"uid": "weekly"}


@pytest.mark.parametrize("block", ["absent", "delegation", "role", "policy", "project"])
def test_access_loss_stops_before_transport(connector, monkeypatch, block):
    source, invoke = connector
    monkeypatch.setattr(connection_credentials, "may_lend", lambda *a, **k: block != "delegation")
    if block == "absent":
        monkeypatch.setattr(jobs, "acting_for_run", lambda *a: None)
    elif block == "role":
        monkeypatch.setattr(mcp_read_tools, "_available", lambda *a: ([], None))
    elif block == "policy":
        source.server["credential_policy"] = "shared"
    elif block == "project":
        source.connection.execute.return_value.scalar.return_value = None
    with pytest.raises(SourceAuthError):
        source.fetch_dashboard("weekly")
    invoke.assert_not_called()


def test_import_needs_human_and_rejects_mcp_error_payload(connector, monkeypatch):
    source, invoke = connector
    source.workflow_run = None
    monkeypatch.setattr(lineage, "current_context", lambda: None)
    with pytest.raises(SourceAuthError):
        source.fetch_dashboard("weekly")
    with pytest.raises(SourceBadQuery):
        unwrap_tool_output({"isError": True, "structuredContent": {"series": []}})
    invoke.assert_not_called()


def test_transient_skill_retains_only_receipt(monkeypatch):
    from boss_engine.services import mcp_registry

    saved = []
    calls = []
    payload = {"series": [{"points": [[10, 3]]}]}

    def transport(*args, **kwargs):
        calls.append(kwargs)
        return {"output": payload, "receipt_id": "receipt"}

    def invoke(runtime, db, project, skill, caller, inputs, *, executor, **kwargs):
        metadata = executor(inputs)
        saved.append(metadata)
        return {"status": "succeeded", "result": metadata}

    monkeypatch.setattr(agent_loop, "_mcp_skill_spec", lambda *args: {"id": "read-metrics"})
    monkeypatch.setattr(agent_loop.SkillExecutorContext, "tenant_scope", lambda ctx: ("org", "ws"))
    monkeypatch.setattr(agent_loop.SkillRuntimeService, "invoke", invoke)
    monkeypatch.setattr(mcp_registry, "call_tool_with_receipt", transport)
    result = agent_loop._invoke_mcp_skill(Mock(), Mock(), "ops", {"id": "s"}, {"name": "range"}, {},
                                          run_id="wf", step=0, actor="person", caller="validator",
                                          transient_read=True)
    assert result["result"]["output"] == payload
    assert saved == [{"receipt_id": "receipt"}]
    assert calls[0]["transient_read"] is True
    assert calls[0]["principal"] == "person"


def test_a_governed_read_is_bounded_and_its_failures_are_named(connector, monkeypatch):
    """Review should-fixes: an explicit timeout (read-only tools only), a byte cap, a point cap,
    a lost connection as SourceUnreachable, and a grant that must cover skill:invoke."""
    from boss_engine.vigil.sources import governed_mcp
    from boss_engine.vigil.sources.base import SignalQuery, SourceUnreachable

    source, invoke = connector
    monkeypatch.setattr(connection_credentials, "may_lend", Mock(return_value=True))
    seen = {}
    monkeypatch.setattr(grants, "covers", lambda *a, **k: seen.update(k) or True)
    source.fetch_dashboard("weekly")
    assert seen["permissions"] == frozenset({"skill:invoke"})
    # Not a read-only tool: refused before any call (it would run without the read timeout).
    source.server["risk_tier"] = 2
    with pytest.raises(SourceAuthError):
        source.fetch_dashboard("weekly")
    source.server["risk_tier"] = 0
    invoke.side_effect = TimeoutError("timed out")
    with pytest.raises(SourceUnreachable):
        source.fetch_dashboard("weekly")
    invoke.side_effect = None
    monkeypatch.setattr(governed_mcp, "MAX_READ_BYTES", 10)
    invoke.return_value = {"status": "succeeded", "result": {"output": {"uid": "x" * 50}}}
    with pytest.raises(SourceBadQuery, match="bytes"):
        source.fetch_dashboard("weekly")
    monkeypatch.setattr(governed_mcp, "MAX_READ_BYTES", 32 * 1024 * 1024)
    points = [[600 * i, 1.0] for i in range(20)]
    invoke.return_value = {"status": "succeeded",
                           "result": {"output": {"series": [{"labels": {}, "points": points}]}}}
    from dataclasses import replace
    monkeypatch.setattr(source, "_caps", replace(source._caps, max_points_per_query=5))
    monkeypatch.setattr(mcp_read_tools, "_available", lambda *a: (
        [(source.server, {"name": "series"})], "vigil_validator"))
    with pytest.raises(SourceBadQuery, match="points"):
        source.query_range(SignalQuery(id="s", query="up"), 0, 600 * 20, 600)
