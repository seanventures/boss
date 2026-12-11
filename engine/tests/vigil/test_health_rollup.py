"""Health from shards: each region scores its own units (compute_units), the fan-in rolls the
units up (rollup) from what the shards wrote, never the raw series. Same answer as scoring
everything at once (compute_health). Added by S4 (Operation Vigil fan-in) to S2's health.py."""
from __future__ import annotations

import json

import pytest

from boss_engine.vigil.health import (RegionInfo, compute_health, compute_units, rollup,
                                      unit_from_dict)

from .test_group_health import unit_set


def test_rolling_up_shard_units_matches_scoring_everything_at_once():
    s = unit_set("big") + unit_set("small", err_ratio=0.004) + unit_set("mid", err_ratio=0.0012)
    for x in s:
        if x.key.region == "small" and x.meta.kind == "traffic":
            x.v[:] = 1.0
    regions = {"big": RegionInfo(tier=2, groups=("G",)), "small": RegionInfo(tier=0, groups=("G",)),
               "mid": RegionInfo(tier=1, groups=("H",))}
    whole = compute_health(s, [], regions=regions)
    units, models = [], []
    for reg in ("big", "small", "mid"):          # each shard on its own series, through JSON
        u, m = compute_units([x for x in s if x.key.region == reg], [])
        blob = json.loads(json.dumps({"units": [x.__dict__ for x in u], "models": m}))
        units += [unit_from_dict(d) for d in blob["units"]]
        models += blob["models"]
    parts = rollup(units, models, regions=regions)
    assert parts.fleet.grade == whole.fleet.grade
    assert parts.fleet.score == pytest.approx(whole.fleet.score)
    assert {g.name: (g.grade, round(g.score, 6)) for g in parts.groups} == \
        {g.name: (g.grade, round(g.score, 6)) for g in whole.groups}
    assert [r.name for r in parts.regions] == [r.name for r in whole.regions]
    assert parts.models == whole.models
