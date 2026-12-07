"""The install pages name one release, and it is the release this tree is.

The README kept telling people to install v1.0-rc10.39 after 1.0.1, 1.0.2, 1.3.0 and 1.3.1
shipped, and the quickstart, the manual's front page and the installer guide were still on
rc10.32. Nobody bumps a page when a release is cut, so the pages drifted apart silently.

The release a tree is comes from one place: the Helm chart's appVersion, which the release sets
(and engine/tests/test_ha_control_plane_helm_1524.py pins). Every place an install page pins a
tag (a release link, a `--branch`/`--ref`, a `blob/<tag>/` link, the badge, "Install vX" /
"Pin vX") must name that tag. Cutting a release means bumping the chart and these pages together.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGES = ["README.md", "docs/community/QUICKSTART.md", "docs/community/README.md",
         "scripts/install/README.md"]
TAG = r"(v\d+\.\d+(?:\.\d+)?(?:-rc[\d.]*\d)?)"
PINS = [rf"releases/tag/{TAG}", rf"--branch {TAG}", rf"--ref {TAG}", rf"blob/{TAG}/",
        rf"badge/release-(v[\w.-]+?)-[0-9a-f]{{6}}", rf"\bInstall \[?{TAG}", rf"\bPin {TAG}",
        rf"\bFor {TAG},"]


def _release() -> str:
    chart = (ROOT / "deploy/helm/boss/Chart.yaml").read_text(encoding="utf-8")
    m = re.search(r'^appVersion:\s*"?([^"\s]+)"?', chart, re.MULTILINE)
    assert m, "deploy/helm/boss/Chart.yaml has no appVersion"
    return "v" + m.group(1)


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
                                     f"(deploy/helm/boss/Chart.yaml appVersion). Update the page.")
    assert {p for p, _ in found} == set(PAGES), f"a page lost its release pin: {found}"


def test_the_readme_install_uses_flags_the_installer_has():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    flags = set(re.findall(r"(--(?:dir|ref|console-origin|install-tier))\b", readme))
    assert {"--dir", "--ref"} <= flags
    missing = [f for f in sorted(flags) if f not in installer]
    assert not missing, missing
