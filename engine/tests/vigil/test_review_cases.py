"""The independent review's cases (PR #539), pinned as tests: B1-B5 and the should-fixes."""
from __future__ import annotations

import math

import numpy as np
import pytest

from boss_engine.vigil.detect import detect, severity
from boss_engine.vigil.detect.suite import peers_fan_in
from boss_engine.vigil.health import RegionInfo, compute_health, validate_skill
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series
from boss_engine.vigil.settings import SettingsError, VigilSettings

from . import review_cases as R, synth

STEP = synth.STEP
N = 2016


# --- B1: moderate traffic changes ----------------------------------------------------------

@pytest.mark.parametrize("frac", [0.6, 0.7, 0.8])
def test_b1_a_moderate_sustained_traffic_drop_is_reported(frac):
    o = R.batch(10, "traffic", inject=R.shift(frac))
    assert o.detected >= 9 and o.fp_findings == 0


@pytest.mark.parametrize("inject", [R.shift(0.6, start_day=1.6, hours=3),
                                    R.shift(1.8, start_day=1.6, hours=1),
                                    R.shift(0.6, start_day=0)],
                         ids=["x0.6-3h", "x1.8-1h", "x0.6-whole-week"])
def test_b1_short_and_week_long_traffic_changes_are_reported(inject):
    o = R.batch(10, "traffic", inject=inject)
    assert o.detected >= 9 and o.fp_findings == 0


def test_b1_a_persistent_shift_is_found_through_bursty_noise():
    o = R.batch(10, "traffic", "bursty", inject=R.shift(0.6))
    assert o.detected >= 9


# --- B2: timezones and daylight saving -----------------------------------------------------

@pytest.mark.parametrize("week", list(R.DST_WEEKS))
@pytest.mark.parametrize("kind", ["traffic", "latency", "other"])
def test_b2_no_false_alarms_in_the_week_after_a_dst_change(week, kind):
    tz, start = R.DST_WEEKS[week]
    o = R.batch(10, kind, tz=tz, report_start=start, daily_amp=0.85, noise=0.02)
    assert o.series_with_fp == 0, [(x.key.signal, x.z) for x in o.findings]


def test_b2_the_dst_fixture_does_alarm_when_the_timezone_is_ignored():
    tz, start = R.DST_WEEKS["us_autumn"]
    o = R.batch(10, "traffic", tz=tz, report_start=start, daily_amp=0.85, noise=0.02,
                pass_tz=False)
    assert o.series_with_fp >= 8


def test_b2_task_timezone_is_the_default_and_validated():
    tz, start = R.DST_WEEKS["eu_spring"]
    c = synth.make(5, "traffic", tz=tz, report_start=start, daily_amp=0.85, noise=0.02,
                   missing=0.0, jitter=False)
    assert detect([c.series], VigilSettings.from_dict({"timezone": tz}),
                  baseline=[c.baseline]) == []
    with pytest.raises(SettingsError, match="unknown timezone"):
        VigilSettings.from_dict({"timezone": "Mars/Olympus"})
    assert RegionInfo(timezone="Asia/Tokyo").timezone == "Asia/Tokyo"


# --- B4: health never rates a gap as healthy -----------------------------------------------

def _av(region, svc, vals, vol=None, sig="avail", kind="availability", plane=None, unit="ratio"):
    t = synth.REPORT_START + STEP * np.arange(len(vals))
    return make_series(SeriesKey(sig, region, svc), SignalMeta(kind=kind, unit=unit,
                                                               plane=plane),
                       STEP, t, vals, vol)


def test_b4_an_availability_series_that_is_mostly_missing_is_unknown():
    gap = np.full(N, 0.9999)
    gap[200:] = np.nan
    u = compute_health([_av("r1", "s", gap)], []).units[0]
    assert u.grade == "Unknown" and u.score is None
    assert any("10%" in w for w in u.why)
    ok = np.full(N, 0.9999)
    ok[: N // 10] = np.nan                                  # 90% present: still trusted
    assert compute_health([_av("r1", "s", ok)], []).units[0].grade == "Healthy"


def test_b4_coverage_threshold_is_configurable():
    v = np.full(N, 0.9999)
    v[: N // 4] = np.nan                                    # 75% present
    assert compute_health([_av("r1", "s", v)], []).units[0].grade == "Unknown"
    s = VigilSettings.from_dict({"health": {"min_coverage": 0.7}})
    assert compute_health([_av("r1", "s", v)], [], s).units[0].grade == "Healthy"


def test_b4_missing_data_plane_traffic_is_unknown_not_zero_loss():
    tr = np.full(N, 50.0)
    tr[300:] = np.nan                                       # the outage is a gap
    s = [_av("r1", "s", tr, sig="req", kind="traffic", plane="data", unit="req/s")]
    u = compute_health(s, []).units[0]
    assert u.grade == "Unknown"
    assert any("data-plane traffic" in w for w in u.why)


# --- B5: new services ----------------------------------------------------------------------

@pytest.mark.parametrize("weeks", [0, 1, 2, 3])
@pytest.mark.parametrize("kind", ["other", "traffic"])
def test_b5_short_history_with_bursty_noise_stays_quiet(weeks, kind):
    o = R.batch(40, kind, "bursty", hist_weeks=weeks)
    assert o.series_with_fp < 2, [(x.key.signal, x.z, x.notes[:1]) for x in o.findings]


def test_b5_short_history_still_finds_a_clear_dip():
    o = R.batch(10, "other", inject=R.shift(0.4, start_day=3, hours=3), hist_weeks=1)
    assert o.detected >= 9


def test_b5_no_history_emits_only_hard_rules():
    o = R.batch(10, "other", inject=R.shift(0.4, start_day=4, hours=3), hist_weeks=0)
    assert o.detected == 0 and o.fp_findings == 0


# --- should-fix 1: peers -------------------------------------------------------------------

def _peer_run(n, regions, **kw):
    fp = hit = 0
    bad = kw.get("bad")
    for s in range(n):
        cs, bs = R.region_set(s, regions, **kw)
        f = detect(cs, baseline=bs, peers={"g": regions}, timezones=kw.get("tzs"))
        p = [x for x in f if x.kind == "peer_outlier"]
        if bad:
            hit += any(x.key.region == bad for x in p)
            fp += sum(1 for x in p if x.key.region != bad)
        else:
            fp += len(p)
    return fp, hit


@pytest.mark.parametrize("kw", [dict(), dict(phase_h=[0, 1, 3]),
                                dict(tzs={"a": "America/New_York", "b": "Europe/Berlin",
                                          "c": "Asia/Tokyo"})],
                         ids=["plain", "daily-phase-offsets", "three-timezones"])
def test_peers_are_quiet_across_sizes_phases_and_timezones(kw):
    assert _peer_run(10, ["a", "b", "c"], **kw)[0] == 0


def test_peers_with_day_level_variance_stay_rare():
    fp, _ = _peer_run(10, ["a", "b", "c", "d"], model="bursty")
    assert fp <= 3                      # 40 region-weeks with 8% day-to-day swings


@pytest.mark.parametrize("frac", [0.5, 0.7])
def test_peers_find_a_three_region_outlier(frac):
    fp, hit = _peer_run(10, ["a", "b", "c"], bad="c", frac=frac)
    assert hit >= 8 and fp == 0


def test_peers_fan_in_from_shard_summaries_matches_one_process():
    regions = ["a", "b", "c", "d"]
    cs, bs = R.region_set(3, regions, bad="c", frac=0.5)
    together = [f.to_dict() for f in detect(cs, baseline=bs, peers={"g": regions})
                if f.kind == "peer_outlier"]
    summaries = []
    for r in regions:                   # one shard per region, as the pipeline runs them
        mine = [i for i, s in enumerate(cs) if s.key.region == r]
        detect([cs[i] for i in mine], baseline=[bs[i] for i in mine], summaries=summaries)
    fanned = [f.to_dict() for f in peers_fan_in(summaries, {"g": regions})]
    assert together and fanned == together
    per_series = sum(s.t.nbytes + s.observed.nbytes + s.expected.nbytes
                     for s in summaries) / len(summaries)
    assert per_series <= 64 * 1024      # ~48 KB per series-week at 5-minute steps


# --- should-fix 2, 7: CUSUM never alone; bounded customer-facing numbers --------------------

def test_ensemble_any_never_reports_cusum_only_windows():
    s = VigilSettings.from_dict({"ensemble": "any"})
    for kind, model in (("traffic", "bursty"), ("other", "t2")):
        o = R.batch(20, kind, model, settings=s)
        assert all(set(x.detectors) != {"cusum"} for x in o.findings)
        assert o.series_with_fp <= 1


def test_scores_and_p_values_are_bounded():
    cases = [synth.injected(t, 3) for t in ("level_shift", "drop_to_zero", "leak",
                                             "error_burst", "spike")]
    f = detect([c.series for c in cases], baseline=[c.baseline for c in cases])
    assert f
    for x in f:
        assert x.kind == "pattern_shift" or x.p_value >= 1e-12
        assert x.detectors.get("cusum", 0) <= 10.0
        if x.kind == "anomaly" and math.isfinite(x.band_hi) and "baseline_how" in x.detectors:
            assert (x.z > 0) == (x.observed > x.expected) or abs(x.z) < 1


# --- should-fix 4: settings precedence and strict booleans --------------------------------

def test_explicit_min_duration_beats_the_tier_default():
    k = SeriesKey("s", "r1")
    tier0 = VigilSettings().resolve(k, "other", 0)
    assert tier0.min_dur_s == 600                      # tier default applies
    task = VigilSettings().merged({"detectors": {"other": {"baseline_how": {
        "params": {"min_dur_s": 1800}}}}})
    assert task.resolve(k, "other", 0).min_dur_s == 1800
    series = task.merged({"series_overrides": [{"match": {"signal": "s"}, "detectors": {
        "baseline_how": {"params": {"min_dur_s": 300}}}}]})
    assert series.resolve(k, "other", 0).min_dur_s == 300


@pytest.mark.parametrize("bad", [
    {"hard_rules": "false"},
    {"detectors": {"traffic": {"mstl": {"enabled": "false"}}}},
    {"validator": {"adjudicate": 0}},
    {"series_overrides": [{"match": {"signal": "s"}, "detectors": {"mstl": {
        "enabled": "no"}}}]},
])
def test_switches_must_be_real_booleans(bad):
    with pytest.raises(SettingsError, match="true or false"):
        VigilSettings().merged(bad)


# --- should-fix 5: health roll-up cap and stricter skill validation -----------------------

def test_the_availability_cap_applies_to_regions_groups_and_fleet():
    ok = np.full(N, 0.9999)
    bad = ok.copy()
    bad[:200] = 0.0
    vol = np.full(N, 100.0)
    s = [_av("a", "core", bad, vol)] + [_av("a", f"s{i}", ok, vol * 3) for i in range(3)]
    h = compute_health(s, [])
    assert h.regions[0].score <= 69 and any("capped" in w for w in h.regions[0].why)
    regions = {"a": RegionInfo(tier=2, groups=("G",)), "b": RegionInfo(tier=2, groups=("G",))}
    h = compute_health(s + [_av("b", "s", ok, vol)], [], regions=regions)
    assert h.groups[0].score <= 69 and h.fleet.score <= 69


@pytest.mark.parametrize("skill, needle", [
    ({"name": "x", "exclude_signals": "avail"}, "exclude_signals"),
    ({"name": "x", "targets": {"latency": {"p99": "fast"}}}, "targets.latency.p99"),
    ({"name": "x", "slis": {"availability": {"signal": 123}}}, "signal name"),
    ({"name": "x", "weights": {"availability": 0}}, "at least one weight"),
])
def test_skill_validation_rejects_the_reviewed_mistakes(skill, needle):
    assert any(needle in p for p in validate_skill(skill))


# --- should-fix 6: one bad series never aborts the batch -----------------------------------

def test_bad_series_are_skipped_with_reasons_and_the_batch_carries_on():
    good = synth.injected("spike", 4, mag=1.0, dur_min=30)
    k = lambda n: SeriesKey(n, "r1", "s")  # noqa: E731
    m = SignalMeta(kind="other")
    t = synth.REPORT_START + STEP * np.arange(N)
    inf_v = np.full(N, 100.0)
    inf_v[5] = np.inf
    inf = make_series(k("inf"), m, STEP, t, inf_v)
    coarse_b = make_series(k("coarse"), m, 3600, synth.REPORT_START - 7 * 86400
                           + 3600 * np.arange(7 * 24), np.full(7 * 24, 100.0))
    coarse = make_series(k("coarse"), m, STEP, t, np.full(N, 100.0))
    fine_b = make_series(k("fine"), m, 60, synth.REPORT_START - 4 * 604800
                         + 60 * np.arange(4 * 10080), 100 + np.random.default_rng(1).normal(
                             0, 2, 4 * 10080))
    fine = make_series(k("fine"), m, STEP, t, 100 + np.random.default_rng(2).normal(0, 2, N))
    allnan = make_series(k("nan"), m, STEP, t, np.full(N, np.nan))
    skipped = []
    f = detect([good.series, inf, coarse, fine, allnan],
               baseline=[good.baseline, coarse_b, fine_b], skipped=skipped)
    assert any(x.key == good.series.key for x in f)
    why = {d["key"].signal: d["reason"] for d in skipped}
    assert "infinite" in why["inf"] and "coarser" in why["coarse"]
    assert "fine" not in why                     # a finer baseline is resampled
    assert "not scored" in why["nan"]


# --- should-fix 10: traffic share feeds severity --------------------------------------------

def test_traffic_share_raises_severity():
    kw = dict(z=-5, observed=50, expected=100, duration_s=1800, voted=2, applicable=3,
              kind="traffic", direction="down", plane="control")
    assert severity.score(traffic_share=0.9, **kw) > severity.score(traffic_share=0.0, **kw)
