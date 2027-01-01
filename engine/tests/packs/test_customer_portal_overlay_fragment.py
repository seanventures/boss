"""The shared customer portal's overlay keys fit the pack format (p4-portal, #672).

A pack that embeds packs/shared/customer-portal merges overlay-fragment.json into its own
boss-pack.yaml `overlay_schema`. This proves that the merged manifest still validates and
seals, that a customer overlay can set the portal's keys (and only with the declared types),
and that the effective config the portal reads carries them. It also guards the fragment's
own shape: only overlay sections the format knows, every key prefixed `portal_` so it never
collides with a pack's own keys, and every key with a default.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

from boss_engine.packs import (
    OVERLAY_SECTIONS, effective_config, seal, validate_manifest, validate_overlay, verify,
)

from ._fixtures import REPO_ROOT, hello_pack

FRAGMENT_PATH = REPO_ROOT / "packs" / "shared" / "customer-portal" / "overlay-fragment.json"


def _fragment() -> dict:
    data = json.loads(Path(FRAGMENT_PATH).read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if k != "//"}


def _embed(manifest: dict, fragment: dict) -> dict:
    out = copy.deepcopy(manifest)
    for section, spec in fragment.items():
        target = out["overlay_schema"].setdefault(section, {"keys": {}})
        target.setdefault("keys", {}).update(copy.deepcopy(spec["keys"]))
    return seal(out)


def test_the_fragment_uses_only_known_sections_and_prefixed_keys_with_defaults():
    fragment = _fragment()
    assert fragment, "the fragment declares no keys"
    for section, spec in fragment.items():
        assert section in OVERLAY_SECTIONS, f"{section} is not an overlay section"
        for key, decl in spec["keys"].items():
            assert key.startswith("portal_"), f"{section}.{key} must start with portal_"
            assert "default" in decl, f"{section}.{key} has no default"


def test_a_pack_embedding_the_portal_still_validates_and_seals():
    manifest = _embed(hello_pack(), _fragment())
    assert validate_manifest(manifest) == []
    verify(manifest)


def test_a_customer_overlay_sets_the_portal_keys_and_the_effective_config_carries_them():
    manifest = _embed(hello_pack(), _fragment())
    overlay = {"branding": {"portal_org_name": "Example Bank", "portal_primary_color": "#0b5d3b"},
               "limits": {"portal_email_per_item_per_hour": 2}}
    assert validate_overlay(overlay, manifest) == []
    config = effective_config(manifest, overlay)
    assert config["branding"]["portal_org_name"] == "Example Bank"
    assert config["limits"]["portal_email_per_item_per_hour"] == 2
    assert config["limits"]["portal_link_ttl_minutes"] == 15
    assert config["rules"]["portal_email_notifications"] is True


def test_a_wrongly_typed_or_undeclared_portal_key_is_refused():
    manifest = _embed(hello_pack(), _fragment())
    errors = validate_overlay({"limits": {"portal_link_ttl_minutes": "forever", "portal_mfa_off": True}}, manifest)
    assert any("portal_link_ttl_minutes" in e for e in errors), errors
    assert any("portal_mfa_off" in e for e in errors), errors
