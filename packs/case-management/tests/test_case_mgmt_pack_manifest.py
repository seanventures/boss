"""The pack is a valid Solution Pack, its generated parts are current, and the overlay rules hold
(SPEC §9; AT-23's refusals, AT-24's upgrade)."""
from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from case_mgmt import audit, config
from case_mgmt.config import ConfigError, PackConfig

PACK = Path(__file__).resolve().parents[1]
REPO = PACK.parents[1]
sys.path.insert(0, str(REPO / "engine"))


def _manifest() -> dict:
    return yaml.safe_load((PACK / "boss-pack.yaml").read_text(encoding="utf-8"))


def test_the_manifest_validates_and_its_checksum_holds():
    pytest.importorskip("jsonschema")
    from boss_engine.packs import integrity
    from boss_engine.packs.validator import validate_manifest

    m = _manifest()
    warnings: list[str] = []
    assert validate_manifest(m, base_dir=PACK, warnings=warnings) == []
    integrity.verify(m)
    assert m["ops"] == {"include": "ops/ops.yaml"}     # referenced, never copied in
    if (PACK / "ops" / "ops.yaml").is_file():
        assert warnings == []
    else:                                            # until the ops stream (#683) lands
        assert warnings and "ops/ops.yaml" in warnings[0]
    assert m["pack"]["id"] == "case-management"


def test_the_manifest_is_generated_from_the_code():
    sys.path.insert(0, str(PACK / "app" / "tools"))
    import build_manifest

    assert (PACK / "boss-pack.yaml").read_text(encoding="utf-8") == build_manifest.render(), \
        "boss-pack.yaml is stale: run python3 packs/case-management/app/tools/build_manifest.py"
    m = _manifest()
    assert m["overlay_schema"] == config.overlay_schema()
    assert m["evidence"]["audit_trail"]["events"] == list(audit.EVENTS)


def test_the_migration_is_generated_from_the_model():
    sys.path.insert(0, str(PACK / "app" / "tools"))
    import gen_migration

    sql = (PACK / "app" / "migrations" / "0001_case_core.sql").read_text(encoding="utf-8")
    assert sql == gen_migration.render(), \
        "0001_case_core.sql is stale: re-run packs/case-management/app/tools/gen_migration.py"


def test_the_example_overlay_passes_both_validators():
    pytest.importorskip("jsonschema")
    from boss_engine.packs.overlay import validate_overlay

    overlay = yaml.safe_load((PACK / "overlays" / "case-mgmt-aml.example.yaml").read_text())
    assert validate_overlay(overlay, _manifest()) == []
    cfg = PackConfig.from_overlay(overlay)
    assert cfg.roles_for_groups(["fincrime-l2", "fincrime-checkers"]) == {"investigator",
                                                                           "checker"}


@pytest.mark.parametrize("overlay, words", [
    ({"rules": {"four_eyes_enabled": False}}, "Four-eyes cannot be turned off"),
    ({"rules": {"admin_can_approve": True}}, "An admin cannot approve"),
    ({"rules": {"agents_can_decide": True}}, "No agent identity"),
    ({"limits": {"matrix": {**config.defaults()["limits"]["matrix"],
                            "case_close": [{"max_exposure": None, "low": ["admin"],
                                            "medium": ["checker"], "high": ["mlro"],
                                            "critical": ["mlro"]}]}}},
     "An admin cannot approve"),
    ({"limits": {"matrix": {**config.defaults()["limits"]["matrix"],
                            "sar_filing": {"low": ["checker"], "medium": ["mlro"],
                                           "high": ["mlro"], "critical": ["mlro"]}}}},
     "always the MLRO"),
    ({"rules": {"retention": {"alert_closed_fp_years": 3, "case_years": 5, "sar_years": 5}}},
     "retention_override_reason"),
    ({"fields": {"case_outcomes": ["no_action", "false_positive"]}}, "sar_filed cannot be"),
    ({"fields": {"alert_fields": [{"key": "branch_code", "label": "Branch"}]}},
     "data_class: required"),
    ({"rules": {"scoring_bands": {"low": 70, "medium": 65, "high": 85}}}, "low < medium"),
    ({"rules": {"sla_warn_at_pct": "75"}}, "expected integer"),
])
def test_the_overlay_refuses_what_no_customer_may_change(overlay, words):
    with pytest.raises(ConfigError) as e:
        PackConfig.from_overlay(overlay)
    assert words in str(e.value)


def test_retention_below_the_floor_is_allowed_with_a_recorded_reason():
    cfg = PackConfig.from_overlay({"rules": {
        "retention": {"alert_closed_fp_years": 3, "case_years": 5, "sar_years": 5},
        "retention_override_reason": "Local rule 12(b), approved by the board"}})
    assert cfg.get("rules", "retention")["alert_closed_fp_years"] == 3


def test_at24_an_upgrade_keeps_the_customers_overlay():
    """AT-24 at the format level: the pack framework's 3-way merge keeps an SLA change and a
    custom field when the pack moves to a new version that changes another default."""
    pytest.importorskip("jsonschema")
    from boss_engine.packs import integrity
    from boss_engine.packs.overlay import effective_config, three_way_merge

    base = _manifest()
    new = copy.deepcopy(base)
    new["pack"]["version"] = "1.0.1"
    new["overlay_schema"]["rules"]["keys"]["sla_warn_at_pct"]["default"] = 80
    new = integrity.seal(new)
    queues = copy.deepcopy(config.defaults()["rules"]["queues"])
    next(q for q in queues if q["id"] == "fraud-card")["sla_hours"]["high"] = 6
    field = {"key": "branch_code", "label": "Branch code", "type": "string", "required": True,
             "data_class": "I", "applies_to_types": ["fraud_card"]}
    overlay = {"rules": {"queues": queues}, "fields": {"alert_fields": [field]}}
    merged, conflicts = three_way_merge(base, new, overlay)
    assert conflicts == []
    effective = effective_config(new, merged)
    cfg = PackConfig.from_overlay({s: {k: v for k, v in keys.items()}
                                   for s, keys in merged.items()})
    assert cfg.queue("fraud-card")["sla_hours"]["high"] == 6
    assert cfg.custom_fields("alert", "fraud_card")[0]["key"] == "branch_code"
    assert effective["rules"]["sla_warn_at_pct"] == 80


def test_the_build_tools_run_as_scripts():
    out = subprocess.run([sys.executable, str(PACK / "app" / "tools" / "build_manifest.py"),
                          "--check"], capture_output=True, text=True, cwd=REPO)
    if "No module named 'jsonschema'" in out.stderr:
        pytest.skip("jsonschema is not installed here")
    assert out.returncode == 0, out.stdout + out.stderr


def test_the_tier_gate_judges_a_failure_in_every_tiered_directory():
    """A pack's tests live in the pack. scripts/test-tier.sh kept only failed ids under
    engine|apps|scripts|tools, so a red test under packs/ passed the gate. Every top directory
    a tier names must be one the gate's failure filter keeps."""
    import re

    script = (REPO / "scripts" / "test-tier.sh").read_text(encoding="utf-8")
    m = re.search(r"grep -E '\^\(([a-z|]+)\)/' > \"\$OUT/failed.txt\"", script)
    assert m, "the failure filter in scripts/test-tier.sh moved: update this guard"
    judged = set(m.group(1).split("|"))
    tiers = yaml.safe_load((REPO / "tests" / "tiers.yaml").read_text(encoding="utf-8"))
    tops = {f.split("/", 1)[0] for t in ("P0", "P1") for files in (tiers.get(t) or {}).values()
            for f in files or [] if f.endswith(".py")}
    assert tops <= judged, f"the gate drops failures under: {sorted(tops - judged)}"
    # ...and the engine run, which mixes engine/tests with tests/soak and packs/*/tests, names
    # them from the repository root (else pytest roots at engine/ and calls them "engine::x")
    engine_run = next(line for line in script.splitlines() if '"$OUT/engine.files"' in line
                      and "pytest" in line)
    assert '--rootdir="$ROOT"' in engine_run
