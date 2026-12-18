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
        source.server["credential_policy"] = "per_agent"   # an agent's own sign-in: never Vigil's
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



def test_a_shared_read_only_connection_reads_and_says_whose_run_it_was(connector, monkeypatch):
    """Enterprises connect Grafana with a shared read-only service account. A shared connection
    works for a reviewed read-only tool, needs no personal delegation (may_lend), and the audit
    names the person the read was for and the connection it went through."""
    from boss_engine.services import core

    source, invoke = connector
    source.server.update(credential_policy="shared", name="Grafana (read-only)")
    monkeypatch.setattr(connection_credentials, "may_lend",
                        Mock(side_effect=AssertionError("a shared read lends no one's credential")))
    events = []
    monkeypatch.setattr(core, "emit_event", lambda *a, **k: events.append(a))
    assert source.fetch_dashboard("weekly") == {"uid": "weekly"}
    (ev,) = events
    assert ev[2] == "vigil.mcp.shared_read" and ev[3] == "person"
    assert ev[6]["via"] == "shared connection Grafana (read-only)" and ev[6]["for"] == "person"
    assert invoke.call_args.kwargs["actor"] == "person"


@pytest.mark.parametrize("policy", ["shared", "per_user", "per_user_fallback"])
def test_a_write_tool_is_refused_on_every_policy(connector, monkeypatch, policy):
    source, invoke = connector
    monkeypatch.setattr(connection_credentials, "may_lend", Mock(return_value=True))
    source.server.update(credential_policy=policy, risk_tier=2)
    with pytest.raises(SourceAuthError, match="reviewed read-only"):
        source.fetch_dashboard("weekly")
    invoke.assert_not_called()


def test_per_person_is_preferred_and_shared_is_the_fallback(connector, monkeypatch):
    """per_user_fallback: the person's own connection when they have one (no shared audit),
    the org's shared one when they do not (audited as shared)."""
    from types import SimpleNamespace

    from boss_engine.services import core

    source, invoke = connector
    source.server.update(credential_policy="per_user_fallback", name="Grafana")
    monkeypatch.setattr(connection_credentials, "may_lend", Mock(return_value=True))
    events = []
    monkeypatch.setattr(core, "emit_event", lambda *a, **k: events.append(a))
    monkeypatch.setattr(connection_credentials, "resolve",
                        lambda *a, **k: SimpleNamespace(subject_kind="user"))
    source.fetch_dashboard("weekly")
    assert events == []
    monkeypatch.setattr(connection_credentials, "resolve",
                        lambda *a, **k: SimpleNamespace(subject_kind="org"))
    source.fetch_dashboard("weekly")
    assert events and events[0][6]["via"] == "shared connection Grafana"


def test_a_fallback_read_that_would_carry_the_persons_own_connection_needs_their_delegation(
        connector, monkeypatch):
    """Review blocker: under per_user_fallback the person's OWN connection is used when they
    have one, so lending it still needs their delegation (may_lend). Only a read that resolves
    to the org's shared connection lends no one's."""
    from types import SimpleNamespace

    source, invoke = connector
    source.server.update(credential_policy="per_user_fallback", name="Grafana")
    monkeypatch.setattr(connection_credentials, "resolve",
                        lambda *a, **k: SimpleNamespace(subject_kind="user"))
    lend = Mock(return_value=False)
    monkeypatch.setattr(connection_credentials, "may_lend", lend)
    with pytest.raises(SourceAuthError):
        source.fetch_dashboard("weekly")
    invoke.assert_not_called()
    assert lend.called
    lend.return_value = True
    assert source.fetch_dashboard("weekly") == {"uid": "weekly"}
    # The same policy resolving to the shared connection needs no personal delegation.
    monkeypatch.setattr(connection_credentials, "resolve",
                        lambda *a, **k: SimpleNamespace(subject_kind="org"))
    lend.reset_mock()
    lend.return_value = False
    monkeypatch.setattr(core_module(), "emit_event", lambda *a, **k: None)
    assert source.fetch_dashboard("weekly") == {"uid": "weekly"}
    assert not lend.called


def core_module():
    from boss_engine.services import core

    return core


def test_a_shared_read_that_fails_is_audited_with_its_outcome(connector, monkeypatch):
    from boss_engine.vigil.sources.base import SourceUnreachable

    source, invoke = connector
    source.server.update(credential_policy="shared", name="Grafana (read-only)")
    events = []
    monkeypatch.setattr(core_module(), "emit_event", lambda *a, **k: events.append(a))
    invoke.side_effect = TimeoutError("timed out")
    with pytest.raises(SourceUnreachable):
        source.fetch_dashboard("weekly")
    invoke.side_effect = None
    invoke.return_value = {"status": "failed", "result": {}}
    with pytest.raises(SourceBadQuery):
        source.fetch_dashboard("weekly")
    assert [e[6]["outcome"] for e in events] == ["unreachable", "failed"]
    assert all(e[2] == "vigil.mcp.shared_read" and e[6]["for"] == "person" for e in events)

def test_range_windows_reassemble_series_without_filling_gaps(connector, monkeypatch):
    from boss_engine.vigil.sources.base import SignalQuery

    source, _ = connector
    monkeypatch.setattr(source.profile, "query_windows", lambda *args: [(0, 120), (120, 240)], raising=False)
    def read(tool, args):
        points = [[0, 4], [120, 7]] if args["start"] == 0 else [[120, 7], [240, 9]]
        return {"series": [{"labels": {"region": "west"}, "points": points}]}

    monkeypatch.setattr(source, "_read", read)
    series, = source.query_range(SignalQuery(id="latency", query="latency"), 0, 240, 60)
    assert series.t.tolist() == [0, 60, 120, 180, 240]
    assert series.v[[0, 2, 4]].tolist() == [4, 7, 9]
    import numpy as np
    assert np.isnan(series.v[[1, 3]]).all()


def test_progress_is_readable_before_the_next_window_finishes(connector, monkeypatch, tmp_path):
    from boss_engine.vigil import runlog
    from boss_engine.vigil.sources.base import SignalQuery
    from boss_engine.vigil.store.local import LocalStore

    source, _ = connector
    store = LocalStore(tmp_path)
    prefix = "org/task/period/run"
    log = runlog.RunLog(store, prefix, "collect_region", region="west")
    monkeypatch.setattr(source.profile, "query_windows", lambda *args: [(0, 120), (180, 240)], raising=False)

    def read(tool, args):
        if args["start"] == 180:
            lines = runlog.read(store, prefix)["lines"]
            assert len(lines) == 1
            assert lines[0]["region"] == "west"
            assert "1 sample in this response" in lines[0]["msg"]
            assert "private-expression" not in lines[0]["msg"]
        return {"series": [{"points": [[args["start"], 0]]}]}

    monkeypatch.setattr(source, "_read", read)
    with runlog.logging_to(log):
        source.query_range(SignalQuery(id="latency", query="private-expression"), 0, 240, 60)


def test_discovery_response_can_plan_later_metric_reads(connector, monkeypatch):
    from boss_engine.vigil.sources.base import SignalQuery

    source, _ = connector
    names = []

    def requests(*args):
        yield {"operation": "discover"}
        for name in names:
            yield {"metric": name}

    def series(response, args):
        if args.get("operation") == "discover":
            names.extend(response["names"])
            return {"series": []}
        return response

    def read(tool, args):
        if args.get("operation") == "discover":
            return {"names": ["latency"]}
        assert args == {"metric": "latency"}
        return {"series": [{"points": [[60, 7]]}]}

    monkeypatch.setattr(source.profile, "requests", requests)
    monkeypatch.setattr(source.profile, "series", series)
    monkeypatch.setattr(source, "_read", read)
    result, = source.query_range(SignalQuery(id="latency"), 0, 120, 60)
    assert result.v[1] == 7
