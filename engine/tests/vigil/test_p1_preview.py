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


def test_an_unrestricted_dry_run_never_names_a_restricted_region(tmp_path, demo):
    """#557 review: a task scoped to a restricted group plus others, previewing only the
    unrestricted regions. eu-central-1 (the one with the breaches) is restricted: it is not
    scored, not picked, and neither scope.json nor the report names it or its group."""
    p, store = demo
    base = _scope(p)
    secret = "Restricted sample"
    for r in base["regions"]:
        if r["key"] == "eu-central-1":
            r["groups"] = [*r.get("groups", []), secret]
    private = {"eu-central-1"}
    picked, why = pl.preview_regions(base["regions"], sample=3, source=MemorySource(store),
                                     scope=base, private=private)
    assert "eu-central-1" not in [r["key"] for r in picked]
    assert "eu-central-1" not in why["candidates"] and "eu-central-1" not in why["scores"]
    scope = {**base, "regions": picked, "groups": pl.groups_of(picked), "dry_run": True,
             "preview": {**why, "candidates": [r["key"] for r in base["regions"]],
                         "scores": {"eu-central-1": 9.0}},       # as if a caller leaked them
             "by_group": {"Highest traffic": 4, secret: 1},
             "group_tiers": {"Highest traffic": 0, secret: 0}, "restricted": False}
    scope = pl.public_scope(scope, {secret}, private)
    folder = _folder(tmp_path, name="vr_public")
    _run(folder, scope, MemorySource(store), VigilSettings.from_dict({}))
    for path in ("scope.json", "report/v1.json", "report/v1.html", "report/v1.md"):
        body = folder.store.read(f"{folder.prefix}/{path}").decode()
        assert "eu-central-1" not in body and secret not in body, path


def test_the_pre_pass_reads_at_most_ten_lined_signals(demo):
    p, store = demo
    scope = _scope(p)
    lined = [s for s in scope["signals"] if pl._meta_of(s)[1].sev2 is not None
             or pl._meta_of(s)[1].sev3 is not None]
    assert lined
    many = {**scope, "signals": [{**lined[0], "id": f"{lined[0]['id']}-{i}"} for i in range(25)]}
    src = MemorySource(store)
    pl.region_breach_score(src, many, "eu-central-1", scope["period"]["start"],
                           scope["period"]["end"])
    assert src.calls == pl.PREVIEW_RANK_MAX_SIGNALS
