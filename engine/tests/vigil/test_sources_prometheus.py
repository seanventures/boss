"""Vigil Prometheus source: query_range at 5-minute aggregates, label_values, chunking, the
credential rule inherited from the telemetry adapter, aggregates and the push-down rules."""
from __future__ import annotations

import math

import numpy as np
import pytest
import yaml

from boss_engine.services import env_refs, promql_lite as pq
from boss_engine.services.telemetry_connectors import ConnectorCredentialRefused
from boss_engine.vigil.series import SignalMeta
from boss_engine.vigil.sources import pushdown
from boss_engine.vigil.sources.base import SignalQuery, SourceBadQuery, SourceUnreachable
from boss_engine.vigil.sources.prometheus import (
    PrometheusMetricSource, aggregate_query, from_spec, ratio_query,
)

from ._helpers import install

T0 = 1_765_000_200   # step-aligned


def _matrix(result):
    return {"status": "success", "data": {"resultType": "matrix", "result": result}}


@pytest.fixture()
def hosts(monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "prometheus=prom.example.com;grafana=grafana.example.com;"
                       "VIGIL_TEST_PROM_TOKEN=prom.example.com;VIGIL_TEST_GRAFANA_TOKEN=grafana.example.com")
    monkeypatch.setenv("VIGIL_TEST_PROM_TOKEN", "tok-value")


def test_query_range_builds_series_per_region_and_sends_the_named_credential(monkeypatch, hosts):
    def router(path, method, req):
        assert path == "/api/v1/query_range"
        return _matrix([
            {"metric": {"region": "eu-west-1", "service": "api"},
             "values": [[T0, "10"], [T0 + 300, "11"], [T0 + 900, "NaN"]]},
            {"metric": {"region": "na-east-1", "service": "api"}, "values": [[T0 + 600, "7"]]}])
    wire = install(monkeypatch, router)
    src = PrometheusMetricSource("https://prom.example.com", bearer_env="VIGIL_TEST_PROM_TOKEN",
                                 rate_limit_per_s=1000)
    sq = SignalQuery(id="req-rate", query='sum by (region, service) (rate(http_requests_total{region=~"$region"}[$__rate_interval]))',
                     meta=SignalMeta(kind="traffic", direction="down_bad", counter=True),
                     variables={"region": "$__all"})
    got = src.query_range(sq, T0, T0 + 900, 300, dims={"service": "api"})
    assert [s.key.region for s in got] == ["eu-west-1", "na-east-1"]
    eu = got[0]
    assert eu.key.signal == "req-rate" and eu.meta.kind == "traffic" and eu.step_s == 300
    assert eu.t.tolist() == [T0, T0 + 300, T0 + 600, T0 + 900]
    assert eu.v[:2].tolist() == [10.0, 11.0] and np.isnan(eu.v[2]) and np.isnan(eu.v[3])
    call = wire.calls[0]
    q = call["params"]["query"][0]
    assert 'service="api"' in q and "[6m]" in q and "$" not in q
    assert call["params"]["step"] == ["300"]
    assert call["headers"] == {"Authorization": "Bearer tok-value"}


def test_long_ranges_are_chunked_under_the_points_cap(monkeypatch, hosts):
    wire = install(monkeypatch, lambda p, m, r: _matrix([]))
    src = PrometheusMetricSource("https://prom.example.com", max_points_per_query=100,
                                 rate_limit_per_s=1000)
    src.query_range(SignalQuery(id="s", query="up"), T0, T0 + 300 * 1000, 300)
    assert len(wire.calls) == 11
    for c in wire.calls:
        n = (int(c["params"]["end"][0]) - int(c["params"]["start"][0])) // 300 + 1
        assert n <= 100


def test_label_values_for_region_discovery(monkeypatch, hosts):
    from boss_engine.vigil.sources.discovery import discover_regions, guess_region_label

    def router(path, method, req):
        if path.endswith("/label/region/values"):
            assert req["params"]["match[]"] == ['up{job="edge"}']
            return {"status": "success", "data": ["na-east-1", "eu-west-1", "", "test-1"]}
        return {"status": "success", "data": []}
    install(monkeypatch, router)
    src = PrometheusMetricSource("https://prom.example.com", rate_limit_per_s=1000)
    assert discover_regions(src, "region", 'up{job="edge"}', exclude=["^test-"]) == \
        ["eu-west-1", "na-east-1"]
    assert guess_region_label(src, 'up{job="edge"}') == "region"


def test_errors_are_typed_and_unfilled_variables_refused(monkeypatch, hosts):
    install(monkeypatch, lambda p, m, r: {"status": "error", "error": "bad_data: parse error"})
    src = PrometheusMetricSource("https://prom.example.com", rate_limit_per_s=1000)
    with pytest.raises(SourceBadQuery, match="parse error"):
        src.query_range(SignalQuery(id="s", query="up"), T0, T0 + 600, 300)
    with pytest.raises(SourceBadQuery, match="region"):
        src.query_range(SignalQuery(id="s", query='up{region="$region"}'), T0, T0 + 600, 300)

    def down(*a, **k):
        raise SourceUnreachable("prom.example.com: refused")
    from boss_engine.vigil.sources import prometheus
    monkeypatch.setattr(prometheus, "http_json", down)
    with pytest.raises(SourceUnreachable):
        src.label_values("region")


def test_a_credential_never_goes_to_an_unlisted_host(monkeypatch):
    monkeypatch.delenv(env_refs.HOSTS_VAR, raising=False)
    with pytest.raises(ConnectorCredentialRefused):
        PrometheusMetricSource("https://elsewhere.example.net", bearer_env="SOME_TOKEN")
    with pytest.raises(ConnectorCredentialRefused):
        from_spec({"kind": "prometheus", "base_url": "https://x.example.net",
                   "bearer_env": "DATABASE_URL"})


def test_grafana_spec_reaches_prometheus_through_the_datasource_proxy(monkeypatch, hosts):
    wire = install(monkeypatch, lambda p, m, r: _matrix([]))
    src = from_spec({"kind": "grafana", "base_url": "https://grafana.example.com",
                     "prometheus_uid": "prom-1", "rate_limit_per_s": 1000})
    src.query_range(SignalQuery(id="s", query="up"), T0, T0 + 600, 300)
    assert wire.calls[0]["path"] == "/api/datasources/proxy/uid/prom-1/api/v1/query_range"
    assert src.capabilities().promql_pushdown is True


def test_aggregates_rate_before_sum_and_keep_le_for_quantiles():
    lat = aggregate_query("http_request_duration_seconds", SignalMeta(kind="latency", quantile=0.99))
    assert lat == ("histogram_quantile(0.99, sum by (le, region, service) "
                   "(rate(http_request_duration_seconds_bucket[6m])))")
    cnt = aggregate_query("http_requests_total", SignalMeta(kind="traffic", counter=True),
                          matchers='plane="data"', scrape_interval_s=300)
    assert cnt == 'sum by (region, service) (rate(http_requests_total{plane="data"}[20m]))'
    mem = aggregate_query("container_memory_working_set_bytes", SignalMeta(kind="saturation"))
    assert mem.startswith("max by (region, service) (avg_over_time(")
    for expr in (lat, cnt, mem, ratio_query('x{code="5xx"}', "x")):
        pq.parse(expr)          # every aggregate is valid PromQL


def _rate_store():
    """A counter scraped every 60 s at 2 req/s with a reset in the middle."""
    st = pq.Store()
    samples, v = [], 0.0
    for i in range(0, 61):
        v = 0.0 if i == 30 else v + 120.0
        samples.append(((T0 + i * 60) * 1000, v))
    st.add({"__name__": "http_requests_total", "region": "r1", "service": "api"}, samples)
    return st


def test_the_rate_aggregate_handles_a_counter_reset():
    from boss_engine.vigil.sources.floor import evaluate_range

    expr = aggregate_query("http_requests_total", SignalMeta(kind="traffic", counter=True))
    got = evaluate_range(expr, _rate_store(), T0 + 600, T0 + 3600, 300)
    (labels, pts), = got.values()
    assert labels == {"region": "r1", "service": "api"}
    assert all(abs(v - 2.0) < 0.45 for _t, v in pts), pts


def test_pushdown_rules_render_valid_yaml_with_credit_and_weekly_band():
    sigs = [pushdown.PushdownSignal("edge-rps", 'sum by (region) (rate(x{region=~"$region"}[$__rate_interval]))',
                                    SignalMeta(kind="traffic")),
            pushdown.PushdownSignal("p99", aggregate_query("lat", SignalMeta(kind="latency", quantile=0.99)),
                                    SignalMeta(kind="latency", quantile=0.99))]
    text = pushdown.render_rules_yaml(sigs, weeks=4, z_open=4)
    assert "grafana/promql-anomaly-detection" in text and "Apache-2.0" in text
    doc = yaml.safe_load(text)
    sel = doc["groups"][0]["rules"]
    assert [r["labels"]["anomaly_name"] for r in sel] == ["edge-rps", "p99"]
    assert sel[0]["labels"]["anomaly_type"] == "requests" and sel[1]["labels"]["anomaly_type"] == "latency"
    assert "$" not in sel[0]["expr"] and 'region=~".+"' in sel[0]["expr"]
    records = [r["record"] for r in doc["groups"][1]["rules"]]
    for name in pushdown.RECORDED + pushdown.RECORDED_WEEKLY:
        assert name in records
    med = next(r for r in doc["groups"][1]["rules"] if r["record"] == "anomaly:wk:median4w")
    assert all(f"offset {w}w" in med["expr"] for w in range(1, 5))
    for r in sel:
        pq.parse(r["expr"])
    with pytest.raises(ValueError):
        pushdown.render_rules([pushdown.PushdownSignal('bad"id', "up")])


def test_pushdown_reads_recorded_series_or_falls_back(monkeypatch, hosts):
    recorded = {"anomaly:level": 5.0, "anomaly:upper_band": 7.0, "anomaly:lower_band": 3.0,
                "anomaly:wk:z": 0.5, "anomaly:wk:breach": 0.0}

    def with_rules(path, method, req):
        q = req["params"]["query"][0]
        name = q.split("{")[0]
        if name in recorded:
            assert 'anomaly_name="edge-rps"' in q and 'region="eu-west-1"' in q
            return _matrix([{"metric": {"__name__": name, "anomaly_name": "edge-rps",
                                        "region": "eu-west-1"},
                             "values": [[T0, str(recorded[name])]]}])
        return _matrix([{"metric": {"region": "eu-west-1"}, "values": [[T0, "5"]]}])
    install(monkeypatch, with_rules)
    src = PrometheusMetricSource("https://prom.example.com", rate_limit_per_s=1000)
    sq = SignalQuery(id="edge-rps", query="sum by (region) (rate(x[5m]))")
    got = pushdown.query_pushdown(src, sq, T0, T0 + 300, 300, {"region": "eu-west-1"})
    assert got.pushed_down and got.level[0].v[0] == 5.0 and got.upper[0].v[0] == 7.0
    assert got.level[0].key.region == "eu-west-1" and got.level[0].key.labels == ()

    install(monkeypatch, lambda p, m, r: _matrix([]) if "anomaly:" in r["params"]["query"][0]
            else _matrix([{"metric": {"region": "eu-west-1"}, "values": [[T0, "5"]]}]))
    fb = pushdown.query_pushdown(src, sq, T0, T0 + 300, 300, {"region": "eu-west-1"})
    assert not fb.pushed_down and "not installed" in fb.fallback_reason and fb.level[0].v[0] == 5.0
