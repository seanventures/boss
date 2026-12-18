"""The Vigil pipeline's steps on a local run folder, without a database: the demo fleet served
from memory (the same promql_lite evaluation as the BOSS floor), collected per region, detected,
grouped, graded, validated and rendered."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil import pipeline as pl
from boss_engine.vigil.demo import demo_dashboard, plan, regions_catalogue
from boss_engine.vigil.demo.score import score_run
from boss_engine.vigil.regions import order
from boss_engine.vigil.settings import VigilSettings
from boss_engine.vigil.store import LocalStore, RunFolder, run_prefix

from ._demo_memory import MemorySource, demo_store

END = 1_765_411_200
REGIONS = ("na-east-1", "eu-west-1", "ap-south-1", "sa-east-1", "na-west-1")


@pytest.fixture(scope="module")
def demo():
    p = plan(END, regions=REGIONS, services=("nginx-edge",))
    return p, demo_store(p)


def _scope(p, regions=None):
    imp = gi.import_dashboard(demo_dashboard())
    regs = order([r for r in regions_catalogue() if r["key"] in (regions or p.regions)])
    start, end = pl.period_ending(END, 7 * 86400)
    return {"task": {"id": "vt_demo", "name": "Demo weekly", "version": 1},
            "period": {"start": start, "end": end}, "step_s": 300, "baseline_weeks": 4,
            "signals": [s.as_dict() for s in imp.signals],
            "variables": {v.name: "$__all" for v in imp.variables},
            "region_variable": imp.region_variable, "region_label": "region",
            "service_label": "service", "regions": regs, "groups": pl.groups_of(regs),
            "topology": {}, "health_model": {"skills": []}, "report_version": 1}


def _folder(tmp_path, name="vr_1"):
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    return RunFolder(LocalStore(tmp_path), run_prefix("org", "vt_demo", "p1", name), run_id=name,
                     org_id="org", task_id="vt_demo", period="p1", created_at=now,
                     expires_at=now)


def _run(folder, scope, source, settings):
    folder.put("scope.json", pl.dumps(scope))
    covs = []
    for r in scope["regions"]:
        got = pl.collect_region(r, scope, source, sleep=lambda _s: None)
        if got["coverage"]["status"] != "collected":
            covs.append(pl.not_collected(folder, r, got["coverage"]["reason"] or "no data"))
            continue
        det = pl.detect_region(r, got["series"], got["baseline"], settings)
        hl = pl.region_health(got["series"], got["baseline"], det["findings"], settings, scope)
        covs.append(pl.write_region(folder, r["key"], got, det, hl))
    fan = pl.fan_in(folder, scope, settings)
    val = pl.validate(folder, scope, settings)
    pl.impact(folder, scope)
    out = pl.render(folder, scope, version=1, expires_at="2026-12-31T00:00:00Z",
                    generated_at=END + 3600)
    return covs, fan, val, out


def test_the_pipeline_finds_the_leak_as_one_problem_and_not_the_scrape_gap(tmp_path, demo):
    p, store = demo
    scope = _scope(p)
    settings = VigilSettings()
    folder = _folder(tmp_path)
    covs, fan, val, out = _run(folder, scope, MemorySource(store), settings)
    assert all(c["status"] == "collected" for c in covs)
    assert fan["regions_not_collected"] == 0
    assert all(c["series"] == 7 for c in covs)          # 7 signals, one service
    findings = pl.read_jsonl(folder, "findings.jsonl")
    verdicts = {v["finding_id"]: v for v in pl.read_jsonl(folder, "validation.jsonl")}
    sc = score_run(findings, verdicts, [lab.as_dict() for lab in p.labels])
    by = {lab["id"]: lab for lab in sc["labels"]}
    for reg in ("na-east-1", "eu-west-1", "ap-south-1", "sa-east-1"):
        assert by[f"leak-{reg}"]["findings"], reg
    gap = by["edge-scrape-gap-na-west-1"]
    assert all(f["verdict"] in ("rejected", "inconclusive") for f in gap["findings"])
    doc = pl.read_json(folder, "report/v1.json")
    leak_ids = {f["id"] for lab in sc["labels"] if lab["type"] == "memory_leak"
                for f in lab["findings"]}
    cards = [c for k in ("new", "ongoing", "recurring") for c in doc["problems"][k]]
    holding = [c for c in cards if leak_ids & {f["id"] for f in c["findings"]}]
    assert len(holding) == 1 and {"na-east-1", "eu-west-1", "ap-south-1", "sa-east-1"} <= \
        set(holding[0]["regions"])
    assert holding[0]["sparkline"]["t"] and holding[0]["sparkline"]["window"]
    # grades for the fleet, the groups and each region; the heatmap is regions x days
    assert doc["fleet"]["grade"] in ("Healthy", "Watch", "At risk", "Unhealthy", "Unknown")
    assert {g["name"] for g in doc["groups"]} >= {"Highest traffic"}
    assert len(doc["heatmap"]["days"]) == 7 and len(doc["heatmap"]["rows"]) == len(REGIONS)
    # every grade says why, in the JSON and the page
    assert doc["fleet"]["why"] and all(g["why"] for g in doc["groups"])
    assert all(r["why"] for r in doc["regions"])
    assert isinstance(doc["notices"], list)
    html = folder.store.read(f"{folder.prefix}/report/v1.html").decode()
    assert "<th>Why</th>" in html
    assert html.startswith("<!doctype html>") and "<svg" in html and "<script" not in html
    assert "prefers-color-scheme:dark" in html and "kept until" in html
    md = folder.store.read(f"{folder.prefix}/report/v1.md").decode()
    assert md.startswith("# Demo weekly · v1") and "## Fleet health" in md
    xml = folder.store.read(f"{folder.prefix}/report/v1.confluence.xml").decode()
    assert 'ac:name="status"' in xml and "<script" not in xml


def test_the_same_input_renders_the_same_report(tmp_path, demo):
    p, store = demo
    scope = _scope(p, regions=("na-east-1", "eu-west-1"))
    a, b = _folder(tmp_path / "a"), _folder(tmp_path / "b")
    _run(a, scope, MemorySource(store), VigilSettings())
    _run(b, scope, MemorySource(store), VigilSettings())
    for path in ("report/v1.json", "report/v1.html", "report/v1.md", "findings.jsonl",
                 "problems.json", "health.json"):
        assert a.store.read(f"{a.prefix}/{path}") == b.store.read(f"{b.prefix}/{path}"), path


def test_a_region_whose_source_fails_is_not_collected_and_the_run_goes_on(tmp_path, demo):
    p, store = demo
    scope = _scope(p, regions=("na-east-1", "eu-west-1", "na-west-1"))
    src = MemorySource(store, fail_regions={"eu-west-1"})
    folder = _folder(tmp_path)
    covs, fan, _val, _out = _run(folder, scope, src, VigilSettings())
    bad = next(c for c in covs if c["region"] == "eu-west-1")
    assert bad["status"] == "not_collected" and "down" in bad["reason"]
    doc = pl.read_json(folder, "report/v1.json")
    assert [n["region"] for n in doc["fleet"]["not_collected"]] == ["eu-west-1"]
    row = next(r for r in doc["regions"] if r["region"] == "eu-west-1")
    assert row["grade"] == "Unknown"                 # never "healthy" when not collected
    assert fan["regions_collected"] == 2
    assert fan["regions_not_collected"] == 1
    # each signal was tried three times for the failing region (the first try + two retries)
    assert src.calls >= 3 * len(scope["signals"])


def test_concurrency_is_the_smallest_of_cap_free_cores_and_rate_limit():
    class Host:
        cores, load_per_core = 8.0, 0.0

    got = pl.plan_concurrency(cap=12, cpu_reserve=1, rate_limit_per_s=50, host=Host())
    assert got["n"] == 7 and got["limited_by"] == "free_cores"
    got = pl.plan_concurrency(cap=3, cpu_reserve=1, rate_limit_per_s=50, host=Host())
    assert got["n"] == 3 and got["limited_by"] == "cap"
    got = pl.plan_concurrency(cap=12, cpu_reserve=1, rate_limit_per_s=2.5, host=Host())
    assert got["n"] == 2 and got["limited_by"] == "source_rate_limit"

    class Busy:
        cores, load_per_core = 4.0, 1.5

    assert pl.plan_concurrency(cap=12, cpu_reserve=1, rate_limit_per_s=50, host=Busy())["n"] == 1


def test_store_names_are_safe_and_distinct():
    assert pl.fs_name("eu-west-1") == "eu-west-1"
    a, b = pl.fs_name("dc:1/a"), pl.fs_name("dc_1_a")
    assert a != b and "/" not in a and ":" not in a
    assert not pl.fs_name("..x").startswith(".")


def test_fan_in_health_from_shard_summaries_matches_scoring_all_series(tmp_path, demo):
    """The fan-in rolls up what each region shard wrote (health/<region>.json); it must say what
    scoring every series at once says."""
    p, store = demo
    scope = _scope(p, regions=("na-east-1", "eu-west-1", "na-west-1"))
    settings = VigilSettings()
    folder = _folder(tmp_path)
    _run(folder, scope, MemorySource(store), settings)
    got = pl.read_json(folder, "health.json")
    series, _b, findings = pl.load_all(folder, scope)
    regional = [f for f in findings if f.kind != "peer_outlier"]
    want = pl.health_for(series, regional, settings, scope["regions"], [], (0, 0))
    assert got["fleet"]["grade"] == want["fleet"]["grade"]
    assert got["fleet"]["score"] == pytest.approx(want["fleet"]["score"], abs=1e-3)
    assert {r["name"]: r["grade"] for r in got["regions"]} == \
        {r["name"]: r["grade"] for r in want["regions"]}


@pytest.mark.parametrize("value, expected", [(float("nan"), "not_collected"), (0.0, "collected")])
def test_report_coverage_requires_measured_values(monkeypatch, value, expected):
    from types import SimpleNamespace
    import numpy as np
    from boss_engine.vigil.series import Series, SeriesKey, SignalMeta
    from boss_engine.vigil.sources import pushdown
    from boss_engine.vigil.sources.base import SignalQuery

    sq = SignalQuery(id="requests", query="count")
    series = Series(SeriesKey("requests", "west", "identity"), SignalMeta(), 60,
                    np.array([0,60,120]), np.array([1.,value,value]))
    monkeypatch.setattr(pl, "signal_query", lambda *args: sq)
    monkeypatch.setattr(pushdown, "query_pushdown", lambda *a, **k: SimpleNamespace(level=[series], pushed_down=False))
    cov = pl.collect_region({"key":"west"}, {"signals":[{"id":"requests"}],
                            "period":{"start":0,"end":120},"step_s":60}, object())["coverage"]
    assert cov["status"] == expected
    assert cov["observed_samples"] == (2 if expected == "collected" else 0)


def test_reconnect_stops_redundant_reads_and_blocks_an_empty_report(tmp_path, monkeypatch):
    from boss_engine.vigil.sources import pushdown
    from boss_engine.vigil.sources.base import SourceReconnectRequired

    calls = []
    def expired(source, signal, *args, **kwargs):
        calls.append(signal.id)
        raise SourceReconnectRequired("Reconnect DOPE in Skills & MCP.")

    monkeypatch.setattr(pushdown, "query_pushdown", expired)
    region = {"key": "west"}
    scope = {"period": {"start": 0, "end": 600}, "regions": [region],
             "signals": [{"id": name, "title": name, "query": name, "datasource": {}}
                         for name in ("first", "next")]}
    coverage = pl.collect_region(region, scope, object())["coverage"]
    assert calls == ["first"]
    assert coverage["signals_without_samples"] == ["first", "next"]
    folder = _folder(tmp_path)
    folder.put("coverage/west.json", pl.dumps(coverage))
    with pytest.raises(pl.PipelineError, match="No metric samples.*Reconnect DOPE"):
        pl.fan_in(folder, scope, VigilSettings())
    assert pl.read_json(folder, "problems.json") is None
    preview = pl.fan_in(folder, {**scope, "dry_run": True}, VigilSettings())
    assert preview["regions_collected"] == 0
    assert preview["regions_not_collected"] == 1
