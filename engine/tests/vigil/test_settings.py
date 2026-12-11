"""Settings: spec defaults, merge order, tiers, sensitivity and validation."""
from __future__ import annotations

import json
import math

import pytest

from boss_engine.vigil.series import SeriesKey
from boss_engine.vigil.settings import (
    DETECTOR_DOCS, KIND_DETECTORS, PARAMS, SettingsError, VigilSettings, z_scale,
)

KEY = SeriesKey(signal="p99", region="eu-1", service="api")


def test_defaults_match_the_build_spec():
    s = VigilSettings()
    bh = s.detectors["latency"]["baseline_how"].params
    assert (bh["weeks"], bh["smooth_s"], bh["z_open"], bh["z_hold"]) == (4, 900, 4, 2)
    assert (bh["min_dur_s"], bh["merge_gap_s"], bh["spread_floor_rel"]) == (900, 600, 0.05)
    p = lambda d, k: PARAMS[d][k].default  # noqa: E731
    assert p("mstl", "min_history_days") == 14
    assert (p("cusum", "k"), p("cusum", "h")) == (0.5, 5)
    assert p("pelt", "penalty_mult") == 3
    assert p("counts", "ratio") == 0.8                 # review B1: moderate drops count
    assert p("latency", "min_rel") == 0.2 and p("latency", "abs_floor_ms") > 0
    assert (p("errors", "min_pp"), p("errors", "min_ratio")) == (0.5, 2)
    assert (p("saturation", "limit"), p("saturation", "throttle")) == (0.9, 0.25)
    assert p("leak", "ttl_days") == 7
    assert (p("pattern", "corr"), p("pattern", "shift")) == (0.8, 0.25)
    assert p("peers", "z") == 4 and p("peers", "min_peers") == 3
    assert (s.sensitivity, s.fdr_q, s.ensemble, s.hard_rules) == (4, 0.02, "primary+1", True)
    assert s.health.weights == {"availability": 0.5, "latency": 0.2, "errors": 0.15,
                                "saturation": 0.1, "anomaly": 0.05}
    assert s.health.availability_cap == 69
    assert s.health.grades == {"healthy": 90, "watch": 75, "at_risk": 60}
    assert (s.root_cause.auto_severity, s.root_cause.max_per_run) == (80, 3)
    assert (s.retention.default_days, s.retention.ceiling_days) == (21, 90)
    assert (s.parallelism.cap, s.parallelism.cpu_reserve) == (12, 1)
    assert s.group.tau_s == 600


def test_every_parameter_and_detector_has_plain_words_docs():
    for det, params in PARAMS.items():
        assert len(DETECTOR_DOCS[det]) > 30
        for name, spec in params.items():
            assert len(spec.doc) > 20, f"{det}.{name}"
            assert spec.lo <= spec.default <= spec.hi


def test_unknown_metrics_fall_back_to_baseline_cusum_and_peers():
    assert set(KIND_DETECTORS["other"]) >= {"baseline_how", "cusum", "peers"}


def test_json_round_trip_is_lossless():
    s = VigilSettings().merged({"sensitivity": 6, "detectors": {"latency": {"mstl": {
        "enabled": False}}}})
    again = VigilSettings.from_dict(json.loads(json.dumps(s.to_dict())))
    assert again.to_dict() == s.to_dict()


def test_merge_order_org_then_task_then_series():
    org = VigilSettings.from_dict({"sensitivity": 3, "detectors": {"latency": {"latency": {
        "params": {"min_rel": 0.3}}}}})
    task = org.merged({"detectors": {"latency": {"latency": {"params": {"min_rel": 0.4}}}},
                       "series_overrides": [{"match": {"signal": "p99", "region": "eu-1"},
                                             "detectors": {"latency": {"params": {
                                                 "min_rel": 0.5}}},
                                             "sensitivity": 8}]})
    assert org.resolve(KEY, "latency").p("latency", "min_rel") == 0.3
    r = task.resolve(KEY, "latency")
    assert r.p("latency", "min_rel") == 0.5 and r.sensitivity == 8
    other = task.resolve(SeriesKey(signal="p99", region="us-1"), "latency")
    assert other.p("latency", "min_rel") == 0.4 and other.sensitivity == 3
    assert task.sensitivity == 3                    # the task did not touch it


def test_series_override_can_switch_a_detector_off():
    s = VigilSettings().merged({"series_overrides": [
        {"match": {"signal": "p99"}, "detectors": {"mstl": {"enabled": False}}}]})
    assert not s.resolve(KEY, "latency").on("mstl")
    assert s.resolve(SeriesKey(signal="other"), "latency").on("mstl")


def test_sensitivity_scales_z_thresholds():
    assert z_scale(4) == 1.0
    assert z_scale(8) == pytest.approx(math.sqrt(0.5))
    assert z_scale(1) == 2.0
    assert z_scale(100) == z_scale(10)               # clamped


def test_tiers_adjust_sensitivity_relative_to_the_knob_and_set_min_duration():
    s = VigilSettings()
    t0, t2, t3 = (s.resolve(KEY, "latency", t) for t in (0, 2, 3))
    assert t0.z_scale < t2.z_scale < t3.z_scale
    assert t0.min_dur_s < t2.min_dur_s < t3.min_dur_s
    hi = VigilSettings.from_dict({"sensitivity": 8})
    assert hi.resolve(KEY, "latency", 0).sensitivity == pytest.approx(10)  # 8 * 5/4, clamped


def test_primary_falls_back_when_the_primary_is_disabled():
    s = VigilSettings().merged({"detectors": {"traffic": {"counts": {"enabled": False}}}})
    assert s.resolve(KEY, "traffic").primary == "baseline_how"
    assert VigilSettings().resolve(KEY, "traffic").primary == "counts"
    assert VigilSettings().resolve(KEY, "latency").primary == "latency"


@pytest.mark.parametrize("bad, needle", [
    ({"sensitivity": 11}, "sensitivity: must be between"),
    ({"fdr_q": 0}, "fdr_q"),
    ({"ensemble": "vote"}, "ensemble: must be one of"),
    ({"detectors": {"latency": {"baseline_how": {"params": {"z_open": 0.1}}}}},
     "detectors.latency.baseline_how.params.z_open: must be between"),
    ({"detectors": {"latency": {"baseline_how": {"params": {"zz": 1}}}}}, "unknown setting"),
    ({"detectors": {"nope": {}}}, "detectors.nope"),
    ({"detectors": {"latency": {"baseline_how": {"params": {"z_hold": 5}}}}},
     "z_hold must not exceed z_open"),
    ({"health": {"grades": {"healthy": 70, "watch": 80, "at_risk": 60}}}, "health.grades"),
    ({"retention": {"default_days": 120}}, "retention"),
    ({"series_overrides": [{"match": {}}]}, "series_overrides[0].match"),
    ({"bogus": 1}, "bogus: unknown setting"),
])
def test_validation_gives_clear_messages(bad, needle):
    with pytest.raises(SettingsError) as e:
        VigilSettings().merged(bad)
    assert needle in str(e.value)


def test_validation_lists_every_problem_at_once():
    with pytest.raises(SettingsError) as e:
        VigilSettings().merged({"sensitivity": 0, "fdr_q": 2})
    assert len(e.value.problems) == 2


def test_all_detectors_off_for_a_kind_is_rejected():
    off = {d: {"enabled": False} for d in PARAMS}
    with pytest.raises(SettingsError, match="at least one detector"):
        VigilSettings().merged({"detectors": {"other": off}})


def test_parameters_of_a_disabled_detector_still_follow_the_kind_settings():
    s = VigilSettings().merged({"detectors": {"latency": {"baseline_how": {
        "params": {"z_open": 6, "merge_gap_s": 300}}}}})
    r = s.resolve(KEY, "latency")
    assert not r.on("baseline_how")            # latency uses its own primary...
    assert r.p("baseline_how", "z_open") == 6  # ...but the windowing settings still apply
    assert r.p("baseline_how", "merge_gap_s") == 300
