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
HOSTS = {"id": "vss_hosts0001", "name": "Hosts", "version": 1, "region_variable": "region",
         "region_label": "region", "dashboard_uid": "hosts",
         "signals": [{"id": "rps", "title": "Requests", "datasource": {},  # the same query
                      "query": "sum(rate(http_requests_total{region=~\"$region\"}[5m]))"},
                     {"id": "errors", "title": "Node errors", "datasource": {},  # an id clash
                      "query": "sum(rate(node_errors_total[5m]))"},
                     {"id": "cpu", "title": "CPU", "datasource": {},
                      "query": "avg(node_cpu_busy)"}]}


def test_the_union_reads_each_query_once_and_keeps_every_set():
    signals, sections = union_signals([GW, HOSTS])
    assert [s["id"] for s in signals] == ["rps", "errors", "errors__2", "cpu"]
    by = {s["id"]: s for s in signals}
    assert by["rps"]["set_ids"] == ["vss_gateway01", "vss_hosts0001"]
    assert by["errors__2"]["query"] == "sum(rate(node_errors_total[5m]))"
    assert by["cpu"]["region_variable"] == "region"
    assert [(s["name"], s["signals"]) for s in sections] == [
        ("API GW · DP", ["rps", "errors"]), ("Hosts", ["rps", "errors__2", "cpu"])]


DC = {**HOSTS, "id": "vss_dc0000001", "name": "Datacenters", "region_variable": "dc",
      "region_label": "datacenter"}


def test_a_signal_query_uses_its_own_sets_region_variable():
    signals, _ = union_signals([GW, DC])
    by = {s["id"]: s for s in signals}
    # Another region variable is another signal (it is read with other dims), never merged.
    assert by["rps__2"]["set_ids"] == ["vss_dc0000001"] and by["rps"]["set_ids"] == ["vss_gateway01"]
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



def test_the_same_query_with_other_lines_stays_two_signals_each_judged_by_its_own():
    """Review blocker: the dedup merged signals across dashboards and dropped one dashboard's
    thresholds. Same query, different Sev lines: two signals, each with its own lines, each in
    its own dashboard's section; the same query with the same lines is still read once."""
    q = "histogram_quantile(0.99, sum by (le) (rate(latency_bucket[5m])))"
    a = {"id": "vss_strict001", "name": "Strict", "version": 1, "dashboard_uid": "s",
         "signals": [{"id": "p99", "title": "p99", "datasource": {}, "query": q, "kind": "latency",
                      "threshold": {"sev2": 0.5, "sev3": 0.3, "direction": "up"}}]}
    b = {**a, "id": "vss_lenient01", "name": "Lenient", "dashboard_uid": "l",
         "signals": [{**a["signals"][0], "threshold": {"sev2": 2.0, "sev3": 1.0,
                                                       "direction": "up"}}]}
    signals, sections = union_signals([a, b])
    assert [(s["id"], s["threshold"]["sev2"]) for s in signals] == [("p99", 0.5), ("p99__2", 2.0)]
    assert [x["signals"] for x in sections] == [["p99"], ["p99__2"]]
    same, _ = union_signals([a, {**a, "id": "vss_copy00001", "name": "Copy"}])
    assert len(same) == 1 and same[0]["set_ids"] == ["vss_strict001", "vss_copy00001"]
    # Each is detected against its own lines: the threshold detector reads the signal's meta.
    from boss_engine.vigil.pipeline import signal_query

    metas = [signal_query(s, "eu-west-1", {"variables": {}}).meta for s in signals]
    assert [(m.sev2, m.sev3) for m in metas] == [(0.5, 0.3), (2.0, 1.0)]
    # A finding on each lands in its own dashboard's section.
    f = lambda fid, sig: {"id": fid, "kind": "threshold", "direction": "up", "sev": 2,  # noqa: E731
                          "line": 1.0, "duration_s": 600, "start": 100, "end": 700,
                          "severity": 90, "key": {"signal": sig, "region": "eu-west-1"}}
    doc = _doc({"signal_sets": sections, "signals": signals, "regions": []},
               [f("f1", "p99"), f("f2", "p99__2"), f("f3", "p99__2")])
    assert [(x["name"], x["findings"]) for x in doc["signal_set_sections"]] == [
        ("Strict", 1), ("Lenient", 2)]
