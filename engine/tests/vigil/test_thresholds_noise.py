"""Grafana thresholds (Sev2/Sev3) and noise profiles (DESIGN-team-packs §6, §7)."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil.detect import detect
from boss_engine.vigil.detect import threshold as thr
from boss_engine.vigil.group import group
from boss_engine.vigil.series import SeriesKey, SignalMeta, from_parquet_bytes, make_series, \
    to_parquet_bytes
from boss_engine.vigil.settings import NOISE_PROFILES, SettingsError, VigilSettings

from . import synth

FIX = Path(__file__).parent / "fixtures" / "thresholds"
STEP = synth.STEP


def load(name):
    return json.loads((FIX / name).read_text())


def signals(**kw):
    return {s.id: s for s in gi.import_dashboard(load("dashboard_thresholds.json"), **kw).signals}


# --- parsing ---------------------------------------------------------------------------------

def test_field_config_steps_give_direction_and_sev_lines():
    s = signals()
    t = s["5xx-ratio"].threshold
    assert (t["sev3"], t["sev2"], t["direction"], t["source"]) == (0.01, 0.05, "up", "steps")
    a = s["availability"].threshold          # red below, orange, green above: lower is bad
    assert (a["sev2"], a["sev3"], a["direction"]) == (0.99, 0.999, "down")
    assert not a.get("conflict")


def test_legacy_graph_thresholds_use_op_and_colour_mode():
    t = signals()["p99-latency"].threshold
    assert (t["sev3"], t["sev2"], t["direction"], t["source"]) == (0.5, 1.0, "up", "legacy")


def test_panel_text_fills_a_line_the_colours_do_not_draw_and_colours_win_on_conflict():
    s = signals()
    q = s["queue-depth-sev2-5000-sev3-2000"].threshold
    # the colours draw red at 3000 (Sev2); the text's Sev2 5000 disagrees: colours win, and
    # the text's Sev3 2000 fills the line the colours do not draw
    assert (q["sev2"], q["sev3"]) == (3000.0, 2000.0)
    assert "colours used" in q["why"]
    th = s["throttled-ratio"].threshold       # "orange = Sev2" in the description
    assert th["sev2"] == 0.2 and th["sev3"] is None


def test_colour_mapping_is_editable():
    s = signals(colour_sev={"red": "sev2", "orange": "sev2"})
    assert s["5xx-ratio"].threshold["sev2"] == 0.01


def test_hex_and_named_colours():
    assert gi.colour_class("#F2495C") == "red"
    assert gi.colour_class("semi-dark-orange") == "orange"
    assert gi.colour_class("#FADE2A") == "yellow"
    assert gi.colour_class("rgb(115, 191, 105)") == "green"
    assert gi.colour_class("blue") == "other"


def test_a_threshold_drawn_against_the_signals_bad_direction_is_held_for_review():
    dash = load("dashboard_thresholds.json")
    steps = dash["panels"][1]["fieldConfig"]["defaults"]["thresholds"]["steps"]
    steps[:] = [{"value": None, "color": "green"}, {"value": 0.99, "color": "red"}]
    a = {s.id: s for s in gi.import_dashboard(dash).signals}["availability"]
    assert a.threshold["conflict"] and a.needs_review
    assert a.to_meta().sev2 is None                 # kept, but not used until confirmed
    demo = {s.id: s for s in gi.import_dashboard(json.loads(
        (Path(gi.__file__).parent / "demo" / "dashboard.json").read_text())).signals}
    m = demo["data-plane-availability"].to_meta()     # the demo draws it the right way round
    assert (m.sev2, m.threshold_direction) == (0.99, "down")


def test_alert_rules_set_the_line_and_persistence():
    s = signals(alert_rules=load("alert_rules_provisioning.json"))
    rr = s["request-rate"].threshold
    assert (rr["sev2"], rr["direction"], rr["persistence_s"], rr["source"]) == \
        (100.0, "down", 600, "alert")
    p99 = s["p99-latency"].threshold
    assert (p99["sev3"], p99["sev2"], p99["persistence_s"]) == (0.8, 1.0, 300)
    res = gi.import_dashboard(load("dashboard_thresholds.json"),
                              alert_rules=load("alert_rules_provisioning.json"))
    assert {u["uid"] for u in res.alert_rules["unmatched"]} == {"r-orphan"}
    meta = s["request-rate"].to_meta()
    assert (meta.sev2, meta.threshold_direction, meta.threshold_persistence_s) == \
        (100.0, "down", 600)


def test_ruler_shaped_alert_rules():
    rules = gi.alert_rules_from_payload(load("alert_rules_ruler.json"))
    assert len(rules) == 1 and rules[0]["for"] == "15m"
    t = signals(alert_rules=load("alert_rules_ruler.json"))["5xx-ratio"].threshold
    assert (t["sev3"], t["sev2"], t["persistence_s"]) == (0.02, 0.05, 900)


def test_thresholds_are_in_the_reimport_diff():
    old = [s.as_dict() for s in gi.import_dashboard(load("dashboard_thresholds.json")).signals]
    dash = load("dashboard_thresholds.json")
    dash["panels"][0]["fieldConfig"]["defaults"]["thresholds"]["steps"][2]["value"] = 0.08
    d = gi.diff(old, dash)
    changed = {c["id"]: c["fields"] for c in d.changed}
    assert changed == {"5xx-ratio": ["threshold"]}
    assert "threshold" in gi.DIFF_FIELDS


def test_signal_meta_carries_thresholds_through_parquet():
    m = SignalMeta(kind="errors", sev2=0.05, sev3=0.01, threshold_direction="up",
                   threshold_persistence_s=600)
    s = make_series(SeriesKey("e", "r1"), m, STEP, np.arange(3) * STEP, np.ones(3))
    assert from_parquet_bytes(to_parquet_bytes([s]))[0].meta == m


def test_patch_signal_validates_thresholds():
    from boss_engine.vigil.tasks import TaskError, check_threshold

    ok = check_threshold({"sev2": 0.05, "sev3": 0.01, "direction": "up", "persistence": 600})
    assert ok["source"] == "manual" and ok["persistence_s"] == 600
    assert check_threshold(None) is None
    for bad in ({"sev2": "high"}, {"sev2": 1, "direction": "sideways"}, {},
                {"sev2": 0.01, "sev3": 0.05, "direction": "up"}, {"sev2": 1, "persistence": -5},
                {"sev2": 1, "colour": "red"}):
        with pytest.raises(TaskError):
            check_threshold(bad)


# --- the threshold detector ----------------------------------------------------------------

def test_persistence_needs_n_of_m_and_gaps_never_count():
    past = np.array([1, 0, 1, 1, 0, 0, 0, 1, 0, 0], dtype=bool)
    assert thr.persistent(past, 3, 4).tolist() == [1, 0, 1, 1, 0, 0, 0, 0, 0, 0]
    x = np.array([600, np.nan, 600, np.nan, 600, 100], dtype=float)
    lines = thr.Lines(sev2=500, sev3=None, direction="up")
    assert not thr.has_persistence(lines.past(x, 500), 3, 4)


def _with_lines(case, **lines):
    meta = replace(case.series.meta, **lines)
    return case.series.copy(meta=meta), case.baseline.copy(meta=meta)


def test_a_sustained_breach_is_a_hard_rule_with_sev_floor():
    c = synth.make(1, "latency", missing=0.0)
    s, b = _with_lines(c, sev2=300.0, sev3=200.0, threshold_direction="up")
    s.v[500:506] = 250.0                     # 30 min past Sev3 only
    s.v[700:720] = 350.0                     # 100 min past Sev2
    f = [x for x in detect([s], baseline=[b]) if x.kind == "threshold"]
    by = {x.sev: x for x in f}
    assert set(by) == {"sev2", "sev3"}
    assert by["sev2"].severity >= 70 and by["sev3"].severity >= 45
    assert by["sev2"].line == 300.0 and by["sev2"].duration_s == 20 * STEP
    assert by["sev2"].observed == pytest.approx(350.0)
    assert all(x.p_value == 1e-12 for x in f)
    assert len(group(f).problems) == 2


def test_a_short_breach_is_dropped_and_an_extreme_single_point_is_a_spike():
    c = synth.make(2, "latency", missing=0.0)
    s, b = _with_lines(c, sev2=300.0, sev3=200.0, threshold_direction="up")
    s.v[400:402] = 320.0                     # 2 points: below 3 of 4
    s.v[600] = 320.0                         # single point, not extreme: dropped
    s.v[900] = 700.0                         # single point above 2x Sev2: a spike
    f = [x for x in detect([s], baseline=[b]) if x.kind in ("threshold", "spike")]
    assert [x.kind for x in f] == ["spike"]
    assert f[0].severity < 45 and group(f).problems == []


def test_an_alert_for_duration_replaces_the_profile_persistence():
    c = synth.make(3, "latency", missing=0.0)
    s, b = _with_lines(c, sev2=300.0, threshold_direction="up", threshold_persistence_s=1800)
    s.v[500:504] = 350.0                     # 20 min: enough for 3 of 4, not for 30 min
    assert not [x for x in detect([s], baseline=[b]) if x.kind == "threshold"]
    s.v[500:507] = 350.0                     # 35 min
    assert [x for x in detect([s], baseline=[b]) if x.kind == "threshold"]


def test_lower_is_bad_lines():
    c = synth.make(4, "traffic", missing=0.0)
    s, b = _with_lines(c, sev2=5.0, threshold_direction="down")
    s.v[300:312] = 1.0
    f = [x for x in detect([s], baseline=[b]) if x.kind == "threshold"]
    assert f and f[0].direction == "down" and f[0].sev == "sev2"


def test_a_drift_under_the_line_is_found_and_marked_below_threshold():
    c = synth.make(5, "other", missing=0.0)
    s, b = _with_lines(c, sev2=1e7, sev3=1e6, threshold_direction="up")
    s.v[600:700] *= 1.6
    f = detect([s], baseline=[b])
    an = [x for x in f if x.kind == "anomaly"]
    assert an and all(x.below_threshold for x in an)
    assert any("below threshold" in n for n in an[0].notes)
    assert not [x for x in f if x.kind == "threshold"]


def test_thresholds_run_with_no_history():
    c = synth.make(6, "latency", missing=0.0, hist_weeks=0)
    s = c.series.copy(meta=replace(c.series.meta, sev2=300.0, threshold_direction="up"))
    s.v[100:110] = 400.0
    assert [x.kind for x in detect([s])] == ["threshold"]


# --- noise profiles ------------------------------------------------------------------------

def test_profiles_match_the_design_table_and_balanced_is_default():
    assert {k: (p.n, p.m, p.min_dur_s, p.z) for k, p in NOISE_PROFILES.items()} == {
        "strict": (4, 5, 1500, 5.0), "balanced": (3, 4, 900, 4.0),
        "sensitive": (2, 3, 600, 3.0)}
    rs = VigilSettings().resolve(SeriesKey("x"), "other")
    assert rs.noise_profile == "balanced" and rs.persistence == (3, 4)
    assert rs.min_dur_s == 900 and rs.p("baseline_how", "z_open") == 4
    assert all(len(p.doc) > 40 for p in NOISE_PROFILES.values())


def test_profile_sets_persistence_duration_and_z_and_series_can_override():
    s = VigilSettings.from_dict({"noise": {"profile": "strict"}, "series_overrides": [
        {"match": {"signal": "busy"}, "noise": {"profile": "sensitive"}}]})
    strict = s.resolve(SeriesKey("x"), "other")
    assert (strict.persistence, strict.min_dur_s, strict.p("baseline_how", "z_open")) == \
        ((4, 5), 1500, 5.0)
    sens = s.resolve(SeriesKey("busy"), "other")
    assert (sens.persistence, sens.min_dur_s, sens.p("baseline_how", "z_open")) == \
        ((2, 3), 600, 3.0)
    explicit = VigilSettings.from_dict({"noise": {"profile": "strict"}, "detectors": {
        "other": {"baseline_how": {"params": {"z_open": 4.5, "min_dur_s": 1200}}}}})
    r = explicit.resolve(SeriesKey("x"), "other")
    assert (r.p("baseline_how", "z_open"), r.min_dur_s) == (4.5, 1200)   # explicit wins


def test_unknown_profiles_are_rejected():
    with pytest.raises(SettingsError, match="noise.profile"):
        VigilSettings.from_dict({"noise": {"profile": "chill"}})
    with pytest.raises(SettingsError, match="noise"):
        VigilSettings.from_dict({"series_overrides": [{"match": {"signal": "a"},
                                                       "noise": {"profile": "x"}}]})


def test_profiles_change_what_is_reported():
    c = synth.injected("dip", 7, mag=0.3, dur_min=20)
    found = {p: len(detect([c.series], VigilSettings.from_dict({"noise": {"profile": p}}),
                           baseline=[c.baseline])) for p in NOISE_PROFILES}
    assert found["strict"] <= found["balanced"] <= found["sensitive"]
    assert found["strict"] == 0 and found["sensitive"] >= 1


def test_noise_profile_is_in_the_settings_registry():
    from boss_engine.vigil import settings_docs

    reg = settings_docs.registry()
    assert set(reg["noise_profiles"]) == set(NOISE_PROFILES)
    assert "noise.profile" in reg["knobs"]


# --- the demo dashboard's thresholds --------------------------------------------------------

def test_demo_dashboard_thresholds_flag_the_5xx_burst_and_nothing_else():
    from boss_engine.vigil.demo import fleet

    demo = {s.id: s for s in gi.import_dashboard(json.loads(
        (Path(gi.__file__).parent / "demo" / "dashboard.json").read_text())).signals}
    # the pipeline reads the rate() query's result as a ratio, not a counter (pipeline._meta_of)
    meta = replace(demo[fleet.SIG_DATA_ERRORS].to_meta(), counter=False)
    assert (meta.sev3, meta.sev2) == (0.01, 0.05)
    end = synth.REPORT_START + 7 * 86400
    p = fleet.plan(end, services=("checkout-api",))
    split = end - 7 * 86400
    series, base = [], []
    for region, _svc, raw in fleet.iter_fleet(p):
        tot = {r.labels["code"]: r for r in raw
               if r.name == "http_requests_total" and r.labels.get("plane") == "data"}
        ok, bad = (np.diff(tot[c].v, prepend=np.nan) for c in ("2xx", "5xx"))
        ok, bad = np.where(ok < 0, np.nan, ok), np.where(bad < 0, np.nan, bad)
        with np.errstate(invalid="ignore", divide="ignore"):
            ratio = bad / (ok + bad)
        t = tot["2xx"].t
        key = SeriesKey(fleet.SIG_DATA_ERRORS, region, "checkout-api")
        m = t > split
        series.append(make_series(key, meta, STEP, t[m], ratio[m], (ok + bad)[m]))
        base.append(make_series(key, meta, STEP, t[~m], ratio[~m], (ok + bad)[~m]))
    f = detect(series, baseline=base)
    th = [x for x in f if x.kind == "threshold"]
    lab = next(lb for lb in p.labels if lb.type == "error_burst")
    assert th and all(x.key.region == lab.region for x in th)
    assert any(x.sev == "sev2" and x.start < lab.end and x.end > lab.start for x in th)


# --- review of #555 ------------------------------------------------------------------------

def test_spike_bar_is_the_sev_gap_past_sev2_in_both_directions():
    avail = thr.Lines(sev2=0.99, sev3=0.999, direction="down")
    lat = thr.Lines(sev2=1.0, sev3=0.5, direction="up")
    assert avail.extreme() == pytest.approx(0.981)
    assert lat.extreme() == pytest.approx(1.5)
    assert thr.Lines(sev2=300.0, sev3=None, direction="up").extreme() == 600.0
    assert thr.Lines(sev2=0.99, sev3=None, direction="down").extreme() == pytest.approx(0.495)


def _one_point(kind, lines, values, **make_kw):
    c = synth.make(11, kind, missing=0.0, **make_kw)
    s, b = _with_lines(c, **lines)
    for i, v in values.items():
        s.v[i] = v
    return [x.kind for x in detect([s], baseline=[b]) if x.kind in ("threshold", "spike")]


def test_availability_spike_counts_near_the_ceiling():
    lines = dict(sev2=0.99, sev3=0.999, threshold_direction="down")
    flat = dict(base=0.9995, daily_amp=0.0, weekly_amp=0.0, noise=0.0001, jitter=False,
                heavy_tails=False)
    assert _one_point("other", lines, {700: 0.97}, **flat) == ["spike"]       # below 98.1%
    assert _one_point("other", lines, {700: 0.985}, **flat) == []            # past Sev2 only


def test_latency_spike_uses_the_same_rule():
    lines = dict(sev2=1000.0, sev3=500.0, threshold_direction="up")
    assert _one_point("latency", lines, {700: 1600.0}) == ["spike"]           # past 1.5 s
    assert _one_point("latency", lines, {700: 1200.0}) == []


def test_a_parameter_set_to_its_default_still_counts_as_set():
    s = VigilSettings.from_dict({"noise": {"profile": "strict"}, "detectors": {
        "other": {"baseline_how": {"params": {"z_open": 4, "min_dur_s": 900}}}}})
    r = s.resolve(SeriesKey("x"), "other")
    assert (r.p("baseline_how", "z_open"), r.min_dur_s) == (4, 900)      # not the profile's
    assert set(s.detectors["other"]["baseline_how"].set) == {"z_open", "min_dur_s"}
    again = VigilSettings.from_dict(s.to_dict())                          # survives storage
    assert again.resolve(SeriesKey("x"), "other").min_dur_s == 900
    plain = VigilSettings.from_dict({"noise": {"profile": "strict"}})
    assert plain.resolve(SeriesKey("x"), "other").min_dur_s == 1500


def test_settings_stored_before_set_tracking_still_load():
    d = VigilSettings().to_dict()
    for kind in d["detectors"].values():
        for cfg in kind.values():
            cfg.pop("set")
    d["detectors"]["other"]["baseline_how"]["params"]["min_dur_s"] = 1200
    s = VigilSettings.from_dict(d)
    assert s.detectors["other"]["baseline_how"].set == frozenset({"min_dur_s"})


def test_alert_rule_payloads_are_capped():
    big = json.dumps([{"uid": f"r{i}", "data": []} for i in range(gi.ALERT_RULES_MAX + 1)])
    with pytest.raises(ValueError, match="more than"):
        gi.alert_rules_from_payload(big)
    with pytest.raises(ValueError, match="larger than"):
        gi.alert_rules_from_payload("x" * (gi.ALERT_RULES_MAX_BYTES + 1))


def test_the_grafana_rules_request_refuses_an_oversized_response(monkeypatch):
    from boss_engine.vigil.sources import base

    class Resp:
        def __init__(self, n):
            self.n = n

        def read(self, k=-1):
            return b"[" + b" " * (self.n if k < 0 else min(k, self.n))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Opener:
        def open(self, req, timeout):
            return Resp(gi.ALERT_RULES_MAX_BYTES + 10)

    monkeypatch.setattr(base, "_opener", lambda: Opener())
    monkeypatch.setattr(base, "refuse_metadata_host", lambda *a, **k: None)
    with pytest.raises(base.SourceBadQuery, match="larger than"):
        base.http_json("http://grafana.example/api/v1/provisioning/alert-rules",
                       max_bytes=gi.ALERT_RULES_MAX_BYTES)
