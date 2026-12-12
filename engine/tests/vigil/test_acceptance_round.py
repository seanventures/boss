"""Operation Vigil acceptance round (BOSSAPP-1679, report ACCEPTANCE.md): the pure parts of the
fixes. The database parts are asserted in test_pipeline_db_e2e.py (run view, traffic weights,
group tiers, lifecycle) and apps/api/tests/test_vigil_getting_started_and_versions.py."""
from __future__ import annotations

import numpy as np
import pytest

from boss_engine.vigil import report, tasks
from boss_engine.vigil.render import html


def test_a_steps_spend_is_its_own_validator_and_root_cause_numbers():
    """D-07: the run view read spend only through agent run ids, which the Vigil steps never
    record; they carry validator_* and root_cause_* themselves (the run counts' numbers)."""
    assert tasks._step_tokens(None, {"validator_tokens": 1171, "validator_usd": 0.068}) == \
        (1171, 0.068)
    assert tasks._step_tokens(None, {"root_cause_tokens": 17668, "root_cause_usd": 0.048,
                                     "investigated": ["p1"]}) == (17668, 0.048)
    assert tasks._step_tokens(None, {"findings": 4}) == (0, 0.0)


def test_validation_is_one_row_per_check_with_its_real_result():
    """D-12: the panel showed "—" (it read ok/passed; a check says result) and repeated every
    check for every finding."""
    def f(region, results):
        return {"region": region, "checks": [
            {"check": c, "result": r, "detail": f"{c} in {region}"}
            for c, r in zip(("requery", "coverage", "alternate_source"), results)]}
    rows = report.problem_validation([f("na-east-1", ["agree", "agree", "skipped"]),
                                      f("eu-west-1", ["agree", "disagree", "skipped"])])
    assert [(r["check"], r["result"], r["ok"], r["agree"], r["disagree"]) for r in rows] == [
        ("requery", "agree", True, 2, 0), ("coverage", "disagree", False, 1, 1),
        ("alternate_source", "skipped", None, 0, 0)]
    assert rows[1]["detail"] == "coverage in eu-west-1" and rows[1]["regions"] == ["eu-west-1"]
    row = report._finding_row({"id": "f1", "kind": "level", "direction": "up", "start": 0,
                               "end": 300, "key": {"region": "a"}},
                              {"verdict": "confirmed",
                               "checks": [{"check": "requery", "result": "agree", "detail": ""}]})
    assert row["checks"][0]["ok"] is True


@pytest.mark.parametrize("notice,want", [
    ({"suggested_timezone": "Asia/Singapore", "suggested_offset_h": 8.0},
     "Asia/Singapore (UTC+8)"),
    ({"suggested_timezone": None, "suggested_offset_h": 5.5}, "UTC+5.5"),
    ({"suggested_timezone": None, "suggested_offset_h": -3}, "UTC-3"),
])
def test_the_timezone_notice_names_the_zone(notice, want):
    """D-09: the report read "local time in (set the region's timezone)"."""
    assert html.zone_text(notice) == want


def test_a_fixed_offset_suspect_is_given_a_zone_a_person_can_set():
    """D-09: a region read in UTC whose traffic follows UTC+8 gets a named zone, not None."""
    from boss_engine.vigil import tz

    step = 300
    t = np.arange(0, 21 * 86400, step, dtype=np.int64)
    local = t + 8 * 3600
    local_h = (local % 86400) / 3600.0
    weekend = ((local // 86400) + 3) % 7 >= 5          # the weekend dip lines up in local time
    x = (100 + 80 * np.exp(-((local_h - 14) ** 2) / 8)) * np.where(weekend, 0.4, 1.0)
    got = tz.suggest_timezone([(t, x)])
    assert got is not None and got["suggested_offset_h"] == 8
    assert got["suggested_timezone"] in ("Asia/Singapore", "Etc/GMT-8")
    assert tz.check_timezone(got["suggested_timezone"]) is None
    assert html.zone_text(got).endswith("(UTC+8)")


def test_region_traffic_is_the_mean_rate_of_its_traffic_signals():
    """D-05: the weight a run writes back is each region's mean requests per second."""
    from boss_engine.vigil import pipeline as pl

    class Folder:
        def __init__(self, files):
            self.files = files

    files = {"health/na-east-1.json": {"units": [{"traffic": 288.0 * 10}, {"traffic": 288.0}]},
             "health/xx-1.json": {"units": [{"traffic": 0}]}}
    orig = pl.read_json
    try:
        pl.read_json = lambda folder, path: folder.files.get(path)
        got = pl.region_traffic(Folder(files), {"period": {"start": 0, "end": 86400},
                                                "step_s": 300},
                                [{"key": "na-east-1"}, {"key": "xx-1"}])
    finally:
        pl.read_json = orig
    assert got == {"na-east-1": 11.0}


def test_intake_retention_never_runs_ddl_as_the_app_role(monkeypatch):
    """Outside Vigil: the intake processor's sweep tried CREATE TABLE … PARTITION OF as the app
    role every tick; db_roles' guard raised SchemaNotMigrated and the whole sweep (retention
    included) rolled back. As the app role it now skips partition upkeep and keeps retention."""
    from boss_engine.services import intake_retention as ir

    class Result:
        rowcount = 0

        def all(self):
            return []

    class Conn:
        def execute(self, *_a, **_k):
            return Result()

    monkeypatch.setattr(ir, "is_partitioned", lambda _c: True)
    monkeypatch.setattr(ir, "may_run_ddl", lambda _c: False)
    monkeypatch.setattr(ir, "ensure_monthly_partitions",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("DDL ran")))
    got = ir.sweep_retention(Conn())
    assert got["partitions_created"] == [] and "app role" in got["partitions_skipped"]


def test_demo_labels_without_a_project_says_what_to_pass(capsys):
    """D-17: `labels` before a load crashed with "'NoneType' object is not callable"."""
    from boss_engine.vigil.demo.__main__ import main
    from boss_engine.vigil.demo.load import loaded_end

    assert main(["labels"]) == 2
    assert "--project" in capsys.readouterr().err
    assert loaded_end(None, "") is None


def test_traffic_weights_are_shares_of_the_fleet_never_absolute_rates():
    """The data rule (#547 review): the catalogue (Postgres, vigil:read, outside retention)
    holds each region's SHARE of the fleet's traffic, never business volumes."""
    from boss_engine.vigil.regions import relative_weights

    # A first run over the whole fleet: the shares are the measured ratios.
    got = relative_weights({}, ["a", "b", "c"], {"a": 6000.0, "b": 3000.0, "c": 1000.0})
    assert got == {"a": 0.6, "b": 0.3, "c": 0.1}
    # A run over part of the fleet: those regions keep the share they held together and divide
    # it by what was measured; the others keep theirs.
    later = relative_weights(got, ["a", "b", "c"], {"a": 1.0, "b": 3.0})
    assert later == {"a": 0.225, "b": 0.675, "c": 0.1}
    # A first run over part of the fleet: assumed their part by count, the rest unchanged ratio.
    part = relative_weights({}, ["a", "b", "c", "d"], {"a": 900.0, "b": 100.0})
    assert part == {"a": 0.45, "b": 0.05, "c": 0.25, "d": 0.25}
    # Old absolute weights become shares; nothing written is above 1 or carries the volume.
    fixed = relative_weights({"a": 120000.0, "b": 40000.0}, ["a", "b"], {})
    assert fixed == {"a": 0.75, "b": 0.25}
    for out in (got, later, part, fixed):
        assert all(0 <= v <= 1 for v in out.values())
        assert sum(out.values()) == pytest.approx(1.0, abs=0.002)


def test_a_region_with_no_share_never_brings_its_own_volume_into_a_share_roll_up():
    from boss_engine.vigil import pipeline as pl

    info = pl._health_regions([{"key": "a", "traffic_weight": 0.7},
                               {"key": "b", "traffic_weight": 0.0}])
    assert info["a"].traffic_weight == 0.7 and info["b"].traffic_weight == 0.0
    none = pl._health_regions([{"key": "a", "traffic_weight": 0}])
    assert none["a"].traffic_weight is None      # no shares at all: weighted by the run's data
