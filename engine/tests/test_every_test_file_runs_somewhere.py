"""EVERY TEST FILE RUNS SOMEWHERE (test/no-orphan-tests, 2026-12-29).

test_every_built_in_template_validates_and_is_complete sat in engine/tests/templates/, which no
tier collected: tests/tiers.yaml did not name it and scripts/test-tier.sh P2 listed only a suite's
top level. It never ran, and a broken template shipped to main. 170 files sat in the same blind
spots. This guard fails on any test file that no tier, no CI job and no reasoned entry in
tests/untiered.yaml covers (scripts/tier_coverage.py)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import known_failures as kf  # noqa: E402
import tier_coverage as tc  # noqa: E402


def test_every_test_file_runs_in_some_tier_or_job():
    uncovered, problems = tc.check(ROOT)
    assert not problems, "tests/untiered.yaml:\n" + "\n".join(problems)
    assert not uncovered, (
        f"{len(uncovered)} test file(s) run nowhere: put each in a tier (tests/tiers.yaml), under a "
        "suite directory P2 collects, or in tests/untiered.yaml with the reason:\n"
        + "\n".join(uncovered))


def test_a_suite_subdirectory_is_collected():
    """The class that hid the template guard: a file below a suite's top level."""
    engine = kf.suite_files("engine", ROOT)
    assert "engine/tests/templates/test_template_validator.py" in engine
    assert not [f for f in engine if "/fixtures/" in f], "fixture trees are not a suite's tests"


def test_the_template_guard_is_in_p0():
    import yaml

    p0 = yaml.safe_load((ROOT / "tests" / "tiers.yaml").read_text(encoding="utf-8"))["P0"]
    assert "engine/tests/templates/test_template_validator.py" in p0["engine"]


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


BASE = {
    "tests/tiers.yaml": "P0:\n  engine:\n    - engine/tests/test_a.py\nsecurity: []\n",
    "engine/tests/test_a.py": "def test_a(): pass\n",
    "engine/tests/sub/test_b.py": "def test_b(): pass\n",
    ".github/workflows/ci.yml": "run: make go-test\n",
}


@pytest.mark.parametrize("extra, uncovered, problem", [
    ({}, [], None),
    ({"tools2/tests/test_orphan.py": "x"}, ["tools2/tests/test_orphan.py"], None),
    ({"tools2/tests/test_orphan.py": "x",
      "tests/untiered.yaml": "excluded:\n  - path: tools2/tests/\n    why: nothing\n"}, [], None),
    ({"svc/x_test.go": "x",
      "tests/untiered.yaml": "elsewhere:\n  - path: svc/\n    job: .github/workflows/ci.yml\n"
                             "    runs: make go-test\n    why: go job\n"}, [], None),
    ({"svc/x_test.go": "x",
      "tests/untiered.yaml": "elsewhere:\n  - path: svc/\n    job: .github/workflows/ci.yml\n"
                             "    runs: go vet\n    why: go job\n"}, [], "no longer runs"),
    ({"tests/untiered.yaml": "excluded:\n  - path: gone/\n    why: old\n"}, [], "names no test file"),
    ({"x/test_y.py": "x", "tests/untiered.yaml": "excluded:\n  - path: x/test_y.py\n"},
     [], "needs a path and a why"),
])
def test_the_guard_catches_each_way_a_file_goes_missing(tmp_path, extra, uncovered, problem):
    root = _repo(tmp_path, {**BASE, "tests/untiered.yaml": "{}\n", **extra})
    got, problems = tc.check(root)
    assert got == uncovered
    if problem:
        assert any(problem in p for p in problems), problems
    else:
        assert not problems, problems
