"""Follow-ups from the S4 demo pipeline run (#542): skill targets in the roll-up, pattern shift
vs availability, steady (chronic) burn, and min_peers."""
from __future__ import annotations

import numpy as np
import pytest

from boss_engine.vigil.detect import detect, peers
from boss_engine.vigil.group import group
from boss_engine.vigil.health import compute_health
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series
from boss_engine.vigil.settings import PARAMS

from . import synth

STEP = synth.STEP
N = 2016
T = synth.REPORT_START + STEP * np.arange(N)


def _av(region, svc, value, vol=1000.0):
    return make_series(SeriesKey("avail", region, svc), SignalMeta(kind="availability",
                                                                  unit="ratio"),
                       STEP, T, np.full(N, value), np.full(N, vol))


# --- 1: roll-up uses the skill's targets ----------------------------------------------------

def test_rollup_holds_skill_covered_services_to_the_skills_target():
    skill = {"name": "strict-api", "services": ["api"], "targets": {"availability": 0.9999}}
    h = compute_health([_av("eu-1", "api", 0.9995)], [], skills=[skill])
    u, r = h.units[0], h.regions[0]
    assert u.availability_missed and u.availability_target == 0.9999
    # the region is held to the skill's 99.99%, not the settings' 99.9%
    assert r.availability_target == pytest.approx(0.9999) and r.score <= 69
    assert h.fleet.score <= 69 and h.fleet.availability_target == pytest.approx(0.9999)


def test_rollup_caps_on_the_skill_target_even_when_units_score_well():
    """A region whose units each score well but whose traffic-weighted availability misses
    the skill-weighted objective is capped (the case the demo hit)."""
    skill = {"name": "strict", "services": ["a", "b"], "targets": {"availability": 0.9999},
             "availability_cap": 100, "weights": {"availability": 0.0, "anomaly": 1.0}}
    s = [_av("eu-1", "a", 0.9995), _av("eu-1", "b", 0.9995)]
    h = compute_health(s, [], skills=[skill])
    assert all(u.score > 69 for u in h.units)               # the skill removed the unit cap
    r = h.regions[0]
    assert r.score <= 69 and "99.99%" in " ".join(r.why)
    plain = compute_health(s, []).regions[0]
    assert plain.score > 69                                  # 99.95% meets the settings 99.9%


def test_rollup_mixes_targets_by_traffic():
    skill = {"name": "strict-api", "services": ["api"], "targets": {"availability": 0.9999}}
    s = [_av("eu-1", "api", 0.99999, vol=100.0), _av("eu-1", "web", 0.9995, vol=900.0)]
    r = compute_health(s, [], skills=[skill]).regions[0]
    assert r.availability_target == pytest.approx(0.1 * 0.9999 + 0.9 * 0.999)
    assert r.score > 69                      # 99.95% against a 99.909% objective: met
    plain = compute_health([_av("eu-1", "web", 0.9995)], []).regions[0]
    assert plain.availability_target == 0.999 and plain.grade != "Unknown"


# --- 2: a reshaped week is not lost traffic -------------------------------------------------

def test_a_moved_daily_peak_is_a_finding_not_lost_availability():
    c = synth.make(41, "traffic", plane="data", missing=0.0)
    rng = np.random.default_rng(41)
    synth.pattern_change(c, rng, shift_h=4.0)
    f = detect([c.series], baseline=[c.baseline])
    assert any(x.kind == "pattern_shift" for x in f)
    windows = [x for x in f if x.kind == "anomaly"]
    assert windows and all(x.explained and x.severity < 45 for x in windows)
    u = compute_health([c.series], f).units[0]
    assert not any("below expected" in w for w in u.why)
    assert u.availability is not None and not u.availability_missed
    assert group(f).problems == []           # findings only, never a problem


def test_a_daily_outage_at_a_lower_level_still_costs_traffic():
    from . import review_cases as R
    o = R.batch(1, "traffic", inject=R.daytime(0.4), plane="data")
    assert not any(x.explained for x in o.findings if x.kind == "anomaly")


# --- 3: chronic burn ----------------------------------------------------------------------

def _errors_with_daily_burn(seed, base_burn=0.03, report_burn=None):
    c = synth.make(seed, "errors", missing=0.0)
    for s in (c.baseline, c.series):
        hour = (s.t % 86400) // 3600
        m = (hour >= 2) & (hour < 4)
        s.v[m] = base_burn
    if report_burn is not None:
        s = c.series
        hour = (s.t % 86400) // 3600
        day = (s.t - s.t[0]) // 86400
        m = (hour >= 2) & (hour < 4) & (day == 3)
        s.v[m] = report_burn
    return c


def test_a_burn_that_happens_every_baseline_week_is_chronic_not_an_incident():
    c = _errors_with_daily_burn(42)
    f = detect([c.series], baseline=[c.baseline])
    burns = [x for x in f if "burn" in " ".join(x.notes)]
    assert burns and all(x.kind == "chronic_burn" and x.severity < 45 for x in burns)
    assert not any(x.kind == "anomaly" for x in f)
    assert any("every" in n or "each of the" in n for x in burns for n in x.notes)
    assert group(f).problems == []
    u = compute_health([c.series], f).units[0]
    assert u.components["anomaly"] == 100.0   # not anomaly load; errors component still counts
    assert u.components["errors"] is not None and u.components["errors"] < 90


def test_a_burn_that_rises_above_its_own_baseline_is_still_an_incident():
    c = _errors_with_daily_burn(43, report_burn=0.10)
    f = detect([c.series], baseline=[c.baseline])
    day3 = int(c.series.t[0]) + 3 * 86400
    rising = [x for x in f if x.kind == "anomaly" and day3 <= x.start < day3 + 86400]
    assert rising and "errors" in rising[0].detectors


# --- 4: min_peers ---------------------------------------------------------------------------

def _summaries(n, outlier_dev=0.25):
    out = []
    for i in range(n):
        dev = np.zeros(N)
        if i == 0:
            dev[600:640] = outlier_dev
        out.append(peers.PeerSummary(key=SeriesKey("rps", f"r{i}", "api"),
                                     meta=SignalMeta(kind="traffic"), step_s=STEP, t=T,
                                     observed=1.0 + dev, expected=np.ones(N)))
    return out


def test_min_peers_is_three_everywhere():
    assert PARAMS["peers"]["min_peers"].default == 3
    assert "3" in peers.__doc__.split("min_peers")[1][:12]
    groups = {"g": [f"r{i}" for i in range(2)]}
    assert peers.detect(_summaries(2), groups, z_open=4, min_peers=3, merge_gap=2,
                        min_len=3) == []                   # 1 other region: never compared


def test_a_three_region_group_uses_the_stricter_threshold():
    # the same +25% deviation: peer z 5 against the 5% floor
    five = peers.detect(_summaries(5), {"g": [f"r{i}" for i in range(5)]}, z_open=4,
                        min_peers=3, merge_gap=2, min_len=3)
    three = peers.detect(_summaries(3), {"g": [f"r{i}" for i in range(3)]}, z_open=4,
                         min_peers=3, merge_gap=2, min_len=3)
    assert five and five[0].item.key.region == "r0"
    assert three == []                                      # 5 / 1.5 = 3.3 < 4
    strong = peers.detect(_summaries(3, outlier_dev=0.5), {"g": ["r0", "r1", "r2"]}, z_open=4,
                          min_peers=3, merge_gap=2, min_len=3)
    assert strong and strong[0].n_peers == 3                # 10 / 1.5 = 6.7 >= 4
