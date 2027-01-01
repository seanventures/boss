"""The pack's Vigil tasks (ops content) are well formed for the pack manifest and for Vigil, and
the signals they reason over compute what SPEC §8.3 / AT-08 say."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import yaml

from _case_investigator_support import ROOT
from case_investigator.ops_signals import sla_breach_risk, volume_anomaly

TASKS = ROOT / "packs" / "case-management" / "ops" / "vigil-tasks.yaml"


def _tasks():
    data = yaml.safe_load(TASKS.read_text(encoding="utf-8"))
    assert data["format"] == "case-mgmt-vigil-tasks/v1"
    return data["tasks"]


def test_both_tasks_are_defined():
    assert [t["name"] for t in _tasks()] == ["alert-volume-anomaly", "sla-breach-risk"]


def test_the_manifest_part_validates_against_the_pack_format():
    """The hello pack with its ops.vigil_tasks swapped for these still validates."""
    pytest.importorskip("jsonschema")   # the pack validator's own dependency
    from boss_engine.packs.validator import validate_manifest

    hello = ROOT / "examples" / "packs" / "hello-pack" / "boss-pack.yaml"
    manifest = yaml.safe_load(hello.read_text(encoding="utf-8"))
    manifest["ops"]["vigil_tasks"] = [{k: t[k] for k in ("name", "schedule", "description")}
                                      for t in _tasks()]
    assert validate_manifest(manifest) == []


def test_the_definitions_are_in_vigils_own_task_shape():
    from boss_engine.services import workflow_schedules as ws
    from boss_engine.vigil.health_schema import validate_skill
    from boss_engine.vigil.tasks import DEFINITION_FIELDS, PUBLISH_POLICIES, RUN_AS

    for t in _tasks():
        d = t["definition"]
        assert set(d) <= set(DEFINITION_FIELDS), set(d) - set(DEFINITION_FIELDS)
        assert d["run_as"] in RUN_AS and d["approval"]["publish"] in PUBLISH_POLICIES
        s = d["schedule"]
        ws.validate(cadence=s["cadence"], minute=s["minute"], hour=s.get("hour", 0),
                    weekday=s.get("weekday"), tz_name=s["timezone"])
        for skill in d["health_model"]["skills"]:
            assert validate_skill(skill) == [], skill["name"]
        assert set(t["recipients"]) <= {"queue_owner", "mlro", "admin"}
        assert t["method"]["computed_by"].split(".")[1] in ("volume_anomaly", "sla_breach_risk")


NOW = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)


def test_at08_twelve_of_forty_alerts_breach_at_one_per_hour():
    due = [NOW + timedelta(minutes=20 * k) for k in range(1, 13)]      # 12 due within 4 h
    due += [NOW + timedelta(hours=30 + k) for k in range(28)]            # 28 due later
    out = sla_breach_risk("AML – High risk", due, clearance_per_hour=1.0, now=NOW)
    assert (out["open_alerts"], out["due_within_horizon"], out["projected_breaches"]) == \
        (40, 12, 12)
    assert out["first_breach_at"] == due[0].isoformat()
    assert out["breach_by"] == due[11].isoformat()


def test_a_fast_enough_queue_projects_no_breach():
    due = [NOW + timedelta(hours=3, minutes=k) for k in range(5)]
    assert sla_breach_risk("Fraud – Card", due, clearance_per_hour=10, now=NOW)[
        "projected_breaches"] == 0
    assert sla_breach_risk("Fraud – Card", due, clearance_per_hour=0, now=NOW)[
        "projected_breaches"] == 5


def test_volume_anomaly_reads_the_same_hour_and_weekday_over_four_weeks():
    history = {(NOW - timedelta(weeks=w)).strftime("%Y-%m-%dT%H"): c
               for w, c in ((1, 10), (2, 12), (3, 8), (4, 10))}
    history[(NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H")] = 500     # another hour: ignored
    out = volume_anomaly("fraud_card", 42, history, at=NOW)
    assert out["baseline"] == 10.0 and out["ratio"] == 4.2 and out["weeks_of_history"] == 4
    thin = volume_anomaly("fraud_card", 42, {}, at=NOW)
    assert thin["enough_history"] is False and thin["ratio"] is None
