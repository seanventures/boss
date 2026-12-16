"""Noise fixes from the egress-proxy evaluation ("Egress · API GW CP", 233 findings, 211 on
signals with no threshold): error budgets only for ratios, threshold units, one finding per
episode, and a changepoint check that ignores single-bucket blips.

The fixture ``fixtures/egress_cp/`` is a query cache of that run: the series every signal of the
API GW control-plane dashboard returned for the three regions (report week and four baseline
weeks, 5-minute step), recorded from the sample's VictoriaMetrics by ``record.py``, with the
dashboard and the answer key's two control-plane incidents (A01, A03)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil.detect import detect
from boss_engine.vigil.detect.suite import episodes
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.series import SeriesKey, SignalMeta, from_parquet_bytes, make_series
from boss_engine.vigil.settings import VigilSettings

from . import synth

D = Path(__file__).parent / "fixtures" / "egress_cp"


def _ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


@pytest.fixture(scope="module")
def cp_run():
    """Detection over the recorded control-plane run, with signal metas from a fresh import of
    the dashboard (as a re-import would give them)."""
    from boss_engine.vigil.pipeline import _meta_of

    scope = json.loads((D / "scope.json").read_text())
    settings = VigilSettings.from_dict(scope["settings"])
    metas = {s.id: _meta_of(s.as_dict())[1] for s in
             gi.import_dashboard(json.loads((D / "dashboard.json").read_text())).signals}
    findings = []
    for r in scope["regions"]:
        rep = from_parquet_bytes((D / f"{r['key']}.report.parquet").read_bytes())
        base = from_parquet_bytes((D / f"{r['key']}.baseline.parquet").read_bytes())
        rep = [s.copy(meta=metas.get(s.key.signal, s.meta)) for s in rep]
        base = [s.copy(meta=metas.get(s.key.signal, s.meta)) for s in base]
        findings += detect(rep, settings, baseline=base, tiers={r["key"]: r["tier"]},
                           timezones={r["key"]: r["timezone"]})
    key = json.loads((D / "answer_key.json").read_text())
    return findings, key


def test_the_control_plane_run_is_under_80_findings_with_every_incident(cp_run):
    findings, key = cp_run
    assert len(findings) < 80                         # was 233 on the evaluation run
    for a in key:
        s, e = _ts(a["start"]), _ts(a["end"])
        hit = [f for f in findings if f.key.region == a["region"] and f.start < e + 1800
               and f.end > s - 1800]
        assert hit, a["id"]
        assert any(f.severity >= 70 for f in hit), a["id"]


def test_every_control_plane_finding_is_on_an_answer_key_incident(cp_run):
    findings, key = cp_run
    windows = [(a["region"], _ts(a["start"]) - 1800, _ts(a["end"]) + 1800) for a in key]
    stray = [f for f in findings if not any(f.key.region == r and f.start < e and f.end > s
                                            for r, s, e in windows)]
    assert stray == []


def test_no_chronic_burn_from_error_rates_and_no_week_long_false_breaches(cp_run):
    findings, _ = cp_run
    assert not [f for f in findings if f.kind == "chronic_burn"]
    assert not [f for f in findings if f.kind == "threshold" and f.duration_s > 86400]


# --- 1. error budgets only for ratios -------------------------------------------------------

def _rate_errors(unit, settings=None, ratio_scale=1.0):
    c = synth.make(5, "errors", missing=0.0)
    meta = replace(c.series.meta, unit=unit)
    s, b = c.series.copy(meta=meta, volume=None), c.baseline.copy(meta=meta, volume=None)
    for x in (s, b):            # a steady low error rate with a daily 2-hour bump
        hour = (x.t % 86400) // 3600
        x.v[:] = 0.002 * ratio_scale
        x.v[(hour >= 2) & (hour < 4)] = 0.05 * ratio_scale
    return detect([s], settings, baseline=[b])


def test_an_error_rate_gets_no_error_budget():
    got = _rate_errors("reqps")
    assert not [f for f in got if f.kind == "chronic_burn" or "burn" in " ".join(f.notes)]


def test_an_error_ratio_keeps_its_burn_rules():
    got = _rate_errors("percentunit")
    assert [f for f in got if f.kind == "chronic_burn"]


def test_an_explicit_slo_turns_burn_rules_on_for_a_rate():
    s = VigilSettings.from_dict({"series_overrides": [{"match": {"signal": "errors_5"},
                                                        "detectors": {"errors": {"params": {
                                                            "slo": 0.999}}}}]})
    got = _rate_errors("reqps", s)
    assert [f for f in got if f.kind == "chronic_burn"]


def test_ratio_detection_by_unit():
    from boss_engine.vigil.detect.errors import is_ratio

    assert is_ratio("percent") and is_ratio("percentunit") and is_ratio("ratio")
    assert not is_ratio("reqps") and not is_ratio("ops")
    assert not is_ratio("reqps", volume=np.ones(3))     # volume never makes a rate a ratio
    assert is_ratio(None, np.array([0.0, 0.2])) and not is_ratio(None, np.array([3.0, 9.0]))


# --- 2. threshold units -----------------------------------------------------------------------

def test_threshold_text_is_converted_into_the_panel_unit():
    assert gi.to_panel_unit(3, "min", "s") == 180
    assert gi.to_panel_unit(500, "ms", "s") == 0.5
    assert gi.to_panel_unit(2, "s", "ms") == 2000
    assert gi.to_panel_unit(5, "%", "percentunit") == 0.05
    assert gi.to_panel_unit(5, "%", "percent") == 5
    assert gi.to_panel_unit(4, "MB", "bytes") == 4e6
    assert gi.to_panel_unit(60, "/s", "reqps") == 60


def test_sample_dashboard_lines_are_in_the_series_unit():
    sig = {s.panel_title.split(" (")[0]: s for s in
           gi.import_dashboard(json.loads((D / "dashboard.json").read_text())).signals}
    lines = {t: (s.threshold["sev3"], s.threshold["sev2"]) for t, s in sig.items()
             if s.threshold}
    assert lines["Workflow duration p95 by workflow"] == (60, 180)      # "3 min" in seconds
    assert lines["Oldest queued workflow age"] == (600, 3600)
    assert lines["Config drift lag"] == (120, 600)
    assert lines["API p99 by operation"] == (2, 5)
    assert lines["API 5xx ratio by region"] == (1, 5)                    # percent panel


def test_text_alone_is_converted_too():
    panel = {"title": "Drift (Sev2 > 10 min, Sev3 > 2 min)", "type": "timeseries",
             "fieldConfig": {"defaults": {"unit": "s"}}}
    th = gi.threshold_of_panel(panel)
    assert (th["sev3"], th["sev2"]) == (120, 600)


def test_a_time_line_is_primary_over_statistics_under_it():
    c = synth.make(7, "latency", missing=0.0)
    meta = replace(c.series.meta, unit="ms", sev2=5000.0, sev3=2000.0, threshold_direction="up")
    s, b = c.series.copy(meta=meta), c.baseline.copy(meta=meta)
    s.v[600:660] *= 1.8                         # well past normal, far below the 2 s line
    f = [x for x in detect([s], baseline=[b]) if x.kind == "anomaly"]
    assert f and all(x.below_threshold and x.severity <= 44 for x in f)


# --- 3. one finding per episode ---------------------------------------------------------------

def F(kind, start, end, severity=50, key=None, det="baseline_how", **kw):
    return Finding(id=f"{kind}{start}", key=key or SeriesKey("s", "r1"), kind=kind,
                   direction="up", start=start, end=end, peak_ts=start, observed=2.0,
                   expected=1.0, band_lo=0.5, band_hi=1.5, z=5.0, p_value=1e-6,
                   magnitude_rel=1.0, duration_s=end - start, detectors={det: 5.0},
                   severity=severity, **kw)


def test_overlapping_findings_on_one_series_become_one_episode():
    got = episodes([F("anomaly", 0, 3000, 60), F("threshold", 600, 3600, 80, det="threshold",
                                                   sev="sev2", line=5.0),
                    F("anomaly", 4500, 6000, 40)], VigilSettings())
    assert len(got) == 1
    e = got[0]
    assert (e.kind, e.start, e.end, e.severity, e.sev, e.line) == \
        ("threshold", 0, 6000, 80, "sev2", 5.0)
    assert set(e.detectors) == {"baseline_how", "threshold"}
    assert "one episode of 3 findings" in e.notes[-1]


def test_episodes_keep_series_apart_and_stop_at_a_persistence_gap():
    other = SeriesKey("s", "r2")
    got = episodes([F("anomaly", 0, 600), F("anomaly", 0, 600, key=other),
                    F("anomaly", 600 + 4 * 300 + 1, 3000)], VigilSettings())
    assert len(got) == 3
    shift = F("pattern_shift", 0, 600000)
    assert len(episodes([shift, F("anomaly", 0, 600)], VigilSettings())) == 2


# --- 4. changepoint tolerance -----------------------------------------------------------------

def test_a_single_bucket_blip_is_not_the_changepoint():
    from boss_engine.vigil import verify as vf

    t = 1_000_000 + 60 * np.arange(240)
    v = np.full(240, 10.0)
    v[120:] = 12.0                              # the real onset at minute 120
    v[40:45] = 1000.0                           # a 5-minute artefact, far stronger
    key = SeriesKey("s", "r1")
    fine = make_series(key, SignalMeta(kind="other"), 60, t, v)
    f = F("anomaly", int(t[120]), int(t[-1]), key=key)
    ctx = vf.Context(requery=lambda k, a, b: fine)
    assert vf.check_changepoint(f, ctx).result == "agree"
    raw = vf.change_point(fine.t, fine.v)        # unsmoothed, the blip would win
    assert abs(raw[0] - int(t[40])) <= 300


# --- units the values decide, bits, and "m" as million ---------------------------------------

def test_a_unitless_share_panel_reads_its_scale_from_the_values():
    from boss_engine.vigil.series import resolve_units

    key = SeriesKey("errs", "r1")
    t = 1_000_000 + 300 * np.arange(10)
    pct = make_series(key, SignalMeta(kind="errors", unit=gi.share_hint("5xx ratio", ""),
                                      sev2=5.0, sev3=1.0), 300, t, np.full(10, 2.0))
    frac = pct.copy(v=np.full(10, 0.02))
    (p,), _ = resolve_units([pct])
    (f,), _ = resolve_units([frac])
    assert p.meta.unit == "percent" and (p.meta.sev2, p.meta.sev3) == (5.0, 1.0)
    assert f.meta.unit == "percentunit" and (f.meta.sev2, f.meta.sev3) == (0.05, 0.01)
    assert gi.share_hint("Requests/s", "sum(rate(x[5m]))") is None


def test_sev_percent_on_a_0_1_share_panel_becomes_a_fraction():
    from boss_engine.vigil.series import resolve_units

    key = SeriesKey("hit", "r1")
    t = 1_000_000 + 300 * np.arange(10)
    s = make_series(key, SignalMeta(kind="other", unit="share", sev2=5.0), 300, t,
                    np.full(10, 0.3))                 # the title or query said "%" / "ratio"
    (r,), _ = resolve_units([s])
    assert r.meta.sev2 == 0.05
    big = s.copy(v=np.full(10, 30.0))                 # values past 1: the line stays as written
    assert resolve_units([big])[0][0].meta.sev2 == 5.0


def test_bits_and_bytes_by_case():
    assert gi.to_panel_unit(2, "Gbps", "bps") == 2e9
    assert gi.to_panel_unit(2, "Gbps", "Bps") == 2.5e8
    assert gi.to_panel_unit(4, "Mb", "bytes") == 5e5          # megabits, not megabytes
    assert gi.to_panel_unit(4, "MB", "bytes") == 4e6
    assert gi.to_panel_unit(1, "GiB", "bytes") == 1024 ** 3
    th, _ = gi.text_overrides("Egress (Sev2 < 2 Gbps, Sev3 < 5 Gbps)", unit="bps")
    assert th == {"sev2": 2e9, "sev3": 5e9}


def test_m_is_million_on_count_panels_and_minutes_on_time_panels():
    assert gi.text_overrides("Requests (Sev2 > 1.5m req, Sev3 > 900k)", unit=None)[0] == \
        {"sev2": 1.5e6, "sev3": 9e5}
    assert gi.text_overrides("Requests (Sev2 > 1.5m)", unit="reqps")[0] == {"sev2": 1.5e6}
    assert gi.text_overrides("Lag (Sev2 > 10 m)", unit="s")[0] == {"sev2": 600}
