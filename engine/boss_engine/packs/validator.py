"""Validate a Solution Pack manifest against MANIFEST_SCHEMA, plus the cross-references the
schema alone cannot say: a seed row's entity exists, a field's data class is declared, a mock
provider mocks a declared connector, a maker-checker rule and an approval limit name a declared
role, and a retention override names a declared data class.

`validate_manifest` returns every finding at once (a pack author fixes one upload, not ten),
each as "<json-path>: <message>". `require_valid` raises PackValidationError carrying them.
"""
from __future__ import annotations

from typing import Any

import yaml

from .ops_schema import ops_findings
from .schema import MANIFEST_SCHEMA, OVERLAY_SECTION_NAMES


class PackValidationError(Exception):
    """The manifest is not a valid Solution Pack; `errors` lists every finding."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("invalid Solution Pack manifest: " + "; ".join(errors))


def load_manifest_yaml(text: str) -> dict[str, Any]:
    """Parse boss-pack.yaml text into a mapping; a non-mapping document is a finding."""
    try:
        payload = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise PackValidationError([f"$: not valid YAML ({error})"]) from error
    if not isinstance(payload, dict):
        raise PackValidationError(["$: boss-pack.yaml must be a mapping"])
    return payload


def _json_path(path: Any) -> str:
    out = "$"
    for part in path:
        out += f"[{part}]" if isinstance(part, int) else f".{part}"
    return out


def _schema_errors(manifest: dict[str, Any]) -> list[str]:
    import jsonschema

    validator = jsonschema.Draft202012Validator(MANIFEST_SCHEMA)
    return [f"{_json_path(e.absolute_path)}: {e.message}"
            for e in sorted(validator.iter_errors(manifest), key=lambda e: list(map(str, e.absolute_path)))]


def _cross_reference_errors(manifest: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    domain = manifest.get("domain") or {}
    entities = {e.get("name") for e in domain.get("entities", []) if isinstance(e, dict)}
    for i, seed in enumerate(domain.get("seed_data", [])):
        if isinstance(seed, dict) and seed.get("entity") not in entities:
            errors.append(f"$.domain.seed_data[{i}].entity: "
                          f"'{seed.get('entity')}' is not a declared entity")
    guardrails = manifest.get("guardrails") or {}
    data_classes = {d.get("name") for d in guardrails.get("data_classes", [])
                    if isinstance(d, dict)}
    for i, entity in enumerate(domain.get("entities", [])):
        if not isinstance(entity, dict):
            continue
        for j, field in enumerate(entity.get("fields", [])):
            if isinstance(field, dict) and field.get("data_class") is not None \
                    and field["data_class"] not in data_classes:
                errors.append(f"$.domain.entities[{i}].fields[{j}].data_class: "
                              f"'{field['data_class']}' is not a declared data class")
    for i, override in enumerate((guardrails.get("retention") or {}).get("overrides", [])):
        if isinstance(override, dict) and override.get("data_class") not in data_classes:
            errors.append(f"$.guardrails.retention.overrides[{i}].data_class: "
                          f"'{override.get('data_class')}' is not a declared data class")
    roles = {r.get("key") for r in (manifest.get("agents") or {}).get("roles", [])
             if isinstance(r, dict)}
    for i, rule in enumerate((guardrails.get("maker_checker") or {}).get("rules", [])):
        if isinstance(rule, dict) and rule.get("checker_role") not in roles:
            errors.append(f"$.guardrails.maker_checker.rules[{i}].checker_role: "
                          f"'{rule.get('checker_role')}' is not a declared agent role")
    for i, limit in enumerate(guardrails.get("approval_limits", [])):
        if isinstance(limit, dict) and limit.get("approver_role") not in roles:
            errors.append(f"$.guardrails.approval_limits[{i}].approver_role: "
                          f"'{limit.get('approver_role')}' is not a declared agent role")
    integrations = manifest.get("integrations") or {}
    connectors = {c.get("key") for c in integrations.get("connectors", [])
                  if isinstance(c, dict)}
    for i, mock in enumerate(integrations.get("mock_providers", [])):
        if isinstance(mock, dict) and mock.get("for_connector") not in connectors:
            errors.append(f"$.integrations.mock_providers[{i}].for_connector: "
                          f"'{mock.get('for_connector')}' is not a declared connector")
    overlay_schema = manifest.get("overlay_schema") or {}
    if isinstance(overlay_schema, dict):
        for section in overlay_schema:
            if section not in OVERLAY_SECTION_NAMES:
                errors.append(f"$.overlay_schema.{section}: not an overlay section "
                              f"(one of {', '.join(OVERLAY_SECTION_NAMES)})")
    errors.extend(ops_findings(manifest.get("ops")))  # the ops section (docs/packs/OPS.md)
    return errors


def validate_manifest(manifest: dict[str, Any]) -> list[str]:
    """Every finding against the manifest: schema first, then cross-references (which only
    run once the schema holds, so they never chase a shape the schema already refused)."""
    errors = _schema_errors(manifest)
    if errors:
        return errors
    return _cross_reference_errors(manifest)


def require_valid(manifest: dict[str, Any]) -> dict[str, Any]:
    errors = validate_manifest(manifest)
    if errors:
        raise PackValidationError(errors)
    return manifest
