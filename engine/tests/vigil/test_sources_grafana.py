"""Vigil Grafana source: /api/ds/query for any datasource, frames -> Series, dashboards and
library panels through the API, label values through the datasource proxy."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from boss_engine.services import env_refs
from boss_engine.services.telemetry_connectors import ConnectorCredentialRefused
from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil.sources.base import SignalQuery, SourceBadQuery
from boss_engine.vigil.sources.grafana import (
    GrafanaMetricSource, dashboard_uid_from_url, frames_to_series, from_spec,
)

from ._helpers import install

T0 = 1_765_000_200
FIX = Path(__file__).parent / "fixtures" / "dashboards"


@pytest.fixture(autouse=True)
def hosts(monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "VIGIL_TEST_GRAFANA_TOKEN=grafana.example.com")
    monkeypatch.setenv("VIGIL_TEST_GRAFANA_TOKEN", "glsa-value")


def _frame(labels, ts, vals, name=None):
    return {"schema": {"name": name, "fields": [{"name": "Time", "type": "time"},
                                                 {"name": "Value", "type": "number", "labels": labels}]},
            "data": {"values": [[t * 1000 for t in ts], vals]}}


def _src(**kw):
    return GrafanaMetricSource("https://grafana.example.com", datasource_uid="prom-1",
                               bearer_env="VIGIL_TEST_GRAFANA_TOKEN", rate_limit_per_s=1000, **kw)


def test_ds_query_sends_a_range_target_and_reads_frames(monkeypatch):
    def router(path, method, req):
        assert path == "/api/ds/query" and method == "POST"
        return {"results": {"A": {"frames": [
            _frame({"region": "eu-west-1", "service": "api"}, [T0, T0 + 300], [1.5, None]),
            _frame({"region": "na-east-1", "service": "api"}, [T0 + 300], [2.0])]}}}
    wire = install(monkeypatch, router)
    sq = SignalQuery(id="rps", query='sum by (region, service) (rate(x{region=~"$region"}[$__rate_interval]))',
                     variables={"region": ["eu-west-1", "na-east-1"]})
    got = _src().query_range(sq, T0, T0 + 300, 300, dims={"service": "api"})
    assert [s.key.region for s in got] == ["eu-west-1", "na-east-1"]
    assert got[0].v[0] == 1.5 and np.isnan(got[0].v[1]) and got[1].v[1] == 2.0
    body = wire.calls[0]["body"]
    tgt = body["queries"][0]
    assert tgt["datasource"] == {"uid": "prom-1", "type": "prometheus"}
    assert tgt["range"] is True and tgt["intervalMs"] == 300_000
    assert 'service="api"' in tgt["expr"] and "$" not in tgt["expr"]
    assert body["from"] == str(T0 * 1000) and body["to"] == str((T0 + 300) * 1000)
    assert wire.calls[0]["headers"]["Authorization"] == "Bearer glsa-value"


def test_cloudwatch_target_passes_through_with_region_dimension(monkeypatch):
    wire = install(monkeypatch, lambda p, m, r: {"results": {"A": {"frames": [
        _frame({"LoadBalancer": "app/edge/abc123"}, [T0], [120.0], name="RequestCount")]}}})
    doc = json.loads((FIX / "cloudwatch_aws.json").read_text())
    draft = gi.import_dashboard(doc).signals[0]
    sq = SignalQuery(id=draft.id, query=draft.query, meta=draft.to_meta(),
                     datasource=draft.datasource, target=draft.target,
                     variables={"lb": "app/edge/abc123"})
    src = GrafanaMetricSource("https://grafana.example.com", datasource_uid="cw-prod",
                              datasource_type="cloudwatch", rate_limit_per_s=1000)
    with pytest.raises(SourceBadQuery, match="region"):
        src.query_range(sq, T0, T0 + 300, 300)          # $region has no value yet
    got = src.query_range(sq, T0, T0 + 300, 300, dims={"region": "eu-west-1"})
    tgt = wire.calls[0]["body"]["queries"][0]
    assert tgt["region"] == "eu-west-1" and tgt["dimensions"] == {"LoadBalancer": "app/edge/abc123"}
    assert "query" not in tgt
    assert tgt["namespace"] == "AWS/ApplicationELB" and tgt["metricName"] == "RequestCount"
    assert tgt["datasource"]["type"] == "cloudwatch" and "expr" not in tgt
    assert got[0].v[0] == 120.0 and got[0].key.labels == (("LoadBalancer", "app/edge/abc123"),)
    assert got[0].key.region == "eu-west-1"


def test_a_query_error_in_the_frame_is_a_bad_query(monkeypatch):
    install(monkeypatch, lambda p, m, r: {"results": {"A": {"error": "parse error: unexpected }",
                                                            "status": 400}}})
    with pytest.raises(SourceBadQuery, match="parse error"):
        _src().query_range(SignalQuery(id="s", query="up"), T0, T0 + 300, 300)


def test_wide_frames_and_unlabelled_fields():
    resp = {"results": {"A": {"frames": [{"schema": {"fields": [
        {"name": "time", "type": "time"}, {"name": "orders", "type": "number"},
        {"name": "refunds", "type": "number"}]},
        "data": {"values": [[T0 * 1000], [10], [1]]}}]}}}
    got = frames_to_series(SignalQuery(id="biz"), resp, T0, T0, 300)
    assert sorted(s.key.labels for s in got) == [(("series", "orders"),), (("series", "refunds"),)]


def test_dashboards_and_library_panels_come_from_the_api(monkeypatch):
    lib_model = {"type": "timeseries", "title": "Control-plane request rate",
                 "datasource": {"type": "prometheus", "uid": "prom1"},
                 "targets": [{"refId": "A", "expr": "sum(rate(apiserver_request_total[5m]))"}]}
    doc = json.loads((FIX / "prometheus_service.json").read_text())

    def router(path, method, req):
        if path == "/api/dashboards/uid/svc-overview":
            return {"dashboard": doc, "meta": {"slug": "svc"}}
        if path == "/api/library-elements/lib-cp-rate":
            return {"result": {"uid": "lib-cp-rate", "model": lib_model}}
        if path.startswith("/api/library-elements/"):
            from boss_engine.vigil.sources.base import SourceBadQuery as Missing
            raise Missing("404")
        if path == "/api/search":
            return [{"uid": "svc-overview", "title": "Service overview", "url": "/d/svc-overview/x"}]
        raise AssertionError(path)
    install(monkeypatch, router)
    src = _src()
    assert dashboard_uid_from_url("https://grafana.example.com/d/svc-overview/service?orgId=1") == "svc-overview"
    dash = src.fetch_dashboard("https://grafana.example.com/d/svc-overview/service?orgId=1")
    res = gi.import_dashboard(dash, library_resolver=src.fetch_library_panel)
    cp = next(s for s in res.signals if s.id == "control-plane-request-rate")
    assert cp.plane == "control" and cp.kind == "traffic" and not cp.needs_review
    assert res.unresolved_library_panels == ["lib-missing"]
    assert src.search_dashboards("svc")[0]["uid"] == "svc-overview"


def test_label_values_through_the_proxy_and_refused_for_non_prometheus(monkeypatch):
    wire = install(monkeypatch, lambda p, m, r: {"status": "success", "data": ["b", "a"]})
    assert _src().label_values("region") == ["a", "b"]
    assert wire.calls[0]["path"] == "/api/datasources/proxy/uid/prom-1/api/v1/label/region/values"
    loki = GrafanaMetricSource("https://grafana.example.com", datasource_uid="l", datasource_type="loki")
    with pytest.raises(SourceBadQuery):
        loki.label_values("region")


def test_grafana_credential_rule(monkeypatch):
    monkeypatch.delenv(env_refs.HOSTS_VAR, raising=False)
    with pytest.raises(ConnectorCredentialRefused):
        from_spec({"base_url": "https://grafana.example.com", "bearer_env": "VIGIL_TEST_GRAFANA_TOKEN",
                   "datasource_uid": "x"})
