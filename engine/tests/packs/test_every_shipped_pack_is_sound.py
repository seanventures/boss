"""EVERY SHIPPED SOLUTION PACK INSTALLS (docs/packs/FORMAT.md).

A pack under packs/<id>/ is what a customer installs. For each one: the manifest validates,
its sealed checksum matches its content (an edit without a re-seal would be refused at
install as tampered), its example overlay is one the pack accepts, and every file the manifest
names is in the pack. A new pack is checked with no change here."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from boss_engine.packs import load_manifest_yaml, validate_manifest, validate_overlay, verify

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKS = sorted(p.parent for p in (REPO_ROOT / "packs").glob("*/boss-pack.yaml"))


def _named_paths(manifest: dict) -> list[str]:
    paths = [manifest["app"]["starter"]["path"]]
    paths += [w["export"]["path"] for w in manifest["workflows"] if w["export"].get("path")]
    paths += [d["path"] for d in manifest["docs"]]
    ops = manifest["ops"]
    paths += [d["path"] for d in ops.get("dashboards") or []]
    paths += [r["path"] for r in ops.get("runbooks") or []]
    policy = manifest["guardrails"]["risk_policy"]
    if policy.get("path"):
        paths.append(policy["path"])
    return paths


def test_there_is_a_shipped_pack():
    assert PACKS, "packs/ holds no boss-pack.yaml"


@pytest.mark.parametrize("pack", PACKS, ids=lambda p: p.name)
def test_the_pack_validates_and_its_seal_matches(pack):
    manifest = load_manifest_yaml((pack / "boss-pack.yaml").read_text(encoding="utf-8"))
    assert validate_manifest(manifest) == []
    assert manifest["pack"]["id"] == pack.name, "a pack's directory is its id"
    verify(manifest)          # raises on a checksum that does not match the content


@pytest.mark.parametrize("pack", PACKS, ids=lambda p: p.name)
def test_every_file_the_manifest_names_is_in_the_pack(pack):
    manifest = load_manifest_yaml((pack / "boss-pack.yaml").read_text(encoding="utf-8"))
    missing = [p for p in _named_paths(manifest) if not (pack / p).exists()]
    assert not missing, f"{pack.name} names files it does not ship: {missing}"
    for p in _named_paths(manifest):
        assert (pack / p).resolve().is_relative_to(pack.resolve()), f"{p} leaves the pack"


@pytest.mark.parametrize("pack", PACKS, ids=lambda p: p.name)
def test_the_example_overlay_is_one_the_pack_accepts(pack):
    example = pack / "overlay.example.yaml"
    if not example.exists():
        pytest.skip("no example overlay")
    manifest = load_manifest_yaml((pack / "boss-pack.yaml").read_text(encoding="utf-8"))
    assert validate_overlay(yaml.safe_load(example.read_text(encoding="utf-8")), manifest) == []
