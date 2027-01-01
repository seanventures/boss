"""The configuration overlay (G1): only what the pack's overlay_schema offers can be set, the
effective config is defaults-plus-overlay, and the upgrade's 3-way merge keeps the customer's
customizations while REPORTING every clash — never silently dropping one."""
from __future__ import annotations

import pytest

from boss_engine.packs import (
    OverlayError,
    effective_config,
    three_way_merge,
    validate_overlay,
)
from boss_engine.packs.overlay import require_valid_overlay

from ._fixtures import hello_overlay, hello_pack


def test_the_example_overlay_is_valid_for_the_hello_pack():
    assert validate_overlay(hello_overlay(), hello_pack()) == []


def test_an_overlay_outside_the_schema_is_refused_key_by_key():
    manifest = hello_pack()
    overlay = {
        "secrets": {"api_key": "nope"},            # not an overlay section at all
        "limits": {"surprise_limit": 5},           # section ok, key undeclared
        "branding": {"product_name": 7},           # declared key, wrong type
        "forms": "not-a-mapping",
    }
    errors = validate_overlay(overlay, manifest)
    assert any("$.secrets" in e for e in errors)
    assert any("$.limits.surprise_limit" in e for e in errors)
    assert any("$.branding.product_name" in e and "expected string" in e for e in errors)
    assert any("$.forms" in e for e in errors)
    with pytest.raises(OverlayError) as refused:
        require_valid_overlay(overlay, manifest)
    assert refused.value.errors == errors


def test_a_section_the_pack_does_not_open_is_refused():
    manifest = hello_pack()
    del manifest["overlay_schema"]["forms"]
    errors = validate_overlay({"forms": {"request_form_title": "Hi"}}, manifest)
    assert any("does not open 'forms'" in e for e in errors)


def test_effective_config_is_defaults_plus_overlay():
    manifest = hello_pack()
    config = effective_config(manifest, {"limits": {"bulk_send_limit_usd": 25}})
    assert config["limits"]["bulk_send_limit_usd"] == 25          # the customer's value
    assert config["branding"]["product_name"] == "Greetings Desk"  # the pack's default


def _new_version(manifest, **key_defaults):
    """The hello pack one version on, with chosen overlay defaults changed or removed."""
    import copy

    new = copy.deepcopy(manifest)
    new["pack"]["version"] = "2.0.0"
    for path, default in key_defaults.items():
        section, key = path.split(".")
        if default is _REMOVED:
            del new["overlay_schema"][section]["keys"][key]
        else:
            new["overlay_schema"][section]["keys"][key]["default"] = default
    return new


_REMOVED = object()


def test_an_untouched_default_change_merges_without_conflict():
    base = hello_pack()
    new = _new_version(base, **{"limits.bulk_send_limit_usd": 50})
    overlay = {"branding": {"product_name": "Front Desk"}}  # customer changed something else
    merged, conflicts = three_way_merge(base, new, overlay)
    assert conflicts == []
    assert merged == overlay
    assert effective_config(new, merged)["limits"]["bulk_send_limit_usd"] == 50  # new default


def test_a_default_the_customer_also_overrode_is_a_reported_conflict_and_the_override_wins():
    base = hello_pack()
    new = _new_version(base, **{"limits.bulk_send_limit_usd": 50})
    overlay = {"limits": {"bulk_send_limit_usd": 25}}
    merged, conflicts = three_way_merge(base, new, overlay)
    assert merged["limits"]["bulk_send_limit_usd"] == 25
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["kind"] == "changed_default"
    assert conflict["path"] == "limits.bulk_send_limit_usd"
    assert (conflict["base_value"], conflict["new_value"], conflict["overlay_value"]) == (10, 50, 25)
    assert conflict["resolution"] == "overlay_kept"


def test_an_override_that_matches_the_new_default_is_no_conflict():
    base = hello_pack()
    new = _new_version(base, **{"limits.bulk_send_limit_usd": 25})
    merged, conflicts = three_way_merge(base, new, {"limits": {"bulk_send_limit_usd": 25}})
    assert conflicts == []
    assert merged["limits"]["bulk_send_limit_usd"] == 25


def test_a_key_the_new_pack_removed_is_reported_never_silently_dropped():
    base = hello_pack()
    new = _new_version(base, **{"fields.greeting_extra_field": _REMOVED})
    overlay = {"fields": {"greeting_extra_field": "pronouns"}}
    merged, conflicts = three_way_merge(base, new, overlay)
    assert "fields" not in merged  # it cannot survive into the merged overlay...
    assert len(conflicts) == 1    # ...but it never vanishes unseen
    conflict = conflicts[0]
    assert conflict["kind"] == "removed_key"
    assert conflict["path"] == "fields.greeting_extra_field"
    assert conflict["overlay_value"] == "pronouns"
    assert conflict["resolution"] == "dropped_and_reported"
