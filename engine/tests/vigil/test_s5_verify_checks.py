"""Operation Vigil S5: every deterministic validation check (verify.py) on synthetic series with
known shapes — the change-point re-check, coverage (gaps, lost scrape targets, counter resets),
the alternate source, baseline sensitivity (3 weeks / 5 weeks / suspect week dropped, 2 of 3),
peers within a region (replicas, zones), known changes (deploys, maintenance, holidays) and the
feedback exclusions. No database, no network, no model."""
from __future__ import annotations

import numpy as np

from boss_engine.vigil import verify as vf
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.series import Series, SeriesKey, SignalMeta
from boss_engine.vigil.settings import VigilSettings

STEP = 300
WEEK = 7 * 86400
T0 = 1_764_547_200          # a Monday 00:00 UTC


def _series(key, t, v, *, kind="traffic", counter=False, step=STEP):
    return Series(key, SignalMeta(kind=kind, counter=counter), step, np.asarray(t, dtype=np.int64),
                  np.asarray(v, dtype=float))


def _finding(key, start, end, *, direction="down", observed=40.0, expected=100.0,
             kind="anomaly", z=-8.0):
    return Finding(id=f"f-{key.region}-{start}", key=key, kind=kind, direction=direction,
                   start=start, end=end, peak_ts=start, observed=observed, expected=expected,
                   band_lo=expected * 0.9, band_hi=expected * 1.1, z=z, p_value=1e-6,
                   magnitude_rel=(observed - expected) / expected, duration_s=end - start,
                   detectors={"baseline_how": z}, severity=70)


KEY = SeriesKey("rps", "eu-west-1", "checkout")


# ── change point ──────────────────────────────────────────────────────────────────────────────

def _fine(start, end, drop_at, pad=3600, step=60, low=40.0, high=100.0):
    t = np.arange(start - pad, end + pad, step)
    v = np.where((t >= drop_at) & (t < end), low, high).astype(float)
    return _series(KEY, t, v, step=step)


def test_the_change_point_sits_at_the_reported_start():
    s0, e0 = T0 + 10 * 3600, T0 + 11 * 3600
    f = _finding(KEY, s0, e0)
    ctx = vf.Context(requery=lambda k, a, b: _fine(s0, e0, drop_at=s0))
    got = vf.check_changepoint(f, ctx)
    assert got.result == "agree", got.detail
    assert vf.check_requery(f, ctx).result == "agree"


def test_a_change_elsewhere_in_the_window_disagrees():
    s0, e0 = T0 + 10 * 3600, T0 + 14 * 3600
    f = _finding(KEY, s0, e0)
    # The level actually dropped 2 h into the reported window: another event.
    ctx = vf.Context(requery=lambda k, a, b: _fine(s0, e0, drop_at=s0 + 2 * 3600))
    assert vf.check_changepoint(f, ctx).result == "disagree"


def test_a_leak_has_no_single_onset_to_recheck():
    f = _finding(KEY, T0, T0 + 86400, kind="leak", direction="up")
    assert vf.check_changepoint(f, vf.Context(requery=lambda *a: None)).result == "skipped"


# ── coverage ──────────────────────────────────────────────────────────────────────────────────

def _flat(n=288 * 2, value=100.0, key=KEY, counter=False):
    t = T0 + np.arange(n) * STEP
    return _series(key, t, np.full(n, value), counter=counter)


def test_lost_scrape_targets_reject_a_drop():
    s = _flat()
    f = _finding(KEY, T0 + 3600, T0 + 7200)
    up = _series(KEY, s.t, np.where((s.t >= T0 + 3600) & (s.t < T0 + 7200), 0.5, 1.0))
    ctx = vf.Context(series={KEY: s}, up=lambda *a: up)
    got = vf.check_coverage(f, ctx)
    assert got.result == "disagree" and "scrape targets" in got.detail
    assert vf.decide([got]) == "rejected"


def test_a_counter_reset_rejects_the_finding():
    s = _flat(counter=True)
    f = _finding(KEY, T0 + 3600, T0 + 7200, direction="up", observed=500)
    ctx = vf.Context(series={KEY: s}, resets=lambda *a: 2)
    got = vf.check_coverage(f, ctx)
    assert got.result == "disagree" and "reset" in got.detail


def test_full_coverage_agrees_and_says_what_it_checked():
    s = _flat(counter=True)
    f = _finding(KEY, T0 + 3600, T0 + 7200)
    up = _series(KEY, s.t, np.ones(len(s.t)))
    got = vf.check_coverage(f, vf.Context(series={KEY: s}, up=lambda *a: up,
                                          resets=lambda *a: 0))
    assert got.result == "agree" and "targets up 100%" in got.detail and "no counter" in got.detail


def test_a_gap_is_missing_data_not_a_drop():
    s = _flat()
    s.v[(s.t >= T0 + 3600) & (s.t < T0 + 7200)] = np.nan
    f = _finding(KEY, T0 + 3600, T0 + 7200)
    assert vf.check_coverage(f, vf.Context(series={KEY: s})).result == "disagree"


# ── alternate source ──────────────────────────────────────────────────────────────────────────

def test_the_alternate_source_agrees_or_not():
    f = _finding(KEY, T0 + 3600, T0 + 7200)
    same = _series(KEY, [T0 + 3600, T0 + 3900], [42.0, 41.0])
    other = _series(KEY, [T0 + 3600, T0 + 3900], [99.0, 101.0])
    assert vf.check_alternate(f, vf.Context(alternate=lambda *a: same)).result == "agree"
    assert vf.check_alternate(f, vf.Context(alternate=lambda *a: other)).result == "disagree"
    assert vf.check_alternate(f, vf.Context()).result == "skipped"


# ── baseline sensitivity ──────────────────────────────────────────────────────────────────────

def _weekly(weeks, *, odd_week=None, odd_value=60.0):
    n = weeks * WEEK // STEP
    t = T0 + np.arange(n) * STEP
    v = 100.0 + 10 * np.sin(2 * np.pi * (t - T0) / 86400.0)
    if odd_week is not None:
        m = (t >= T0 + odd_week * WEEK) & (t < T0 + (odd_week + 1) * WEEK)
        v[m] = odd_value
    return t, v


def test_the_suspect_week_is_the_one_most_unlike_the_others():
    t, v = _weekly(5, odd_week=2)
    b = _series(KEY, t, v)
    assert vf._suspect_week(b) == 2
    names = [n for n, _v in vf.baseline_variants(b, 5)]
    assert names == ["3 weeks", "5 weeks", "suspect week 3 of 5 dropped"]
    dropped = dict(vf.baseline_variants(b, 5))["suspect week 3 of 5 dropped"]
    assert np.isnan(dropped.v[(t >= T0 + 2 * WEEK) & (t < T0 + 3 * WEEK)]).all()


def test_baseline_survival_counts(monkeypatch):
    t, v = _weekly(5, odd_week=2)
    b = _series(KEY, t, v)
    f = _finding(KEY, T0 + 5 * WEEK + 3600, T0 + 5 * WEEK + 7200)
    s = _series(KEY, T0 + 5 * WEEK + np.arange(288) * STEP, np.full(288, 40.0))
    ctx = vf.Context(series={KEY: s}, baseline={KEY: b}, baseline_weeks_pulled=5)
    for survive, want in ((3, "agree"), (2, "agree"), (1, "disagree"), (0, "disagree")):
        calls = {"n": 0}

        def survives(*_a, k=survive, calls=calls):
            calls["n"] += 1
            return calls["n"] <= k

        monkeypatch.setattr(vf, "_survives", survives)
        got = vf.check_baseline(f, ctx)
        assert got.result == want, (survive, got.detail)
        assert f"{survive} of 3" in got.detail


# ── peers within a region ─────────────────────────────────────────────────────────────────────

def test_replica_peers_say_whether_one_zone_or_all_moved():
    keys = [SeriesKey("rps", "eu-west-1", "checkout", (("zone", z),)) for z in "abc"]
    n = 288
    t = T0 + np.arange(n) * STEP
    win = (t >= T0 + 3600) & (t < T0 + 7200)
    series, base = {}, {}
    for i, k in enumerate(keys):
        v = np.full(n, 100.0) + np.random.default_rng(i).normal(0, 1, n)
        if i == 0:
            v[win] = 40.0
        series[k] = _series(k, t, v)
        base[k] = _series(k, t, np.full(n, 100.0) + np.random.default_rng(10 + i).normal(0, 1, n))
    f = _finding(keys[0], T0 + 3600, T0 + 7200)
    got = vf.check_peers(f, vf.Context(series=series, baseline=base))
    assert got.result == "agree" and "0 of 2 other zones moved too (only this one)" in got.detail


# ── known changes ─────────────────────────────────────────────────────────────────────────────

def test_maintenance_makes_a_finding_inconclusive_and_a_deploy_names_a_cause():
    f = _finding(KEY, T0 + 3600, T0 + 5400)
    maint = vf.Context(changes=[{"kind": "maintenance", "at": T0 + 3000, "end": T0 + 7200,
                                 "title": "Sunday patching", "service": ["checkout"]}])
    got = vf.check_changes(f, maint)
    assert got.result == "disagree" and "Sunday patching" in got.detail
    assert vf.decide([got, vf.Check("requery", "agree")]) == "inconclusive"
    other = vf.Context(changes=[{"kind": "maintenance", "at": T0 + 3000, "end": T0 + 7200,
                                 "title": "x", "service": ["payments"]}])
    assert vf.check_changes(f, other).result == "agree"
    deploy = vf.Context(changes=[{"kind": "deploy", "at": T0 + 3000, "title": "checkout r42",
                                  "service": "checkout"}])
    got = vf.check_changes(f, deploy)
    assert got.result == "agree" and "checkout r42" in got.detail and "10 min before" in got.detail


def test_a_traffic_drop_on_a_holiday_is_expected():
    day = "2025-12-01"
    s = _flat()
    f = _finding(KEY, T0 + 3600, T0 + 7200)
    got = vf.check_changes(f, vf.Context(series={KEY: s}, holidays=[day]))
    assert got.result == "disagree" and day in got.detail
    up = _finding(KEY, T0 + 3600, T0 + 7200, direction="up")
    assert vf.check_changes(up, vf.Context(series={KEY: s}, holidays=[day])).result == "agree"


# ── exclusions (feedback) ─────────────────────────────────────────────────────────────────────

def test_an_excluded_window_rejects_the_finding_even_weekly():
    st = VigilSettings.from_dict({"series_overrides": [{
        "match": {"signal": "rps", "region": "eu-west-1"},
        "exclude": [{"start": T0 + 3000, "end": T0 + 8000, "reason": "maintenance",
                     "every": "week"}]}]})
    f = _finding(KEY, T0 + WEEK + 3600, T0 + WEEK + 7200)
    got = vf.check_exclusions(f, vf.Context(settings=st))
    assert got.result == "disagree" and "maintenance" in got.detail
    assert vf.decide([got, vf.Check("requery", "agree")]) == "rejected"
    other = _finding(SeriesKey("rps", "us-east-1", "checkout"), T0 + 3600, T0 + 7200)
    assert vf.check_exclusions(other, vf.Context(settings=st)).result == "skipped"


def test_verify_runs_every_check_and_records_them():
    s = _flat()
    f = _finding(KEY, T0 + 3600, T0 + 7200)
    v = vf.verify([f], vf.Context(series={KEY: s}))[0]
    assert [c.check for c in v.checks] == list(vf.CHECKS)
    d = v.as_dict()
    assert "cost" not in d and "bounds" not in d
