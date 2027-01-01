#!/usr/bin/env python3
"""What a BOSS release ships, derived from the tree so nothing can be left out of its SBOMs.

    release_plan.py images     every image the install builds (scripts/install/community-compose.yml),
                               one entry per distinct Dockerfile + target, as a JSON list
    release_plan.py packages   every shipped package directory (a dependency manifest under apps/,
                               packages/, services/, engine/ or metatron/), as a JSON list

The release workflow (.github/workflows/release.yml) builds its matrices from this output, so a
new compose image or a new package gets an SBOM without anyone editing the workflow.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "scripts/install/community-compose.yml"

# A directory is a shipped package when it holds one of these, directly.
MANIFESTS = ("requirements.txt", "pyproject.toml", "package.json", "Cargo.toml", "go.mod")
# Where shipped packages live: each child of these (or the directory itself, for engine/metatron).
PACKAGE_PARENTS = ("apps", "packages", "services")
PACKAGE_ROOTS = ("engine", "metatron")


def _image_base(image: str) -> str:
    """`${X:-boss-community-api:${TAG:-boss-community}}` -> `boss-community-api`."""
    ref = image
    while ref.startswith("${") and ":-" in ref:
        ref = ref.split(":-", 1)[1]
    ref = ref.split("/")[-1]
    return ref.split(":", 1)[0].rstrip("}")


_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^{}]*))?\}")


def _compose_default(value: str) -> str:
    """Expand `${VAR:-default}` as compose does with nothing set: to its default, innermost first."""
    prev = None
    while prev != value:
        prev = value
        value = _VAR.sub(lambda m: m.group(2) or "", value)
    return value


def _build_args(build: dict) -> str:
    """The compose build args at their install defaults, one `KEY=value` per line (empty ones
    dropped: the Dockerfile's own default applies). Same args as the installer's build."""
    args = build.get("args") or {}
    if isinstance(args, list):
        args = dict(a.split("=", 1) if "=" in a else (a, "") for a in args)
    out = []
    for key in sorted(args):
        if key in _CI_STAMPS:
            continue
        val = _compose_default(str(args[key] if args[key] is not None else ""))
        if val:
            out.append(f"{key}={val}")
    return "\n".join(out)


# Set by the workflow from the commit itself.
_CI_STAMPS = ("BOSS_SOURCE_SHA", "BOSS_BUILT_AT")


def images(compose: Path = COMPOSE) -> list[dict[str, str]]:
    import yaml  # PyYAML: the compose file uses anchors and merge keys

    doc = yaml.safe_load(compose.read_text(encoding="utf-8"))
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for service, spec in (doc.get("services") or {}).items():
        build = spec.get("build")
        if not build:
            continue
        if isinstance(build, str):
            build = {"context": build}
        context = (compose.parent / build.get("context", ".")).resolve()
        dockerfile = (context / build.get("dockerfile", "Dockerfile")).resolve()
        target = build.get("target") or ""
        key = (str(dockerfile), target)
        if key in seen:
            seen[key]["services"] += f",{service}"
            continue
        base = _image_base(str(spec.get("image") or f"boss-community-{service}"))
        name = base.removeprefix("boss-community-") or service
        seen[key] = {
            "name": name,
            "image": base,
            "context": context.relative_to(ROOT).as_posix() or ".",
            "dockerfile": dockerfile.relative_to(ROOT).as_posix(),
            "target": target,
            "services": service,
            "build_args": _build_args(build),
        }
    out = sorted(seen.values(), key=lambda e: e["name"])
    names = [e["name"] for e in out]
    if len(names) != len(set(names)):
        raise SystemExit(f"release_plan: two images share a name: {names}")
    return out


def packages(root: Path = ROOT) -> list[dict[str, str]]:
    dirs: list[Path] = [root / d for d in PACKAGE_ROOTS]
    for parent in PACKAGE_PARENTS:
        p = root / parent
        if p.is_dir():
            dirs.extend(sorted(c for c in p.iterdir() if c.is_dir()))
    out = []
    for d in dirs:
        found = [m for m in MANIFESTS if (d / m).is_file()]
        if not found:
            continue
        rel = d.relative_to(root).as_posix()
        out.append({"name": rel.replace("/", "-"), "path": rel, "manifests": ",".join(found)})
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("images", "packages"):
        print("usage: release_plan.py images|packages", file=sys.stderr)
        return 2
    data = images() if argv[0] == "images" else packages()
    print(json.dumps(data, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
