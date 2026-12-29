"""Every version stamp is the release in VERSION, and a tag cannot claim another (P0).

v1.5.0 through v1.5.5 were tagged with every stamp still at 1.4.0. The Helm chart's appVersion is
the default image tag, so a Helm install of "v1.5.5" pulled 1.4.0 images; the engine's
__version__ (the API's X-Boss-Version), the console's "BOSS Community x.y.z" label, the OpenAPI
document and most install pages said 1.4.0 too. The test that would have caught it ran in no CI
tier. scripts/version_stamps.py lists every stamp; this test holds them to VERSION.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/version_stamps.py"
_spec = importlib.util.spec_from_file_location("version_stamps", SCRIPT)
assert _spec and _spec.loader
vs = importlib.util.module_from_spec(_spec)
sys.modules["version_stamps"] = vs
_spec.loader.exec_module(vs)


def test_version_file_is_a_release_version():
    assert vs.SEMVER.match(vs.read_version()), "VERSION must hold x.y.z (or x.y.z-pre)"


def test_every_stamp_equals_the_version_file():
    bad = vs.problems()
    assert not bad, "stamps that are not VERSION:\n  " + "\n  ".join(bad) + (
        "\nRun `python3 scripts/version_stamps.py set X.Y.Z` to stamp them all.")


def test_the_helm_default_image_tag_is_the_release():
    chart = (ROOT / "deploy/helm/boss/Chart.yaml").read_text(encoding="utf-8")
    assert f'appVersion: "{vs.read_version()}"' in chart
    # The chart's images take appVersion when no tag is given: no hand-typed default tag.
    values = (ROOT / "deploy/helm/boss/values.yaml").read_text(encoding="utf-8")
    assert 'tag: ""' in values


def test_runtime_readers_derive_the_version_and_never_type_it():
    release_ts = (ROOT / "apps/web/lib/release.ts").read_text(encoding="utf-8")
    assert 'import pkg from "../package.json"' in release_ts
    main = (ROOT / "apps/api/app/main.py").read_text(encoding="utf-8")
    assert "from boss_engine import __version__" in main


def _copy_stamped_tree(tmp: Path) -> Path:
    for rel in {s.path for s in vs.STAMPS} | {"VERSION",
                                              f"docs/community/RELEASE_NOTES_v{vs.read_version()}.md"}:
        dst = tmp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    return tmp


def test_one_stale_stamp_is_named(tmp_path):
    root = _copy_stamped_tree(tmp_path)
    chart = root / "deploy/helm/boss/Chart.yaml"
    chart.write_text(chart.read_text().replace(f'appVersion: "{vs.read_version()}"',
                                               'appVersion: "0.0.1"'))
    bad = vs.problems(root)
    assert len(bad) == 1 and "appVersion" in bad[0] and "0.0.1" in bad[0], bad


def test_set_rewrites_every_stamp_and_nothing_else(tmp_path):
    root = _copy_stamped_tree(tmp_path)
    (root / "docs/community/RELEASE_NOTES_v9.8.7.md").write_text("# BOSS Community 9.8.7\n")
    openapi_before = (root / "api/openapi.yaml").read_text()
    vs.set_version("9.8.7", root)
    assert (root / "VERSION").read_text().strip() == "9.8.7"
    assert vs.problems(root) == []
    openapi = (root / "api/openapi.yaml").read_text()
    assert openapi.startswith("openapi: 3.1.0\ninfo:\n")   # the spec version is not ours
    assert len(openapi) == len(openapi_before)              # only info.version moved (same width)


@pytest.mark.parametrize("tag, ok", [("v{v}", True), ("refs/tags/v{v}", True),
                                     ("v0.0.1", False), ("{v}", False)])
def test_check_tag_refuses_a_tag_that_is_not_the_version(tag, ok):
    tag = tag.format(v=vs.read_version())
    out = subprocess.run([sys.executable, str(SCRIPT), "check-tag", tag],
                         capture_output=True, text=True, check=False)
    assert (out.returncode == 0) is ok, out.stdout + out.stderr


def test_the_release_workflow_runs_the_tag_check():
    wf = (ROOT / ".github/workflows/release-version-guard.yml").read_text(encoding="utf-8")
    assert 'tags: ["v*"]' in wf
    assert "scripts/version_stamps.py check-tag" in wf
    # Metatron's tag publish waits on the same check, so no binaries attach to a wrong tag.
    metatron = (ROOT / ".github/workflows/metatron.yml").read_text(encoding="utf-8")
    assert "scripts/version_stamps.py check-tag" in metatron


def test_the_checks_are_in_p0():
    tiers = (ROOT / "tests/tiers.yaml").read_text(encoding="utf-8")
    p0 = tiers.split("\nP1:")[0]
    for test in ("scripts/tests/test_every_version_stamp_is_the_release.py",
                 "scripts/tests/test_install_pages_name_the_latest_release.py"):
        assert f"- {test}" in p0, f"{test} is not in P0"
