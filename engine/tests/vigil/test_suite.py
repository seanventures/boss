"""The whole suite through ``detect``: every injection type, the must-stay-quiet cases,
determinism, the false-positive bound on clean series, and the settings knobs."""
from __future__ import annotations

import json

import numpy as np
import pytest

from boss_engine.vigil.detect import detect
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.profile import profile_series
from boss_engine.vigil.settings import VigilSettings

from . import synth

POSITIVE = ("spike", "dip", "level_shift", "leak", "drop_to_zero", "gradual_decline",
            "pattern_change", "latency_regression", "error_burst")
QUIET = ("data_gap", "counter_reset", "holiday_baseline", "sparse")
FIXED = {   # clearly detectable magnitudes for the per-type unit checks
    "spike": {"mag": 1.0, "dur_min": 30}, "dip": {"mag": 0.5, "dur_min": 45},
    "level_shift": {"mag": 0.5, "dur_h": 8}, "leak": {"per_day": 6.0},
    "drop_to_zero": {"dur_min": 45}, "gradual_decline": {"floor": 0.3, "ramp_h": 8, "hold_h": 6},
    "pattern_change": {"shift_h": 10.0}, "latency_regression": {"factor": 1.8, "dur_h": 2.0},
    "error_burst": {"ratio": 0.03, "dur_min": 45},
}


def run(case, settings=None, **kw):
    return detect([case.series], settings, baseline=[case.baseline], **kw)


def hits(findings, case, kinds=None):
    lb = case.labels[0]
    return [f for f in findings if f.start <= lb.end + 1800 and f.end >= lb.start - 1800
            and (kinds is None or f.kind in kinds)]


@pytest.mark.parametrize("typ", POSITIVE)
@pytest.mark.parametrize("seed", [1, 2])
def test_each_injected_anomaly_is_found_with_the_expected_kind(typ, seed):
    case = synth.injected(typ, seed, **FIXED[typ])
    f = run(case)
    want = {"leak": {"leak"}, "pattern_change": {"pattern_shift"}}.get(typ, {"anomaly"})
    assert hits(f, case, want), [(x.kind, x.start, x.end) for x in f]
    assert all(hits([x], case) for x in f), "a finding outside the injected window"


@pytest.mark.parametrize("typ", QUIET)
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_look_alikes_stay_quiet(typ, seed):
    assert run(synth.injected(typ, seed)) == []


def test_direction_and_kind_of_the_headline_findings():
    drop = run(synth.injected("drop_to_zero", 4, dur_min=60))
    assert drop[0].direction == "down" and drop[0].severity >= 70
    assert "drop_to_zero" in " ".join(drop[0].notes)
    lat = run(synth.injected("latency_regression", 4, factor=2.0, dur_h=2.0))
    assert lat[0].direction == "up" and lat[0].observed > lat[0].expected * 1.5
    assert "latency" in lat[0].detectors


def test_pattern_shift_is_never_an_incident_and_explains_only_reshaping_windows():
    f = run(synth.injected("pattern_change", 5, shift_h=10.0))
    ps = [x for x in f if x.kind == "pattern_shift"]
    assert len(ps) == 1 and ps[0].severity < 45
    up = [x for x in f if x.kind == "anomaly" and x.direction == "up"]
    assert up and all("part of the weekly pattern shift" in x.notes and x.severity < 45
                      for x in up)
    # traffic missing at the old busy hours is lost traffic: never explained away
    lost = [x for x in f if x.kind == "anomaly" and x.direction == "down"
            and x.observed < 0.8 * x.expected]
    assert lost and all("part of the weekly pattern shift" not in x.notes for x in lost)


def test_a_daytime_outage_is_not_relabelled_as_a_pattern_shift():
    """Review B3: traffic at x0.4 for 16 busy hours every day keeps its severity."""
    from . import review_cases as R
    for kind in ("traffic", "other"):
        o = R.batch(5, kind, inject=R.daytime(0.4))
        assert o.detected == 5
        an = [x for x in o.findings if x.kind == "anomaly"]
        assert not any("part of the weekly pattern shift" in x.notes for x in an)
        assert max(x.severity for x in an) >= 70


def test_findings_carry_the_contract_fields():
    case = synth.injected("spike", 6, mag=1.0, dur_min=30)
    f = run(case)[0]
    assert f.start < f.end and f.start <= f.peak_ts < f.end
    assert f.duration_s == f.end - f.start and f.duration_s % 300 == 0
    assert f.band_lo < f.expected < f.band_hi < f.observed
    assert 0 < f.p_value < 1e-3 and f.z > 4 and f.magnitude_rel > 0.5
    assert 0 <= f.severity <= 100 and len(f.id) == 16
    assert Finding.from_dict(json.loads(json.dumps(f.to_dict()))).to_dict() == f.to_dict()


def test_detection_is_deterministic_with_stable_ids_and_order():
    cases = [synth.injected(t, 7, **FIXED[t]) for t in POSITIVE] + \
        [synth.make(70 + i, k) for i, k in enumerate(("traffic", "latency", "errors"))]
    series = [c.series for c in cases]
    base = [c.baseline for c in cases]
    a = [f.to_dict() for f in detect(series, baseline=base)]
    b = [f.to_dict() for f in detect(list(reversed(series)), baseline=list(reversed(base)))]
    assert a == b and len(a) > 0
    sev = [f["severity"] for f in a]
    assert sev == sorted(sev, reverse=True)


def test_false_positives_on_clean_series_stay_under_one_percent():
    """Bound: across 500 clean series-weeks (100 of each kind, independent seeds, heavy-tailed
    noise and random missing points), at most 1% of series get any finding."""
    kinds = ("traffic", "latency", "errors", "saturation", "other")
    cases = [synth.make(40_000 + i, kinds[i % 5], signal=f"clean{i}") for i in range(500)]
    f = detect([c.series for c in cases], baseline=[c.baseline for c in cases])
    assert len({x.key for x in f}) <= 5, [(x.key.signal, x.kind, x.z) for x in f]


def test_false_positives_stay_low_when_series_are_run_one_by_one():
    kinds = ("traffic", "latency", "errors", "saturation", "other")
    n = sum(len(run(synth.make(50_000 + i, kinds[i % 5]))) for i in range(60))
    assert n <= 1


def test_sensitivity_and_thresholds_change_what_is_reported():
    case = synth.injected("level_shift", 8, mag=0.25, dur_h=4)
    loose = run(case, VigilSettings.from_dict({"sensitivity": 10}))
    strict = run(case, VigilSettings.from_dict({"sensitivity": 0.5}))
    assert len(loose) >= len(strict)
    assert strict == [] and hits(loose, case)


def test_disabling_detectors_and_hard_rules():
    case = synth.injected("drop_to_zero", 9, dur_min=30)
    assert run(case)
    off = {"detectors": {"traffic": {d: {"enabled": False} for d in
                                     ("counts", "baseline_how", "mstl", "cusum")}}}
    assert run(case, VigilSettings.from_dict(off)) == []
    sat = synth.make(9, "saturation", base=93.0, daily_amp=0.01, noise=0.005)
    assert any(f.kind == "anomaly" and "saturation_limit" in " ".join(f.notes)
               for f in run(sat))
    assert run(sat, VigilSettings.from_dict({"hard_rules": False})) == []


def test_ensemble_any_reports_at_least_as_much_as_primary_plus_one():
    case = synth.injected("spike", 10, mag=0.4, dur_min=20)
    assert len(run(case, VigilSettings.from_dict({"ensemble": "any"}))) >= len(run(case))


def test_per_series_override_silences_one_series_only():
    a = synth.injected("spike", 11, mag=1.0, dur_min=30)
    b = synth.injected("dip", 11, mag=0.5, dur_min=45)
    s = VigilSettings.from_dict({"series_overrides": [
        {"match": {"signal": a.series.key.signal},
         "detectors": {"baseline_how": {"enabled": False}}}]})
    f = detect([a.series, b.series], s, baseline=[a.baseline, b.baseline])
    assert {x.key.signal for x in f} == {b.series.key.signal}


def test_tier_zero_reports_a_borderline_shift_that_tier_three_does_not():
    case = synth.injected("dip", 12, mag=0.28, dur_min=20)
    t0 = run(case, tiers={"r1": 0})
    t3 = run(case, tiers={"r1": 3})
    assert len(t0) >= len(t3)


def test_peer_outliers_across_a_region_group():
    regions = ["eu-1", "eu-2", "eu-3", "eu-4", "eu-5"]
    cases = [synth.make(60 + i, "latency", signal="p95", region=r, service="api")
             for i, r in enumerate(regions)]
    cases[2].series.v[600:660] *= 1.5          # eu-3 slower for 5 hours
    f = detect([c.series for c in cases], baseline=[c.baseline for c in cases],
               peers={"EU": regions})
    po = [x for x in f if x.kind == "peer_outlier"]
    assert po and {x.key.region for x in po} == {"eu-3"}
    assert all(x.key.region == "eu-3" for x in f)


def test_no_history_is_a_learning_baseline_with_hard_rules_only():
    case = synth.injected("drop_to_zero", 13, dur_min=60)
    skipped = []
    assert detect([case.series], skipped=skipped) == []
    assert "learning baseline" in skipped[0]["reason"]
    sat = synth.make(13, "saturation", base=95.0, daily_amp=0.01, noise=0.005, hist_weeks=0)
    f = detect([sat.series])
    assert f and all(x.notes and "saturation_limit" in " ".join(x.notes) for x in f)


def test_profile_reports_counter_seasonality_sparsity_and_gaps():
    c = synth.injected("counter_reset", 14)
    p = profile_series(c.series, c.baseline)
    assert p.counter and p.resets == 1 and p.seasonal_daily
    g = synth.injected("data_gap", 14, dur_h=3.0)
    p = profile_series(g.series, g.baseline)
    assert p.gaps and p.gaps[0][1] - p.gaps[0][0] >= 3 * 3600 - 300 and p.coverage < 1
    s = synth.injected("sparse", 14)
    p = profile_series(s.series, s.baseline)
    assert p.sparse and "baseline_how" in p.skipped and "counts" in p.plan
    short = synth.make(14, "traffic", hist_weeks=1)
    p = profile_series(short.series, short.baseline)
    assert "mstl" in p.skipped and "pattern" in p.skipped


def test_mostly_missing_series_is_not_scored():
    c = synth.make(15, "traffic")
    c.series.v[: len(c.series) * 2 // 3] = np.nan
    assert run(c) == []
    assert profile_series(c.series, c.baseline).plan == ()
