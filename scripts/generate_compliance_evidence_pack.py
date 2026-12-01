#!/usr/bin/env python3
"""Generate or verify BOSS's Enterprise Compliance & Assurance Evidence Pack (v1.3.1).

Usage:
    # Regenerate committed living docs:
    python scripts/generate_compliance_evidence_pack.py --write

    # Fail-closed CI drift detector (default mode):
    python scripts/generate_compliance_evidence_pack.py --check
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_DIR = REPO_ROOT / "engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from boss_engine.services.compliance_evidence import (  # noqa: E402
    DEFAULT_MANIFEST_REL_PATH,
    DEFAULT_MARKDOWN_REL_PATH,
    write_or_check_evidence_pack,
)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Generate or verify BOSS Enterprise Compliance Evidence Pack "
            "(SOC 2 Type II, ISO/IEC 27001:2022, NIST AI RMF 1.0)."
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate committed Markdown and JSON compliance evidence pack files.",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify all proof files exist and committed docs have 0 drift (default).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (defaults to this repository).",
    )
    parser.add_argument(
        "--markdown-out",
        default=DEFAULT_MARKDOWN_REL_PATH,
        help=f"Repo-relative Markdown output path (default: {DEFAULT_MARKDOWN_REL_PATH}).",
    )
    parser.add_argument(
        "--manifest-out",
        default=DEFAULT_MANIFEST_REL_PATH,
        help=f"Repo-relative JSON manifest output path (default: {DEFAULT_MANIFEST_REL_PATH}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit summary result as JSON on stdout.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    check_mode = not args.write

    ok, messages, manifest = write_or_check_evidence_pack(
        args.repo_root,
        check=check_mode,
        markdown_rel_path=args.markdown_out,
        manifest_rel_path=args.manifest_out,
    )

    if args.emit_json:
        print(
            json.dumps(
                {
                    "ok": ok,
                    "mode": "check" if check_mode else "write",
                    "overall_status": manifest["overall_status"],
                    "all_verified": manifest["all_verified"],
                    "target_release": manifest["target_release"],
                    "evidence_fingerprint_sha256": manifest["evidence_fingerprint_sha256"],
                    "summary": manifest["summary"],
                    "messages": messages,
                },
                indent=2,
            )
        )
    else:
        stream = sys.stdout if ok else sys.stderr
        for msg in messages:
            print(msg, file=stream)

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
