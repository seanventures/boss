#!/usr/bin/env python3
"""THE RELEASE THIS TREE IS, FROM ONE PLACE: the `VERSION` file at the repository root.

v1.5.0 through v1.5.5 were tagged with every stamp still at 1.4.0: the Helm chart's appVersion
(so a Helm install of "v1.5.5" pulled 1.4.0 images by default), the engine's __version__, the
console's package.json, the OpenAPI document and most install pages. Each stamp was typed by
hand and nothing tied them to the tag. Now:

  * `VERSION` holds the release (x.y.z, or x.y.z-pre for a pre-release);
  * every other stamp is listed in STAMPS below and must equal it
    (scripts/tests/test_every_version_stamp_is_the_release.py, in P0);
  * a `v*` tag whose name is not `v` + VERSION fails .github/workflows/release-version-guard.yml,
    and scripts/release-tag.sh refuses to create one.

    python3 scripts/version_stamps.py check              # every stamp equals VERSION
    python3 scripts/version_stamps.py check-tag v1.5.5   # ... and the tag is v + VERSION
    python3 scripts/version_stamps.py set 1.5.6          # rewrite VERSION and every stamp

Code that needs the version at run time reads a derived stamp, never types one: the console reads
apps/web/package.json (apps/web/lib/release.ts), the API reads boss_engine.__version__.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = ROOT / "VERSION"
SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")
V = r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)"  # one captured version, no leading "v"


@dataclass(frozen=True)
class Stamp:
    path: str
    pattern: str        # group 1 is the version
    what: str
    count: int = 1      # at least this many matches; every match must equal VERSION
    flags: int = re.MULTILINE


# The pages a person installs from: every release pin on them (a release link, a --branch/--ref/
# --to, a blob/<tag>/ link, the badge, "Install vX", "Pin vX", "For vX,", "BOSS Community X", the
# notes link) names this release. scripts/tests/test_install_pages_name_the_latest_release.py
# checks the same pages from the reader's side.
INSTALL_PAGES = ("README.md", "docs/community/QUICKSTART.md", "docs/community/README.md",
                 "scripts/install/README.md", "docs/community/WINDOWS.md",
                 "docs/community/COLIMA.md", "docs/community/hostname.md",
                 "docs/students/STARTER-KIT.md", "docs/students/QUICKSTART.md")
PAGE_PINS = (rf"releases/tag/v{V}", rf"--branch v{V}", rf"--ref v{V}", rf"blob/v{V}/",
             rf"\bInstall \[?v{V}", rf"\bPin v{V}", rf"\bFor v{V},", rf"--to v{V}",
             rf"BOSS Community {V}", rf"RELEASE_NOTES_v{V}\.md", rf"\[v{V}\]\(",
             rf"\btag `v{V}`")

STAMPS: tuple[Stamp, ...] = (
    # Packages
    Stamp("package.json", rf'^  "version": "{V}"', "root package.json version"),
    Stamp("apps/web/package.json", rf'^  "version": "{V}"',
          "console package.json version (the 'BOSS Community x.y.z' label, lib/release.ts)"),
    Stamp("packages/api-client/package.json", rf'^  "version": "{V}"', "api-client version"),
    Stamp("engine/pyproject.toml", rf'^version = "{V}"', "engine Python package version"),
    Stamp("engine/boss_engine/__init__.py", rf'^__version__ = "{V}"',
          "boss_engine.__version__ (the API's version and X-Boss-Version)"),
    Stamp("api/openapi.yaml", rf"\Aopenapi: [^\n]*\ninfo:\n(?:  [^\n]*\n)*?  version: {V}$",
          "OpenAPI info.version"),
    # Helm: appVersion is the default image tag of every BOSS image the chart pulls
    Stamp("deploy/helm/boss/Chart.yaml", rf"^version: {V}$", "Helm chart version"),
    Stamp("deploy/helm/boss/Chart.yaml", rf'^appVersion: "{V}"$',
          "Helm chart appVersion (the default image tag)"),
    Stamp("deploy/helm/boss/values.yaml", rf"Default Stock Cluster Values \(v{V}\)",
          "values.yaml header"),
    Stamp("deploy/helm/boss/values.yaml", rf'^  # - version: "{V}"\n  #   imageTag: "{V}"',
          "values.yaml upgrade-pool example"),
    Stamp("deploy/helm/boss/values-ha.yaml", rf"Production Profile \(v{V}\)", "values-ha header"),
    Stamp("deploy/helm/boss/values-ha.yaml", rf'^  codeVersion: "{V}"$', "values-ha codeVersion"),
    Stamp("deploy/helm/boss/values-ha.yaml", rf"active for v{V}$", "values-ha pool comment"),
    Stamp("deploy/helm/boss/values-ha.yaml", rf'^  - version: "{V}"\n    imageTag: "{V}"',
          "values-ha current worker pool"),
    Stamp("deploy/helm/boss/README.md", rf"^# BOSS Official Kubernetes Helm Chart \(`v{V}`\)",
          "Helm README title"),
    Stamp("deploy/helm/boss/README.md", rf'version pool \(`{V}`\)', "Helm runbook new pool"),
    Stamp("deploy/helm/boss/README.md", rf'^     - version: "{V}"\n       imageTag: "{V}"',
          "Helm runbook pool example"),
    Stamp("deploy/helm/boss/README.md", rf"New runs start on `{V}` workers", "Helm runbook"),
    # Installer and CLI help
    Stamp("install.sh", rf"--ref v{V} +\(BOSS Community {V}, the latest release\)",
          "install.sh --help example"),
    Stamp("scripts/install/boss.sh", rf"boss upgrade --to v{V} \(BOSS Community {V}\)",
          "boss --help example"),
    # Manual navigation: the newest notes are the release's
    Stamp("mkdocs.community.yml", rf"Release notes for BOSS Community {V}: RELEASE_NOTES_v{V}\.md",
          "mkdocs nav, newest release notes"),
) + tuple(Stamp(page, pin, f"install page pin {pin.split('(')[0]!r}", count=0)
          for page in INSTALL_PAGES for pin in PAGE_PINS)


def read_version(root: Path = ROOT) -> str:
    text = (root / "VERSION").read_text(encoding="utf-8").strip()
    if not SEMVER.match(text):
        raise SystemExit(f"VERSION holds {text!r}, not x.y.z (or x.y.z-pre)")
    return text


def problems(root: Path = ROOT, version: str | None = None) -> list[str]:
    """Every stamp that does not equal VERSION, each named with its file and what it is."""
    want = version or read_version(root)
    out: list[str] = []
    pages_pinned: dict[str, int] = {}
    for st in STAMPS:
        path = root / st.path
        if not path.is_file():
            out.append(f"{st.path}: missing ({st.what})")
            continue
        found = [m.group(1) for m in re.finditer(st.pattern, path.read_text(encoding="utf-8"),
                                                 st.flags)]
        if st.path in INSTALL_PAGES and st.count == 0:
            pages_pinned[st.path] = pages_pinned.get(st.path, 0) + len(found)
        if len(found) < st.count:
            out.append(f"{st.path}: no {st.what} found (pattern {st.pattern!r})")
        out += [f"{st.path}: {st.what} is {got}, VERSION is {want}" for got in found if got != want]
    out += [f"{page}: no release pin at all" for page, n in pages_pinned.items() if n == 0]
    notes = root / f"docs/community/RELEASE_NOTES_v{want}.md"
    if not notes.is_file():
        out.append(f"{notes.relative_to(root)}: missing (every release has its notes)")
    return out


def set_version(new: str, root: Path = ROOT) -> list[str]:
    """Rewrite VERSION and every stamp to `new`. Returns the files changed."""
    if not SEMVER.match(new):
        raise SystemExit(f"{new!r} is not x.y.z (or x.y.z-pre)")
    changed: list[str] = []
    by_path: dict[str, list[Stamp]] = {}
    for st in STAMPS:
        by_path.setdefault(st.path, []).append(st)
    for rel, stamps in by_path.items():
        path = root / rel
        text = before = path.read_text(encoding="utf-8")
        for st in stamps:
            def repl(m: re.Match[str]) -> str:
                # Replace only the captured versions (some patterns capture V twice); the rest of
                # the match stays as it is (the OpenAPI pattern also spans "openapi: 3.1.0").
                s, base = m.group(0), m.start()
                for i in range(len(m.groups()), 0, -1):
                    a, b = m.span(i)
                    s = s[:a - base] + new + s[b - base:]
                return s
            text = re.sub(st.pattern, repl, text, flags=st.flags)
        if text != before:
            path.write_text(text, encoding="utf-8")
            changed.append(rel)
    (root / "VERSION").write_text(new + "\n", encoding="utf-8")
    return ["VERSION", *changed]


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in {"check", "check-tag", "set"}:
        print("usage: version_stamps.py check | check-tag vX.Y.Z | set X.Y.Z", file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "set":
        if len(argv) != 3:
            print("usage: version_stamps.py set X.Y.Z", file=sys.stderr)
            return 2
        for rel in set_version(argv[2]):
            print(f"stamped {rel}")
        left = problems()
        for p in left:
            print(f"STILL WRONG: {p}", file=sys.stderr)
        return 1 if left else 0
    version = read_version()
    bad = problems(version=version)
    if cmd == "check-tag":
        if len(argv) != 3:
            print("usage: version_stamps.py check-tag vX.Y.Z", file=sys.stderr)
            return 2
        tag = argv[2].removeprefix("refs/tags/")
        if tag != f"v{version}":
            bad.insert(0, f"tag {tag} is not v{version}: VERSION says {version}. Run "
                          f"`python3 scripts/version_stamps.py set {tag.removeprefix('v')}`, "
                          "commit, merge, then tag that commit")
    for p in bad:
        print(f"version stamp: {p}", file=sys.stderr)
    if not bad:
        print(f"every version stamp is {version}" + (f"; tag {argv[2]} matches" if cmd == "check-tag" else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
