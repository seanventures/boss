"""Vigil settings validation and merging, and region rules and run order, without a database
(BOSSAPP-1675). The database paths are in apps/api/tests/test_vigil_api.py."""
from __future__ import annotations

import json

import pytest

from boss_engine.vigil import regions, settings_store as ss
from boss_engine.vigil.settings import VigilSettings


# ── settings: one shape, the S2 dataclasses ────────────────────────────────────────────────

def test_the_defaults_are_valid_and_carry_the_spec_values():
    d = ss.defaults()
    assert ss.validate(d, partial=False) == d
    assert d["retention"] == {"default_days": 21, "ceiling_days": 90}
    assert d["sensitivity"] == 4.0 and d["fdr_q"] == 0.02 and d["ensemble"] == "primary+1"
    assert d["root_cause"]["auto_severity"] == 80 and d["root_cause"]["max_per_run"] == 3
    assert d["root_cause"]["engine"] == "claude_code" and d["root_cause"]["model"] == ""
    assert d["validator"]["engine"] == "claude_code"
    assert d["parallelism"] == {"cap": 12, "cpu_reserve": 1, "agent_slots": {}}
    bh = d["detectors"]["latency"]["baseline_how"]["params"]
    assert (bh["weeks"], bh["z_open"], bh["z_hold"], bh["spread_floor_rel"]) == (4, 4, 2, 0.05)
    assert d["health"]["availability_cap"] == 69
    assert d["sources"] == {"allowed_hosts": []}
    assert ss.defaults() is not d and ss.defaults()["detectors"] == d["detectors"]


def test_the_stored_json_round_trips_through_the_dataclasses():
    """What the store saves is VigilSettings.to_dict(): JSON in, the same settings out."""
    org = {"sensitivity": 6, "detectors": {"latency": {"pattern": {"enabled": False}}},
           "tiers": {"0": {"sensitivity": 7.5}}, "root_cause": {"engine": "codex",
                                                               "model": "gpt-5-codex"},
           "sources": {"allowed_hosts": ["prom.example.com", "93.184.216.0/24"]}}
    stored = json.loads(json.dumps(ss.validate(org)))
    a = VigilSettings().merged(stored)
    full = json.loads(json.dumps(a.to_dict()))
    assert ss.validate(full, partial=False) == full
    b = VigilSettings.from_dict(full)
    assert b.to_dict() == a.to_dict()
    assert b.root_cause.engine == "codex" and b.root_cause.model == "gpt-5-codex"
    assert b.tiers[0]["sensitivity"] == 7.5
    assert not b.detectors["latency"]["pattern"].enabled
    assert b.sources.allowed_hosts == ["prom.example.com", "93.184.216.0/24"]


def test_merge_is_deep_and_lists_replace():
    base = ss.defaults()
    out = ss.merge(base, {"retention": {"default_days": 7},
                          "sources": {"allowed_hosts": ["a.example.com"]}})
    assert out["retention"] == {"default_days": 7, "ceiling_days": 90}
    assert out["sources"]["allowed_hosts"] == ["a.example.com"]
    assert base["retention"]["default_days"] == 21          # the input is untouched


@pytest.mark.parametrize("bad, field", [
    ({"sensitivity": 11}, "sensitivity"),
    ({"sensitivity": True}, "sensitivity"),
    ({"ensemble": "two"}, "ensemble"),
    ({"fdr_q": 0.9}, "fdr_q"),
    ({"retention": {"default_days": 120}}, "retention"),
    ({"retention": {"ceiling_days": 91}}, "ceiling_days"),
    ({"detectors": {"latency": {"magic": {"enabled": True}}}}, "detectors.latency.magic"),
    ({"detectors": {"weird_kind": {}}}, "weird_kind"),
    ({"detectors": {"latency": {"latency": {"params": {"min_rel": 99}}}}}, "min_rel"),
    ({"root_cause": {"max_per_run": 99}}, "max_per_run"),
    ({"root_cause": {"engine": ""}}, "root_cause.engine"),
    ({"validator": {"model": "bad model name"}}, "validator.model"),
    ({"parallelism": {"cap": 0}}, "parallelism"),
    ({"parallelism": {"cap": 21}}, "parallelism"),
    ({"sources": {"allowed_hosts": ["http://x/"]}}, "sources.allowed_hosts"),
    ({"surprise": 1}, "surprise"),
])
def test_a_bad_setting_is_refused_naming_its_field(bad, field):
    with pytest.raises(ss.SettingsError) as caught:
        ss.validate(bad)
    assert field in str(caught.value)


def test_a_whole_document_must_be_complete_and_cross_field_rules_hold():
    with pytest.raises(ss.SettingsError):
        ss.validate({"sensitivity": 4}, partial=False)
    with pytest.raises(ss.SettingsError):
        ss.validate(ss.merge(ss.defaults(), {"retention": {"default_days": 30,
                                                           "ceiling_days": 14}}), partial=False)
    with pytest.raises(ss.SettingsError):
        ss.validate(ss.merge(ss.defaults(), {"health": {"grades": {"watch": 95}}}),
                    partial=False)


def _fake_engines(listing):
    return dict(registered=lambda e: e in listing, offered=lambda e: listing.get(e, ()),
                compatible=lambda m, e: True)


def test_codex_with_a_model_it_lists_is_a_valid_root_cause_engine():
    kw = _fake_engines({"codex": ("gpt-5-codex", "gpt-5.1-codex-max"), "claude_code": ("opus",)})
    ok = ss.validate({"root_cause": {"engine": "codex", "model": "gpt-5.1-codex-max"},
                      "validator": {"engine": "claude_code", "model": "opus"}},
                     check_engines=True, **kw)
    assert ok["root_cause"]["engine"] == "codex"
    with pytest.raises(ss.SettingsError) as caught:
        ss.validate({"root_cause": {"engine": "codex", "model": "opus"}}, check_engines=True, **kw)
    assert "root_cause" in str(caught.value) and "codex lists" in str(caught.value)
    with pytest.raises(ss.SettingsError) as caught:
        ss.validate({"validator": {"engine": "nosuch"}}, check_engines=True, **kw)
    assert "validator" in str(caught.value) and "not an engine" in str(caught.value)
    # The engine's default (no model) is always a valid choice.
    assert ss.validate({"root_cause": {"engine": "codex", "model": ""}}, check_engines=True, **kw)


def test_an_engine_that_cannot_list_its_models_is_accepted_unverified():
    from boss_engine.vigil import engines

    got = engines.check("codex", "gpt-9", registered=lambda e: True, offered=lambda e: (),
                        compatible=lambda m, e: True)
    assert got["ok"] and not got["verified"]
    other = engines.check("codex", "opus", registered=lambda e: True, offered=lambda e: (),
                          compatible=lambda m, e: m != "opus")
    assert not other["ok"]


def test_the_real_registry_knows_codex():
    from boss_engine.vigil import engines

    got = engines.check("codex", "", offered=lambda e: ())
    assert got["ok"], got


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
        # sort is the groups' priority: a region in several takes the first one's tier
        {"name": "EU", "tier": 2, "sort": 2, "rule": {"kind": "regex", "pattern": "^eu-"}},
        {"name": "Top 2", "tier": 0, "sort": 0, "rule": {"kind": "top_traffic", "n": 2}},
        {"name": "Restricted", "tier": 1, "sort": 1,
         "rule": {"kind": "label", "label": "sov", "equals": "y"}},
        {"name": "Build-out", "tier": 3, "sort": 3, "rule": {"kind": "status", "in": ["building"]}},
        {"name": "Hand", "tier": None, "sort": 4, "rule": None},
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
    assert plan["eu-west-1"] == {"groups": ["EU", "Hand", "Top 2"], "tier": 0, "timezone": "UTC"}
    assert plan["us-east-1"] == {"groups": ["Top 2"], "tier": 0, "timezone": "UTC"}
    assert plan["eu-north-9"] == {"groups": ["Build-out", "EU"], "tier": 2, "timezone": "UTC"}
    assert plan["gov-1"] == {"groups": ["Restricted"], "tier": 1, "timezone": "UTC"}
    # Manual groups: untouched (though it matches ^eu-).
    assert "eu-south-1" not in plan
    # Manual tier: its groups change, its tier does not.
    assert plan["eu-central-1"] == {"groups": ["EU"], "tier": 1, "timezone": "UTC"}
    # Applying the plan again changes nothing (idempotent).
    applied = [dict(r, **plan.get(r["key"], {})) for r in regs]
    assert regions.plan_rules(applied, groups) == {}


def test_a_region_in_overlapping_groups_takes_the_first_groups_tier_by_sort():
    """Acceptance D-06: Highest traffic (tier 0), Newest regions (tier 1) and All other regions (tier 2) overlap. A region
    takes the tier of its highest-priority group (sort, then name), not the lowest tier of all
    its groups; a tier set by hand on the region wins."""
    groups = [
        {"name": "All other regions", "tier": 2, "sort": 2, "rule": {"kind": "regex", "pattern": "."}},
        {"name": "Newest regions", "tier": 1, "sort": 1, "rule": {"kind": "regex", "pattern": "^af-"}},
        {"name": "Highest traffic", "tier": 0, "sort": 0, "rule": {"kind": "top_traffic", "n": 1}},
    ]
    regs = [_r("na-east-1", weight=100), _r("af-south-1", weight=1), _r("eu-west-1", weight=50),
            _r("af-west-1", weight=0, tier=3, manual=["tier"])]
    plan = regions.plan_rules(regs, groups)
    assert plan["na-east-1"]["tier"] == 0          # Highest traffic first, though All other regions also holds it
    assert plan["af-south-1"]["tier"] == 1         # Newest regions before All other regions
    assert plan["eu-west-1"]["tier"] == 2
    assert plan.get("af-west-1", {"tier": 3})["tier"] == 3      # by hand
    # Swapping the priorities swaps the tier: All other regions first means tier 2 for everyone in it.
    swapped = [dict(g, sort=-1) if g["name"] == "All other regions" else g for g in groups]
    assert regions.plan_rules(regs, swapped)["af-south-1"]["tier"] == 2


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


def test_sample_fleets_are_neutral_and_cover_the_sample_rules():
    """DESIGN-team-packs §5a: BOSS ships no org's own group names, only editable samples: by
    traffic rank, launch age, compliance attribute, geography prefix and an explicit list, and
    the neutral fleets Highest traffic, Newest regions, Restricted and All other regions."""
    got = regions.samples()
    assert [f["name"] for f in got["fleets"]] == [
        "Highest traffic", "Newest regions", "Restricted", "All other regions"]
    assert {r["key"] for r in got["rules"]} == {
        "traffic_rank", "launch_age", "compliance", "geography", "explicit"}
    for item in got["fleets"] + got["rules"]:
        assert regions.validate_rule(item["rule"]) == item["rule"]
    assert [f for f in got["fleets"] if f["restricted"]] == [got["fleets"][2]]


def test_the_sample_fleets_place_every_region_once_by_its_attributes():
    now = 1_765_411_200.0
    groups = [dict(f, name=f["name"]) for f in regions.samples()["fleets"]]
    regs = [_r(f"r{i}", weight=100 - i) for i in range(8)]
    regs.append(_r("new-1", weight=0.5, labels={"launched": "2025-11-01"}))
    regs.append(_r("old-1", weight=0.4, labels={"launched": "2020-01-01"}))
    regs.append(_r("res-1", weight=0.3, labels={"compliance": "restricted"}))
    plan = regions.plan_rules(regs, groups, now=now)
    fleet = {k: v["groups"] for k, v in plan.items()}
    assert sorted(k for k, g in fleet.items() if "Highest traffic" in g) == [f"r{i}" for i in range(6)]
    assert fleet["new-1"] == ["Newest regions"] and plan["new-1"]["tier"] == 2
    assert fleet["res-1"] == ["Restricted"] and plan["res-1"]["tier"] == 1
    assert fleet["old-1"] == ["All other regions"] and fleet["r7"] == ["All other regions"]
    assert all("All other regions" not in fleet[f"r{i}"] for i in range(6))


@pytest.mark.parametrize("rule,error", [
    ({"kind": "launched_within", "days": 0}, "days"),
    ({"kind": "list", "keys": []}, "keys"),
    ({"kind": "list", "keys": ["../x"]}, "region"),
])
def test_new_rule_kinds_are_checked(rule, error):
    with pytest.raises(regions.RegionError) as got:
        regions.validate_rule(rule)
    assert error in str(got.value).lower()


def test_an_explicit_list_rule_takes_exactly_its_regions():
    groups = [{"name": "Pilot", "tier": 0, "sort": 0, "rule": {"kind": "list", "keys": ["b", "a"]}}]
    plan = regions.plan_rules([_r("a"), _r("b"), _r("c")], groups)
    assert plan["a"]["groups"] == ["Pilot"] and plan["b"]["groups"] == ["Pilot"]
    assert "c" not in plan
