"""Detection fixes from the independent egress scorecard (9 of 13 caught, 9% precision):
scientific notation in thresholds, region scoping inside topk / aggregations, below-the-line
findings never forming problems, problem windows trimmed to the bad span, a Sev level on every
problem, and standing / routine breaches of a line kept out of problems."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from boss_engine.services import promql_lite as pq
from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil.detect import detect
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.group import group, problem_level
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series
from boss_engine.vigil.sources.base import SourceBadQuery, apply_dims_promql, region_scopable

from . import synth

D = Path(__file__).parent / "fixtures" / "egress_cp"


def F(kind, start, end, severity=50, key=None, **kw):
    return Finding(id=f"{kind}{start}{key}", key=key or SeriesKey("s", "r1"), kind=kind,
                   direction="up", start=start, end=end, peak_ts=start, observed=2.0,
                   expected=1.0, band_lo=0.5, band_hi=1.5, z=5.0,
                   p_value=kw.pop("p_value", 1e-3), magnitude_rel=1.0, duration_s=end - start,
                   detectors={"baseline_how": 5.0}, severity=severity, **kw)


# --- 1. scientific notation -------------------------------------------------------------------

def test_scientific_notation_in_text_steps_and_alert_rules():
    panel = {"title": "Qdisc backlog bytes (Sev2 > 4e+06, Sev3 > 256000)",
             "fieldConfig": {"defaults": {"unit": "decbytes"}}}
    th = gi.threshold_of_panel(panel)                       # text only
    assert (th["sev2"], th["sev3"]) == (4e6, 256000)
    panel["fieldConfig"]["defaults"]["thresholds"] = {"mode": "absolute", "steps": [
        {"color": "green", "value": None}, {"color": "orange", "value": "2.56e5"},
        {"color": "red", "value": "4e+06"}]}
    th = gi.threshold_of_panel(panel)                       # steps given as strings
    assert (th["sev2"], th["sev3"]) == (4e6, 256000)
    rule = {"uid": "r", "title": "backlog", "data": [
        {"datasourceUid": "vm", "model": {"expr": "node_qdisc_backlog"}},
        {"datasourceUid": "__expr__", "model": {"type": "threshold", "conditions": [
            {"evaluator": {"type": "gt", "params": ["4e+06"]}}]}}]}
    assert gi.parse_alert_rule(rule)["value"] == 4e6


# --- 2. region scoping inside topk / aggregations ---------------------------------------------

@pytest.mark.parametrize("expr", [
    'topk(10, sum by (container) (rate(container_cpu_usage_seconds_total{service="x"}[5m])))',
    "bottomk(3, avg by (host) (node_load1))",
    'quantile(0.9, rate(x[5m]))',
    'sum by (host) (rate(a[5m])) / on(host) group_left(role) node_info',
    'label_replace(rate(x[5m]), "h", "$1", "instance", "(.*):.*")',
])
def test_every_inner_selector_is_scoped(expr):
    out = apply_dims_promql(expr, {"region": "us-east"})
    node = pq.parse(out, lenient=True)
    sels = []

    def walk(n):
        if isinstance(n, pq.Selector):
            sels.append(n)
        for child in ("expr", "lhs", "rhs", "param"):
            if getattr(n, child, None) is not None:
                walk(getattr(n, child))
        for a in getattr(n, "args", []) or []:
            walk(a)
    walk(node)
    assert sels and all(("region", "=", "us-east") in s.matchers for s in sels)


def test_the_evaluator_and_project_scoping_stay_strict():
    with pytest.raises(pq.PromQLUnsupported):
        pq.parse("topk(5, x)")
    with pytest.raises(pq.PromQLUnsupported):
        pq.inject_scope("topk(5, x)", {"project": "p1"})


def test_an_unscopable_query_is_marked_at_import_and_skipped_by_a_run():
    assert region_scopable("max_over_time(rate(x[5m])[1h:5m])") is not None
    with pytest.raises(SourceBadQuery):
        apply_dims_promql("max_over_time(rate(x[5m])[1h:5m])", {"region": "a"})
    dash = {"uid": "u", "title": "t", "templating": {"list": [
        {"name": "region", "type": "query", "query": "label_values(up, region)"}]},
        "panels": [{"id": 1, "type": "timeseries", "title": "Peak rps",
                    "datasource": {"type": "prometheus", "uid": "vm"},
                    "targets": [{"refId": "A", "expr":
                                 'max_over_time(sum(rate(rq_total{region=~"$region"}[5m]))[1h:5m])'}]},
                   {"id": 2, "type": "timeseries", "title": "Top hosts",
                    "datasource": {"type": "prometheus", "uid": "vm"},
                    "targets": [{"refId": "A", "expr":
                                 'topk(5, sum by (host) (rate(rq_total{region=~"$region"}[5m])))'}]}]}
    sigs = {s.panel_title: s for s in gi.import_dashboard(dash).signals}
    assert "subquer" in sigs["Peak rps"].not_region_scopable
    assert any("not region-scopable" in r for r in sigs["Peak rps"].reasons)
    assert sigs["Top hosts"].not_region_scopable is None

    from boss_engine.vigil import pipeline

    class Src:
        def capabilities(self):
            raise AssertionError("the skipped signal must not reach the source")

    scope = {"period": {"start": 1_000_000, "end": 1_000_000 + 86400}, "step_s": 300,
             "baseline_weeks": 1, "region_label": "region",
             "signals": [sigs["Peak rps"].as_dict()]}
    got = pipeline.collect_region({"key": "us-east"}, scope, Src(), sleep=lambda s: None)
    cov = got["coverage"]
    assert cov["signals_failed"] == []
    assert cov["signals_skipped"][0]["reason"] == "not_region_scopable"


# --- 3. below the team's line: context, never a problem on its own -----------------------------

def test_below_line_findings_never_form_a_problem_unless_a_strong_peer_fires():
    weak = F("anomaly", 0, 3600, 80, below_threshold=True)
    assert group([weak]).problems == []
    peer = F("peer_outlier", 0, 3600, 60, key=SeriesKey("s", "r2"), below_threshold=True,
             p_value=1e-8)
    probs = group([weak, peer]).problems
    assert len(probs) == 1 and probs[0].below_line and "below the team's line" in \
        probs[0].sev_why
    assert probs[0].finding_ids == [peer.id]


def test_every_below_line_statistical_finding_is_capped_whatever_the_unit():
    c = synth.make(7, "traffic", missing=0.0)
    meta = replace(c.series.meta, unit="pps", kind="errors", direction="up_bad",
                   sev2=1e9, sev3=1e8, threshold_direction="up")
    s, b = c.series.copy(meta=meta), c.baseline.copy(meta=meta)
    s.v[600:660] *= 3.0
    f = [x for x in detect([s], baseline=[b]) if x.kind == "anomaly"]
    assert f and all(x.below_threshold and x.severity <= 44 for x in f)
    assert all(any("below the team's line" in n for n in x.notes) for x in f)


# --- 4. windows cover the bad span only -------------------------------------------------------

def test_a_threshold_window_is_trimmed_to_the_points_past_the_line():
    c = synth.make(3, "latency", missing=0.0)
    meta = replace(c.series.meta, unit="s", sev2=5.0, sev3=2.0, threshold_direction="up")
    s, b = c.series.copy(meta=meta), c.baseline.copy(meta=meta)
    for x in (s, b):
        x.v[:] = np.clip(x.v, 0, 1.0)
    s.v[1000:1010] = 6.0
    th = [x for x in detect([s], baseline=[b]) if x.kind == "threshold"]
    assert th and th[0].start == int(s.t[1000]) and th[0].end == int(s.t[1009]) + s.step_s


# --- 5. a Sev level on every problem ---------------------------------------------------------

def test_problem_level_from_a_breach_or_the_strongest_score():
    lvl, why = problem_level([F("threshold", 0, 600, 60, sev="sev3", line=2.0),
                              F("anomaly", 0, 600, 90)])
    assert lvl == "sev3" and "Sev3 line 2" in why
    lvl, why = problem_level([F("anomaly", 0, 600, 76), F("anomaly", 0, 600, 50)])
    assert lvl == "sev2" and "scores 76" in why and "70 and up is Sev2" in why
    assert problem_level([F("anomaly", 0, 600, 55)])[0] == "sev3"
    p = group([F("anomaly", 0, 600, 76)]).problems[0]
    assert p.sev == "sev2" and p.sev_why


# --- standing and routine breaches stay out of problems ----------------------------------------

def _restarts(level_hist, level_rep, spike_at=None, spike=None, every_week=None):
    key = SeriesKey("restarts", "r1", labels=(("host", "h1"),))
    meta = SignalMeta(kind="saturation", direction="up_bad", unit="short", sev2=20.0, sev3=5.0,
                      threshold_direction="up")
    step = 300
    t_hist = 1_000_000 + step * np.arange(4 * 2016)
    t_rep = t_hist[-1] + step * np.arange(1, 2017)
    rng = np.random.default_rng(1)
    vh = level_hist + rng.integers(0, 3, len(t_hist)).astype(float)
    vr = level_rep + rng.integers(0, 3, len(t_rep)).astype(float)
    if every_week:
        for w in range(4):
            vh[w * 2016 + 500:w * 2016 + 512] = every_week
        vr[700:712] = every_week
    if spike_at is not None:
        vr[spike_at:spike_at + 12] = spike
    return (make_series(key, meta, step, t_rep, vr), make_series(key, meta, step, t_hist, vh))


def test_a_line_the_series_normally_runs_past_is_one_standing_finding():
    s, b = _restarts(4.0, 4.0)                              # 4-6: past Sev3 5 about 2/3 of time
    th = [f for f in detect([s], baseline=[b]) if f.kind == "threshold"]
    assert len(th) == 1 and th[0].explained and th[0].severity <= 44
    assert "standing breach" in th[0].notes[0]
    assert group(th).problems == []


def test_routine_breaches_are_context_and_a_bigger_one_is_an_incident():
    s, b = _restarts(0.0, 0.0, every_week=6.0)
    th = [f for f in detect([s], baseline=[b]) if f.kind == "threshold"]
    assert th and all(f.explained for f in th)
    assert any("routine breach" in n for f in th for n in f.notes)
    s, b = _restarts(0.0, 0.0, every_week=6.0, spike_at=1500, spike=15.0)
    th = [f for f in detect([s], baseline=[b]) if f.kind == "threshold" and not f.explained]
    assert th and group(th).problems


# --- the recorded control-plane run: incident windows hold ------------------------------------

def test_cp_problem_windows_sit_on_the_incident(tmp_path):
    from .test_egress_noise import _ts

    scope = json.loads((D / "scope.json").read_text())
    from boss_engine.vigil.pipeline import _meta_of
    from boss_engine.vigil.series import from_parquet_bytes
    from boss_engine.vigil.settings import VigilSettings

    metas = {s.id: _meta_of(s.as_dict())[1] for s in
             gi.import_dashboard(json.loads((D / "dashboard.json").read_text())).signals}
    r = next(r for r in scope["regions"] if r["key"] == "us-east")
    rep = [s.copy(meta=metas.get(s.key.signal, s.meta)) for s in
           from_parquet_bytes((D / "us-east.report.parquet").read_bytes())]
    base = [s.copy(meta=metas.get(s.key.signal, s.meta)) for s in
            from_parquet_bytes((D / "us-east.baseline.parquet").read_bytes())]
    fs = detect(rep, VigilSettings.from_dict(scope["settings"]), baseline=base,
                tiers={"us-east": r["tier"]}, timezones={"us-east": r["timezone"]})
    probs = group(fs).problems
    a01 = json.loads((D / "answer_key.json").read_text())[0]
    s0, e0 = _ts(a01["start"]), _ts(a01["end"])
    p = next(p for p in probs if p.start < e0 and p.end > s0)
    assert abs(p.start - s0) <= 900 and abs(p.end - e0) <= 900
    assert p.sev == "sev2"


# --- duplicate signal ids are label-safe and collected in every region -----------------------

class _PushdownSource:
    """A push-down source (recording rules not installed): reads fall back to the query."""

    def capabilities(self):
        from types import SimpleNamespace
        return SimpleNamespace(promql_pushdown=True, promql=True)

    def query_raw(self, selector, start, end, step):
        return []

    def query_range(self, sq, start, end, step, dims=None):
        from boss_engine.vigil.series import Series
        t = np.arange(start - start % step + step, end + 1, step)
        return [Series(SeriesKey(sq.id, dims and next(iter(dims.values()))), sq.meta, step, t,
                       np.ones(len(t)))]


def test_a_renamed_duplicate_is_collected_in_every_region():
    from boss_engine.vigil import pipeline
    from boss_engine.vigil.tasks import union_signals

    sig = {"id": "tcp-retransmit", "title": "TCP retransmit", "kind": "errors",
           "datasource": {"type": "prometheus"}}
    sets = [{"id": "a", "signals": [dict(sig, query="sum(rate(a_total[5m]))")]},
            {"id": "b", "signals": [dict(sig, query="sum(rate(b_total[5m]))")]}]
    signals, _ = union_signals(sets)
    assert [s["id"] for s in signals] == ["tcp-retransmit", "tcp-retransmit__2"]
    old = dict(signals[1], id="tcp-retransmit~2")          # a scope written before the fix
    for sigs in (signals, [signals[0], old]):
        scope = {"period": {"start": 1_000_200, "end": 1_000_200 + 7200}, "step_s": 300,
                 "baseline_weeks": 0, "region_label": "region", "signals": sigs}
        for region in ("us-east", "us-west", "us-central"):
            got = pipeline.collect_region({"key": region}, scope, _PushdownSource(),
                                          sleep=lambda s: None)
            assert got["coverage"]["signals_failed"] == [], region
            assert {s.key.signal for s in got["series"]} == {"tcp-retransmit",
                                                             "tcp-retransmit__2"}


def test_ids_stored_with_the_old_suffix_still_match():
    from boss_engine.vigil.group import _lifecycle
    from boss_engine.vigil.settings import VigilSettings

    s = VigilSettings.from_dict({"series_overrides": [{"match": {"signal": "p99~2"},
                                                        "detectors": {"errors": {"params": {
                                                            "slo": 0.99}}}}]})
    rs = s.resolve(SeriesKey("p99__2", "r1"), "errors", None)
    assert "slo" in rs.explicit.get("errors", ())
    p = group([F("anomaly", 0, 600, 60, key=SeriesKey("p99__2", "r1"))]).problems
    _lifecycle(p, [{"id": "old", "members": [m.replace("__2", "~2") for m in p[0].members],
                    "end": 600}], 3600, 0.5)
    assert p[0].status == "ongoing" and p[0].previous_id == "old"


# --- review: standing / routine folds only breaches within the baseline's own ------------------

def test_a_deep_or_long_breach_on_a_standing_series_is_reported():
    s, b = _restarts(4.0, 4.0, spike_at=1000, spike=60.0)        # ten times deeper
    th = [f for f in detect([s], baseline=[b]) if f.kind == "threshold" and not f.explained]
    assert th and th[0].sev == "sev2" and group(th).problems
    s, b = _restarts(4.0, 4.0)
    s.v[1000:1000 + 288] = 7.0                                     # a whole day past the line
    th = [f for f in detect([s], baseline=[b]) if f.kind == "threshold" and not f.explained]
    assert any(f.end - f.start >= 86400 - 3600 for f in th)


def test_one_baseline_outlier_does_not_make_every_breach_routine():
    s, b = _restarts(0.0, 0.0, every_week=6.0)
    b.v[2016 * 2 + 1000:2016 * 2 + 1012] = 18.0                    # one big week-2 breach
    s.v[1500:1512] = 15.0                                          # this week: big, but < 18
    th = [f for f in detect([s], baseline=[b]) if f.kind == "threshold" and not f.explained]
    assert th and group(th).problems


def test_an_explained_sev3_next_to_a_real_sev2_gives_a_sev2_problem():
    from boss_engine.vigil.detect.suite import episodes
    from boss_engine.vigil.settings import VigilSettings

    ex = F("threshold", 0, 3000, 40, sev="sev3", line=5.0, explained=True)
    real = F("threshold", 3000, 3600, 80, sev="sev2", line=20.0)
    eps = episodes([ex, real], VigilSettings())
    assert len(eps) == 2                                           # never merged
    p = group(eps).problems[0]
    assert p.sev == "sev2" and p.finding_ids == [real.id]
    merged = episodes([F("threshold", 0, 600, 60, sev="sev3", line=5.0),
                       F("threshold", 300, 900, 80, sev="sev2", line=20.0)], VigilSettings())
    assert len(merged) == 1 and (merged[0].sev, merged[0].line) == ("sev2", 20.0)


def test_lines_are_read_as_percent_only_with_a_share_hint():
    from boss_engine.vigil.series import resolve_units

    key = SeriesKey("hit", "r1")
    t = 1_000_000 + 300 * np.arange(10)
    plain = make_series(key, SignalMeta(kind="other", sev2=5.0), 300, t, np.full(10, 0.3))
    assert resolve_units([plain])[0][0].meta.sev2 == 5.0
    share = make_series(key, SignalMeta(kind="other", unit="share", sev2=5.0), 300, t,
                        np.full(10, 0.3))
    assert resolve_units([share])[0][0].meta.sev2 == 0.05


def test_an_empty_group_left_join_is_said_in_coverage():
    from boss_engine.vigil import pipeline

    class Empty(_PushdownSource):
        def query_range(self, sq, start, end, step, dims=None):
            return []

    scope = {"period": {"start": 1_000_200, "end": 1_000_200 + 7200}, "step_s": 300,
             "baseline_weeks": 0, "region_label": "region",
             "signals": [{"id": "j", "title": "J", "kind": "other",
                          "datasource": {"type": "prometheus"},
                          "query": "sum by (host) (rate(a[5m])) * on(host) group_left(role) info"}]}
    cov = pipeline.collect_region({"key": "us-east"}, scope, Empty(), sleep=lambda s: None)[
        "coverage"]
    assert cov["signals_empty"][0]["detail"].startswith("no series: the join's right side")
