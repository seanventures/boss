#!/usr/bin/env python3
"""Release supply-chain integrity engine for BOSS (BOSSAPP-1533).

Provides:
  1. Dual-format SBOM generation (CycloneDX 1.5 JSON + SPDX 2.3 JSON) covering
     Python (`pyproject.toml`, `requirements*.txt`), Node/pnpm (`package.json`,
     `pnpm-lock.yaml`), container base images, and checksummed toolchains.
  2. Deterministic SHA256SUMS manifest generation and fail-closed verification.
  3. Release bundle & tag signing and verification supporting Ed25519 (local
     cryptographic verification without external network dependencies), Cosign
     (keyless OIDC or keyed), and SSH (`ssh-keygen -Y` / `git tag -s`).
  4. CI GitHub Actions SHA-pinning audit, container image digest-pinning audit,
     and combined dependency vulnerability + deterministic SAST high-severity gate
     (wrapping `scripts/deps_audit_strict.py`).
"""

from __future__ import annotations

import argparse
import ast
import base64
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

try:
    from scripts import deps_audit_strict
except ImportError:  # pragma: no cover - direct invocation from scripts/
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import deps_audit_strict  # type: ignore[no-redef]


REPO_ROOT_DEFAULT = Path(__file__).resolve().parent.parent
TOOL_NAME = "boss-release-supply-chain"
TOOL_VERSION = "1.0.0"

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA1_40_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_PIN_RE = re.compile(r"@sha256:[0-9a-fA-F]{64}$")
_SHA256SUMS_LINE_RE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_SPDX_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9.-]+")

_PY_REQ_DEFAULT_FILES = (
    "engine/requirements.txt",
    "apps/api/requirements.txt",
    "apps/worker/requirements.txt",
    "apps/api/requirements-observability.txt",
    "apps/egress/requirements.txt",
    "apps/runner/requirements.txt",
    "scripts/metatron-requirements.txt",
)

_PYPROJECT_DEFAULT_FILES = (
    "pyproject.toml",
    "engine/pyproject.toml",
)

_PACKAGE_JSON_DEFAULT_FILES = (
    "package.json",
    "apps/web/package.json",
    "packages/api-client/package.json",
    "packages/create-boss/package.json",
)

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".next",
        "dist",
        "build",
        "sbom-out",
    }
)

_FLOATING_TAGS = frozenset(
    {
        "latest",
        "main",
        "master",
        "edge",
        "nightly",
        "dev",
        "devel",
        "canary",
        "stable",
    }
)

_SAFE_YAML_LOADERS = frozenset(
    {
        "SafeLoader",
        "CSafeLoader",
        "BaseLoader",
        "CBaseLoader",
    }
)

_SUBPROCESS_FUNCS = frozenset(
    {
        "run",
        "Popen",
        "call",
        "check_call",
        "check_output",
    }
)

_PRIVATE_KEY_HEADER_RE = re.compile(
    r"-{5}BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-{5}"
)
_JS_EXEC_INTERP_RE = re.compile(
    r"\b(?:exec|execSync)\s*\(\s*(?:`[^`]*\$\{[^}]+\}[^`]*`|[^)\n]*\+\s*[A-Za-z_$])"
)
_JS_EVAL_RE = re.compile(
    r"\b(?:eval\s*\(\s*(?!['\"])[^)\n]+|new\s+Function\s*\([^)\n]*(?:req|request|input|body|query|param|user)[^)\n]*)"
)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _detect_repo_version(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "describe", "--tags", "--always"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "0.0.0-dev"


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _normalize_pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _npm_purl(name: str, version: str) -> str:
    if name.startswith("@") and "/" in name:
        scope, pkg = name.split("/", 1)
        encoded_scope = urllib.parse.quote(scope, safe="")
        return f"pkg:npm/{encoded_scope}/{pkg}@{version}"
    return f"pkg:npm/{name}@{version}"


def _pypi_purl(name: str, version: str) -> str:
    norm = _normalize_pypi_name(name)
    return f"pkg:pypi/{norm}@{version}" if version and version != "unspecified" else f"pkg:pypi/{norm}"


def _spdx_safe_id(prefix: str, value: str, seen: set[str]) -> str:
    cleaned = _SPDX_ID_SAFE_RE.sub("-", value).strip("-") or "item"
    base = f"SPDXRef-{prefix}-{cleaned}"
    candidate = base
    counter = 2
    while candidate in seen:
        candidate = f"{base}-{counter}"
        counter += 1
    seen.add(candidate)
    return candidate


def _sri_to_alg_hex(integrity: str) -> tuple[str, str] | None:
    """Convert an npm SRI string like 'sha512-<base64>' to ('SHA-512', '<hex>')."""
    if "-" not in integrity:
        return None
    alg_raw, b64_val = integrity.split("-", 1)
    alg_map = {
        "sha256": "SHA-256",
        "sha384": "SHA-384",
        "sha512": "SHA-512",
        "sha1": "SHA-1",
    }
    alg = alg_map.get(alg_raw.lower())
    if not alg:
        return None
    try:
        raw = base64.b64decode(b64_val, validate=True)
    except Exception:
        return None
    return alg, raw.hex()


# ---------------------------------------------------------------------------
# 1. Dual-Format SBOM Generator (CycloneDX 1.5 + SPDX 2.3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SBOMComponent:
    name: str
    version: str
    ecosystem: str  # "pypi", "npm", "container", "toolchain"
    component_type: str  # "library", "container", "application"
    purl: str
    bom_ref: str
    declared_in: str
    source_sha256: str
    artifact_hashes: tuple[tuple[str, str], ...] = ()
    properties: tuple[tuple[str, str], ...] = ()


def _parse_pep508_spec(spec: str) -> tuple[str, str] | None:
    """Parse a PEP 508 requirement string into (normalized_name, version_or_spec)."""
    cleaned = spec.split("#", 1)[0].strip()
    if not cleaned or cleaned.startswith(("-", "git+", "http://", "https://")):
        return None
    # Strip environment markers
    cleaned = cleaned.split(";", 1)[0].strip()
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(.*)$", cleaned)
    if not match:
        return None
    raw_name = match.group(1)
    rest = match.group(2).strip()
    if not rest:
        return _normalize_pypi_name(raw_name), "unspecified"
    exact = re.match(r"^===\s*([^\s,]+)|^==\s*([^\s,]+)", rest)
    if exact:
        ver = exact.group(1) or exact.group(2)
        return _normalize_pypi_name(raw_name), ver
    # Keep normalized specifier if range (e.g. >=1.43,<2)
    return _normalize_pypi_name(raw_name), rest.replace(" ", "")


def _parse_requirements_txt(path: Path, root: Path) -> list[SBOMComponent]:
    rel = _rel_posix(path, root)
    file_hash = sha256_file(path)
    items: list[SBOMComponent] = []
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parsed = _parse_pep508_spec(raw_line)
        if parsed is None:
            continue
        name, version = parsed
        purl = _pypi_purl(name, version)
        items.append(
            SBOMComponent(
                name=name,
                version=version,
                ecosystem="pypi",
                component_type="library",
                purl=purl,
                bom_ref=purl,
                declared_in=rel,
                source_sha256=file_hash,
                artifact_hashes=(("SHA-256", file_hash),),
            )
        )
    return items


def _parse_pyproject_toml(path: Path, root: Path) -> list[SBOMComponent]:
    rel = _rel_posix(path, root)
    file_hash = sha256_file(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []

    project = data.get("project")
    if not isinstance(project, dict):
        return []

    specs: list[tuple[str, str]] = []
    for dep in project.get("dependencies") or []:
        if isinstance(dep, str):
            specs.append((dep, "runtime"))
    opt = project.get("optional-dependencies")
    if isinstance(opt, dict):
        for group, deps in sorted(opt.items()):
            if isinstance(deps, list):
                for dep in deps:
                    if isinstance(dep, str):
                        specs.append((dep, f"optional:{group}"))

    items: list[SBOMComponent] = []
    for spec, scope in specs:
        parsed = _parse_pep508_spec(spec)
        if parsed is None:
            continue
        name, version = parsed
        purl = _pypi_purl(name, version)
        items.append(
            SBOMComponent(
                name=name,
                version=version,
                ecosystem="pypi",
                component_type="library",
                purl=purl,
                bom_ref=purl,
                declared_in=rel,
                source_sha256=file_hash,
                artifact_hashes=(("SHA-256", file_hash),),
                properties=(("boss:dependency-scope", scope),),
            )
        )
    return items


def _parse_package_json(path: Path, root: Path) -> list[SBOMComponent]:
    rel = _rel_posix(path, root)
    file_hash = sha256_file(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []

    items: list[SBOMComponent] = []
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        deps = data.get(section)
        if not isinstance(deps, dict):
            continue
        for name, raw_ver in sorted(deps.items()):
            if not isinstance(raw_ver, str):
                continue
            if raw_ver.startswith(("workspace:", "link:", "file:")):
                continue
            clean_ver = raw_ver.lstrip("^~>=< ")
            purl = _npm_purl(name, clean_ver)
            items.append(
                SBOMComponent(
                    name=name,
                    version=clean_ver,
                    ecosystem="npm",
                    component_type="library",
                    purl=purl,
                    bom_ref=purl,
                    declared_in=rel,
                    source_sha256=file_hash,
                    artifact_hashes=(("SHA-256", file_hash),),
                    properties=(("boss:dependency-scope", section),),
                )
            )
    return items


def _split_pnpm_pkg_key(key: str) -> tuple[str, str] | None:
    """Split a pnpm v9 lockfile package key like '@esbuild/linux-arm64@0.21.5' or 'next@16.4.6(...)'."""
    stripped = key.strip().lstrip("/")
    if not stripped:
        return None
    # Strip peer-dependency suffix in parentheses
    paren_idx = stripped.find("(")
    if paren_idx != -1:
        stripped = stripped[:paren_idx]
    at_idx = stripped.rfind("@")
    if at_idx <= 0:
        return None
    name = stripped[:at_idx]
    version = stripped[at_idx + 1 :]
    if not name or not version:
        return None
    return name, version


def _parse_pnpm_lock(path: Path, root: Path) -> list[SBOMComponent]:
    rel = _rel_posix(path, root)
    file_hash = sha256_file(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(data, dict):
        return []

    items: list[SBOMComponent] = []
    packages = data.get("packages")
    if isinstance(packages, dict):
        for pkg_key, meta in sorted(packages.items()):
            parsed = _split_pnpm_pkg_key(str(pkg_key))
            if parsed is None:
                continue
            name, version = parsed
            hashes: list[tuple[str, str]] = [("SHA-256", file_hash)]
            if isinstance(meta, dict):
                resolution = meta.get("resolution")
                if isinstance(resolution, dict) and isinstance(resolution.get("integrity"), str):
                    converted = _sri_to_alg_hex(resolution["integrity"])
                    if converted is not None:
                        hashes.insert(0, converted)
            purl = _npm_purl(name, version)
            items.append(
                SBOMComponent(
                    name=name,
                    version=version,
                    ecosystem="npm",
                    component_type="library",
                    purl=purl,
                    bom_ref=purl,
                    declared_in=rel,
                    source_sha256=file_hash,
                    artifact_hashes=tuple(hashes),
                    properties=(("boss:lockfile-resolved", "true"),),
                )
            )

    # Also capture resolved importer versions if packages map was empty
    if not items and isinstance(data.get("importers"), dict):
        for importer_name, importer_data in sorted(data["importers"].items()):
            if not isinstance(importer_data, dict):
                continue
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                deps = importer_data.get(section)
                if not isinstance(deps, dict):
                    continue
                for name, entry in sorted(deps.items()):
                    if not isinstance(entry, dict):
                        continue
                    ver = str(entry.get("version") or "").split("(", 1)[0].strip()
                    if not ver or ver.startswith(("link:", "file:", "workspace:")):
                        continue
                    purl = _npm_purl(name, ver)
                    items.append(
                        SBOMComponent(
                            name=name,
                            version=ver,
                            ecosystem="npm",
                            component_type="library",
                            purl=purl,
                            bom_ref=purl,
                            declared_in=f"{rel}#{importer_name}",
                            source_sha256=file_hash,
                            artifact_hashes=(("SHA-256", file_hash),),
                        )
                    )
    return items


def _parse_dockerfile_components(path: Path, root: Path) -> list[SBOMComponent]:
    rel = _rel_posix(path, root)
    file_hash = sha256_file(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    items: list[SBOMComponent] = []

    for img in sorted(
        set(re.findall(r"(?:FROM|--from=)\s*([a-z0-9./_-]+:[^\s@]+@sha256:[0-9a-f]{64})", text))
    ):
        name_tag, digest = img.split("@", 1)
        repo, tag = name_tag.rsplit(":", 1)
        digest_hex = digest.split(":", 1)[1]
        purl = f"pkg:oci/{repo.split('/')[-1]}@sha256:{digest_hex}?tag={urllib.parse.quote(tag, safe='')}"
        items.append(
            SBOMComponent(
                name=repo,
                version=tag,
                ecosystem="container",
                component_type="container",
                purl=purl,
                bom_ref=img,
                declared_in=rel,
                source_sha256=file_hash,
                artifact_hashes=(("SHA-256", digest_hex),),
                properties=(("boss:pinned-by", "digest"),),
            )
        )

    args = dict(re.findall(r"^ARG ([A-Z0-9_]+)=(\S+)", text, re.M))
    for tool in ("JDK", "MAVEN", "GRADLE", "SEMGREP", "OSV_SCANNER", "ZAP", "GO"):
        ver = args.get(f"{tool}_VERSION")
        if not ver:
            continue
        hashes: list[tuple[str, str]] = []
        for key, val in sorted(args.items()):
            if key.startswith(tool + "_SHA"):
                alg = "SHA-512" if key.endswith("SHA512") else "SHA-256"
                hashes.append((alg, val))
        if not hashes:
            hashes.append(("SHA-256", file_hash))
        tool_slug = tool.lower().replace("_", "-")
        items.append(
            SBOMComponent(
                name=tool_slug,
                version=ver,
                ecosystem="toolchain",
                component_type="application",
                purl=f"pkg:generic/{tool_slug}@{urllib.parse.quote(ver, safe='')}",
                bom_ref=f"toolchain:{tool_slug}@{ver}",
                declared_in=rel,
                source_sha256=file_hash,
                artifact_hashes=tuple(hashes),
            )
        )
    return items


def discover_sbom_components(root: Path) -> tuple[list[SBOMComponent], dict[str, str]]:
    """Collect deduplicated SBOM components and manifest file SHA-256 hashes."""
    root = Path(root).resolve()
    raw_components: list[SBOMComponent] = []
    manifest_hashes: dict[str, str] = {}

    def _record(path: Path) -> None:
        if path.is_file():
            manifest_hashes[_rel_posix(path, root)] = sha256_file(path)

    # 1. Python requirements*.txt (explicit canonical list + any top-level/service requirements*.txt)
    req_paths: list[Path] = []
    seen_req: set[Path] = set()
    for rel in _PY_REQ_DEFAULT_FILES:
        p = root / rel
        if p.is_file() and p.resolve() not in seen_req:
            req_paths.append(p)
            seen_req.add(p.resolve())
    for p in sorted(root.glob("requirements*.txt")):
        if p.is_file() and p.resolve() not in seen_req:
            req_paths.append(p)
            seen_req.add(p.resolve())
    for p in req_paths:
        _record(p)
        raw_components.extend(_parse_requirements_txt(p, root))

    # 2. Python pyproject.toml
    for rel in _PYPROJECT_DEFAULT_FILES:
        p = root / rel
        if p.is_file():
            _record(p)
            raw_components.extend(_parse_pyproject_toml(p, root))

    # 3. pnpm-lock.yaml (preferred for resolved npm versions + integrity hashes)
    pnpm_lock = root / "pnpm-lock.yaml"
    if pnpm_lock.is_file():
        _record(pnpm_lock)
        raw_components.extend(_parse_pnpm_lock(pnpm_lock, root))

    # 4. package.json files (ensures direct web deps are included even without pnpm-lock.yaml)
    for rel in _PACKAGE_JSON_DEFAULT_FILES:
        p = root / rel
        if p.is_file():
            _record(p)
            raw_components.extend(_parse_package_json(p, root))

    # 5. Dockerfile.community base images & checksummed toolchains (mirrors scripts/sbom.sh)
    dockerfile = root / "Dockerfile.community"
    if dockerfile.is_file():
        _record(dockerfile)
        raw_components.extend(_parse_dockerfile_components(dockerfile, root))

    # Deduplicate by (ecosystem, name, version) keeping richer metadata (e.g. exact pins / lockfile hashes)
    deduped: dict[tuple[str, str, str], SBOMComponent] = {}
    # Also prefer exact pinned versions over range specs when same (ecosystem, name) exists in requirements + pyproject
    exact_names: set[tuple[str, str]] = set()
    for comp in raw_components:
        if comp.ecosystem == "pypi" and not any(op in comp.version for op in (">", "<", "~", "!", ",")):
            exact_names.add((comp.ecosystem, comp.name))
        if comp.ecosystem == "npm" and ("boss:lockfile-resolved", "true") in comp.properties:
            exact_names.add((comp.ecosystem, comp.name))

    for comp in raw_components:
        if (
            comp.ecosystem == "pypi"
            and any(op in comp.version for op in (">", "<", "~", "!", ","))
            and (comp.ecosystem, comp.name) in exact_names
        ):
            continue
        if (
            comp.ecosystem == "npm"
            and ("boss:lockfile-resolved", "true") not in comp.properties
            and (comp.ecosystem, comp.name) in exact_names
        ):
            continue
        key = (comp.ecosystem, comp.name, comp.version)
        existing = deduped.get(key)
        if existing is None or len(comp.artifact_hashes) > len(existing.artifact_hashes):
            deduped[key] = comp

    ordered = sorted(
        deduped.values(),
        key=lambda c: (c.ecosystem, c.name, c.version, c.bom_ref),
    )
    return ordered, dict(sorted(manifest_hashes.items()))


def generate_cyclonedx_sbom(
    root: Path | str,
    output_path: Path | str | None = None,
    *,
    version: str | None = None,
    include_files: bool = True,
    use_syft: bool = False,
) -> dict[str, Any]:
    """Generate a CycloneDX 1.5 JSON SBOM for the repository."""
    root_path = Path(root).resolve()
    rel_version = version or _detect_repo_version(root_path)

    if use_syft and shutil.which("syft"):
        out_tmp = Path(output_path).resolve() if output_path else None
        if out_tmp is not None:
            out_tmp.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [
                    "syft",
                    f"dir:{root_path}",
                    "-q",
                    "--source-name",
                    "boss",
                    "--source-version",
                    rel_version,
                    "--exclude",
                    "./**/node_modules/**",
                    "--exclude",
                    "./engine/tests/**",
                    "--exclude",
                    "./apps/api/tests/**",
                    "--exclude",
                    "./examples/**",
                    "--exclude",
                    "./templates/**",
                    "--exclude",
                    "./sbom-out/**",
                    "-o",
                    f"cyclonedx-json={out_tmp}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and out_tmp.is_file():
                return json.loads(out_tmp.read_text(encoding="utf-8"))

    components, manifest_hashes = discover_sbom_components(root_path)

    cdx_components: list[dict[str, Any]] = []
    dep_refs: list[str] = []
    seen_refs: set[str] = set()

    for comp in components:
        ref = comp.bom_ref
        if ref in seen_refs:
            continue
        seen_refs.add(ref)
        dep_refs.append(ref)

        hashes_list = [
            {"alg": alg, "content": val}
            for alg, val in comp.artifact_hashes
        ]
        if not any(h["alg"] == "SHA-256" for h in hashes_list):
            hashes_list.append({"alg": "SHA-256", "content": comp.source_sha256})

        props = [
            {"name": "boss:ecosystem", "value": comp.ecosystem},
            {"name": "boss:declared-in", "value": comp.declared_in},
            {"name": "boss:manifest-sha256", "value": comp.source_sha256},
        ]
        for k, v in comp.properties:
            props.append({"name": k, "value": v})

        cdx_components.append(
            {
                "type": comp.component_type,
                "name": comp.name,
                "version": comp.version,
                "purl": comp.purl,
                "bom-ref": ref,
                "hashes": hashes_list,
                "properties": props,
            }
        )

    if include_files:
        for rel_file, digest in manifest_hashes.items():
            file_ref = f"file:{rel_file}"
            if file_ref in seen_refs:
                continue
            seen_refs.add(file_ref)
            cdx_components.append(
                {
                    "type": "file",
                    "name": rel_file,
                    "version": rel_version,
                    "bom-ref": file_ref,
                    "hashes": [{"alg": "SHA-256", "content": digest}],
                    "properties": [{"name": "boss:role", "value": "dependency-manifest"}],
                }
            )

    root_ref = f"boss@{rel_version}"
    fingerprint = sha256_bytes(
        json.dumps(
            {"version": rel_version, "refs": dep_refs, "manifests": manifest_hashes},
            sort_keys=True,
        ).encode("utf-8")
    )
    serial_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"https://github.com/seanventures/boss/cdx/{fingerprint}")

    bom: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial_uuid}",
        "version": 1,
        "metadata": {
            "timestamp": _utc_now_iso(),
            "tools": {
                "components": [
                    {
                        "type": "application",
                        "name": TOOL_NAME,
                        "version": TOOL_VERSION,
                    }
                ]
            },
            "component": {
                "type": "application",
                "name": "boss",
                "version": rel_version,
                "purl": f"pkg:github/seanventures/boss@{urllib.parse.quote(rel_version, safe='')}",
                "bom-ref": root_ref,
            },
            "properties": [
                {"name": "boss:sbom-generator", "value": TOOL_NAME},
                {"name": "boss:manifest-count", "value": str(len(manifest_hashes))},
                {"name": "boss:package-count", "value": str(len(components))},
            ],
        },
        "components": cdx_components,
        "dependencies": [
            {
                "ref": root_ref,
                "dependsOn": dep_refs,
            }
        ],
    }

    if output_path is not None:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(bom, indent=2) + "\n", encoding="utf-8")

    return bom


def generate_spdx_sbom(
    root: Path | str,
    output_path: Path | str | None = None,
    *,
    version: str | None = None,
    include_files: bool = True,
) -> dict[str, Any]:
    """Generate an SPDX 2.3 JSON SBOM for the repository."""
    root_path = Path(root).resolve()
    rel_version = version or _detect_repo_version(root_path)
    components, manifest_hashes = discover_sbom_components(root_path)

    seen_ids: set[str] = {"SPDXRef-DOCUMENT", "SPDXRef-Package-boss"}

    root_pkg: dict[str, Any] = {
        "SPDXID": "SPDXRef-Package-boss",
        "name": "boss",
        "versionInfo": rel_version,
        "downloadLocation": "https://github.com/seanventures/boss",
        "filesAnalyzed": False,
        "supplier": "Organization: seanventures",
        "licenseConcluded": "NOASSERTION",
        "licenseDeclared": "NOASSERTION",
        "copyrightText": "NOASSERTION",
        "externalRefs": [
            {
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": f"pkg:github/seanventures/boss@{urllib.parse.quote(rel_version, safe='')}",
            }
        ],
    }

    spdx_packages: list[dict[str, Any]] = [root_pkg]
    relationships: list[dict[str, str]] = [
        {
            "spdxElementId": "SPDXRef-DOCUMENT",
            "relationshipType": "DESCRIBES",
            "relatedSpdxElement": "SPDXRef-Package-boss",
        }
    ]

    for comp in components:
        spdx_id = _spdx_safe_id(f"{comp.ecosystem}", f"{comp.name}-{comp.version}", seen_ids)
        checksums: list[dict[str, str]] = []
        for alg, val in comp.artifact_hashes:
            spdx_alg = alg.replace("-", "")
            checksums.append({"algorithm": spdx_alg, "checksumValue": val})
        if not any(c["algorithm"] == "SHA256" for c in checksums):
            checksums.append({"algorithm": "SHA256", "checksumValue": comp.source_sha256})

        spdx_packages.append(
            {
                "SPDXID": spdx_id,
                "name": comp.name,
                "versionInfo": comp.version,
                "downloadLocation": "NOASSERTION",
                "filesAnalyzed": False,
                "supplier": "NOASSERTION",
                "licenseConcluded": "NOASSERTION",
                "licenseDeclared": "NOASSERTION",
                "copyrightText": "NOASSERTION",
                "checksums": checksums,
                "externalRefs": [
                    {
                        "referenceCategory": "PACKAGE-MANAGER",
                        "referenceType": "purl",
                        "referenceLocator": comp.purl,
                    }
                ],
                "comment": f"Declared in {comp.declared_in} ({comp.ecosystem})",
            }
        )
        relationships.append(
            {
                "spdxElementId": "SPDXRef-Package-boss",
                "relationshipType": "DEPENDS_ON",
                "relatedSpdxElement": spdx_id,
            }
        )

    spdx_files: list[dict[str, Any]] = []
    if include_files:
        for rel_file, digest in manifest_hashes.items():
            file_id = _spdx_safe_id("File", rel_file, seen_ids)
            spdx_files.append(
                {
                    "SPDXID": file_id,
                    "fileName": f"./{rel_file}",
                    "checksums": [{"algorithm": "SHA256", "checksumValue": digest}],
                    "licenseConcluded": "NOASSERTION",
                    "copyrightText": "NOASSERTION",
                }
            )
            relationships.append(
                {
                    "spdxElementId": "SPDXRef-Package-boss",
                    "relationshipType": "CONTAINS",
                    "relatedSpdxElement": file_id,
                }
            )

    fingerprint = sha256_bytes(
        json.dumps(
            {
                "version": rel_version,
                "packages": [(c.ecosystem, c.name, c.version) for c in components],
                "manifests": manifest_hashes,
            },
            sort_keys=True,
        ).encode("utf-8")
    )

    doc: dict[str, Any] = {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"boss-{rel_version}",
        "documentNamespace": f"https://github.com/seanventures/boss/spdx/{urllib.parse.quote(rel_version, safe='')}/{fingerprint[:16]}",
        "creationInfo": {
            "created": _utc_now_iso(),
            "creators": [f"Tool: {TOOL_NAME}-{TOOL_VERSION}"],
            "licenseListVersion": "3.22",
        },
        "documentDescribes": ["SPDXRef-Package-boss"],
        "packages": spdx_packages,
        "files": spdx_files,
        "relationships": relationships,
    }

    if output_path is not None:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    return doc


# ---------------------------------------------------------------------------
# 2. SHA256SUMS Manifest Generator & Fail-Closed Verifier
# ---------------------------------------------------------------------------


@dataclass
class ChecksumVerificationResult:
    ok: bool
    verified: list[str] = field(default_factory=list)
    mismatches: list[dict[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def generate_sha256sums(
    files: Sequence[Path | str],
    output_path: Path | str | None = None,
    *,
    base_dir: Path | str | None = None,
) -> str:
    """Produce a deterministic, path-sorted GNU `sha256sum` manifest."""
    out_resolved = Path(output_path).resolve() if output_path is not None else None
    base = Path(base_dir).resolve() if base_dir is not None else (
        out_resolved.parent if out_resolved is not None else None
    )

    entries: dict[str, str] = {}
    for item in files:
        p = Path(item)
        if not p.is_absolute() and base is not None:
            p = base / p
        resolved = p.resolve()
        if out_resolved is not None and resolved == out_resolved:
            continue
        if not resolved.is_file():
            raise FileNotFoundError(f"Cannot checksum missing or non-regular file: {p}")
        if base is not None:
            try:
                rel = resolved.relative_to(base).as_posix()
            except ValueError as exc:
                raise ValueError(
                    f"Artifact {resolved} is outside base_dir {base}"
                ) from exc
        else:
            rel = p.name
        entries[rel] = sha256_file(resolved)

    if not entries:
        raise ValueError("generate_sha256sums requires at least one existing artifact file")

    lines = [f"{entries[rel]}  {rel}" for rel in sorted(entries)]
    manifest_text = "\n".join(lines) + "\n"

    if out_resolved is not None:
        out_resolved.parent.mkdir(parents=True, exist_ok=True)
        out_resolved.write_text(manifest_text, encoding="utf-8")

    return manifest_text


def verify_sha256sums(
    manifest_path: Path | str,
    *,
    base_dir: Path | str | None = None,
    expected_files: Sequence[Path | str] | None = None,
    strict_extra_files: bool = False,
) -> ChecksumVerificationResult:
    """Verify a SHA256SUMS manifest fail-closed on any tamper, missing, or extra file."""
    manifest = Path(manifest_path).resolve()
    base = Path(base_dir).resolve() if base_dir is not None else manifest.parent

    result = ChecksumVerificationResult(ok=False)

    if not manifest.is_file():
        result.errors.append(f"SHA256SUMS manifest not found: {manifest}")
        return result

    raw_text = manifest.read_text(encoding="utf-8", errors="replace")
    raw_lines = [line for line in raw_text.splitlines() if line.strip()]
    if not raw_lines:
        result.errors.append("SHA256SUMS manifest is empty")
        return result

    manifest_entries: dict[str, str] = {}
    for idx, line in enumerate(raw_lines, start=1):
        match = _SHA256SUMS_LINE_RE.match(line)
        if not match:
            result.errors.append(f"Malformed SHA256SUMS line {idx}: {line!r}")
            continue
        digest_hex = match.group(1).lower()
        rel_name = match.group(2).strip()
        if rel_name.startswith("./"):
            rel_name = rel_name[2:]
        rel_path = Path(rel_name)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            result.errors.append(f"Unsafe path in SHA256SUMS line {idx}: {rel_name!r}")
            continue
        if rel_name in manifest_entries:
            result.errors.append(f"Duplicate entry in SHA256SUMS line {idx}: {rel_name!r}")
            continue
        manifest_entries[rel_name] = digest_hex

    for rel_name, expected_digest in sorted(manifest_entries.items()):
        target = (base / rel_name).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            result.errors.append(f"Resolved path escapes base_dir: {rel_name!r}")
            continue
        if not target.is_file():
            result.missing.append(rel_name)
            continue
        actual_digest = sha256_file(target)
        if actual_digest != expected_digest:
            result.mismatches.append(
                {
                    "file": rel_name,
                    "expected": expected_digest,
                    "actual": actual_digest,
                }
            )
        else:
            result.verified.append(rel_name)

    if expected_files is not None:
        expected_rels: set[str] = set()
        for ef in expected_files:
            p = Path(ef)
            if p.is_absolute():
                try:
                    expected_rels.add(p.resolve().relative_to(base).as_posix())
                except ValueError:
                    expected_rels.add(p.name)
            else:
                expected_rels.add(p.as_posix().lstrip("./"))
        for rel_name in sorted(expected_rels - set(manifest_entries)):
            result.extra.append(rel_name)
        if strict_extra_files:
            for rel_name in sorted(set(manifest_entries) - expected_rels):
                result.extra.append(rel_name)
    elif strict_extra_files:
        ignored_suffixes = (".sig", ".bundle", ".pem", ".pub", ".asc")
        ignored_names = {manifest.name, "release-signature-bundle.json", "allowed_signers"}
        for candidate in sorted(base.rglob("*")):
            if not candidate.is_file():
                continue
            if candidate.resolve() == manifest:
                continue
            if candidate.name in ignored_names or candidate.suffix in ignored_suffixes:
                continue
            rel = candidate.resolve().relative_to(base).as_posix()
            if rel not in manifest_entries:
                result.extra.append(rel)

    result.ok = (
        bool(result.verified)
        and not result.mismatches
        and not result.missing
        and not result.extra
        and not result.errors
    )
    return result


# ---------------------------------------------------------------------------
# 3. Release Tag & Artifact Signing / Verification (Ed25519, Cosign, SSH)
# ---------------------------------------------------------------------------


def generate_ed25519_keypair(
    private_key_path: Path | str,
    public_key_path: Path | str,
    *,
    seed: bytes | None = None,
) -> tuple[Path, Path]:
    """Generate an Ed25519 signing keypair in PEM format (deterministic if 32-byte seed given)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if seed is not None:
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be exactly 32 bytes")
        private_key = Ed25519PrivateKey.from_private_bytes(seed)
    else:
        private_key = Ed25519PrivateKey.generate()

    public_key = private_key.public_key()

    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    priv_path = Path(private_key_path)
    pub_path = Path(public_key_path)
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.parent.mkdir(parents=True, exist_ok=True)

    priv_path.write_bytes(priv_pem)
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    pub_path.write_bytes(pub_pem)
    return priv_path, pub_path


def _load_ed25519_private_key(path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError(f"Expected Ed25519 private key in {path}")
    return key


def _load_ed25519_public_key(path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise TypeError(f"Expected Ed25519 public key in {path}")
    return key


def verify_git_tag_signature(repo_root: Path | str, tag: str) -> dict[str, Any]:
    """Verify a signed Git tag using `git tag -v`."""
    proc = subprocess.run(
        ["git", "-C", str(Path(repo_root).resolve()), "tag", "-v", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "tag": tag,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


@dataclass
class BundleSignatureResult:
    ok: bool
    method: str
    manifest_path: str
    signature_path: str
    bundle_metadata_path: str
    public_key_fingerprint: str = ""
    artifacts: dict[str, str] = field(default_factory=dict)
    git_tag: str | None = None
    cosign_bundle_path: str | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class BundleVerificationResult:
    ok: bool
    method: str
    signature_valid: bool
    checksum_result: dict[str, Any]
    tag_verified: bool | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def sign_release_bundle(
    artifacts: Sequence[Path | str],
    output_dir: Path | str,
    *,
    method: str = "ed25519",
    private_key_path: Path | str | None = None,
    public_key_path: Path | str | None = None,
    seed: bytes | None = None,
    cosign_key: Path | str | None = None,
    cosign_keyless: bool = False,
    ssh_namespace: str = "boss-release",
    git_tag: str | None = None,
    repo_root: Path | str | None = None,
) -> BundleSignatureResult:
    """Generate SHA256SUMS for release artifacts and sign it with Ed25519, Cosign, or SSH."""
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "SHA256SUMS"
    signature_path = out_dir / "SHA256SUMS.sig"
    bundle_meta_path = out_dir / "release-signature-bundle.json"

    # Ensure all artifacts are located under out_dir (copy if external)
    staged_paths: list[Path] = []
    for item in artifacts:
        src = Path(item).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Release artifact not found: {item}")
        try:
            src.relative_to(out_dir)
            staged_paths.append(src)
        except ValueError:
            dst = out_dir / src.name
            shutil.copy2(src, dst)
            staged_paths.append(dst)

    manifest_text = generate_sha256sums(staged_paths, manifest_path, base_dir=out_dir)
    manifest_bytes = manifest_text.encode("utf-8")
    manifest_digest = sha256_bytes(manifest_bytes)

    artifact_digests = {
        p.resolve().relative_to(out_dir).as_posix(): sha256_file(p)
        for p in sorted(staged_paths, key=lambda x: x.resolve().relative_to(out_dir).as_posix())
    }

    method_norm = method.strip().lower()
    pub_fingerprint = ""
    cosign_bundle_str: str | None = None
    sig_b64 = ""

    if method_norm == "ed25519":
        from cryptography.hazmat.primitives import serialization

        if private_key_path is None:
            priv_p = out_dir / "release-ed25519.key.pem"
            pub_p = Path(public_key_path) if public_key_path else (out_dir / "release-ed25519.pub.pem")
            generate_ed25519_keypair(priv_p, pub_p, seed=seed)
        else:
            priv_p = Path(private_key_path)
            if not priv_p.is_file() and seed is not None:
                pub_p = Path(public_key_path) if public_key_path else priv_p.with_suffix(".pub.pem")
                generate_ed25519_keypair(priv_p, pub_p, seed=seed)
            else:
                pub_p = Path(public_key_path) if public_key_path else None

        priv_key = _load_ed25519_private_key(priv_p)
        pub_key = priv_key.public_key()
        if pub_p is not None and not pub_p.exists():
            pub_p.parent.mkdir(parents=True, exist_ok=True)
            pub_p.write_bytes(
                pub_key.public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            )
        raw_pub = pub_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        pub_fingerprint = sha256_bytes(raw_pub)
        sig_bytes = priv_key.sign(manifest_bytes)
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        signature_path.write_text(sig_b64 + "\n", encoding="utf-8")

    elif method_norm == "cosign":
        if not shutil.which("cosign"):
            raise RuntimeError(
                "cosign binary not found on PATH; install cosign or use --method ed25519"
            )
        cosign_bundle = out_dir / "SHA256SUMS.bundle"
        cmd = [
            "cosign",
            "sign-blob",
            "--yes",
            "--output-signature",
            str(signature_path),
        ]
        if cosign_keyless or cosign_key is None:
            cmd.extend(["--output-bundle", str(cosign_bundle)])
            cosign_bundle_str = str(cosign_bundle)
        else:
            cmd.extend(["--key", str(cosign_key)])
        cmd.append(str(manifest_path))
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"cosign sign-blob failed: {proc.stderr.strip()}")
        sig_b64 = signature_path.read_text(encoding="utf-8").strip()

    elif method_norm == "ssh":
        if not shutil.which("ssh-keygen"):
            raise RuntimeError("ssh-keygen not found on PATH")
        if private_key_path is None:
            raise ValueError("method='ssh' requires private_key_path")
        proc = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "sign",
                "-f",
                str(private_key_path),
                "-n",
                ssh_namespace,
                str(manifest_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"ssh-keygen -Y sign failed: {proc.stderr.strip()}")
        sig_b64 = base64.b64encode(signature_path.read_bytes()).decode("ascii")

    else:
        raise ValueError(f"Unsupported signing method: {method!r} (expected ed25519, cosign, or ssh)")

    # Optionally create signed git tag when git_tag + repo_root are provided and tag doesn't exist
    if git_tag and repo_root is not None:
        check_tag = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", f"refs/tags/{git_tag}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if check_tag.returncode != 0 and method_norm == "ssh":
            tag_proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "tag",
                    "-s",
                    git_tag,
                    "-m",
                    f"BOSS release {git_tag}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if tag_proc.returncode != 0:
                raise RuntimeError(f"git tag -s failed: {tag_proc.stderr.strip()}")

    bundle_doc: dict[str, Any] = {
        "schema_version": "1.0",
        "method": method_norm,
        "manifest": manifest_path.name,
        "manifest_sha256": manifest_digest,
        "signature_file": signature_path.name,
        "signature_b64": sig_b64,
        "public_key_fingerprint": pub_fingerprint,
        "cosign_bundle": Path(cosign_bundle_str).name if cosign_bundle_str else None,
        "git_tag": git_tag,
        "artifacts": artifact_digests,
        "signed_at": _utc_now_iso(),
    }
    bundle_meta_path.write_text(json.dumps(bundle_doc, indent=2) + "\n", encoding="utf-8")

    return BundleSignatureResult(
        ok=True,
        method=method_norm,
        manifest_path=str(manifest_path),
        signature_path=str(signature_path),
        bundle_metadata_path=str(bundle_meta_path),
        public_key_fingerprint=pub_fingerprint,
        artifacts=artifact_digests,
        git_tag=git_tag,
        cosign_bundle_path=cosign_bundle_str,
    )


def verify_release_bundle(
    bundle_dir: Path | str,
    *,
    method: str = "ed25519",
    manifest_path: Path | str | None = None,
    signature_path: Path | str | None = None,
    public_key_path: Path | str | None = None,
    allowed_signers_path: Path | str | None = None,
    ssh_principal: str = "release@boss.local",
    ssh_namespace: str = "boss-release",
    cosign_key: Path | str | None = None,
    cosign_bundle: Path | str | None = None,
    cosign_identity: str | None = None,
    cosign_oidc_issuer: str | None = None,
    git_tag: str | None = None,
    repo_root: Path | str | None = None,
    strict_extra_files: bool = False,
) -> BundleVerificationResult:
    """Cryptographically verify a release bundle's signature and SHA256SUMS manifest (fail-closed)."""
    base = Path(bundle_dir).resolve()
    manifest = Path(manifest_path).resolve() if manifest_path else (base / "SHA256SUMS")
    sig_file = Path(signature_path).resolve() if signature_path else (base / "SHA256SUMS.sig")

    errors: list[str] = []
    sig_valid = False
    method_norm = method.strip().lower()

    if not manifest.is_file():
        errors.append(f"Missing manifest: {manifest}")
    if not sig_file.is_file():
        errors.append(f"Missing signature file: {sig_file}")

    if not errors:
        if method_norm == "ed25519":
            from cryptography.exceptions import InvalidSignature

            if public_key_path is None:
                errors.append("Ed25519 verification requires explicit public_key_path trust anchor")
            else:
                pub_path = Path(public_key_path).resolve()
                if not pub_path.is_file():
                    errors.append(f"Public key not found: {pub_path}")
                else:
                    try:
                        pub_key = _load_ed25519_public_key(pub_path)
                        raw_sig = base64.b64decode(
                            sig_file.read_text(encoding="utf-8").strip(), validate=True
                        )
                        pub_key.verify(raw_sig, manifest.read_bytes())
                        sig_valid = True
                    except InvalidSignature:
                        errors.append("Ed25519 signature verification failed (manifest or signature tampered)")
                    except Exception as exc:
                        errors.append(f"Ed25519 verification error: {exc}")

        elif method_norm == "cosign":
            if not shutil.which("cosign"):
                errors.append("cosign binary not found on PATH")
            else:
                cmd = ["cosign", "verify-blob", "--signature", str(sig_file)]
                if cosign_key is not None:
                    cmd.extend(["--key", str(cosign_key)])
                else:
                    bundle_p = Path(cosign_bundle) if cosign_bundle else (base / "SHA256SUMS.bundle")
                    if bundle_p.is_file():
                        cmd.extend(["--bundle", str(bundle_p)])
                    if cosign_identity:
                        cmd.extend(["--certificate-identity-regexp", cosign_identity])
                    if cosign_oidc_issuer:
                        cmd.extend(["--certificate-oidc-issuer", cosign_oidc_issuer])
                cmd.append(str(manifest))
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                if proc.returncode == 0:
                    sig_valid = True
                else:
                    errors.append(f"cosign verify-blob failed: {proc.stderr.strip()}")

        elif method_norm == "ssh":
            if not shutil.which("ssh-keygen"):
                errors.append("ssh-keygen binary not found on PATH")
            elif allowed_signers_path is None:
                errors.append("SSH verification requires allowed_signers_path")
            else:
                proc = subprocess.run(
                    [
                        "ssh-keygen",
                        "-Y",
                        "verify",
                        "-f",
                        str(allowed_signers_path),
                        "-I",
                        ssh_principal,
                        "-n",
                        ssh_namespace,
                        "-s",
                        str(sig_file),
                    ],
                    input=manifest.read_bytes(),
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0:
                    sig_valid = True
                else:
                    errors.append(
                        f"ssh-keygen -Y verify failed: {proc.stderr.decode('utf-8', errors='replace').strip()}"
                    )
        else:
            errors.append(f"Unsupported verification method: {method!r}")

    checksum_res = verify_sha256sums(
        manifest,
        base_dir=base,
        strict_extra_files=strict_extra_files,
    )
    if not checksum_res.ok:
        errors.append("SHA256SUMS verification failed")

    tag_verified: bool | None = None
    if git_tag and repo_root is not None:
        tag_res = verify_git_tag_signature(repo_root, git_tag)
        tag_verified = bool(tag_res["ok"])
        if not tag_verified:
            errors.append(f"Git tag signature verification failed for {git_tag}: {tag_res['stderr']}")

    overall_ok = (
        sig_valid
        and checksum_res.ok
        and (tag_verified is not False)
        and not errors
    )
    return BundleVerificationResult(
        ok=overall_ok,
        method=method_norm,
        signature_valid=sig_valid,
        checksum_result=checksum_res.to_dict(),
        tag_verified=tag_verified,
        errors=errors,
    )


# ---------------------------------------------------------------------------
# 4. CI Action Pinning Audit
# ---------------------------------------------------------------------------


def _resolve_workflow_files(paths: Sequence[Path | str] | Path | str) -> list[Path]:
    if isinstance(paths, (str, Path)):
        raw_list = [Path(paths)]
    else:
        raw_list = [Path(p) for p in paths]

    discovered: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp.is_file() and rp not in seen:
            seen.add(rp)
            discovered.append(rp)

    for entry in raw_list:
        if entry.is_file():
            _add(entry)
        elif entry.is_dir():
            # If this looks like a repo root, scan canonical workflow locations
            gh_dir = entry / ".github" / "workflows"
            maint_ci_dir = entry / "docs" / "maintainers" / "ci"
            if gh_dir.is_dir() or maint_ci_dir.is_dir():
                for d in (gh_dir, maint_ci_dir):
                    if d.is_dir():
                        for wf in sorted(d.glob("*.y*ml")):
                            _add(wf)
            else:
                for wf in sorted(entry.rglob("*.y*ml")):
                    _add(wf)
    return discovered


def audit_ci_action_pins(
    paths: Sequence[Path | str] | Path | str,
    *,
    fail_on_unpinned: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Audit GitHub Actions workflow YAML files and flag any `uses:` not pinned to a 40-char SHA."""
    workflow_files = _resolve_workflow_files(paths)
    base = Path(root).resolve() if root is not None else (
        Path(paths).resolve() if isinstance(paths, (str, Path)) and Path(paths).is_dir() else None
    )

    uses_line_re = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^'\"#\s]+)['\"]?")
    findings: list[dict[str, Any]] = []
    total_uses = 0
    pinned_count = 0
    files_scanned: list[str] = []

    for wf in workflow_files:
        display_path = _rel_posix(wf, base) if base is not None else wf.as_posix()
        files_scanned.append(display_path)
        text = wf.read_text(encoding="utf-8", errors="replace")

        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            match = uses_line_re.match(line)
            if not match:
                continue
            uses_val = match.group(1).strip()
            if not uses_val or uses_val.startswith("./"):
                continue

            total_uses += 1
            if uses_val.startswith("docker://"):
                if _DIGEST_PIN_RE.search(uses_val):
                    pinned_count += 1
                else:
                    findings.append(
                        {
                            "file": display_path,
                            "line": line_no,
                            "uses": uses_val,
                            "ref": "",
                            "severity": "high",
                            "reason": "Docker action reference is not pinned to a sha256 digest",
                        }
                    )
                continue

            if "@" not in uses_val:
                findings.append(
                    {
                        "file": display_path,
                        "line": line_no,
                        "uses": uses_val,
                        "ref": "",
                        "severity": "high",
                        "reason": "Action reference is missing an @<40-char-sha> pin",
                    }
                )
                continue

            _, ref = uses_val.rsplit("@", 1)
            if _SHA1_40_RE.match(ref):
                pinned_count += 1
            else:
                findings.append(
                    {
                        "file": display_path,
                        "line": line_no,
                        "uses": uses_val,
                        "ref": ref,
                        "severity": "high",
                        "reason": (
                            f"Action ref {ref!r} is not a full 40-character commit SHA "
                            "(floating tags/branches can be mutated upstream)"
                        ),
                    }
                )

    passed = len(findings) == 0
    exit_code = 1 if (not passed and fail_on_unpinned) else 0
    return {
        "ok": passed or not fail_on_unpinned,
        "passed": passed,
        "exit_code": exit_code,
        "files_scanned": files_scanned,
        "total_uses": total_uses,
        "pinned_count": pinned_count,
        "unpinned_count": len(findings),
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 5. Container Image Digest-Pinning Audit
# ---------------------------------------------------------------------------


def _is_dockerfile(path: Path) -> bool:
    name = path.name
    return name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile")


def _is_manifest_yaml(path: Path) -> bool:
    if path.suffix.lower() not in (".yml", ".yaml"):
        return False
    low = path.as_posix().lower()
    name = path.name.lower()
    return (
        "compose" in name
        or "helm" in low
        or "charts" in low
        or name in ("values.yaml", "values.yml")
        or "/k8s/" in low
        or "/deploy/" in low
    )


def _resolve_container_files(paths: Sequence[Path | str] | Path | str) -> list[Path]:
    if isinstance(paths, (str, Path)):
        raw_list = [Path(paths)]
    else:
        raw_list = [Path(p) for p in paths]

    discovered: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp.is_file() and rp not in seen:
            seen.add(rp)
            discovered.append(rp)

    for entry in raw_list:
        if entry.is_file():
            _add(entry)
        elif entry.is_dir():
            for root_dir, dirnames, filenames in os.walk(entry):
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _SKIP_DIR_NAMES
                    and d not in ("tests", "examples", "templates")
                ]
                for fname in sorted(filenames):
                    fpath = Path(root_dir) / fname
                    if _is_dockerfile(fpath) or _is_manifest_yaml(fpath):
                        _add(fpath)
    return discovered


def _unwrap_compose_default(image_ref: str) -> str:
    """Resolve simple `${VAR:-default}` shell-style compose defaults for auditing."""
    current = image_ref.strip().strip("'\"")
    pattern = re.compile(r"\$\{[A-Za-z0-9_]+:-([^}]+)\}")
    for _ in range(3):
        updated = pattern.sub(r"\1", current)
        if updated == current:
            break
        current = updated
    return current


def _classify_container_image(
    image_ref: str,
    *,
    allow_local_build_images: bool = True,
) -> tuple[bool, str | None, str | None]:
    """Return (is_pinned_ok, severity, reason)."""
    ref = _unwrap_compose_default(image_ref).strip()
    if not ref or ref.lower() == "scratch":
        return True, None, None
    if ref.startswith("$") and ":-" not in image_ref:
        # Pure template variable (e.g. ARG-selected stage like `FROM toolchains-${TC_JAVA}`)
        return True, None, None

    if _DIGEST_PIN_RE.search(ref):
        return True, None, None

    # Check tag portion (taking care with registry port numbers like localhost:5000/img:tag)
    last_slash = ref.rfind("/")
    colon_idx = ref.rfind(":")
    if colon_idx > last_slash:
        repo = ref[:colon_idx]
        tag = ref[colon_idx + 1 :]
    else:
        repo = ref
        tag = ""

    tag_low = tag.lower()
    is_floating = (
        not tag_low
        or tag_low in _FLOATING_TAGS
        or tag_low.startswith("latest-")
        or tag_low.endswith("-latest")
    )

    if allow_local_build_images and repo.startswith("boss-community-") and not is_floating:
        return True, None, None

    if is_floating:
        return (
            False,
            "critical",
            f"Floating/mutable tag in container image {ref!r} (must pin to @sha256:<64-hex>)",
        )

    return (
        False,
        "high",
        f"Container image {ref!r} is pinned by mutable tag only; missing @sha256:<64-hex> digest",
    )


def _scan_helm_image_blocks(
    data: Any,
    display_path: str,
    allow_local_build_images: bool,
) -> list[tuple[str, bool, str | None, str | None]]:
    """Inspect Helm values dicts like {'image': {'repository': ..., 'tag': ..., 'digest': ...}}."""
    results: list[tuple[str, bool, str | None, str | None]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "repository" in node and isinstance(node["repository"], str):
                repo = node["repository"].strip()
                tag = str(node.get("tag") or "").strip()
                digest = str(node.get("digest") or "").strip()
                if digest and re.match(r"^sha256:[0-9a-fA-F]{64}$", digest):
                    combined = f"{repo}:{tag}@{digest}" if tag else f"{repo}@{digest}"
                elif digest and _SHA256_RE.match(digest):
                    combined = f"{repo}:{tag}@sha256:{digest}" if tag else f"{repo}@sha256:{digest}"
                else:
                    combined = f"{repo}:{tag}" if tag else repo
                ok, sev, reason = _classify_container_image(
                    combined, allow_local_build_images=allow_local_build_images
                )
                results.append((combined, ok, sev, reason))
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    return results


def audit_container_image_pins(
    paths: Sequence[Path | str] | Path | str,
    *,
    fail_on_unpinned: bool = True,
    allow_local_build_images: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Scan Dockerfiles, Compose files, and Helm/K8s manifests for unpinned container images."""
    target_files = _resolve_container_files(paths)
    base = Path(root).resolve() if root is not None else (
        Path(paths).resolve() if isinstance(paths, (str, Path)) and Path(paths).is_dir() else None
    )

    from_re = re.compile(
        r"^\s*FROM\s+(?:--platform=\S+\s+)?([^\s]+)(?:\s+AS\s+([A-Za-z0-9._-]+))?",
        re.IGNORECASE,
    )
    yaml_image_re = re.compile(r"^\s*(?:-\s*)?image:\s*['\"]?([^'\"#\n]+?)['\"]?\s*(?:#.*)?$")

    findings: list[dict[str, Any]] = []
    files_scanned: list[str] = []
    total_images = 0
    pinned_count = 0
    floating_latest_count = 0

    for fpath in target_files:
        display_path = _rel_posix(fpath, base) if base is not None else fpath.as_posix()
        files_scanned.append(display_path)
        text = fpath.read_text(encoding="utf-8", errors="replace")

        if _is_dockerfile(fpath):
            stages: set[str] = set()
            for line_no, line in enumerate(text.splitlines(), start=1):
                match = from_re.match(line)
                if not match:
                    continue
                image_ref = match.group(1).strip()
                stage_name = match.group(2)
                if stage_name:
                    stages.add(stage_name)
                if image_ref in stages or image_ref.lower() == "scratch":
                    continue
                if "${" in image_ref and ":" not in image_ref and "/" not in image_ref:
                    # Dynamic multi-stage alias (e.g. `FROM toolchains-${TC_JAVA}`)
                    continue
                total_images += 1
                ok, severity, reason = _classify_container_image(
                    image_ref, allow_local_build_images=allow_local_build_images
                )
                if ok:
                    pinned_count += 1
                else:
                    if severity == "critical":
                        floating_latest_count += 1
                    findings.append(
                        {
                            "file": display_path,
                            "line": line_no,
                            "image": image_ref,
                            "severity": severity,
                            "category": "floating_tag" if severity == "critical" else "missing_digest",
                            "reason": reason,
                        }
                    )
        else:
            # YAML: Compose / Helm / K8s
            found_inline_image = False
            for line_no, line in enumerate(text.splitlines(), start=1):
                if line.lstrip().startswith("#"):
                    continue
                match = yaml_image_re.match(line)
                if not match:
                    continue
                image_ref = match.group(1).strip()
                if not image_ref or image_ref.startswith(("{{", "{")):
                    continue
                found_inline_image = True
                total_images += 1
                ok, severity, reason = _classify_container_image(
                    image_ref, allow_local_build_images=allow_local_build_images
                )
                if ok:
                    pinned_count += 1
                else:
                    if severity == "critical":
                        floating_latest_count += 1
                    findings.append(
                        {
                            "file": display_path,
                            "line": line_no,
                            "image": image_ref,
                            "severity": severity,
                            "category": "floating_tag" if severity == "critical" else "missing_digest",
                            "reason": reason,
                        }
                    )

            # Check Helm structured `image: {repository, tag, digest}` blocks
            if not found_inline_image:
                try:
                    parsed_yaml = yaml.safe_load(text)
                except yaml.YAMLError:
                    parsed_yaml = None
                if parsed_yaml is not None:
                    for img, ok, severity, reason in _scan_helm_image_blocks(
                        parsed_yaml, display_path, allow_local_build_images
                    ):
                        total_images += 1
                        if ok:
                            pinned_count += 1
                        else:
                            if severity == "critical":
                                floating_latest_count += 1
                            findings.append(
                                {
                                    "file": display_path,
                                    "line": 1,
                                    "image": img,
                                    "severity": severity,
                                    "category": "floating_tag" if severity == "critical" else "missing_digest",
                                    "reason": reason,
                                }
                            )

    passed = len(findings) == 0
    exit_code = 1 if (not passed and fail_on_unpinned) else 0
    return {
        "ok": passed or not fail_on_unpinned,
        "passed": passed,
        "exit_code": exit_code,
        "files_scanned": files_scanned,
        "total_images": total_images,
        "pinned_count": pinned_count,
        "unpinned_count": len(findings),
        "floating_latest_count": floating_latest_count,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 6. Dependency Audit + Deterministic High-Severity SAST Gate
# ---------------------------------------------------------------------------


def _is_dynamic_expr(node: ast.AST) -> bool:
    """Return True if an AST expression is NOT a pure static string/tuple-of-strings constant."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return False
    if isinstance(node, (ast.List, ast.Tuple)):
        return any(_is_dynamic_expr(elt) for elt in node.elts)
    return True


def _has_nosec(lines: list[str], lineno: int) -> bool:
    if 1 <= lineno <= len(lines):
        line = lines[lineno - 1].lower()
        return "nosec" in line or "sast: ignore" in line or "supply-chain: ignore" in line
    return False


def _scan_python_sast(path: Path, display_path: str) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    findings: list[dict[str, Any]] = []

    # Rule SAST-001: Hardcoded private key material
    for line_no, line in enumerate(lines, start=1):
        if _PRIVATE_KEY_HEADER_RE.search(line) and not _has_nosec(lines, line_no):
            findings.append(
                {
                    "rule_id": "SAST-001",
                    "severity": "high",
                    "file": display_path,
                    "line": line_no,
                    "message": "Hardcoded PEM private key header detected in source file",
                }
            )

    try:
        tree = ast.parse(text, filename=display_path)
    except SyntaxError:
        return findings

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        lineno = getattr(node, "lineno", 1)
        if _has_nosec(lines, lineno):
            continue

        # Rule SAST-002: yaml.load(...) without SafeLoader / CSafeLoader / BaseLoader
        if isinstance(node.func, ast.Attribute) and node.func.attr == "load":
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "yaml":
                loader_node: ast.AST | None = None
                if len(node.args) >= 2:
                    loader_node = node.args[1]
                for kw in node.keywords:
                    if kw.arg == "Loader":
                        loader_node = kw.value
                loader_name = ""
                if isinstance(loader_node, ast.Attribute):
                    loader_name = loader_node.attr
                elif isinstance(loader_node, ast.Name):
                    loader_name = loader_node.id
                if loader_name not in _SAFE_YAML_LOADERS:
                    findings.append(
                        {
                            "rule_id": "SAST-002",
                            "severity": "high",
                            "file": display_path,
                            "line": lineno,
                            "message": (
                                "Unsafe yaml.load() without SafeLoader "
                                "(use yaml.safe_load() or Loader=yaml.SafeLoader)"
                            ),
                        }
                    )

        # Rule SAST-003: subprocess(..., shell=True) or os.system/popen with dynamic command
        if isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
                and node.func.attr in _SUBPROCESS_FUNCS
            ):
                shell_true = any(
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                    for kw in node.keywords
                )
                if shell_true and node.args and _is_dynamic_expr(node.args[0]):
                    findings.append(
                        {
                            "rule_id": "SAST-003",
                            "severity": "high",
                            "file": display_path,
                            "line": lineno,
                            "message": (
                                f"subprocess.{node.func.attr}(..., shell=True) with dynamic command "
                                "(command injection risk)"
                            ),
                        }
                    )
            elif (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "os"
                and node.func.attr in ("system", "popen")
            ):
                if node.args and _is_dynamic_expr(node.args[0]):
                    findings.append(
                        {
                            "rule_id": "SAST-003",
                            "severity": "high",
                            "file": display_path,
                            "line": lineno,
                            "message": f"os.{node.func.attr}() called with dynamic command string",
                        }
                    )

        # Rule SAST-004: eval(...) / exec(...) on dynamic/untrusted expressions
        if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
            if node.args and _is_dynamic_expr(node.args[0]):
                findings.append(
                    {
                        "rule_id": "SAST-004",
                        "severity": "high",
                        "file": display_path,
                        "line": lineno,
                        "message": f"Dynamic {node.func.id}() invocation detected (arbitrary code execution risk)",
                    }
                )

    return findings


def _scan_js_sast(path: Path, display_path: str) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    findings: list[dict[str, Any]] = []

    for line_no, line in enumerate(lines, start=1):
        if _has_nosec(lines, line_no):
            continue
        if _PRIVATE_KEY_HEADER_RE.search(line):
            findings.append(
                {
                    "rule_id": "SAST-001",
                    "severity": "high",
                    "file": display_path,
                    "line": line_no,
                    "message": "Hardcoded PEM private key header detected in source file",
                }
            )
        if _JS_EXEC_INTERP_RE.search(line):
            findings.append(
                {
                    "rule_id": "SAST-003",
                    "severity": "high",
                    "file": display_path,
                    "line": line_no,
                    "message": "Dynamic shell command interpolation in exec/execSync",
                }
            )
        if _JS_EVAL_RE.search(line):
            findings.append(
                {
                    "rule_id": "SAST-004",
                    "severity": "high",
                    "file": display_path,
                    "line": line_no,
                    "message": "Dynamic eval() or Function() invocation on untrusted input",
                }
            )
    return findings


def scan_sast_high_severity(
    paths: Sequence[Path | str] | Path | str,
    *,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Run lightweight deterministic Python & JS/TS high-severity SAST checks."""
    if isinstance(paths, (str, Path)):
        raw_list = [Path(paths)]
    else:
        raw_list = [Path(p) for p in paths]

    base = Path(root).resolve() if root is not None else (
        raw_list[0].resolve() if len(raw_list) == 1 and raw_list[0].is_dir() else None
    )

    files_to_scan: list[Path] = []
    seen: set[Path] = set()
    for entry in raw_list:
        if entry.is_file():
            rp = entry.resolve()
            if rp not in seen:
                seen.add(rp)
                files_to_scan.append(rp)
        elif entry.is_dir():
            for root_dir, dirnames, filenames in os.walk(entry):
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _SKIP_DIR_NAMES and d != "tests"
                ]
                for fname in sorted(filenames):
                    fpath = Path(root_dir) / fname
                    if fpath.suffix.lower() in (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
                        rp = fpath.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            files_to_scan.append(rp)

    findings: list[dict[str, Any]] = []
    for fpath in files_to_scan:
        display = _rel_posix(fpath, base) if base is not None else fpath.as_posix()
        if fpath.suffix.lower() == ".py":
            findings.extend(_scan_python_sast(fpath, display))
        else:
            findings.extend(_scan_js_sast(fpath, display))

    return {
        "ok": len(findings) == 0,
        "files_scanned": len(files_to_scan),
        "finding_count": len(findings),
        "findings": findings,
    }


def _evaluate_npm_audit_json(path: Path) -> tuple[int, list[str]]:
    """Evaluate pnpm/npm audit JSON output; block on high or critical advisories."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    blocking: list[str] = []
    # pnpm audit / npm v6 style: {"advisories": {"123": {"severity": "high", "github_advisory_id": "..."}}}
    advisories = doc.get("advisories")
    if isinstance(advisories, dict):
        for adv_id, adv in sorted(advisories.items()):
            if not isinstance(adv, dict):
                continue
            sev = str(adv.get("severity") or "").casefold()
            if sev in ("high", "critical"):
                ident = str(adv.get("github_advisory_id") or adv.get("id") or adv_id)
                blocking.append(ident)
    # npm v7+ style: {"vulnerabilities": {"pkg": {"severity": "high", "via": [...]}}}
    vulns = doc.get("vulnerabilities")
    if isinstance(vulns, dict):
        for pkg, info in sorted(vulns.items()):
            if not isinstance(info, dict):
                continue
            sev = str(info.get("severity") or "").casefold()
            if sev in ("high", "critical"):
                blocking.append(f"npm:{pkg}:{sev}")
    return (1 if blocking else 0), blocking


def _render_gate_markdown(report: dict[str, Any]) -> str:
    status_badge = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"# Release Supply-Chain Dependency & SAST Gate ({status_badge})",
        "",
        "| Check | Status | Blocking Findings |",
        "|---|---|---|",
        f"| Python runtime dependency audit (`deps_audit_strict`) | {'PASS' if report['python_deps']['ok'] else 'FAIL'} | {len(report['python_deps']['blocking_ids'])} |",
        f"| Node/pnpm dependency audit | {'PASS' if report['npm_deps']['ok'] else 'FAIL'} | {len(report['npm_deps']['blocking_ids'])} |",
        f"| Deterministic High-Severity SAST | {'PASS' if report['sast']['ok'] else 'FAIL'} | {report['sast']['finding_count']} |",
        "",
        f"- Runtime Python pins inspected: `{report['python_deps']['runtime_pin_count']}`",
        f"- Source files scanned by SAST: `{report['sast']['files_scanned']}`",
        f"- Exit code: `{report['exit_code']}`",
    ]

    if report["python_deps"]["blocking_ids"]:
        lines.extend(["", "## Blocking Python Vulnerabilities", ""])
        for vid in report["python_deps"]["blocking_ids"]:
            lines.append(f"- `{vid}`")

    if report["npm_deps"]["blocking_ids"]:
        lines.extend(["", "## Blocking Node/pnpm Vulnerabilities", ""])
        for vid in report["npm_deps"]["blocking_ids"]:
            lines.append(f"- `{vid}`")

    if report["sast"]["findings"]:
        lines.extend(["", "## High-Severity SAST Findings", ""])
        for finding in report["sast"]["findings"]:
            lines.append(
                f"- `{finding['rule_id']}` ({finding['severity']}) `{finding['file']}:{finding['line']}` — {finding['message']}"
            )

    return "\n".join(lines) + "\n"


def audit_dependency_and_sast_gate(
    root: Path | str,
    *,
    pip_audit_json: Path | str | None = None,
    npm_audit_json: Path | str | None = None,
    sast_paths: Sequence[Path | str] | None = None,
    report_json: Path | str | None = None,
    report_markdown: Path | str | None = None,
) -> dict[str, Any]:
    """Run dependency audit (via scripts/deps_audit_strict.py) + deterministic SAST gate."""
    root_path = Path(root).resolve()

    runtime_pins = deps_audit_strict.load_runtime_pins(root_path)
    py_rc = 0
    py_blocking: list[str] = []
    if pip_audit_json is not None:
        py_rc, py_blocking = deps_audit_strict.evaluate(
            root_path, sys.executable, Path(pip_audit_json)
        )

    npm_rc = 0
    npm_blocking: list[str] = []
    if npm_audit_json is not None:
        npm_rc, npm_blocking = _evaluate_npm_audit_json(Path(npm_audit_json))

    if sast_paths is not None:
        scan_targets: list[Path | str] = list(sast_paths)
    else:
        scan_targets = [
            p
            for p in (root_path / "engine", root_path / "apps", root_path / "scripts")
            if p.exists()
        ]
        if not scan_targets:
            scan_targets = [root_path]

    sast_report = scan_sast_high_severity(scan_targets, root=root_path)

    overall_ok = (py_rc == 0) and (npm_rc == 0) and bool(sast_report["ok"])
    exit_code = 0 if overall_ok else 1

    report: dict[str, Any] = {
        "ok": overall_ok,
        "exit_code": exit_code,
        "generated_at": _utc_now_iso(),
        "python_deps": {
            "ok": py_rc == 0,
            "runtime_pin_count": len(runtime_pins),
            "blocking_ids": py_blocking,
            "audit_file": str(pip_audit_json) if pip_audit_json else None,
        },
        "npm_deps": {
            "ok": npm_rc == 0,
            "blocking_ids": npm_blocking,
            "audit_file": str(npm_audit_json) if npm_audit_json else None,
        },
        "sast": sast_report,
    }
    markdown = _render_gate_markdown(report)
    report["markdown"] = markdown

    if report_json is not None:
        jpath = Path(report_json)
        jpath.parent.mkdir(parents=True, exist_ok=True)
        jpath.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if report_markdown is not None:
        mpath = Path(report_markdown)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(markdown, encoding="utf-8")

    return report


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_supply_chain",
        description="BOSS Release Supply-Chain Integrity Engine (BOSSAPP-1533)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # sbom
    p_sbom = sub.add_parser("sbom", help="Generate CycloneDX 1.5 and SPDX 2.3 SBOMs")
    p_sbom.add_argument("--root", default=str(REPO_ROOT_DEFAULT))
    p_sbom.add_argument("--out", required=True, help="Output directory")
    p_sbom.add_argument("--version", default=None)
    p_sbom.add_argument(
        "--format",
        choices=("both", "cyclonedx", "spdx"),
        default="both",
    )
    p_sbom.add_argument("--use-syft", action="store_true")
    p_sbom.add_argument("--checksums", action="store_true", help="Also write SHA256SUMS")

    # checksums
    p_sum = sub.add_parser("checksums", help="Generate or verify SHA256SUMS manifest")
    mode = p_sum.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generate", action="store_true")
    mode.add_argument("--verify", action="store_true")
    p_sum.add_argument("--manifest", required=True, help="Path to SHA256SUMS")
    p_sum.add_argument("--base-dir", default=None)
    p_sum.add_argument("--strict-extra", action="store_true")
    p_sum.add_argument("files", nargs="*")

    # sign
    p_sign = sub.add_parser("sign", help="Sign release bundle artifacts and SHA256SUMS")
    p_sign.add_argument("--out", required=True, help="Bundle output directory")
    p_sign.add_argument("--method", choices=("ed25519", "cosign", "ssh"), default="ed25519")
    p_sign.add_argument("--private-key", default=None)
    p_sign.add_argument("--public-key", default=None)
    p_sign.add_argument("--cosign-key", default=None)
    p_sign.add_argument("--cosign-keyless", action="store_true")
    p_sign.add_argument("--ssh-namespace", default="boss-release")
    p_sign.add_argument("--git-tag", default=None)
    p_sign.add_argument("--repo-root", default=None)
    p_sign.add_argument("artifacts", nargs="+")

    # verify
    p_ver = sub.add_parser("verify", help="Verify signed release bundle")
    p_ver.add_argument("--bundle-dir", required=True)
    p_ver.add_argument("--method", choices=("ed25519", "cosign", "ssh"), default="ed25519")
    p_ver.add_argument("--public-key", default=None)
    p_ver.add_argument("--allowed-signers", default=None)
    p_ver.add_argument("--ssh-principal", default="release@boss.local")
    p_ver.add_argument("--ssh-namespace", default="boss-release")
    p_ver.add_argument("--cosign-key", default=None)
    p_ver.add_argument("--cosign-bundle", default=None)
    p_ver.add_argument("--cosign-identity", default=None)
    p_ver.add_argument("--cosign-oidc-issuer", default=None)
    p_ver.add_argument("--git-tag", default=None)
    p_ver.add_argument("--repo-root", default=None)
    p_ver.add_argument("--strict-extra", action="store_true")

    # audit-ci
    p_ci = sub.add_parser("audit-ci", help="Audit GitHub Actions workflow SHA pins")
    p_ci.add_argument("--root", default=str(REPO_ROOT_DEFAULT))
    p_ci.add_argument("--advisory", action="store_true", help="Report findings without exit 1")
    p_ci.add_argument("--json", dest="json_out", default=None)
    p_ci.add_argument("paths", nargs="*")

    # audit-images
    p_img = sub.add_parser("audit-images", help="Audit container image digest pins")
    p_img.add_argument("--root", default=str(REPO_ROOT_DEFAULT))
    p_img.add_argument("--advisory", action="store_true", help="Report findings without exit 1")
    p_img.add_argument("--strict-local", action="store_true")
    p_img.add_argument("--json", dest="json_out", default=None)
    p_img.add_argument("paths", nargs="*")

    # audit-deps-sast
    p_gate = sub.add_parser("audit-deps-sast", help="Run dependency audit and SAST high-severity gate")
    p_gate.add_argument("--root", default=str(REPO_ROOT_DEFAULT))
    p_gate.add_argument("--pip-audit-json", default=None)
    p_gate.add_argument("--npm-audit-json", default=None)
    p_gate.add_argument("--sast-path", action="append", default=None)
    p_gate.add_argument("--json", dest="json_out", default=None)
    p_gate.add_argument("--markdown", dest="md_out", default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "sbom":
        out_dir = Path(args.out).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        produced: list[Path] = []
        summary: dict[str, Any] = {"out": str(out_dir), "files": []}
        if args.format in ("both", "cyclonedx"):
            cdx_path = out_dir / "boss-source.cdx.json"
            cdx = generate_cyclonedx_sbom(
                args.root, cdx_path, version=args.version, use_syft=args.use_syft
            )
            produced.append(cdx_path)
            summary["cyclonedx_components"] = len(cdx.get("components") or [])
        if args.format in ("both", "spdx"):
            spdx_path = out_dir / "boss-source.spdx.json"
            spdx = generate_spdx_sbom(args.root, spdx_path, version=args.version)
            produced.append(spdx_path)
            summary["spdx_packages"] = len(spdx.get("packages") or [])
        if args.checksums and produced:
            generate_sha256sums(produced, out_dir / "SHA256SUMS", base_dir=out_dir)
            summary["sha256sums"] = str(out_dir / "SHA256SUMS")
        summary["files"] = [str(p) for p in produced]
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "checksums":
        if args.generate:
            manifest = generate_sha256sums(
                args.files, args.manifest, base_dir=args.base_dir
            )
            sys.stdout.write(manifest)
            return 0
        res = verify_sha256sums(
            args.manifest,
            base_dir=args.base_dir,
            strict_extra_files=args.strict_extra,
        )
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    if args.command == "sign":
        res = sign_release_bundle(
            args.artifacts,
            args.out,
            method=args.method,
            private_key_path=args.private_key,
            public_key_path=args.public_key,
            cosign_key=args.cosign_key,
            cosign_keyless=args.cosign_keyless,
            ssh_namespace=args.ssh_namespace,
            git_tag=args.git_tag,
            repo_root=args.repo_root,
        )
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    if args.command == "verify":
        res = verify_release_bundle(
            args.bundle_dir,
            method=args.method,
            public_key_path=args.public_key,
            allowed_signers_path=args.allowed_signers,
            ssh_principal=args.ssh_principal,
            ssh_namespace=args.ssh_namespace,
            cosign_key=args.cosign_key,
            cosign_bundle=args.cosign_bundle,
            cosign_identity=args.cosign_identity,
            cosign_oidc_issuer=args.cosign_oidc_issuer,
            git_tag=args.git_tag,
            repo_root=args.repo_root,
            strict_extra_files=args.strict_extra,
        )
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    if args.command == "audit-ci":
        targets = args.paths if args.paths else [args.root]
        report = audit_ci_action_pins(
            targets, fail_on_unpinned=not args.advisory, root=args.root
        )
        if args.json_out:
            Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2))
        return int(report["exit_code"])

    if args.command == "audit-images":
        targets = args.paths if args.paths else [args.root]
        report = audit_container_image_pins(
            targets,
            fail_on_unpinned=not args.advisory,
            allow_local_build_images=not args.strict_local,
            root=args.root,
        )
        if args.json_out:
            Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2))
        return int(report["exit_code"])

    if args.command == "audit-deps-sast":
        report = audit_dependency_and_sast_gate(
            args.root,
            pip_audit_json=args.pip_audit_json,
            npm_audit_json=args.npm_audit_json,
            sast_paths=args.sast_path,
            report_json=args.json_out,
            report_markdown=args.md_out,
        )
        output_copy = {k: v for k, v in report.items() if k != "markdown"}
        print(json.dumps(output_copy, indent=2))
        return int(report["exit_code"])

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
