"""The boss-pack.yaml schema: the shipped hello pack passes whole; each broken manifest is
refused with a finding that names the exact path (G1, docs/packs/FORMAT.md)."""
from __future__ import annotations

import pytest

from boss_engine.packs import load_manifest_yaml, validate_manifest
from boss_engine.packs.schema import MANIFEST_SCHEMA, OVERLAY_SECTION_NAMES
from boss_engine.packs.validator import PackValidationError, require_valid

from ._fixtures import hello_pack


def test_the_hello_pack_validates_clean():
    assert validate_manifest(hello_pack()) == []


def test_the_hello_pack_exercises_every_part_of_the_manifest():
    """The fixture is the living example: it carries every required section, every overlay
    section a customer may set, and the optional shapes (inline workflow export, maker-checker
    rules, retention overrides, signatures excepted — tests sign copies)."""
    manifest = hello_pack()
    for section in MANIFEST_SCHEMA["required"]:
        assert section in manifest, f"hello pack is missing manifest section '{section}'"
    assert set(manifest["overlay_schema"]) == set(OVERLAY_SECTION_NAMES)
    exports = [w["export"] for w in manifest["workflows"]]
    assert any("path" in e for e in exports) and any("definition" in e for e in exports)
    assert manifest["guardrails"]["maker_checker"]["rules"]
    assert manifest["guardrails"]["retention"]["overrides"]
    assert manifest["domain"]["seed_data"][0]["rows"]
    assert manifest["integrations"]["mock_providers"]


@pytest.mark.parametrize("section", [
    "pack", "app", "domain", "workflows", "agents", "guardrails",
    "integrations", "ops", "evidence", "docs", "acceptance_tests", "overlay_schema",
])
def test_a_manifest_missing_a_required_section_is_refused(section):
    manifest = hello_pack()
    del manifest[section]
    errors = validate_manifest(manifest)
    assert errors and any(section in e for e in errors)


def test_an_unknown_top_level_key_is_refused():
    manifest = hello_pack()
    manifest["surprise"] = {"anything": True}
    assert any("surprise" in e for e in validate_manifest(manifest))


def test_a_bad_version_is_refused():
    manifest = hello_pack()
    manifest["pack"]["version"] = "one-point-oh"
    assert any("$.pack.version" in e for e in validate_manifest(manifest))


def test_a_workflow_export_needs_a_known_format_and_a_payload():
    manifest = hello_pack()
    manifest["workflows"][0]["export"] = {"format": "boss-workflow-export/v1"}
    assert any("$.workflows[0].export" in e for e in validate_manifest(manifest))
    manifest = hello_pack()
    manifest["workflows"][0]["export"]["format"] = "zip"
    assert any("$.workflows[0].export.format" in e for e in validate_manifest(manifest))


def test_a_seed_row_for_an_undeclared_entity_is_refused():
    manifest = hello_pack()
    manifest["domain"]["seed_data"][0]["entity"] = "ghost"
    assert any("not a declared entity" in e for e in validate_manifest(manifest))


def test_a_field_naming_an_undeclared_data_class_is_refused():
    manifest = hello_pack()
    manifest["domain"]["entities"][0]["fields"][1]["data_class"] = "super-secret"
    assert any("not a declared data class" in e for e in validate_manifest(manifest))


def test_guardrails_naming_an_undeclared_role_are_refused():
    manifest = hello_pack()
    manifest["guardrails"]["approval_limits"][0]["approver_role"] = "nobody"
    assert any("not a declared agent role" in e for e in validate_manifest(manifest))
    manifest = hello_pack()
    manifest["guardrails"]["maker_checker"]["rules"][0]["checker_role"] = "nobody"
    assert any("not a declared agent role" in e for e in validate_manifest(manifest))


def test_a_mock_provider_for_an_undeclared_connector_is_refused():
    manifest = hello_pack()
    manifest["integrations"]["mock_providers"][0]["for_connector"] = "crm"
    assert any("not a declared connector" in e for e in validate_manifest(manifest))


def test_an_overlay_schema_outside_the_closed_section_list_is_refused():
    manifest = hello_pack()
    manifest["overlay_schema"]["secrets"] = {"keys": {"api_key": {"type": "string"}}}
    assert any("overlay_schema" in e and "secrets" in e for e in validate_manifest(manifest))


def test_every_finding_is_reported_at_once_and_require_valid_raises():
    manifest = hello_pack()
    manifest["pack"]["version"] = "nope"
    manifest["domain"]["seed_data"][0]["entity"] = "ghost"  # only found once the schema holds
    del manifest["docs"]
    errors = validate_manifest(manifest)
    assert len(errors) >= 2  # schema findings come together
    with pytest.raises(PackValidationError) as refused:
        require_valid(manifest)
    assert refused.value.errors == errors


def test_yaml_that_is_not_a_mapping_is_refused():
    with pytest.raises(PackValidationError):
        load_manifest_yaml("- just\n- a\n- list\n")
    with pytest.raises(PackValidationError):
        load_manifest_yaml("pack: [unclosed\n")
