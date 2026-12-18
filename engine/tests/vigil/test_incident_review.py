"""Cross-service regressions for weekly incident review."""
from types import SimpleNamespace

import numpy as np

from boss_engine.vigil import agents, impact, incident_evidence, weekly_trends
from boss_engine.vigil.render import evidence
from boss_engine.vigil.series import Series, SeriesKey, SignalMeta, to_parquet_bytes

T = 1893456000
CFG = {"server_id": "team-tracker", "site": "https://tickets.example", "projects": ["DPL"],
       "fields": {"severity": "priority_band", "cause": "analysis"}}


def ticket(key="DPL-7"):
    return {"key": key, "fields": {"summary": "west Gateway WorkerLost", "created": "2030-01-01T00:00:00Z",
            "updated": "2030-02-01T00:00:00Z", "priority_band": {"value": "Sev2"},
            "analysis": "Worker restarted", "description": "private account detail"}}


def test_incident_survives_quiet_metrics_and_redacts_body():
    issue = incident_evidence.from_jira(ticket(), CFG)
    assert issue.created_at == T
    result = impact.match_problems([], (T, T + 86400), {
        "tickets": [issue], "scope": {"regions": [{"key": "west"}]}})
    row, = result["incidents"]
    assert row["key"] == "DPL-7" and row["reported_cause"] == "Worker restarted"
    assert row["metric_matches"] == [] and "reported_impact" not in row
    assert "private account detail" not in str(row)
    assert not issue.overlaps(T - 100, T)
    assert incident_evidence.from_jira(ticket("OTHER-9"), CFG) is None


def test_nonseverity_priority_is_not_graded_as_a_major_incident():
    data = ticket()
    data["fields"]["priority_band"] = "High"
    assert incident_evidence.from_jira(data, CFG).severity is None


def test_duplicate_page_keeps_verified_rows_and_reports_partial_coverage():
    context = {"scope": {}}
    def repeated(tool, args):
        assert "ORDER BY" not in args["jql"]
        assert "project in (DPL)" in args["jql"]
        return {"issues": [ticket()], "total": 4}
    rows = incident_evidence.pages(repeated, "search", CFG, T, T + 1000, context)
    assert [t.key for t in rows] == ["DPL-7"]
    assert "pagination stopped" in context["source_notes"][0]


def test_ticket_window_checks_the_named_signal_without_promoting_it_to_cause():
    signal = Series(SeriesKey("workers"), SignalMeta(), 3600, np.array([T, T + 3600]), np.array([2., 80.]))
    store = SimpleNamespace(read=lambda path: to_parquet_bytes([signal]))
    folder = SimpleNamespace(store=store, prefix="org/task/week/run")
    scope = {"period": {"start": T, "end": T + 86400},
             "signals": [{"id": "workers", "query": "Gateway.WorkerLost[1m]"}]}
    row = {"regions": ["west"], "title": "west Gateway WorkerLost", "started_at": None,
           "created_at": "2030-01-01T00:00:00Z"}
    incident_evidence.compare_windows(folder, scope, [row])
    hit, = row["window_evidence"]
    assert (hit["samples"], hit["peak"], hit["anchor"]) == (1, 2, "ticket creation")
    assert "reported_cause" not in row
    scope["signals"][0].update(query="Gateway.WorkerLost (p99)", target={"metric": "Gateway.WorkerLost"})
    row.pop("window_evidence")
    incident_evidence.compare_windows(folder, scope, [row])
    assert row["window_evidence"] == [hit]


def test_weekly_means_pair_only_identical_slots_and_series():
    week = weekly_trends.WEEK
    def values(start, value, *, counter=False):
        t = np.arange(start, start + week, 3600)
        return Series(SeriesKey("request-rate", "west"), SignalMeta(counter=counter), 3600,
                      t, np.full(len(t), value, dtype=float))
    base, now = values(T - week, 0), values(T, 2)
    row, = weekly_trends.compare([now], [base], T, T + week)
    assert (row["previous"], row["current"], row["change_pct"], row["coverage"]) == (0, 2, None, 1)
    assert row["daily_means"] == [2.] * 7
    now.v[13] = 17
    row, = weekly_trends.compare([now], [base], T, T + week)
    assert (row["highest_series_sample"], row["peak_ts"], row["previous_series_max"]) == (17, T + 13 * 3600, 0)
    base.v[:50] = np.nan
    assert weekly_trends.compare([now], [base], T, T + week) == []
    assert weekly_trends.compare([values(T, 2, counter=True)], [base], T, T + week) == []


def test_reasoning_pin_applies_to_the_report_roles_on_any_engine():
    # Model-agnostic (ent review should-fix 3): the validator and root cause ask for high
    # effort on every engine; each engine maps it or notes that it has none.
    from boss_engine.services.agent_loop import _with_engine_pin
    pin = agents.engine_pin("root_cause", "codex", "model-name")
    assert _with_engine_pin({}, pin)["agent_step"]["engine_pin"]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in agents.engine_pin("skill_author", "codex", "model-name")
    assert agents.engine_pin("validator", "codex", "")["reasoning_effort"] == "high"
    claude = agents.engine_pin("validator", "claude_code", "")
    assert _with_engine_pin({}, claude)["agent_step"]["engine_pin"]["reasoning_effort"] == "high"
    assert _with_engine_pin({"agent_step": {"engine_pin": pin}}, None) == {"agent_step": {}}
    assert not evidence.safe_url("javascript:alert(1)")


def test_regional_alarm_deduplicates_entities_and_respects_time_and_region():
    from boss_engine.vigil import incident_metrics
    first, second = "worker-123456789012", "worker-333333333333"
    case = ("example", "DPL-51")
    rule = {"name": "Worker restart predicate", "ticket_term": "RestartBurst",
            "query": "worker_restart > 2", "entity_label": "worker"}
    profile = SimpleNamespace(requests=lambda *args: iter([{}, {}]), series=lambda payload, args: payload)
    source = SimpleNamespace(profile=profile, query_tool="metrics",
        _read=lambda tool, args: {"series": [
            {"labels": {"worker": first}, "points": [[T, 1], [T + 1, 2]]},
            {"labels": {"worker": second}, "points": [[T - 1, 4], [T + 1, 0], [T + 3600, 9]]}]})
    counts, matches = incident_metrics.count(source, rule, {"period": {"start": T, "end": T + 3600},
        "step_s": 120}, "west", {first: [(case, T)]})
    assert counts == {"observed_entities": 2, "positive_entities": 1, "queries": 2}
    assert matches[case] == ({first}, {first})
    from boss_engine.vigil.skills import validate
    assert validate({"kind": "health_model", "name": "Data plane", "investigate": {
        "tickets": {"jira_mcp": CFG, "alarm_checks": [rule], "require_region": True}}}) == []


def test_model_pin_reaches_codex_cli_arguments(monkeypatch, tmp_path):
    from pathlib import Path
    from boss_engine.services import agent_loop, codex_cli_adapter, model_routing
    pin = agents.engine_pin("validator", "codex", "test-model")
    ctx = agent_loop._with_engine_pin({}, pin)
    purpose = agent_loop._agent_purpose(None, "run", "project", [], ctx)
    assert purpose.agent_policy["pinned_model"] == "test-model"
    adapter = codex_cli_adapter.CodexCliAdapter(SimpleNamespace(), model="test-model")
    decision = SimpleNamespace(engine="codex", refused=False, mode="fixed", binding=True,
                               model="test-model", source_id=None, reason="agent")
    monkeypatch.setattr(model_routing, "route_call", lambda *args: decision)
    monkeypatch.setattr(model_routing, "routed_settings", lambda *args: None)
    monkeypatch.setattr(model_routing, "adapter_for", lambda *args, **kwargs: adapter)
    monkeypatch.setattr(model_routing, "_failover", lambda a, *args: a)
    bound = model_routing.project_chat_adapter(None, None, "project", purpose=purpose)
    monkeypatch.setattr(bound, "_child_env", lambda: {})
    monkeypatch.setattr(bound, "_scratch_dir", lambda: str(tmp_path))
    monkeypatch.setattr(codex_cli_adapter, "spawn_kwargs", lambda *args: {})
    def invoke(cmd, **kwargs):
        assert cmd[cmd.index("--model") + 1] == "test-model"
        assert ("-c", 'model_reasoning_effort="high"') in list(zip(cmd, cmd[1:]))
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text("ready")
        return SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr(codex_cli_adapter.owned_process, "run", invoke)
    assert bound._invoke("synthetic test")["result"] == "ready"


def test_native_and_delegated_issue_share_one_ledger_entry():
    rich = incident_evidence.from_jira(ticket(), CFG)
    simple = impact.Ticket(rich.key, rich.title, rich.created_at, provider="jira", url=rich.url, severity=2)
    rows, notes = impact.fetch({}, [lambda *args: [simple, rich]], T, T + 100)
    assert rows == [rich] and not notes


def test_reverse_audit_keeps_region_gaps_and_separates_alarm_from_detector():
    from boss_engine.vigil.ticket_validation import reconcile
    from boss_engine.vigil.customer_evidence import correlations

    issue = {"key": "DPL-7", "channel": "Manual", "severity": 2, "regions": ["west"],
             "created_at": "2030-01-01T00:00:00Z", "reported_impact": "Data-plane requests timed out.",
             "metric_matches": [{"id": "p1", "reasons": ["shared signal terms payment timeout"]}]}
    finding = {"signal": "pay", "region": "west", "verdict": "confirmed", "kind": "spike",
               "start": issue["created_at"], "end": issue["created_at"], "grafana_url": "https://graphs.example"}
    doc = {"incidents": [issue], "problems": {"new": [{"id": "p1", "findings": [finding]}]}}
    assert correlations(doc) == []
    audit = reconcile(doc, [{"key": "DPL-8", "severity": 2}])
    assert audit["counts"] == {"Detector candidate needs corroboration": 1, "Selected region unverified": 1}
    issue["entity_matches"] = [{"nearby_entities": 1, "rule": "queue"}]
    assert reconcile(doc)["rows"][0]["disposition"] == "Resource threshold corroborated"


def test_multi_region_field_and_partial_duplicate_page():
    config = {**CFG, "fields": {**CFG["fields"], "affected_regions": "areas"}}
    one = ticket()
    one["fields"]["areas"] = [{"value": "west"}, {"value": "north"}]
    assert incident_evidence.from_jira(one, config).region == "west north"
    context = {"scope": {}}
    def search(tool, args):
        rows = [one, ticket("DPL-8")] if args["start_at"] == 0 else [ticket("DPL-8"), ticket("DPL-9")]
        return {"issues": rows, "total": 4}
    assert len(incident_evidence.pages(search, "search", config, T, T + 3600, context)) == 3
    assert any("distinct issues" in n for n in context["source_notes"])


def test_reverse_event_requires_an_observed_bucket_in_the_exact_signal_window():
    from boss_engine.vigil.ticket_validation import event_matches
    ticket = {"window_evidence": [{"from": 10, "to": 20, "positive_series": 2,
                                   "region": "west", "signal": "drops", "composite": True}]}
    event = {"signal": "drops", "region": "west", "first_ts": 2, "last_ts": 31, "peak_ts": 20}
    assert not event_matches(ticket, [event])
    assert not event_matches(ticket, [{**event, "region": "east", "peak_ts": 19}])
    assert event_matches(ticket, [{**event, "peak_ts": 19}])[0]["observed_at"] == [19]


def test_ticket_location_from_configured_resource_type_only():
    cfg = {**CFG, "resource_region_segments": {"service.loadbalancer.": 3}}
    incident_evidence.validate(cfg)
    row = ticket()
    row["fields"]["description"] = "service.db.prod.east.1234567890123456"
    assert not incident_evidence.from_jira(row, cfg).region
    row["fields"]["description"] += " service.loadbalancer.prod.west.1234567890123456"
    assert incident_evidence.from_jira(row, cfg).region == "west"

def test_wrapped_multiselect_values_support_incident_regions_and_noc_attribution():
    cfg = {**CFG, "fields": {"affected_regions": "locations", "impacted_services": "affected"},
           "service_names": ["Data plane"]}
    data = ticket()
    data["fields"].update(locations={"value": ["West", "East"]}, affected={"value": ["Data plane"]})
    issue = incident_evidence.from_jira(data, cfg)
    assert issue.region == "West East"
    assert "Service impacted" in issue.service_roles
