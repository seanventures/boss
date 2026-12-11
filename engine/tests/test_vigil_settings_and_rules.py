"""Vigil settings validation and merging, and region rules and run order, without a database
(BOSSAPP-1675). The database paths are in apps/api/tests/test_vigil_api.py."""
from __future__ import annotations

import pytest

from boss_engine.vigil import regions, settings_store as ss


# ── settings ────────────────────────────────────────────────────────────────────────────────

def test_the_defaults_are_valid_and_carry_the_spec_values():
    d = ss.defaults()
    assert ss.validate(d, partial=False) == d
    assert d["retention"] == {"default_days": 21, "ceiling_days": 90}
    assert d["sensitivity"] == 4.0 and d["false_positives"]["fdr_q"] == 0.02
    assert d["root_cause"]["auto_severity"] == 80 and d["root_cause"]["max_per_run"] == 3
    assert d["parallelism"] == {"cap": 12, "cpu_reserve": 1}
    bh = d["detectors"]["latency"]["params"]["baseline_how"]
    assert (bh["weeks"], bh["z_open"], bh["z_hold"], bh["spread_floor_rel"]) == (4, 4, 2, 0.05)
    assert d["health"]["availability_cap"] == 69
    assert ss.defaults() is not d and ss.defaults()["detectors"] == d["detectors"]


def test_merge_is_deep_and_lists_replace():
    base = ss.defaults()
    out = ss.merge(base, {"retention": {"default_days": 7},
                          "detectors": {"traffic": {"enabled": ["counts"]}}})
    assert out["retention"] == {"default_days": 7, "ceiling_days": 90}
    assert out["detectors"]["traffic"]["enabled"] == ["counts"]
    assert out["detectors"]["traffic"]["params"] == base["detectors"]["traffic"]["params"]
    assert base["retention"]["default_days"] == 21          # the input is untouched


@pytest.mark.parametrize("bad, field", [
    ({"sensitivity": 11}, "sensitivity"),
    ({"sensitivity": True}, "sensitivity"),
    ({"false_positives": {"ensemble": "two"}}, "ensemble"),
    ({"false_positives": {"fdr_q": 0.9}}, "fdr_q"),
    ({"retention": {"default_days": 120}}, "default_days"),
    ({"retention": {"ceiling_days": 91}}, "ceiling_days"),
    ({"detectors": {"latency": {"enabled": ["magic"]}}}, "detectors.latency.enabled"),
    ({"detectors": {"weird_kind": {}}}, "weird_kind"),
    ({"tier_overrides": {"4": {}}}, "tier_overrides"),
    ({"root_cause": {"max_per_run": 3.5}}, "max_per_run"),
    ({"root_cause": {"engine": ""}}, "root_cause.engine"),
    ({"parallelism": {"cap": 0}}, "parallelism.cap"),
    ({"surprise": 1}, "surprise"),
])
def test_a_bad_setting_is_refused_naming_its_field(bad, field):
    with pytest.raises(ss.SettingsError) as caught:
        ss.validate(bad)
    assert field in str(caught.value)


def test_cross_field_rules_hold_on_the_merged_settings():
    with pytest.raises(ss.SettingsError):
        ss.validate(ss.merge(ss.defaults(), {"retention": {"default_days": 30,
                                                           "ceiling_days": 14}}), partial=False)
    with pytest.raises(ss.SettingsError):
        ss.validate(ss.merge(ss.defaults(), {"health": {"grade_cutoffs": {"watch": 95}}}),
                    partial=False)
    ok = ss.merge(ss.defaults(), {"root_cause": {"engine": "codex", "model": "gpt-5-codex"},
                                  "validator": {"engine": "claude", "adjudicate": False}})
    assert ss.validate(ok, partial=False)["root_cause"]["engine"] == "codex"


# ── rules and order ─────────────────────────────────────────────────────────────────────────

def _r(key, tier=2, weight=0.0, groups=(), status="active", labels=None, manual=()):
    return {"key": key, "tier": tier, "traffic_weight": weight, "groups": list(groups),
            "status": status, "labels": labels or {}, "manual_fields": list(manual)}


def test_run_order_is_tier_then_traffic_then_key():
    got = regions.order([_r("b", 2, 5), _r("a", 2, 5), _r("c", 0, 1), _r("d", 2, 9),
                         _r("e", 1, 0)])
    assert [r["key"] for r in got] == ["c", "e", "d", "a", "b"]


@pytest.mark.parametrize("rule", [None, {"kind": "regex", "pattern": "^eu-"},
                                  {"kind": "label", "label": "geo", "equals": "eu"},
                                  {"kind": "label", "label": "geo", "in": ["eu", "uk"]},
                                  {"kind": "top_traffic", "n": 6},
                                  {"kind": "status", "in": ["building"]}])
def test_valid_rules(rule):
    assert regions.validate_rule(rule) == rule


@pytest.mark.parametrize("rule", [{"kind": "regex", "pattern": "("}, {"kind": "sql"},
                                  {"kind": "top_traffic", "n": 0}, {"kind": "label"},
                                  {"kind": "status", "in": ["gone"]}, "x"])
def test_invalid_rules(rule):
    with pytest.raises(regions.RegionError):
        regions.validate_rule(rule)


def test_rules_assign_groups_and_tiers_and_manual_fields_win():
    groups = [
        {"name": "EU", "tier": 2, "rule": {"kind": "regex", "pattern": "^eu-"}},
        {"name": "Big-2", "tier": 0, "rule": {"kind": "top_traffic", "n": 2}},
        {"name": "Sovereign", "tier": 1, "rule": {"kind": "label", "label": "sov", "equals": "y"}},
        {"name": "Build-out", "tier": 3, "rule": {"kind": "status", "in": ["building"]}},
        {"name": "Hand", "tier": None, "rule": None},
    ]
    regs = [
        _r("eu-west-1", weight=90, groups=["Hand"]),
        _r("us-east-1", weight=100),
        _r("eu-north-9", weight=1, status="building"),
        _r("gov-1", weight=5, labels={"sov": "y"}),
        _r("eu-south-1", weight=50, groups=["Hand"], manual=["groups"]),   # a person's choice
        _r("old-1", weight=500, status="retired"),                         # never in a top-N
        _r("eu-central-1", tier=1, weight=3, manual=["tier"]),
    ]
    plan = regions.plan_rules(regs, groups)
    assert plan["eu-west-1"] == {"groups": ["Big-2", "EU", "Hand"], "tier": 0, "timezone": "UTC"}
    assert plan["us-east-1"] == {"groups": ["Big-2"], "tier": 0, "timezone": "UTC"}
    assert plan["eu-north-9"] == {"groups": ["Build-out", "EU"], "tier": 2, "timezone": "UTC"}
    assert plan["gov-1"] == {"groups": ["Sovereign"], "tier": 1, "timezone": "UTC"}
    # Manual groups: untouched (though it matches ^eu-).
    assert "eu-south-1" not in plan
    # Manual tier: its groups change, its tier does not.
    assert plan["eu-central-1"] == {"groups": ["EU"], "tier": 1, "timezone": "UTC"}
    # Applying the plan again changes nothing (idempotent).
    applied = [dict(r, **plan.get(r["key"], {})) for r in regs]
    assert regions.plan_rules(applied, groups) == {}


def test_group_rules_set_the_timezone_and_a_manual_one_wins():
    groups = [
        {"name": "EU", "tier": 2, "sort": 1, "timezone": "Europe/Dublin",
         "rule": {"kind": "regex", "pattern": "^eu-"}},
        {"name": "Frankfurt", "tier": 1, "sort": 0, "timezone": "Europe/Berlin",
         "rule": {"kind": "regex", "pattern": "^eu-central-"}},
        {"name": "Any", "tier": None, "sort": 0, "timezone": None,
         "rule": {"kind": "regex", "pattern": "."}},
    ]
    regs = [_r("eu-west-1"), _r("eu-central-1"), _r("us-east-1"),
            dict(_r("eu-north-1", manual=["timezone"]), timezone="Europe/Stockholm")]
    plan = regions.plan_rules(regs, groups)
    assert plan["eu-west-1"]["timezone"] == "Europe/Dublin"
    assert plan["eu-central-1"]["timezone"] == "Europe/Berlin"       # the first by sort
    assert plan["us-east-1"]["timezone"] == "UTC"                    # no group names one
    assert plan["eu-north-1"]["timezone"] == "Europe/Stockholm"      # a person's value wins


@pytest.mark.parametrize("name", ["Europe/Dublin", "UTC", "America/Los_Angeles"])
def test_valid_timezones(name):
    assert regions._timezone(name) == name


@pytest.mark.parametrize("name", ["Mars/Olympus", "", "../etc/passwd", "/etc/localtime", "x" * 80])
def test_invalid_timezones(name):
    with pytest.raises(regions.RegionError):
        regions._timezone(name)
