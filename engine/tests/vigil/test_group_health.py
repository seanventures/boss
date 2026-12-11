"""Grouping findings into problems, and the standard health model with skill overrides."""
from __future__ import annotations

import numpy as np
import pytest

from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.group import group
from boss_engine.vigil.health import (
    RegionInfo, budget_score, compute_health, grade, validate_skill,
)
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series
from boss_engine.vigil.settings import VigilSettings

T0 = 1_764_460_800
STEP = 300


def F(sig, region, service, start, dur=1800, sev=50, kind="anomaly", direction="up", fid=None):
    k = SeriesKey(sig, region, service)
    return Finding(id=fid or f"{sig}-{region}-{start}", key=k, kind=kind, direction=direction,
                   start=start, end=start + dur, peak_ts=start, observed=2.0, expected=1.0,
                   band_lo=0.5, band_hi=1.5, z=6.0, p_value=1e-6, magnitude_rel=1.0,
                   duration_s=dur, detectors={"baseline_how": 6.0}, severity=sev)


# --- grouping ------------------------------------------------------------------------------

def test_same_signal_in_five_regions_is_one_problem():
    fs = [F("5xx", f"r{i}", "api", T0 + 60 * i) for i in range(5)]
    res = group(fs)
    assert len(res.problems) == 1
    p = res.problems[0]
    assert p.regions == [f"r{i}" for i in range(5)] and p.origin == fs[0].id


def test_topology_links_neighbours_and_keeps_strangers_apart():
    fs = [F("mem", "r1", "nginx", T0, kind="saturation"), F("5xx", "r1", "api", T0 + 300),
          F("disk", "r1", "batch", T0 + 200)]
    res = group(fs, {"nginx": ["api"]})
    sets = sorted(sorted(p.services) for p in res.problems)
    assert sets == [["api", "nginx"], ["batch"]]
    both = [p for p in res.problems if len(p.services) == 2][0]
    assert both.severity > 50                        # + 10 x log2(2 services)
    assert both.origin == fs[0].id and "resource" in both.origin_reason


def test_time_alone_groups_only_tightly_overlapping_findings():
    a = F("x", "r1", "s1", T0, dur=3600)
    b = F("y", "r1", "s2", T0 + 120, dur=3600)
    c = F("z", "r1", "s3", T0 + 3 * 3600)
    res = group([a, b, c])
    assert sorted(len(p.finding_ids) for p in res.problems) == [1, 2]
    assert len(group([a, F("w", "r1", "s4", T0 + 3000)]).problems) == 2   # far apart starts


def test_pattern_shifts_never_join_problems():
    res = group([F("t", "r1", "s", T0, kind="pattern_shift"), F("t", "r1", "s", T0 + 60)])
    assert len(res.problems) == 1 and len(res.problems[0].finding_ids) == 1


def test_grouping_is_deterministic_and_order_independent():
    fs = [F("5xx", f"r{i}", "api", T0 + 37 * i) for i in range(6)] + \
        [F("lat", "r9", "web", T0 + 9000)]
    a = [p.to_dict() for p in group(fs, {"api": ["web"]}).problems]
    b = [p.to_dict() for p in group(list(reversed(fs)), {"api": ["web"]}).problems]
    assert a == b


def test_lead_lag_names_the_signal_that_moves_first():
    n = 200
    t = T0 + STEP * np.arange(n)
    rng = np.random.default_rng(0)
    base = rng.normal(0, 1, n).cumsum()
    mem = make_series(SeriesKey("mem", "r1", "nginx"), SignalMeta(kind="saturation"), STEP, t,
                      base + 100)
    err = make_series(SeriesKey("5xx", "r1", "api"), SignalMeta(kind="errors"), STEP, t,
                      np.concatenate([[0, 0], base[:-2]]) + 50)      # follows 10 min later
    fa = F("mem", "r1", "nginx", int(t[100]), fid="a")
    fb = F("5xx", "r1", "api", int(t[100]), fid="b")
    p = group([fb, fa], {"nginx": ["api"]}, series={mem.key: mem, err.key: err}).problems[0]
    assert p.origin == "a" and p.lead_lag[0]["leader"] == "a" and p.lead_lag[0]["lag_s"] == 600


def test_lifecycle_new_ongoing_recurring_resolved():
    prev_ongoing = {"id": "p1", "members": ["5xx|api|r1|up"], "end": T0 + 60}
    prev_recur = {"id": "p2", "members": ["lat|web|r2|up"], "end": T0 - 5 * 86400}
    prev_gone = {"id": "p3", "members": ["disk|db|r3|up"], "end": T0 - 86400}
    fs = [F("5xx", "r1", "api", T0), F("lat", "r2", "web", T0 + 7200),
          F("cpu", "r4", "etl", T0 + 20000)]
    res = group(fs, previous=[prev_ongoing, prev_recur, prev_gone])
    st = {p.signals[0]: (p.status, p.previous_id) for p in res.problems}
    assert st == {"5xx": ("ongoing", "p1"), "lat": ("recurring", "p2"), "cpu": ("new", None)}
    assert [r["id"] for r in res.resolved] == ["p3"]


# --- health --------------------------------------------------------------------------------

def series(sig, region, service, kind, v, vol=None, unit=None, plane=None, labels=()):
    n = len(v)
    return make_series(SeriesKey(sig, region, service, labels), SignalMeta(
        kind=kind, unit=unit, plane=plane), STEP, T0 + STEP * np.arange(n), v, vol)


def unit_set(region, err_ratio=0.0002, n=288, svc="api", lat=None):
    vol = np.full(n, 1000.0)
    out = [series("req", region, svc, "traffic", np.full(n, 50.0), unit="req/s", plane="data"),
           series("err", region, svc, "errors", np.full(n, err_ratio), vol, unit="ratio")]
    if lat is not None:
        out.append(series("p95", region, svc, "latency", lat, unit="ms"))
    return out


def test_budget_score_and_grades():
    assert budget_score(0) == 100 and budget_score(0.5) == 90
    assert budget_score(1) == 75 and budget_score(2) == 0 and budget_score(5) == 0
    cut = {"healthy": 90, "watch": 75, "at_risk": 60}
    assert [grade(s, cut) for s in (95, 80, 65, 10, None)] == \
        ["Healthy", "Watch", "At risk", "Unhealthy", "Unknown"]


def test_healthy_unit_uses_request_based_availability():
    h = compute_health(unit_set("r1"), [])
    u = h.units[0]
    assert u.availability_source == "request" and u.availability == pytest.approx(0.9998)
    assert u.grade == "Healthy" and h.fleet.grade == "Healthy"
    assert h.to_dict()["model"] == {"name": "standard", "version": "1.0"}


def test_missed_availability_caps_the_score_at_69():
    u = compute_health(unit_set("r1", err_ratio=0.0015), []).units[0]
    assert u.availability_missed and u.score <= 69 and u.grade in ("At risk", "Unhealthy")
    assert any("objective" in w for w in u.why)


def test_sli_preference_request_then_probe_then_time():
    n = 288
    probe = series("probe_ok", "r1", "api", "availability", np.full(n, 0.99))
    up = series("up", "r1", "api", "availability", np.ones(n))
    u = compute_health([probe, up], []).units[0]
    assert u.availability_source == "probe" and u.availability == pytest.approx(0.99)
    u = compute_health([up], []).units[0]
    assert u.availability_source == "time"
    u = compute_health(unit_set("r1") + [probe], []).units[0]
    assert u.availability_source == "request"


def test_missing_availability_is_unknown_never_good():
    n = 288
    lat = series("p95", "r1", "api", "latency", np.full(n, 100.0), unit="ms")
    h = compute_health([lat], [])
    assert h.units[0].grade == "Unknown" and h.units[0].score is None
    assert h.fleet.grade == "Unknown"


def test_data_plane_traffic_drop_costs_availability():
    s = unit_set("r1")
    s[0].v[100:124] = 0.0                                  # two hours of no traffic, no errors
    drop = F("req", "r1", "api", int(s[0].t[100]), dur=7200, direction="down")
    drop.expected = 50.0
    u = compute_health(s, [drop]).units[0]
    assert u.availability < 0.995 and u.availability_missed
    assert any("data plane" in w for w in u.why)


def test_rollup_is_traffic_weighted_and_tier0_is_worst_of():
    s = unit_set("big") + unit_set("small", err_ratio=0.004)
    for x in s:
        if x.key.region == "small" and x.meta.kind == "traffic":
            x.v[:] = 1.0                                   # 2% of the traffic
    regions = {"big": RegionInfo(tier=2, groups=("G",)), "small": RegionInfo(tier=0,
                                                                               groups=("G",))}
    h = compute_health(s, [], regions=regions)
    rg = {r.name: r for r in h.regions}
    assert rg["big"].grade == "Healthy" and rg["small"].score < 60
    assert h.fleet.score > 85                              # traffic-weighted
    g = h.groups[0]
    assert g.score == pytest.approx(rg["small"].score) and "worst-of" in g.why[0]


def test_health_skill_overrides_targets_weights_grades_and_cap_for_named_services():
    s = unit_set("r1", err_ratio=0.0005) + unit_set("r1", err_ratio=0.0005, svc="web")
    std = compute_health(s, [])
    assert all(u.grade == "Healthy" for u in std.units)
    skill = {"name": "api-health", "version": "3", "services": ["api"],
             "targets": {"availability": 0.9999}, "availability_cap": 50,
             "grades": {"healthy": 95, "watch": 85, "at_risk": 70},
             "weights": {"availability": 1.0}}
    h = compute_health(s, [], skills=[skill])
    u = {x.service: x for x in h.units}
    assert u["api"].model == {"name": "api-health", "version": "3"}
    assert u["api"].availability_missed and u["api"].score <= 50
    assert u["web"].model["name"] == "standard" and u["web"].grade == "Healthy"
    assert {"name": "api-health", "version": "3"} in h.models


def test_skill_can_pin_the_sli_and_set_latency_targets():
    n = 288
    lat = np.full(n, 100.0)
    lat[:50] = 400.0
    s = unit_set("r1", lat=lat)
    skill = {"name": "k", "services": "*", "targets": {"latency": {"p95": 300}},
             "slis": {"availability": {"signal": "err", "source": "request"}}}
    u = compute_health(s, [], skills=[skill]).units[0]
    assert u.components["latency"] < 60 and any("latency met" in w for w in u.why)


@pytest.mark.parametrize("bad, needle", [
    ({}, "name"),
    ({"name": "x", "weights": {"speed": 1}}, "weights.speed"),
    ({"name": "x", "grades": {"healthy": 50, "watch": 60, "at_risk": 70}}, "grades"),
    ({"name": "x", "targets": {"availability": 2}}, "targets.availability"),
    ({"name": "x", "slis": {"availability": {"signal": "a", "source": "guess"}}}, "source"),
])
def test_skill_validation(bad, needle):
    assert any(needle in p for p in validate_skill(bad))
    with pytest.raises(ValueError):
        compute_health(unit_set("r1"), [], skills=[bad])


def test_settings_change_weights_and_cutoffs():
    s = VigilSettings.from_dict({"health": {"grades": {"healthy": 99.9, "watch": 75,
                                                       "at_risk": 60}}})
    u = compute_health(unit_set("r1", err_ratio=0.0004), [], s).units[0]
    assert u.grade == "Watch"
