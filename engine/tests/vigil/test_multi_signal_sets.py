"""A task reviews several signal sets (dashboards) at once (v1.5.3): the operator needed five
tasks for the reports they wanted. The pipeline reads the union of the signals, each query once;
the report adds a section per dashboard; a task saved with the single field reads as a list."""
from __future__ import annotations

import pytest

from boss_engine.vigil import pipeline as pl
from boss_engine.vigil import report as rp
from boss_engine.vigil.tasks import TaskError, set_ids_of, union_signals

GW = {"id": "vss_gateway01", "name": "API GW · DP", "version": 3, "region_variable": "region",
      "region_label": "region", "dashboard_uid": "gw",
      "signals": [{"id": "rps", "query": "sum(rate(http_requests_total{region=~\"$region\"}[5m]))"},
                  {"id": "errors", "query": "sum(rate(http_5xx_total[5m]))"}]}
HOSTS = {"id": "vss_hosts0001", "name": "Hosts", "version": 1, "region_variable": "dc",
         "region_label": "datacenter", "dashboard_uid": "hosts",
         "signals": [{"id": "rps", "title": "Requests", "datasource": {},  # the same query
                      "query": "sum(rate(http_requests_total{region=~\"$region\"}[5m]))"},
                     {"id": "errors", "title": "Node errors", "datasource": {},  # an id clash
                      "query": "sum(rate(node_errors_total[5m]))"},
                     {"id": "cpu", "title": "CPU", "datasource": {},
                      "query": "avg(node_cpu_busy)"}]}


def test_the_union_reads_each_query_once_and_keeps_every_set():
    signals, sections = union_signals([GW, HOSTS])
    assert [s["id"] for s in signals] == ["rps", "errors", "errors~2", "cpu"]
    by = {s["id"]: s for s in signals}
    assert by["rps"]["set_ids"] == ["vss_gateway01", "vss_hosts0001"]
    assert by["errors~2"]["query"] == "sum(rate(node_errors_total[5m]))"
    # Each signal keeps its own dashboard's region variable and label.
    assert by["cpu"]["region_variable"] == "dc" and by["cpu"]["region_label"] == "datacenter"
    assert by["errors"]["region_label"] == "region"
    assert [(s["name"], s["signals"]) for s in sections] == [
        ("API GW · DP", ["rps", "errors"]), ("Hosts", ["rps", "errors~2", "cpu"])]


def test_a_signal_query_uses_its_own_sets_region_variable():
    signals, _ = union_signals([GW, HOSTS])
    cpu = next(s for s in signals if s["id"] == "cpu")
    sq = pl.signal_query(cpu, "eu-west-1", {"region_variable": "region",
                                           "variables": {"dc": "$__all"}})
    assert sq.variables["dc"] == "eu-west-1" and sq.region_label == "datacenter"


def test_a_single_set_task_reads_as_a_list():
    assert set_ids_of({"signal_set_id": "vss_a"}) == ["vss_a"]
    assert set_ids_of({"signal_set_ids": ["vss_a", "vss_b", "vss_a"]}) == ["vss_a", "vss_b"]
    assert set_ids_of({"signal_set_ids": ["vss_b"], "signal_set_id": "vss_a"}) == ["vss_b"]
    assert set_ids_of({}) == []
    with pytest.raises(TaskError):
        set_ids_of({"signal_set_ids": "vss_a"})


def _doc(scope, findings):
    return rp.build(task={"id": "t", "name": "Weekly"}, period=(0, 7 * 86400), version=1,
                    generated_at=0, expires_at="2027-01-01T00:00:00Z", scope=scope, coverage=[],
                    health={"fleet": {"grade": "Watch", "score": 80}}, heatmap={},
                    availability_history={}, problems=[], resolved=[], findings=findings,
                    verdicts={}, sparklines={})


def test_the_report_has_a_section_per_dashboard_only_when_there_are_several():
    signals, sections = union_signals([GW, HOSTS])
    f = {"id": "f1", "kind": "threshold", "direction": "up", "sev": 2, "line": 1.0,
         "duration_s": 600, "start": 100, "end": 700, "severity": 90,
         "key": {"signal": "cpu", "region": "eu-west-1", "service": "host"}}
    doc = _doc({"signal_sets": sections, "signals": signals, "regions": []}, [f])
    by = {s["name"]: s for s in doc["signal_set_sections"]}
    assert by["Hosts"]["findings"] == 1 and by["Hosts"]["regions"] == ["eu-west-1"]
    assert by["Hosts"]["breaches"] == {"sev2": 1, "sev3": 0}
    assert by["API GW · DP"]["findings"] == 0
    from boss_engine.vigil.render import confluence, html, markdown
    for out in (html.render(doc), markdown.render(doc), confluence.render(doc)):
        assert "By dashboard" in out and "Hosts" in out
    one = _doc({"signal_sets": sections[:1], "regions": []}, [f])
    assert one["signal_set_sections"] == []
    assert "By dashboard" not in html.render(one)
