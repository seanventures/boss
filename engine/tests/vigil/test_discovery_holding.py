"""v1.5.3 region discovery: a discovered region held in a group a person chose is never taken by a
sample group's ``others`` catch-all, while every specific rule (a restricted label, a regex, top
traffic) still places it. Pure (plan_rules), no database."""
from __future__ import annotations

from boss_engine.vigil.regions import plan_rules

GROUPS = [
    {"name": "All other regions", "tier": 2, "sort": 3, "rule": {"kind": "others"}},
    {"name": "Restricted", "tier": 1, "sort": 2, "restricted": True,
     "rule": {"kind": "label", "label": "compliance", "in": ["restricted"]}},
    {"name": "EU", "tier": 1, "sort": 1, "rule": {"kind": "regex", "pattern": "^eu-"}},
    {"name": "Discovered 2026-12-16", "tier": None, "sort": 100, "rule": None},
]


def _r(key, groups, source="discovered", labels=None):
    return {"key": key, "status": "active", "traffic_weight": 1.0, "tier": 2, "groups": groups,
            "manual_fields": [], "labels": labels or {}, "source": source, "timezone": "UTC"}


def test_a_held_discovered_region_is_not_taken_by_the_catch_all():
    plan = plan_rules([_r("xx-new-1", ["Discovered 2026-12-16"])], GROUPS, now=0)
    assert "xx-new-1" not in plan       # stays only in the group the person chose


def test_specific_rules_still_place_a_held_region_restricted_above_all():
    plan = plan_rules([_r("eu-new-1", ["Discovered 2026-12-16"]),
                       _r("gov-1", ["Discovered 2026-12-16"], labels={"compliance": "restricted"})],
                      GROUPS, now=0)
    assert plan["eu-new-1"]["groups"] == ["Discovered 2026-12-16", "EU"]
    assert plan["gov-1"]["groups"] == ["Discovered 2026-12-16", "Restricted"]


def test_the_catch_all_still_takes_a_region_in_no_chosen_group():
    plan = plan_rules([_r("xx-old-1", []), _r("xx-manual-1", [], source="manual")], GROUPS, now=0)
    assert plan["xx-old-1"]["groups"] == ["All other regions"]
    assert plan["xx-manual-1"]["groups"] == ["All other regions"]
