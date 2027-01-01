#!/usr/bin/env python3
"""CycloneDX 1.6 SBOM for one pnpm workspace package, resolved from the root pnpm-lock.yaml.

    pnpm_sbom.py IMPORTER OUT.json --version V     e.g. IMPORTER = apps/web

syft reads a package.json without its own lockfile as no components, and a workspace member's
versions live only in the root lockfile. This walks the lockfile from that importer: its
dependencies and optional dependencies (scope "required") and their transitive closure, plus its
dev dependencies and theirs (scope "excluded": build/test only, not in the running product).
Each component carries its npm purl and the lockfile's integrity hash.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / "pnpm-lock.yaml"
_HASH_ALG = {"sha512": "SHA-512", "sha384": "SHA-384", "sha256": "SHA-256", "sha1": "SHA-1"}


def _strip_peers(version: str) -> str:
    return re.sub(r"\(.*$", "", version)


def _key(name: str, version: str) -> str:
    return f"{name}@{version}"


def _split_key(key: str) -> tuple[str, str]:
    base = _strip_peers(key)
    at = base.rfind("@")
    return base[:at], base[at + 1 :]


def _purl(name: str, version: str) -> str:
    if name.startswith("@"):
        scope, _, pkg = name[1:].partition("/")
        return f"pkg:npm/%40{scope}/{pkg}@{version}"
    return f"pkg:npm/{name}@{version}"


def _hashes(integrity: str | None) -> list[dict[str, str]]:
    if not integrity or "-" not in integrity:
        return []
    alg, _, b64 = integrity.partition("-")
    if alg not in _HASH_ALG:
        return []
    return [{"alg": _HASH_ALG[alg], "content": base64.b64decode(b64).hex()}]


def build(importer: str, version: str, lock_path: Path = LOCK) -> dict:
    import yaml

    lock = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    imp = (lock.get("importers") or {}).get(importer)
    if imp is None:
        raise SystemExit(f"pnpm_sbom: {importer} is not an importer in {lock_path.name}")
    snapshots = lock.get("snapshots") or {}
    packages = lock.get("packages") or {}

    scope_of: dict[str, str] = {}

    def walk(start: list[str], scope: str) -> None:
        stack = list(start)
        while stack:
            key = stack.pop()
            if scope_of.get(key) == "required" or scope_of.get(key) == scope:
                continue
            scope_of[key] = scope
            snap = snapshots.get(key) or {}
            for section in ("dependencies", "optionalDependencies"):
                for dep, ver in (snap.get(section) or {}).items():
                    stack.append(_key(dep, str(ver)))

    def roots(sections: tuple[str, ...]) -> list[str]:
        out = []
        for section in sections:
            for dep, spec in (imp.get(section) or {}).items():
                ver = str(spec.get("version", "")) if isinstance(spec, dict) else str(spec)
                if ver.startswith("link:") or not ver:
                    continue  # a workspace sibling: it has its own SBOM
                out.append(_key(dep, ver))
        return out

    walk(roots(("dependencies", "optionalDependencies")), "required")
    walk(roots(("devDependencies",)), "excluded")

    components = {}
    for key, scope in scope_of.items():
        name, ver = _split_key(key)
        ref = _purl(name, ver)
        if ref in components:
            if scope == "required":
                components[ref]["scope"] = "required"
            continue
        meta = packages.get(_key(name, ver)) or {}
        comp = {"type": "library", "bom-ref": ref, "name": name, "version": ver,
                "purl": ref, "scope": scope}
        hashes = _hashes((meta.get("resolution") or {}).get("integrity"))
        if hashes:
            comp["hashes"] = hashes
        components[ref] = comp

    pkg_json = ROOT / importer / "package.json"
    pkg_name = json.loads(pkg_json.read_text(encoding="utf-8")).get("name", importer) if pkg_json.is_file() else importer
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "tools": {"components": [{"type": "application", "name": "boss-pnpm-sbom"}]},
            "component": {"type": "application", "name": f"boss-{importer.replace('/', '-')}",
                          "version": version, "description": f"{pkg_name} ({importer}), from pnpm-lock.yaml"},
        },
        "components": sorted(components.values(), key=lambda c: c["bom-ref"]),
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("importer")
    ap.add_argument("out")
    ap.add_argument("--version", required=True)
    a = ap.parse_args(argv)
    doc = build(a.importer, a.version)
    Path(a.out).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
