"""The configuration overlay: the ONLY way a customer customizes a Solution Pack.

An overlay is `{section: {key: value}}` over the closed section list (roles, limits, fields,
forms, rules, branding, integrations). Which keys exist, their types and their defaults are
the pack's own `overlay_schema`, so an overlay never forks the pack — and an upgrade can carry
it forward.

`three_way_merge(base, new, overlay)` merges the customer's overlay onto the NEW pack version
knowing the BASE version it was written against. Every clash is REPORTED, never silently
dropped:
  changed_default  the customer overrode a key whose default the new pack also changed;
                   the customer's value is kept and the conflict says what the pack now ships
  removed_key      the customer set a key the new pack no longer declares; the value is
                   dropped FROM THE MERGE but reported, so nothing vanishes unseen
"""
from __future__ import annotations

from typing import Any, Optional

from .schema import OVERLAY_SECTION_NAMES

OVERLAY_SECTIONS = OVERLAY_SECTION_NAMES

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
}


class OverlayError(Exception):
    """The overlay sets something the pack's overlay_schema does not offer; `errors` lists
    every finding."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("invalid configuration overlay: " + "; ".join(errors))


def validate_overlay(overlay: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    """Every finding against this pack's overlay_schema: unknown sections, unknown keys,
    wrong-typed values, and a non-mapping shape."""
    errors: list[str] = []
    if not isinstance(overlay, dict):
        return ["$: an overlay is a mapping of section -> {key: value}"]
    declared = manifest.get("overlay_schema") or {}
    for section, values in overlay.items():
        if section not in OVERLAY_SECTIONS:
            errors.append(f"$.{section}: not an overlay section "
                          f"(one of {', '.join(OVERLAY_SECTIONS)})")
            continue
        if section not in declared:
            errors.append(f"$.{section}: this pack's overlay_schema does not open "
                          f"'{section}' to customization")
            continue
        if not isinstance(values, dict):
            errors.append(f"$.{section}: a section is a mapping of key -> value")
            continue
        keys = (declared.get(section) or {}).get("keys") or {}
        for key, value in values.items():
            spec = keys.get(key)
            if spec is None:
                errors.append(f"$.{section}.{key}: not a key this pack's overlay_schema "
                              f"declares under '{section}'")
                continue
            check = _TYPE_CHECKS.get(spec.get("type", ""))
            if check is not None and not check(value):
                errors.append(f"$.{section}.{key}: expected {spec.get('type')}, "
                              f"got {type(value).__name__}")
    return errors


def require_valid_overlay(overlay: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    errors = validate_overlay(overlay, manifest)
    if errors:
        raise OverlayError(errors)
    return overlay


def _defaults(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{section: {key: default}} for every key the manifest's overlay_schema declares."""
    out: dict[str, dict[str, Any]] = {}
    for section, spec in (manifest.get("overlay_schema") or {}).items():
        out[section] = {key: key_spec.get("default")
                        for key, key_spec in (spec.get("keys") or {}).items()}
    return out


def effective_config(manifest: dict[str, Any],
                     overlay: Optional[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The configuration a project runs on: the pack's declared defaults with the customer's
    overlay values on top. Overlay keys the pack does not declare are left out (they are the
    merge's `removed_key` conflicts, never silently effective)."""
    config = _defaults(manifest)
    for section, values in (overlay or {}).items():
        if section not in config or not isinstance(values, dict):
            continue
        for key, value in values.items():
            if key in config[section]:
                config[section][key] = value
    return config


def three_way_merge(base_manifest: dict[str, Any], new_manifest: dict[str, Any],
                    overlay: Optional[dict[str, Any]]
                    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Merge the customer's overlay onto the new pack version, against the base it was written
    for. Returns (merged_overlay, conflicts).

    merged_overlay holds exactly the customer's surviving customizations (so a later upgrade
    merges from the same three points); conflicts reports every clash — see the module
    docstring for the two kinds. Nothing is ever dropped without a conflict row.
    """
    base_defaults = _defaults(base_manifest)
    new_defaults = _defaults(new_manifest)
    merged: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    for section, values in (overlay or {}).items():
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            new_has = section in new_defaults and key in new_defaults[section]
            if not new_has:
                conflicts.append({
                    "kind": "removed_key",
                    "path": f"{section}.{key}",
                    "overlay_value": value,
                    "resolution": "dropped_and_reported",
                    "detail": (f"the new pack version no longer declares overlay key "
                               f"'{section}.{key}'; your value was removed from the overlay "
                               f"and is preserved in this report"),
                })
                continue
            base_default = base_defaults.get(section, {}).get(key)
            new_default = new_defaults[section][key]
            if base_default != new_default and value != new_default:
                conflicts.append({
                    "kind": "changed_default",
                    "path": f"{section}.{key}",
                    "base_value": base_default,
                    "new_value": new_default,
                    "overlay_value": value,
                    "resolution": "overlay_kept",
                    "detail": (f"the new pack version changed the default of "
                               f"'{section}.{key}'; your override is kept — review whether "
                               f"the new default should replace it"),
                })
            merged.setdefault(section, {})[key] = value
    return merged, conflicts
