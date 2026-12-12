"""P1 acceptance walk B2: a dry run's preview shows the thresholds and the noise rule.

- The preview regions are the ones whose signals crossed their own lines most this period (a
  cheap pre-pass), else traffic order; a person can pick them instead.
- Every signal gets a chart in the preview, not only those with a problem.
- On the demo data the noise profile visibly matters: the 5xx burst's short blips are reported
  by Sensitive and Balanced, not by Strict.
"""
from __future__ import annotations

import pytest

from boss_engine.vigil import pipeline as pl
from boss_engine.vigil.demo import fleet, plan
from boss_engine.vigil.settings import VigilSettings

from ._demo_memory import MemorySource, demo_store
from .test_pipeline import END, _folder, _run, _scope

REGIONS = ("na-east-1", "na-west-1", "eu-west-1", "eu-central-1", "ap-east-1")


@pytest.fixture(scope="module")
def demo():
    p = plan(END, regions=REGIONS, services=("checkout-api",))
    return p, demo_store(p)


def test_the_preview_picks_the_region_that_crossed_its_lines(demo):
    p, store = demo
    scope = _scope(p)
    order = [r["key"] for r in scope["regions"]]
    assert order.index("eu-central-1") >= 3          # traffic order alone would leave it out
    picked, why = pl.preview_regions(scope["regions"], sample=3, source=MemorySource(store),
                                     scope=scope)
    assert picked[0]["key"] == "eu-central-1" and len(picked) == 3
    assert why["picked_by"] == "breaches" and why["scores"]["eu-central-1"] > 0


def test_a_person_picks_the_preview_regions_and_traffic_is_the_fallback(demo):
    p, _store = demo
    scope = _scope(p)
    picked, why = pl.preview_regions(scope["regions"], sample=3, asked=["ap-east-1", "nowhere"])
    assert [r["key"] for r in picked] == ["ap-east-1"] and why["picked_by"] == "you"
    picked, why = pl.preview_regions(scope["regions"], sample=2)       # no source: traffic order
    assert [r["key"] for r in picked] == [r["key"] for r in scope["regions"][:2]]
    assert why["picked_by"] == "traffic"


def test_every_signal_has_a_chart_and_the_noise_profile_changes_the_breaches(tmp_path, demo):
    p, store = demo
    base = _scope(p)
    picked, why = pl.preview_regions(base["regions"], sample=3, source=MemorySource(store),
                                     scope=base)
    counts = {}
    for profile in ("strict", "balanced", "sensitive"):
        scope = {**base, "regions": picked, "groups": pl.groups_of(picked), "dry_run": True,
                 "preview": why}
        folder = _folder(tmp_path / profile, name=f"vr_{profile}")
        _run(folder, scope, MemorySource(store),
             VigilSettings.from_dict({"noise": {"profile": profile}}))
        doc = pl.read_json(folder, "report/v1.json")
        tb = doc["threshold_breaches"]
        errs = [b for b in tb["breaches"] if b["signal"] == fleet.SIG_DATA_ERRORS]
        counts[profile] = len(errs)
        assert any(b["sev"] == 2 and b["region"] == "eu-central-1" for b in errs)
        assert all(b["unit"] == "percentunit" for b in errs)
        prev = doc["preview"]
        assert "eu-central-1" in prev["regions"] and prev["picked_by"] == "breaches"
        charted = set(prev["signals"])
        assert charted == {s["id"] for s in scope["signals"]}, "every signal gets a chart"
        five = prev["signals"][fleet.SIG_DATA_ERRORS]
        assert five["region"] == "eu-central-1" and len(five["v"]) > 10
        assert {ln["sev"] for ln in five["threshold_lines"]} == {2, 3}
    assert counts["strict"] < counts["balanced"] < counts["sensitive"], counts
