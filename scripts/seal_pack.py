#!/usr/bin/env python3
"""Seal a Solution Pack: validate its boss-pack.yaml and rewrite `integrity.checksum` in place
(comments and layout kept), the step a pack publisher runs last (docs/packs/FORMAT.md).

    python3 scripts/seal_pack.py packs/<name>            # seal
    python3 scripts/seal_pack.py --check packs/<name>    # exit 1 when the checksum is stale

Signing (integrity.signature) stays a publisher's own step with its key; this only seals."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))

from boss_engine.packs import compute_checksum, load_manifest_yaml, validate_manifest  # noqa: E402

CHECKSUM_LINE = re.compile(r'^(\s*checksum:\s*)"?sha256:[0-9a-f]{64}"?\s*$', re.MULTILINE)


def seal_text(text: str) -> tuple[str, str, str]:
    """(sealed text, old checksum, new checksum). Raises ValueError on an invalid manifest."""
    manifest = load_manifest_yaml(text)
    errors = validate_manifest(manifest)
    if errors:
        raise ValueError("\n".join(errors))
    new = compute_checksum(manifest)
    old = (manifest.get("integrity") or {}).get("checksum", "")
    if not CHECKSUM_LINE.search(text):
        raise ValueError("boss-pack.yaml needs an `integrity:` block with a `checksum:` line")
    return CHECKSUM_LINE.sub(lambda m: f'{m.group(1)}"{new}"', text, count=1), old, new


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pack_dir")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    path = Path(args.pack_dir) / "boss-pack.yaml"
    try:
        sealed, old, new = seal_text(path.read_text(encoding="utf-8"))
    except ValueError as error:
        print(f"{path}: not sealable:\n{error}", file=sys.stderr)
        return 2
    if args.check:
        if old != new:
            print(f"{path}: checksum is stale; run scripts/seal_pack.py {args.pack_dir}",
                  file=sys.stderr)
            return 1
        print(f"{path}: sealed ({new})")
        return 0
    path.write_text(sealed, encoding="utf-8")
    print(f"{path}: {new}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
