"""The pack ops schema (Phase 5, docs/packs/OPS.md): the Case Management pack's ops content and
every template validate as a pack's `ops` section under the strict companion contract
(boss-pack-ops/v1); a pack written before it (the hello pack) still validates; broken
references are each named; components are generic archetypes, never service names; and BOSS
renders the dashboards and alert rules Grafana and Prometheus read."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from boss_engine.packs import seal, validate_manifest
from boss_engine.packs import ops as pack_ops
from boss_engine.packs.ops_schema import ARCHETYPES, SIGNAL_KINDS, ops_findings

from ._fixtures import REPO_ROOT, hello_pack

CASE_OPS = REPO_ROOT / "packs" / "case-management" / "ops" / "ops.yaml"


def case_ops() -> dict:
    return yaml.safe_load(CASE_OPS.read_text())


def with_ops(ops: dict) -> dict:
    manifest = hello_pack()
    manifest["ops"] = copy.deepcopy(ops)
    return seal(manifest)


def test_the_case_management_ops_validate_as_a_pack_section():
    assert validate_manifest(with_ops(case_ops())) == []


@pytest.mark.parametrize("name", pack_ops.templates())
def test_every_template_validates_as_a_pack_section(name):
    ops = pack_ops.template(name)
    assert ops["format"] == "boss-pack-ops/v1"
    assert validate_manifest(with_ops(ops)) == []


def test_templates_cover_the_other_packs_and_refuse_an_unknown_name():
    assert {"claims", "disputes", "regulatory-change"} <= set(pack_ops.templates())
    with pytest.raises(KeyError):
        pack_ops.template("no-such-pack")


def test_a_pack_written_before_the_companion_contract_still_validates():
    assert "format" not in hello_pack()["ops"]
    assert validate_manifest(hello_pack()) == []


def test_the_case_ops_ship_what_phase_5_asks_for():
    ops = case_ops()
    tasks = {t["name"]: t for t in ops["vigil_tasks"]}
    assert tasks["alert-volume-anomaly"]["method"] == "seasonal_anomaly"
    assert tasks["sla-breach-risk"]["method"] == "projection"
    assert {tasks["api-error-rate"]["slo"], tasks["api-latency-p95"]["slo"]} == {
        "api-error-rate", "api-latency-p95"}
    assert tasks["api-latency-p95"]["remediation"]["mode"] == "governed_fix"
    assert ops["slos"] and ops["dashboards"][0]["panels"] and ops["alerts"]


def test_components_are_generic_archetypes_never_service_names():
    bad = case_ops()
    bad["components"][0]["archetype"] = "identity-service"
    errors = validate_manifest(with_ops(bad))
    assert any("$.ops.components[0].archetype" in e for e in errors), errors
    for ops in [case_ops()] + [pack_ops.template(n) for n in pack_ops.templates()]:
        assert {c["archetype"] for c in ops["components"]} <= set(ARCHETYPES)


def test_every_broken_reference_is_named_at_once():
    bad = case_ops()
    bad["metrics"][0]["component"] = "nowhere"
    bad["slos"][0]["metric"] = "not_a_metric"
    bad["alerts"][0]["slo"] = "not-an-slo"
    bad["alerts"][0]["runbook"] = "ops/runbooks/missing.md"
    bad["vigil_tasks"][0]["signal"] = "not_a_metric"
    bad["dashboards"][0]["panels"].append("not_a_metric")
    errors = ops_findings(bad)
    assert validate_manifest(with_ops(bad)) == errors      # the manifest validator runs them
    for where in ("$.ops.metrics[0].component", "$.ops.slos[0].metric", "$.ops.alerts[0].slo",
                  "$.ops.alerts[0].runbook", "$.ops.vigil_tasks[0].signal",
                  "$.ops.dashboards[0].panels[8]"):
        assert any(e.startswith(where) for e in errors), (where, errors)


def test_the_strict_contract_needs_an_evaluable_task_and_a_remediation():
    bad = case_ops()
    del bad["vigil_tasks"][2]["remediation"]
    del bad["vigil_tasks"][3]["slo"]
    del bad["metrics"][0]["query"]
    del bad["alerts"][0]["threshold"]
    errors = ops_findings(bad)
    assert any(e.startswith("$.ops.vigil_tasks[2].remediation") for e in errors), errors
    assert any(e.startswith("$.ops.vigil_tasks[3].slo") for e in errors), errors
    assert any(e.startswith("$.ops.metrics[0].query") for e in errors), errors
    assert any(e.startswith("$.ops.alerts[0]:") for e in errors), errors


def test_the_schema_speaks_vigils_signal_kinds():
    from boss_engine.vigil.kinds import KINDS

    assert tuple(SIGNAL_KINDS) == tuple(KINDS)


def test_boss_renders_the_dashboard_and_the_alert_rules():
    ops = case_ops()
    dash = pack_ops.render_dashboard("case-management", ops, ops["dashboards"][0],
                                     app="sample-case-app")
    assert dash["uid"].startswith(pack_ops.FILE_PREFIX)
    assert len(dash["panels"]) == len(ops["dashboards"][0]["panels"])
    exprs = [p["targets"][0]["expr"] for p in dash["panels"]]
    assert all("$app" not in e for e in exprs) and 'app="sample-case-app"' in exprs[0]
    p95 = next(p for p in dash["panels"] if p["targets"][0]["legendFormat"]
               == "http_request_duration_p95_seconds")
    assert p95["fieldConfig"]["defaults"]["thresholds"]["steps"][1]["value"] == 0.5
    assert "data plane" in p95["title"]
    rule = pack_ops.render_alert_rule(ops, ops["alerts"][0], app="sample-case-app")
    assert rule["alert"] == "case-api-error-rate" and rule["for"] == "10m"
    assert rule["expr"].endswith("> 0.01") and rule["labels"]["severity"] == "critical"


def test_the_case_ops_name_no_real_product_or_person():
    text = CASE_OPS.read_text().lower()
    for word in ("kaappu", "amex", "visa", "mastercard", "aws", "azure", "okta"):
        assert word not in text
    for p in Path(CASE_OPS.parent / "runbooks").glob("*.md"):
        assert p.read_text().startswith("# ")
    assert {r["path"].split("/")[-1] for r in case_ops()["runbooks"]} == {
        p.name for p in (CASE_OPS.parent / "runbooks").glob("*.md")}
