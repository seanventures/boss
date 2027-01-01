"""A manifest section may live in its own file: `ops: {include: ops/ops.yaml}` (FORMAT.md).
The file is read from the pack directory; a file not there yet is a warning and the section
is not checked; an escaping path, a non-mapping or a sha256 mismatch is an error."""
from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest
import yaml

pytest.importorskip("jsonschema")

from boss_engine.packs.validator import resolve_includes, validate_manifest  # noqa: E402

HELLO = Path(__file__).resolve().parents[3] / "examples" / "packs" / "hello-pack"


def _pack(tmp_path: Path, ops_file: bool = True, **ref):
    manifest = yaml.safe_load((HELLO / "boss-pack.yaml").read_text())
    ops = manifest["ops"]
    if ops_file:
        (tmp_path / "ops").mkdir()
        (tmp_path / "ops" / "ops.yaml").write_text(yaml.safe_dump(ops))
    manifest["ops"] = {"include": "ops/ops.yaml", **ref}
    return manifest, ops


def test_an_included_section_is_read_and_checked(tmp_path):
    manifest, ops = _pack(tmp_path)
    assert validate_manifest(manifest, base_dir=tmp_path) == []
    resolved, errors, warnings = resolve_includes(manifest, tmp_path)
    assert resolved["ops"] == ops and errors == warnings == []
    broken = copy.deepcopy(ops)
    broken["unknown_key"] = 1
    (tmp_path / "ops" / "ops.yaml").write_text(yaml.safe_dump(broken))
    assert any(e.startswith("$.ops") for e in validate_manifest(manifest, base_dir=tmp_path))


def test_a_missing_include_is_a_warning_not_an_error(tmp_path):
    manifest, _ = _pack(tmp_path, ops_file=False)
    warnings: list[str] = []
    assert validate_manifest(manifest, base_dir=tmp_path, warnings=warnings) == []
    assert "ops/ops.yaml" in warnings[0]
    warnings = []
    assert validate_manifest(manifest, warnings=warnings) == []     # no pack directory
    assert "no pack directory" in warnings[0]


@pytest.mark.parametrize("rel, words", [("../outside.yaml", "inside the pack"),
                                        ("/etc/ops.yaml", "inside the pack")])
def test_an_include_never_leaves_the_pack(tmp_path, rel, words):
    manifest, _ = _pack(tmp_path)
    manifest["ops"] = {"include": rel}
    assert any(words in e for e in validate_manifest(manifest, base_dir=tmp_path))


def test_a_pinned_include_must_match_its_sha256(tmp_path):
    manifest, _ = _pack(tmp_path)
    digest = hashlib.sha256((tmp_path / "ops" / "ops.yaml").read_bytes()).hexdigest()
    manifest["ops"]["sha256"] = digest
    assert validate_manifest(manifest, base_dir=tmp_path) == []
    manifest["ops"]["sha256"] = "0" * 64
    assert any("sha256" in e for e in validate_manifest(manifest, base_dir=tmp_path))
    (tmp_path / "ops" / "ops.yaml").write_text("- not a mapping\n")
    manifest["ops"].pop("sha256")
    assert any("mapping" in e for e in validate_manifest(manifest, base_dir=tmp_path))
