"""The install pages name one release, and it is the release this tree is.

The README kept telling people to install v1.0-rc10.39 after 1.0.1, 1.0.2, 1.3.0 and 1.3.1
shipped, and the quickstart, the manual's front page and the installer guide were still on
rc10.32. Nobody bumps a page when a release is cut, so the pages drifted apart silently.

The release a tree is comes from one place: the VERSION file at the root (scripts/version_stamps.py
lists every stamp derived from it, and `version_stamps.py set X.Y.Z` rewrites them all). v1.5.0 to
v1.5.5 were tagged with this test red and in no CI tier, every stamp still at 1.4.0; it is in P0
now, and a v* tag that is not v + VERSION fails .github/workflows/release-version-guard.yml. Every place an install page pins a
tag (a release link, a `--branch`/`--ref`/`--to`, a `blob/<tag>/` link, the badge, "Install vX" /
"Pin vX") must name that tag. Cutting a release means bumping the chart and these pages together.

1.4.0 added the console and the CLI help: the console named no release at all, and every version
string the build carried was stale (package.json 1.0.0-rc.10.32, X-Boss-Version 0.2.1) because a
release bumped only the chart and the README. The console now reads apps/web/package.json through
apps/web/lib/release.ts, so that file must be the release too, the screens that name the release
must read it from there, and the release must have its notes.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGES = ["README.md", "docs/community/QUICKSTART.md", "docs/community/README.md",
         "scripts/install/README.md", "docs/community/WINDOWS.md", "docs/community/COLIMA.md",
         "docs/community/hostname.md", "docs/students/STARTER-KIT.md", "docs/students/QUICKSTART.md"]
TAG = r"(v\d+\.\d+(?:\.\d+)?(?:-rc[\d.]*\d)?)"
PINS = [rf"releases/tag/{TAG}", rf"--branch {TAG}", rf"--ref {TAG}", rf"blob/{TAG}/",
        rf"badge/release-(v[\w.-]+?)-[0-9a-f]{{6}}", rf"\bInstall \[?{TAG}", rf"\bPin {TAG}",
        rf"\bFor {TAG},", rf"--to {TAG}"]


def _release() -> str:
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    chart = (ROOT / "deploy/helm/boss/Chart.yaml").read_text(encoding="utf-8")
    m = re.search(r'^appVersion:\s*"?([^"\s]+)"?', chart, re.MULTILINE)
    assert m, "deploy/helm/boss/Chart.yaml has no appVersion"
    assert m.group(1) == version, (f"the Helm appVersion is {m.group(1)}, VERSION is {version}: "
                                   "a Helm install would pull the wrong images")
    return "v" + version


def test_every_install_page_pins_the_release_this_tree_is():
    want = _release()
    found = []
    for page in PAGES:
        text = (ROOT / page).read_text(encoding="utf-8")
        for pattern in PINS:
            for m in re.finditer(pattern, text):
                tag = m.group(1).replace("--", "-")  # shields.io escapes '-' as '--'
                found.append((page, tag))
                assert tag == want, (f"{page} pins {tag}, but this tree is {want} "
                                     f"(the VERSION file). Run scripts/version_stamps.py set.")
    assert {p for p, _ in found} == set(PAGES), f"a page lost its release pin: {found}"


def test_the_readme_install_uses_flags_the_installer_has():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    flags = set(re.findall(r"(--(?:dir|ref|console-origin|install-tier))\b", readme))
    assert {"--dir", "--ref"} <= flags
    missing = [f for f in sorted(flags) if f not in installer]
    assert not missing, missing


def _web_version() -> str:
    import json
    return json.loads((ROOT / "apps/web/package.json").read_text(encoding="utf-8"))["version"]


def test_the_console_names_the_release_this_tree_is():
    assert "v" + _web_version() == _release(), (
        "apps/web/package.json (what the console shows, via apps/web/lib/release.ts) is "
        f"{_web_version()}, but this tree is {_release()}")
    release_ts = (ROOT / "apps/web/lib/release.ts").read_text(encoding="utf-8")
    assert 'from "../package.json"' in release_ts
    # Every screen that names the release reads lib/release.ts; none types a version.
    for screen in ("apps/web/app/setup/setup-board.tsx", "apps/web/app/ConsoleShell.tsx"):
        text = (ROOT / screen).read_text(encoding="utf-8")
        assert "bossProductLabel" in text and "lib/release" in text, screen
    typed = re.compile(r"BOSS (?:Community|Enterprise|Cloud) v?\d+\.\d+")
    for path in (ROOT / "apps/web").rglob("*.tsx"):
        if "node_modules" in path.parts or "tests" in path.parts:
            continue
        m = typed.search(path.read_text(encoding="utf-8"))
        assert not m, f"{path.relative_to(ROOT)} types {m.group(0)!r}; use lib/release.ts"


def test_the_release_has_its_notes_and_the_cli_help_names_it():
    tag = _release()
    notes = ROOT / f"docs/community/RELEASE_NOTES_{tag}.md"
    assert notes.is_file(), f"{notes.relative_to(ROOT)} is missing"
    assert f"RELEASE_NOTES_{tag}.md" in (ROOT / "mkdocs.community.yml").read_text(encoding="utf-8")
    for script, pattern in (("install.sh", rf"--ref {TAG}"), ("scripts/install/boss.sh", rf"--to {TAG}")):
        found = re.findall(pattern, (ROOT / script).read_text(encoding="utf-8"))
        assert found and set(found) == {tag}, f"{script} names {found}, not {tag}"
