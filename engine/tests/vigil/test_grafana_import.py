"""Grafana dashboard JSON -> Vigil signals: four realistic dashboards (Prometheus, Loki,
CloudWatch, mixed), the region variable, the rules-only classification and re-import diff."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from boss_engine.vigil import grafana_import as gi

FIX = Path(__file__).parent / "fixtures" / "dashboards"
LIB = {"lib-cp-rate": {"type": "timeseries", "title": "Control-plane request rate",
                       "datasource": {"type": "prometheus", "uid": "prom1"},
                       "fieldConfig": {"defaults": {"unit": "reqps"}},
                       "targets": [{"refId": "A", "expr": "sum by (cluster) (rate(apiserver_request_total[5m]))"}]}}


def load(name):
    return json.loads((FIX / name).read_text())


def by_id(res):
    return {s.id: s for s in res.signals}


def test_prometheus_dashboard_rows_library_panels_and_region_variable():
    res = gi.import_dashboard(load("prometheus_service.json"), library_resolver=LIB.get)
    s = by_id(res)
    assert res.uid == "svc-overview"
    # $cluster is the region dimension, its values are regions to discover
    assert res.region_variable == "cluster" and res.region_label == "cluster"
    assert res.region_values == ["c-east", "c-west", "c-north"]
    assert res.region_match == 'up{job="api"}'
    # ${DS_PROMETHEUS} resolved from __inputs
    assert s["request-rate"].datasource == {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}
    expect = {
        "request-rate": ("traffic", "down_bad", "reqps", None),
        "error-ratio": ("errors", "up_bad", "percentunit", None),
        "latency-a": ("latency", "up_bad", "s", 0.99),
        "latency-b": ("latency", "up_bad", "s", 0.5),
        "availability-probe": ("availability", "down_bad", "percentunit", None),
        "cpu-usage": ("saturation", "up_bad", "percentunit", None),          # collapsed row
        "memory-working-set": ("saturation", "up_bad", "bytes", None),
        "kafka-consumer-lag": ("queue", "up_bad", "short", None),
        "control-plane-request-rate": ("traffic", "down_bad", "reqps", None),  # library panel
    }
    for sid, (kind, direction, unit, q) in expect.items():
        d = s[sid]
        assert (d.kind, d.direction, d.unit, d.quantile) == (kind, direction, unit, q), sid
        assert not d.needs_review and d.confidence >= 0.75, (sid, d.reasons)
    assert s["control-plane-request-rate"].plane == "control"
    assert s["request-rate"].counter and not s["memory-working-set"].counter
    assert s["error-ratio"].thresholds[0]["value"] == 0.05
    assert "latency-c" not in s                          # hidden target skipped
    assert s["cache-weirdness"].needs_review and s["cache-weirdness"].kind == "other"
    lib = s["unresolvable-library-panel"]
    assert lib.needs_review and "could not be resolved" in lib.reasons[0]
    assert res.unresolved_library_panels == ["lib-missing"]
    assert "runbook" not in s                            # text panel


def test_unresolved_library_panels_without_a_resolver():
    res = gi.import_dashboard(load("prometheus_service.json"))
    assert sorted(res.unresolved_library_panels) == ["lib-cp-rate", "lib-missing"]
    assert len(res.needs_review) == 3


def test_loki_dashboard():
    res = gi.import_dashboard(load("loki_logs.json"))
    s = by_id(res)
    assert res.region_variable == "region"
    assert res.region_values == ["eu-west-1", "na-east-1", "ap-south-1"]    # custom variable
    assert s["error-log-lines-per-second"].kind == "errors"
    assert s["log-volume"].kind == "traffic" and s["log-volume"].direction == "down_bad"
    assert s["timeouts-in-logs"].kind == "errors"
    assert all(d.datasource["type"] == "loki" for d in res.signals)
    assert "raw-logs" not in s                                               # logs panel


def test_cloudwatch_dashboard():
    res = gi.import_dashboard(load("cloudwatch_aws.json"))
    s = by_id(res)
    assert res.region_variable == "region" and res.region_values == ["na-east-1", "eu-west-1"]
    assert s["alb-requests"].query == "AWS/ApplicationELB/RequestCount Sum {LoadBalancer=$lb}"
    assert (s["alb-requests"].kind, s["alb-requests"].counter) == ("traffic", True)
    assert s["alb-5xx"].kind == "errors"
    assert (s["target-response-time-p99"].kind, s["target-response-time-p99"].quantile) == ("latency", 0.99)
    assert s["healthy-hosts"].kind == "availability" and s["healthy-hosts"].direction == "down_bad"
    assert s["orders-queue-depth"].kind == "queue"
    assert s["db-cpu"].kind == "saturation"
    assert not res.needs_review
    assert s["alb-requests"].target["metricName"] == "RequestCount"


def test_mixed_dashboard_old_rows_layout_and_expressions():
    res = gi.import_dashboard(load("mixed_overview.json"))     # API envelope
    s = by_id(res)
    assert res.uid == "mixed-ops" and res.region_variable == "dc" and res.region_values == ["dc1", "dc2"]
    a, b = s["edge-traffic-and-errors-a"], s["edge-traffic-and-errors-b"]
    assert (a.kind, a.datasource["type"]) == ("traffic", "prometheus")
    assert (b.kind, b.datasource["type"]) == ("errors", "loki")
    assert any(x["reason"].startswith("__expr__") for x in res.skipped)
    p95 = s["edge-p95-latency"]
    assert (p95.kind, p95.quantile, p95.unit, p95.datasource["type"]) == ("latency", 0.95, "ms", "prometheus")
    assert p95.thresholds[0]["value"] == 250
    assert s["backend-queue-backlog"].kind == "queue" and not s["backend-queue-backlog"].needs_review
    assert s["legacy-graphite-thing"].needs_review
    restarts = s["pod-restarts"]
    assert restarts.needs_review and any("namespace" in r for r in restarts.reasons)
    assert s["orders-per-minute-warehouse"].kind == "business"


@pytest.mark.parametrize("title,query,unit,kind,direction", [
    ("p99", "histogram_quantile(0.99, sum by (le) (rate(x_bucket[5m])))", None, "latency", "up_bad"),
    ("Response time", "avg(x)", "ms", "latency", "up_bad"),
    ("5xx", 'sum(rate(x{status=~"5.."}[5m]))', None, "errors", "up_bad"),
    ("Up", "up", None, "availability", "down_bad"),
    ("Probe", "probe_success", None, "availability", "down_bad"),
    ("Throughput", "sum(rate(x_total[5m]))", None, "traffic", "down_bad"),
    ("Mem", "x", "bytes", "saturation", "up_bad"),
    ("CPU", "rate(node_cpu_seconds_total[5m])", None, "saturation", "up_bad"),
    ("Backlog", "jobs_waiting", None, "queue", "up_bad"),
    ("Lag", "consumer_lag_seconds", "s", "queue", "up_bad"),
    ("Mystery", "foo_bar", None, "other", "both"),
])
def test_classification_rules(title, query, unit, kind, direction):
    c = gi.classify(title, query, unit, "prometheus")
    assert (c.kind, c.direction) == (kind, direction)


def test_reimport_diff_added_changed_removed():
    old = gi.import_dashboard(load("prometheus_service.json"), library_resolver=LIB.get).signals
    new = copy.deepcopy(load("prometheus_service.json"))
    panels = new["panels"]
    panels[:] = [p for p in panels if p.get("id") != 4]                       # removed
    rr = next(p for p in panels if p.get("id") == 1)
    rr["title"] = "Requests per second"                                       # renamed, same query
    er = next(p for p in panels if p.get("id") == 2)
    er["targets"][0]["expr"] = er["targets"][0]["expr"].replace("[5m]", "[10m]")  # changed query
    panels.append({"id": 50, "type": "timeseries", "title": "Disk usage", "datasource": {"type": "prometheus", "uid": "${DS_PROMETHEUS}"},
                   "fieldConfig": {"defaults": {"unit": "percent"}},
                   "targets": [{"refId": "A", "expr": "max by (cluster) (disk_used_ratio)"}]})   # added
    d = gi.diff([s.as_dict() for s in old], new, library_resolver=LIB.get)
    assert [s.id for s in d.added] == ["disk-usage"]
    assert [s.id for s in d.removed] == ["availability-probe"]
    changed = {c["id"]: c for c in d.changed}
    assert changed["request-rate"]["new_id"] == "requests-per-second"
    assert changed["request-rate"]["fields"] == ["id", "title"]
    assert changed["error-ratio"]["fields"] == ["query"]
    assert "memory-working-set" in d.unchanged
    same = gi.diff(old, load("prometheus_service.json"), library_resolver=LIB.get)
    assert same.empty


def test_inputs_from_upload_api_envelope_and_mcp():
    raw = (FIX / "loki_logs.json").read_bytes()
    assert gi.load_dashboard_bytes(raw)["uid"] == "logs-errors"
    env = {"dashboard": json.loads(raw), "meta": {}}
    assert gi.unwrap(env)["uid"] == "logs-errors"
    mcp = {"output": {"content": [{"type": "text", "text": json.dumps(env)}]}}
    assert gi.dashboard_from_mcp(mcp)["uid"] == "logs-errors"
    with pytest.raises(ValueError):
        gi.unwrap(b"{not json")
    with pytest.raises(ValueError):
        gi.unwrap({"foo": 1})


def test_region_variable_names_are_configurable():
    res = gi.import_dashboard(load("prometheus_service.json"), region_variables=("stamp",))
    assert res.region_variable is None
    assert next(v for v in res.variables if v.name == "cluster").dimension is None


# --------------------------------------------------------------------------- #
# Hostile dashboards
# --------------------------------------------------------------------------- #


def _panel(i, title="Same title"):
    return {"id": i, "type": "timeseries", "title": title,
            "datasource": {"type": "prometheus", "uid": "p"},
            "targets": [{"refId": "A", "expr": "sum(rate(http_requests_total[5m]))"}]}


def test_many_panels_with_one_title_get_unique_ids_in_linear_time():
    import time

    dash = {"title": "t", "panels": [_panel(i) for i in range(2000)]}
    t0 = time.perf_counter()
    res = gi.import_dashboard(dash)
    assert time.perf_counter() - t0 < 5
    ids = [s.id for s in res.signals]
    assert len(set(ids)) == 2000 and ids[:3] == ["same-title", "same-title-2", "same-title-3"]
    # a literal "same-title-2" panel elsewhere still gets its own id
    mixed = gi.import_dashboard({"title": "t", "panels": [_panel(1), _panel(2, "Same title 2"),
                                                          _panel(3)]})
    assert [s.id for s in mixed.signals] == ["same-title", "same-title-2", "same-title-3"]


def test_panel_cap_is_named():
    dash = {"title": "t", "panels": [_panel(i) for i in range(gi.MAX_PANELS + 1)]}
    with pytest.raises(ValueError, match=f"more than {gi.MAX_PANELS} panels"):
        gi.import_dashboard(dash)
    nested = {"title": "t", "panels": [{"type": "row", "title": "r",
                                        "panels": [_panel(i) for i in range(30)]}]}
    with pytest.raises(ValueError, match="more than 20 panels"):
        gi.import_dashboard(nested, max_panels=20)


def test_library_lookup_cap_is_named():
    calls = []
    lib = [{"id": i, "title": f"l{i}", "libraryPanel": {"uid": f"u{i}"}}
           for i in range(gi.MAX_LIBRARY_LOOKUPS + 5)]
    with pytest.raises(ValueError, match=f"more than {gi.MAX_LIBRARY_LOOKUPS} library-panel"):
        gi.import_dashboard({"title": "t", "panels": lib},
                            library_resolver=lambda uid: calls.append(uid) or None)
    assert len(calls) == gi.MAX_LIBRARY_LOOKUPS


def test_deep_nesting_is_a_value_error():
    deep: dict = {"type": "row", "title": "r", "panels": []}
    cur = deep
    for _ in range(5000):
        nxt = {"type": "row", "title": "r", "panels": []}
        cur["panels"].append(nxt)
        cur = nxt
    with pytest.raises(ValueError, match="nested too deeply"):
        gi.import_dashboard({"title": "t", "panels": [deep]}, max_panels=10**6)
    text = '{"title": "t", "panels": ' + "[" * 100_000 + "]" * 100_000 + "}"
    with pytest.raises(ValueError):
        gi.import_dashboard(text)
