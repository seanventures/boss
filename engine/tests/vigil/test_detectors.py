"""Each detector on its own: a positive case (it finds what was injected) and a negative one
(it stays quiet on clean data, or on the look-alike it must not report)."""
from __future__ import annotations

import numpy as np
import pytest

from boss_engine.vigil.detect import (
    baseline_how as bh, changepoint, counts, cusum, ensemble, errors, fdr, latency, leak, mstl,
    pattern, peers, saturation, severity,
)
from boss_engine.vigil.detect.windows import Candidate, Finding, finding_id, hysteresis
from boss_engine.vigil.series import SeriesKey, join_history

from . import synth

STEP = synth.STEP


def joined(case):
    j, nh = join_history(case.baseline, case.series)
    return j.v, nh


def rng(seed=0):
    return np.random.default_rng(seed)


def label_idx(case):
    lb = case.labels[0]
    return (lb.start - case.series.start) // STEP, (lb.end - case.series.start) // STEP - 1


def overlaps(cands, a, b, slack=6):
    return [c for c in cands if c.s <= b + slack and c.e >= a - slack]


# --- windows -------------------------------------------------------------------------------

def test_hysteresis_opens_holds_merges_and_drops_blips():
    z = np.zeros(40)
    z[5:9] = [2.5, 4.5, 3, 2.1]       # opens at 4.5, held by the 2+ points around it
    z[10:12] = [2.2, 4.1]             # 1-point gap -> merged with the first
    z[20] = 6.0                       # a 1-point blip -> dropped by min_len 3
    z[30:33] = [2.5, 3.0, 3.5]        # never reaches 4 -> never opens
    assert hysteresis(z, 4, 2, merge_gap=2, min_len=3) == [(5, 11)]


def test_hysteresis_does_not_hold_through_missing_points():
    z = np.array([0, 5, 5, np.nan, np.nan, np.nan, 5, 5, 0], dtype=float)
    assert hysteresis(z, 4, 2, merge_gap=0, min_len=1) == [(1, 2), (6, 7)]


def test_finding_id_is_stable_and_depends_on_key_start_and_detectors():
    k = SeriesKey("a", "r", "s")
    a = finding_id(k, 100, ["mstl", "baseline_how"])
    assert a == finding_id(k, 100, ["baseline_how", "mstl"])
    assert a != finding_id(k, 400, ["baseline_how", "mstl"])
    assert a != finding_id(k, 100, ["baseline_how"])


def test_finding_round_trips_through_json_dict():
    f = Finding(id="x", key=SeriesKey("a", "r"), kind="anomaly", direction="up", start=1, end=2,
                peak_ts=1, observed=2.0, expected=1.0, band_lo=float("nan"), band_hi=1.5,
                z=5.0, p_value=1e-5, magnitude_rel=1.0, duration_s=300,
                detectors={"baseline_how": 5.0}, severity=50, notes=["n"])
    g = Finding.from_dict(f.to_dict())
    assert g.to_dict() == f.to_dict() and np.isnan(g.band_lo)


# --- baseline_how --------------------------------------------------------------------------

def _bh_cands(case, direction="both"):
    x, nh = joined(case)
    bl = bh.seasonal_baseline(x, nh, STEP)
    return bl, bh.detect(bl, direction=direction, z_open=4, z_hold=2, merge_gap=2, min_len=3)


def test_baseline_how_finds_a_spike_and_a_dip():
    c = synth.spike(synth.make(1, "other"), rng(1), mag=0.8, dur_min=30)
    _, cands = _bh_cands(c)
    a, b = label_idx(c)
    assert [x.direction for x in overlaps(cands, a, b)] == ["up"]
    c = synth.dip(synth.make(2, "other"), rng(2), mag=0.5, dur_min=45)
    _, cands = _bh_cands(c)
    a, b = label_idx(c)
    assert overlaps(cands, a, b) and overlaps(cands, a, b)[0].direction == "down"


@pytest.mark.parametrize("seed", range(5))
def test_baseline_how_is_quiet_on_clean_series(seed):
    _, cands = _bh_cands(synth.make(seed, "other", heavy_tails=False))
    assert cands == []


def test_baseline_how_respects_the_bad_direction():
    c = synth.spike(synth.make(1, "other"), rng(1), mag=0.8)
    _, cands = _bh_cands(c, direction="down_bad")
    assert cands == []


def test_baseline_how_shrugs_off_one_holiday_week():
    c = synth.holiday_baseline(synth.make(3, "traffic"), rng(3), factor=0.3)
    _, cands = _bh_cands(c)
    assert cands == []


def test_spread_floor_stops_a_flat_series_alarming_on_tiny_wiggles():
    c = synth.make(4, "other", daily_amp=0.0, weekly_amp=0.0, noise=0.0, missing=0.0,
                   jitter=False)
    c.series.v[100:110] *= 1.02      # +2% on a perfectly flat series
    bl, cands = _bh_cands(c)
    assert cands == [] and np.nanmin(bl.spread) > 0


def test_growth_is_projected_only_when_every_week_grew_steadily():
    grow = synth.make(5, "traffic", trend_per_week=0.15)
    x, nh = joined(grow)
    assert bh.seasonal_baseline(x, nh, STEP).growth > 1.05
    _, cands = _bh_cands(grow)
    assert cands == []                # without projection, all week would read "elevated"
    hol = synth.holiday_baseline(synth.make(5, "traffic"), rng(9), factor=0.3)
    x, nh = joined(hol)
    assert bh.seasonal_baseline(x, nh, STEP).growth == 1.0


def test_short_history_falls_back_to_daily_slots_with_stricter_thresholds():
    c = synth.make(6, "other", hist_weeks=1)
    j, nh = join_history(c.baseline, c.series)
    bl = bh.seasonal_baseline(j.v, nh, STEP, t=j.t)
    assert bl.mode == "daily" and bl.strict == 1.6 and bl.len_mult == 2
    assert bl.null_z is not None            # same-kind days of the baseline week calibrate
    two = synth.make(6, "other", hist_weeks=2)
    j, nh = join_history(two.baseline, two.series)
    bl2 = bh.seasonal_baseline(j.v, nh, STEP, t=j.t)
    assert bl2.mode == "weekly" and bl2.strict == 1.4 and bl2.len_mult == 2
    none = synth.make(6, "other", hist_weeks=0)
    bl0 = bh.seasonal_baseline(none.series.v, 0, STEP, t=none.series.t)
    assert bl0.mode == "none"                # learning baseline: no statistical windows


def test_daily_fallback_compares_weekdays_with_weekdays():
    c = synth.make(6, "other", hist_weeks=1, weekly_amp=0.5, heavy_tails=False)
    j, nh = join_history(c.baseline, c.series)
    with_cls = bh.seasonal_baseline(j.v, nh, STEP, t=j.t)
    sat = 5 * 288 + 14 * 12                    # Saturday 14:00 of the report week
    assert abs(with_cls.z[sat]) < 3            # compared with last Saturday and Sunday
    blind = bh.seasonal_baseline(j.v, nh, STEP)  # no calendar: weekdays dominate
    assert blind.z[sat] < -4


def test_same_time_last_week_follows_local_time_across_dst():
    from boss_engine.vigil.tz import utc_offsets
    # report week right after the US autumn change (Sunday 2026-11-01)
    start = synth.REPORT_START - 4 * synth.WEEK
    c = synth.make(8, "other", tz="America/New_York", report_start=start, heavy_tails=False,
                   daily_amp=0.8, noise=0.01, missing=0.0, jitter=False)
    j, nh = join_history(c.baseline, c.series)
    off = utc_offsets("America/New_York", j.t)
    local = bh.seasonal_baseline(j.v, nh, STEP, t=j.t, offsets=off)
    utc = bh.seasonal_baseline(j.v, nh, STEP, t=j.t)
    assert np.nanmax(np.abs(local.z)) < 4 < np.nanmax(np.abs(utc.z))


def test_leave_one_week_out_null_is_centred_on_clean_history():
    x, nh = joined(synth.make(7, "other", heavy_tails=False))
    bl = bh.seasonal_baseline(x, nh, STEP)
    assert abs(np.nanmedian(bl.null_z)) < 0.3 and np.nanpercentile(np.abs(bl.null_z), 99) < 4


# --- mstl ----------------------------------------------------------------------------------

def test_mstl_remainder_flags_a_level_shift_and_not_the_cycles():
    c = synth.level_shift(synth.make(8, "other"), rng(8), mag=0.5, dur_h=6)
    x, nh = joined(c)
    bl = bh.seasonal_baseline(x, nh, STEP)
    z = mstl.remainder_z(x, nh, STEP, expected=bl.b, clean_z=bl.z, spread_floor=50)
    cands = mstl.detect(z, direction="both", z_open=4, z_hold=2, merge_gap=2, min_len=3)
    a, b = label_idx(c)
    assert overlaps(cands, a, b)
    clean = synth.make(9, "other", heavy_tails=False)
    x, nh = joined(clean)
    z = mstl.remainder_z(x, nh, STEP, spread_floor=50)
    assert mstl.detect(z, direction="both", z_open=4, z_hold=2, merge_gap=2, min_len=3) == []


def test_mstl_needs_two_weeks():
    c = synth.make(10, "other", hist_weeks=1)
    x, nh = joined(c)
    assert mstl.remainder_z(x[:nh + 288], nh, STEP) is None


# --- cusum ---------------------------------------------------------------------------------

def test_cusum_path_matches_the_recursion():
    y = rng(0).normal(0, 1, 500) - 0.3
    s, ref = cusum.cusum_path(y), np.zeros(500)
    acc = 0.0
    for i, v in enumerate(y):
        acc = max(0.0, acc + v)
        ref[i] = acc
    assert np.allclose(s, ref)


def test_cusum_finds_a_small_sustained_shift_as_drift():
    z = rng(1).normal(0, 1, 2000)
    z[1000:1100] += 1.5               # never near z=4, but sustained for 8 hours
    cands = cusum.detect(z, direction="up_bad", k=0.5, h=5, min_len=3, drift_min_len=24)
    hit = [c for c in cands if c.s <= 1100 and c.e >= 1000]
    assert hit and hit[0].note == "drift" and abs(hit[0].s - 1000) < 30


def test_cusum_does_not_vote_for_a_short_spike_or_noise():
    z = rng(2).normal(0, 1, 2000)
    z[500] = 6
    assert cusum.detect(z, direction="both", k=0.5, h=5, min_len=3, drift_min_len=24) == [] \
        or all(c.note != "drift" for c in cusum.detect(z, direction="both", k=0.5, h=5,
                                                        min_len=3, drift_min_len=24))


# --- changepoint ---------------------------------------------------------------------------

def test_pelt_snaps_a_late_estimate_back_to_the_true_start():
    z = rng(3).normal(0, 0.5, 300)
    z[100:200] += 6
    assert changepoint.refine(z, 104, 196, pad=12, max_shift=6) == (100, 199)


def test_pelt_leaves_boundaries_alone_without_a_clear_change():
    z = rng(4).normal(0, 1, 300)
    assert changepoint.refine(z, 100, 150, pad=12, max_shift=6) == (100, 150)


# --- counts --------------------------------------------------------------------------------

def _count_inputs(case):
    x, nh = joined(case)
    bl = bh.seasonal_baseline(x, nh, STEP)
    cf = counts.count_factor(case.series.meta.unit, False, STEP)
    lam = bl.b * cf
    return x[nh:] * cf, lam, counts.overdispersion(bl.spread * cf, lam), x, nh, cf


def test_count_test_finds_a_traffic_drop():
    c = synth.gradual_decline(synth.make(11, "traffic"), rng(11), floor=0.2, ramp_h=4, hold_h=4)
    cnt, lam, phi, *_ = _count_inputs(c)
    cands = counts.detect(cnt, lam, phi=phi, direction="both", ratio=0.5, p_eff=1e-4,
                          min_expected=20, merge_gap=2, min_len=3)
    a, b = label_idx(c)
    assert [x.direction for x in overlaps(cands, a, b)] == ["down"]


@pytest.mark.parametrize("seed", range(4))
def test_count_test_is_quiet_on_clean_and_on_sparse_series(seed):
    for case in (synth.make(seed, "traffic"), synth.injected("sparse", seed)):
        cnt, lam, phi, *_ = _count_inputs(case)
        assert counts.detect(cnt, lam, phi=phi, direction="both", ratio=0.5, p_eff=1e-4,
                             min_expected=20, merge_gap=2, min_len=3) == []


def test_traffic_stopped_rule_fires_on_zeros_but_not_on_a_data_gap():
    c = synth.drop_to_zero(synth.make(12, "traffic"), rng(12), dur_min=30)
    cnt, lam, phi, x, nh, cf = _count_inputs(c)
    prior = np.fmax(x[nh - 288:-288] * cf, x[nh - 2016:-2016] * cf)
    hard = counts.drop_to_zero(cnt, lam, prior, phi=phi, p_eff=1e-4, min_len=3)
    assert len(hard) == 1 and hard[0].hard == "drop_to_zero"
    g = synth.data_gap(synth.make(12, "traffic"), rng(12), dur_h=2)
    cnt, lam, phi, x, nh, cf = _count_inputs(g)
    prior = np.fmax(x[nh - 288:-288] * cf, x[nh - 2016:-2016] * cf)
    assert counts.drop_to_zero(cnt, lam, prior, phi=phi, p_eff=1e-4, min_len=3) == []


def test_zeros_on_a_quiet_series_are_not_traffic_stopped():
    c = synth.injected("sparse", 3)
    cnt, lam, phi, x, nh, cf = _count_inputs(c)
    prior = np.fmax(x[nh - 288:-288] * cf, x[nh - 2016:-2016] * cf)
    assert counts.drop_to_zero(cnt, lam, prior, phi=phi, p_eff=1e-4, min_len=3) == []


def test_tail_p_matches_scipy_poisson_without_overdispersion():
    from scipy import stats

    p = counts.tail_p(np.array([3.0]), np.array([10.0]), 1.0, "down")
    assert p[0] == pytest.approx(stats.poisson.cdf(3, 10))
    wide = counts.tail_p(np.array([3.0]), np.array([10.0]), 4.0, "down")
    assert wide[0] > p[0]                    # overdispersion makes a dip less surprising


# --- latency -------------------------------------------------------------------------------

def _lat_cands(case, **kw):
    x, nh = joined(case)
    xt = latency.transform(x, None, 0)
    bl = bh.seasonal_baseline(xt, nh, STEP, log_space=True)
    return latency.detect(bl, x[nh:], unit="ms", quantile=0.95, min_rel=kw.get("min_rel", 0.2),
                          abs_floor_ms=kw.get("abs", 25), z_open=4, z_hold=2, merge_gap=2,
                          min_len=3)


def test_latency_regression_is_found():
    c = synth.latency_regression(synth.make(13, "latency"), rng(13), factor=1.6, dur_h=2)
    a, b = label_idx(c)
    assert overlaps(_lat_cands(c), a, b)


def test_latency_ignores_faster_and_sub_floor_changes():
    c = synth.latency_regression(synth.make(14, "latency"), rng(14), factor=0.5, dur_h=2)
    assert _lat_cands(c) == []                          # faster is never bad
    c = synth.latency_regression(synth.make(15, "latency"), rng(15), factor=1.6, dur_h=2)
    assert _lat_cands(c, abs=200) == []                 # +70 ms is below a 200 ms floor
    assert _lat_cands(c, min_rel=1.0) == []             # +60% is below a +100% floor


def test_latency_low_volume_buckets_are_ignored():
    v = np.array([100.0, 900.0, 110.0])
    vol = np.array([500.0, 3.0, 500.0])
    out = latency.transform(v, vol, 50)
    assert np.isnan(out[1]) and np.isfinite(out[0])
    assert latency.min_volume(0.99, None, 50, 200) == 200
    assert latency.min_volume(0.95, 10, 50, 200) == 10


def test_latency_units_convert_to_ms_for_the_absolute_floor():
    ok = latency.floor_ok(np.array([0.2]), np.array([0.1]), unit="s", quantile=0.95,
                          min_rel=0.2, abs_floor_ms=25)
    assert ok[0]                                        # +100 ms
    ok = latency.floor_ok(np.array([0.11]), np.array([0.1]), unit="s", quantile=0.99,
                          min_rel=0.05, abs_floor_ms=25)
    assert not ok[0]                                    # +10 ms < 50 ms (p99 doubles)


# --- errors --------------------------------------------------------------------------------

def _err_cands(case):
    x, nh = joined(case)
    vol = np.concatenate([case.baseline.volume, case.series.volume])
    bl = bh.seasonal_baseline(x, nh, STEP, abs_floor=0.00125)
    base = errors.overall_rate(x[:nh], vol[:nh])
    p0 = errors.expected_ratio(bl, base)
    p0h = np.maximum(np.nan_to_num(bl.null_b, nan=base), base)
    phi = errors.estimate_phi(errors.binomial_z(x[:nh], vol[:nh], p0h, 1.0))
    z = errors.binomial_z(x[nh:], vol[nh:], p0, phi)
    return errors.detect(z, x[nh:], p0, min_pp=0.5, min_ratio=2, z_open=3.7, z_hold=2,
                         merge_gap=2, min_len=3)


def test_error_burst_is_found():
    c = synth.error_burst(synth.make(16, "errors"), rng(16), ratio=0.02, dur_min=30)
    a, b = label_idx(c)
    assert overlaps(_err_cands(c), a, b)


@pytest.mark.parametrize("seed", range(4))
def test_errors_quiet_on_clean_series(seed):
    assert _err_cands(synth.make(seed, "errors")) == []


def test_errors_below_the_percentage_point_floor_are_ignored():
    c = synth.error_burst(synth.make(17, "errors"), rng(17), ratio=0.003, dur_min=60)
    assert _err_cands(c) == []                         # +0.26pp < 0.5pp


def test_two_errors_out_of_four_requests_is_not_significant():
    z = errors.binomial_z(np.array([0.5]), np.array([4.0]), np.array([0.01]), 1.0)
    assert z[0] < 10
    big = errors.binomial_z(np.array([0.5]), np.array([4000.0]), np.array([0.01]), 1.0)
    assert big[0] > 100


def test_burn_rate_page_needs_both_windows():
    r = np.full(2016 + 288, 0.0005)
    r[2016 + 100:2016 + 124] = 0.03          # 2 hours at 30x a 99.9% budget
    page = errors.burn_rate_page(r, 2016, STEP, 0.999)
    assert page[110] and not page[50]
    r2 = np.full(2016 + 288, 0.0005)
    r2[2016 + 100] = 0.1                     # one 5-minute blip: the hour stays under 14.4x
    assert not errors.burn_rate_page(r2, 2016, STEP, 0.999).any()


def test_budget_consumed_share():
    r = np.full(12, 0.01)
    used = errors.budget_consumed(r, np.full(12, 100.0), 0, 11, STEP, 0.999)
    assert used == pytest.approx(12 * 1.0 / (0.001 * 100 * 8640))


# --- saturation ----------------------------------------------------------------------------

def test_saturation_limit_and_throttling_hard_rules():
    v = np.full(50, 60.0)
    v[10:20] = 95.0
    k = SeriesKey("memory_pct")
    c = saturation.detect(v, key=k, unit="%", limit=0.9, throttle=0.25, min_len=3, merge_gap=1)
    assert len(c) == 1 and (c[0].s, c[0].e) == (10, 19) and c[0].hard == "saturation_limit"
    t = np.full(50, 0.1)
    t[5:30] = 0.4
    c = saturation.detect(t, key=SeriesKey("cpu_throttled_ratio"), unit="ratio", limit=0.9,
                          throttle=0.25, min_len=3, merge_gap=1)
    assert c and c[0].hard == "throttling"


def test_saturation_skips_short_breaches_and_unknown_capacity():
    v = np.full(50, 60.0)
    v[10:12] = 99.0
    assert saturation.detect(v, key=SeriesKey("m"), unit="%", limit=0.9, throttle=0.25,
                             min_len=3, merge_gap=0) == []
    assert saturation.detect(v * 1e6, key=SeriesKey("m"), unit="bytes", limit=0.9,
                             throttle=0.25, min_len=3, merge_gap=0) == []


# --- leak ----------------------------------------------------------------------------------

def _leak(case):
    x, nh = joined(case)
    bl = bh.seasonal_baseline(x, nh, STEP)
    return leak.detect(x[nh:], STEP, expected=bl.b, unit=case.series.meta.unit, ttl_days=7,
                       min_growth_per_day=0.1, p_max=1e-4)


def test_leak_is_found_with_time_to_limit():
    r = _leak(synth.leak(synth.make(18, "saturation"), rng(18), per_day=6))
    assert r is not None and r.ttl_days is not None and r.ttl_days < 7
    assert r.p_value < 1e-4 and r.slope_per_day == pytest.approx(6, rel=0.3)


@pytest.mark.parametrize("seed", range(4))
def test_no_leak_on_clean_series(seed):
    assert _leak(synth.make(seed, "saturation")) is None


def test_a_step_up_is_not_a_leak():
    c = synth.make(19, "saturation")
    c.series.v[1000:] += 15
    assert _leak(c) is None


# --- pattern -------------------------------------------------------------------------------

def _pattern(case):
    j, nh = join_history(case.baseline, case.series)
    return pattern.detect(j.v, j.t, nh, STEP, weeks=4, corr=0.8, shift=0.25)


def test_weekly_pattern_change_is_found():
    r = _pattern(synth.pattern_change(synth.make(20, "traffic"), rng(20), shift_h=10))
    assert r is not None and r.corr < 0.8 and r.shift >= 0.25
    assert 0.8 < r.level_ratio < 1.25            # same volume, new shape


def test_pattern_ignores_clean_weeks_level_shifts_and_short_incidents():
    assert _pattern(synth.make(21, "traffic")) is None
    c = synth.make(22, "traffic")
    c.series.v *= 1.4                                   # same shape, higher level
    assert _pattern(c) is None
    assert _pattern(synth.drop_to_zero(synth.make(23, "traffic"), rng(23), dur_min=120)) is None


# --- peers ---------------------------------------------------------------------------------

def _peer_items(bad_region=None, factor=3.0, n=5):
    """Error ratios in n regions, as the summaries a shard writes (observed vs expected)."""
    items = []
    for i, r in enumerate(["eu-1", "eu-2", "eu-3", "eu-4", "eu-5"][:n]):
        c = synth.make(30 + i, "errors", signal="err", region=r, service="api")
        if r == bad_region:
            c.series.v[700:760] = 0.0004 * factor * 10
        j, nh = join_history(c.baseline, c.series)
        bl = bh.seasonal_baseline(j.v, nh, STEP, t=j.t, abs_floor=0.00125)
        exp = np.maximum(np.nan_to_num(bl.b, nan=0.0004), 0.0004)
        items.append(peers.PeerSummary(key=c.series.key, meta=c.series.meta, step_s=STEP,
                                       t=c.series.t, observed=c.series.v, expected=exp))
    return items


def test_peer_outlier_is_found_against_its_group():
    res = peers.detect(_peer_items("eu-3"), {"EU": ["eu-1", "eu-2", "eu-3", "eu-4", "eu-5"]},
                       z_open=4, min_peers=3, merge_gap=2, min_len=3)
    assert res and {r.item.key.region for r in res} == {"eu-3"}
    assert res[0].candidate.s <= 760 and res[0].candidate.e >= 700
    assert res[0].expected_at(res[0].candidate.peak) < 0.005


def test_peers_quiet_when_all_regions_are_alike_or_the_group_is_too_small():
    groups = {"EU": ["eu-1", "eu-2", "eu-3", "eu-4", "eu-5"]}
    assert peers.detect(_peer_items(), groups, z_open=4, min_peers=3, merge_gap=2,
                        min_len=3) == []
    assert peers.detect(_peer_items("eu-3", n=2), groups, z_open=4, min_peers=3, merge_gap=2,
                        min_len=3) == []


def test_three_peers_need_a_stronger_deviation():
    groups = {"EU": ["eu-1", "eu-2", "eu-3"]}
    big = peers.detect(_peer_items("eu-3", n=3), groups, z_open=4, min_peers=3, merge_gap=2,
                       min_len=3)
    assert big and big[0].n_peers == 3


def test_peer_summary_round_trips_through_json():
    import json
    it = _peer_items(n=1)[0]
    back = peers.PeerSummary.from_dict(json.loads(json.dumps(it.to_dict())))
    assert np.array_equal(back.observed, it.observed, equal_nan=True) and back.key == it.key


# --- fdr -----------------------------------------------------------------------------------

def test_benjamini_hochberg_matches_the_textbook_example():
    p = [0.01, 0.04, 0.03, 0.005, 0.5]
    keep = fdr.benjamini_hochberg(p, 0.05)
    assert list(keep) == [True, True, True, True, False]
    assert list(fdr.benjamini_hochberg(p, 0.03)) == [True, False, False, True, False]
    assert not fdr.benjamini_hochberg(p, 0.02).any()
    from scipy import stats
    assert np.allclose(fdr.bh_adjusted(p), stats.false_discovery_control(p))


def test_null_windows_use_the_same_windowing_and_rank_by_area():
    null_z = rng(5).normal(0, 1, 8064)
    nw = fdr.null_windows(null_z, "up", z_hold=2, merge_gap=2, min_len=3)
    assert nw.usable and nw.span == 8064
    small = fdr.window_p(float(np.median(nw.areas)), nw, 2016)
    big = fdr.window_p(10 * float(nw.areas[-1]), nw, 2016)
    huge = fdr.window_p(100 * float(nw.areas[-1]), nw, 2016)
    assert small > 0.5 and big < 0.01 and fdr.P_MIN <= huge <= big


def test_calibration_penalises_a_series_that_is_often_this_unusual():
    z = np.zeros(2016)
    z[10:13] = 5.0
    area = fdr.window_area(z, 10, 12, "up")
    quiet = fdr.null_windows(rng(6).normal(0, 0.5, 8064), "up", z_hold=2, merge_gap=2,
                             min_len=3)
    noisy = fdr.null_windows(rng(6).standard_t(2, 8064) * 2, "up", z_hold=2, merge_gap=2,
                             min_len=3)
    assert fdr.window_p(area, quiet, 2016, mean_z=5, length=3) < \
        fdr.window_p(area, noisy, 2016, mean_z=5, length=3)


def test_a_long_window_is_calibrated_not_skipped():
    null_z = rng(7).normal(0, 1, 8064)
    nw = fdr.null_windows(null_z, "down", z_hold=2, merge_gap=2, min_len=3)
    z = np.full(2016, -3.0)                         # the whole week 3 spreads low
    p = fdr.window_p(fdr.window_area(z, 0, 2015, "down"), nw, 2016, mean_z=3, length=2016)
    assert p < 1e-6


def test_without_a_null_the_normal_tail_is_used_with_a_floor():
    empty = fdr.null_windows(None, "up", z_hold=2, merge_gap=2, min_len=3)
    assert not empty.usable
    assert fdr.window_p(100.0, empty, 2016, mean_z=50, length=30) == fdr.P_MIN
    assert fdr.window_p(3.0, empty, 2016, mean_z=1.0, length=3) == 1.0


# --- ensemble ------------------------------------------------------------------------------

def C(det, s, e, score=5.0, d="up", hard=None, note=None):
    return Candidate(detector=det, s=s, e=e, direction=d, score=score, peak=s, hard=hard,
                     note=note)


def test_ensemble_primary_plus_one():
    cl = ensemble.cluster([C("baseline_how", 10, 20), C("mstl", 12, 22)], merge_gap=2)
    assert len(cl) == 1 and (cl[0].s, cl[0].e) == (10, 22)
    ensemble.decide(cl[0], rule="primary+1", primary="baseline_how", applicable=3,
                    hard_rules=True, strong_z=6, strong_len=6)
    assert cl[0].accepted
    lone = ensemble.cluster([C("mstl", 10, 20)], merge_gap=2)[0]
    ensemble.decide(lone, rule="primary+1", primary="baseline_how", applicable=3,
                    hard_rules=True, strong_z=6, strong_len=6)
    assert not lone.accepted
    strong = ensemble.cluster([C("baseline_how", 10, 20, score=9)], merge_gap=2)[0]
    ensemble.decide(strong, rule="primary+1", primary="baseline_how", applicable=3,
                    hard_rules=True, strong_z=6, strong_len=6)
    assert strong.accepted


def test_cusum_alone_is_never_enough_in_any_mode():
    for rule in ("any", "majority", "primary+1"):
        cl = ensemble.cluster([C("cusum", 10, 40, note="drift")], merge_gap=2)[0]
        assert not ensemble.decide(cl, rule=rule, primary="baseline_how", applicable=2,
                                   hard_rules=True, strong_z=6, strong_len=6).accepted


def test_co_primaries_either_can_lead():
    for lead in ("counts", "baseline_how"):
        cl = ensemble.cluster([C(lead, 10, 20), C("mstl", 10, 20)], merge_gap=2)[0]
        assert ensemble.decide(cl, rule="primary+1", primary=("counts", "baseline_how"),
                               applicable=4, hard_rules=True, strong_z=6,
                               strong_len=6).accepted


def test_ensemble_any_majority_and_hard_rules():
    cl = ensemble.cluster([C("mstl", 10, 20)], merge_gap=2)[0]
    assert ensemble.decide(cl, rule="any", primary="baseline_how", applicable=3,
                           hard_rules=True, strong_z=6, strong_len=6).accepted
    cl = ensemble.cluster([C("mstl", 10, 20), C("cusum", 5, 20)], merge_gap=2)[0]
    assert ensemble.decide(cl, rule="majority", primary="baseline_how", applicable=3,
                           hard_rules=True, strong_z=6, strong_len=6).accepted
    cl = ensemble.cluster([C("mstl", 10, 20)], merge_gap=2)[0]
    assert not ensemble.decide(cl, rule="majority", primary="baseline_how", applicable=3,
                               hard_rules=True, strong_z=6, strong_len=6).accepted
    h = ensemble.cluster([C("counts", 10, 20, hard="drop_to_zero", d="down")], merge_gap=2)[0]
    assert ensemble.decide(h, rule="primary+1", primary="counts", applicable=3,
                           hard_rules=True, strong_z=6, strong_len=6).accepted
    assert not ensemble.decide(h, rule="primary+1", primary="counts", applicable=3,
                               hard_rules=False, strong_z=6, strong_len=6).accepted


def test_cusum_votes_but_never_chains_windows():
    cands = [C("baseline_how", 10, 12), C("baseline_how", 50, 52), C("cusum", 0, 60)]
    cl = ensemble.cluster(cands, merge_gap=2)
    assert [(k.s, k.e) for k in cl] == [(10, 12), (50, 52)]
    assert all("cusum" in k.votes for k in cl)


# --- severity ------------------------------------------------------------------------------

def test_severity_grows_with_strength_size_duration_and_agreement():
    base = dict(observed=150, expected=100, duration_s=1800, voted=2, applicable=3,
                kind="other", direction="up")
    s1 = severity.score(z=5, **base)
    assert severity.score(z=9, **base) > s1
    assert severity.score(z=5, **{**base, "observed": 300}) > s1
    assert severity.score(z=5, **{**base, "duration_s": 6 * 3600}) > s1
    assert severity.score(z=5, **{**base, "voted": 3}) > s1
    assert 0 <= s1 <= 100


def test_severity_weights_traffic_drops_and_hard_rule_floors():
    a = severity.score(z=-5, observed=50, expected=100, duration_s=900, voted=1, applicable=3,
                       kind="traffic", direction="down")
    b = severity.score(z=5, observed=150, expected=100, duration_s=900, voted=1, applicable=3,
                       kind="traffic", direction="up")
    assert a > b
    c = severity.score(z=0.5, observed=0, expected=0.5, duration_s=900, voted=1, applicable=3,
                       kind="traffic", direction="down", hard=("drop_to_zero",))
    assert c >= 70 and severity.bucket(c) == "critical"
    assert severity.bucket(10) == "appendix"
