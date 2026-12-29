#!/usr/bin/env python3
"""EVERY TEST FILE RUNS SOMEWHERE (test/no-orphan-tests, 2026-12-29).

test_every_built_in_template_validates_and_is_complete lived in engine/tests/templates/, a
subdirectory no tier collected (scripts/test-tier.sh listed only a suite's top level, and
tests/tiers.yaml named nothing there), so it never ran and a broken template shipped to main.
Over a hundred other files sat in the same blind spots: suite subdirectories, tools/tests,
apps/runner/tests, the e2e harness's selftest, the Go sandbox service, two packages.

A test file is COVERED when one of these runs it:
  * tests/tiers.yaml names it (P0, P1 or `security:`), or a known-failures baseline does;
  * scripts/test-tier.sh P2 collects it: every test file under a suite directory
    (scripts/known_failures.SUITES, subdirectories included, `fixtures/` excluded);
  * tests/untiered.yaml `elsewhere:` names a job that runs it, and that job's file says how;
  * tests/untiered.yaml `excluded:` names it on purpose, with the reason.

    python3 scripts/tier_coverage.py          list every uncovered file (exit 1 when any)
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import known_failures as kf  # noqa: E402

ALLOWLIST = Path("tests") / "untiered.yaml"

#: What a test file is called: pytest's test_*.py / *_test.py, vitest/node's *.test.* and
#: *.spec.*, Go's *_test.go.
TEST_FILE = re.compile(
    r"(^|/)(test_[^/]*\.py|[^/]*_test\.py|[^/]*\.(test|spec)\.(ts|tsx|js|jsx|mjs|cjs)|[^/]*_test\.go)$")


def test_files(root: Path = ROOT) -> list[str]:
    """Every tracked test file, repository-relative."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    return sorted(p for p in out.decode().split("\0") if p and TEST_FILE.search(p)
                  and (root / p).is_file())


def tiered(root: Path = ROOT) -> set[str]:
    """The files tests/tiers.yaml names (P0, P1, security) or a baseline names."""
    import yaml

    data = yaml.safe_load((root / "tests" / "tiers.yaml").read_text(encoding="utf-8")) or {}
    names: set[str] = set(kf.security_files(root))
    for tier in ("P0", "P1"):
        for suite, files in (data.get(tier) or {}).items():
            # `release:` lists commands, not files: they never match a test file's path.
            names.update(f for f in files or [] if isinstance(f, str))
    names.update(e.file for b in kf.load_all(root).values() for e in b.values())
    return names


def collected_by_p2(root: Path = ROOT) -> set[str]:
    return {f for s in kf.SUITES for f in kf.suite_files(s, root)}


def load_allowlist(root: Path = ROOT) -> tuple[list[dict], list[dict], list[str]]:
    """(elsewhere, excluded, problems). Every entry needs a path and a why; an `elsewhere` entry
    names its job's file and a `runs` string that file must contain."""
    import yaml

    data = yaml.safe_load((root / ALLOWLIST).read_text(encoding="utf-8")) or {}
    problems: list[str] = []
    elsewhere = data.get("elsewhere") or []
    excluded = data.get("excluded") or []
    for kind, entries in (("elsewhere", elsewhere), ("excluded", excluded)):
        for e in entries:
            if not isinstance(e, dict) or not e.get("path") or not str(e.get("why") or "").strip():
                problems.append(f"{ALLOWLIST} {kind}: every entry needs a path and a why: {e!r}")
    for e in elsewhere + [x for x in excluded if isinstance(x, dict) and (x.get("job") or x.get("runs"))]:
        if not isinstance(e, dict) or not e.get("path"):
            continue
        job, runs = e.get("job"), e.get("runs")
        if not job or not runs:
            problems.append(f"{ALLOWLIST} elsewhere {e.get('path')}: needs `job` and `runs`")
            continue
        jf = root / job
        if not jf.is_file():
            problems.append(f"{ALLOWLIST} elsewhere {e['path']}: {job} does not exist")
        elif runs not in jf.read_text(encoding="utf-8"):
            problems.append(f"{ALLOWLIST} elsewhere {e['path']}: {job} no longer runs `{runs}`")
    return elsewhere, excluded, problems


def _matches(path: str, entry: dict) -> bool:
    p = entry["path"]
    return path == p or (p.endswith("/") and path.startswith(p))


def check(root: Path = ROOT) -> tuple[list[str], list[str]]:
    """(uncovered files, problems with the allowlist itself)."""
    elsewhere, excluded, problems = load_allowlist(root)
    files = test_files(root)
    covered = tiered(root) | collected_by_p2(root)
    entries = elsewhere + excluded
    for e in entries:
        if isinstance(e, dict) and e.get("path") and not any(_matches(f, e) for f in files):
            problems.append(f"{ALLOWLIST}: {e['path']} names no test file any more: delete it")
    for f in sorted(covered & set(files)):
        for e in excluded:
            if isinstance(e, dict) and e.get("path") == f:
                problems.append(f"{ALLOWLIST} excluded {f}: a tier runs it now: delete the entry")
    uncovered = [f for f in files if f not in covered
                 and not any(isinstance(e, dict) and e.get("path") and _matches(f, e) for e in entries)]
    return uncovered, problems


def main() -> int:
    uncovered, problems = check()
    for p in problems:
        print(f"PROBLEM: {p}")
    for f in uncovered:
        print(f"RUNS NOWHERE: {f}")
    print(f"tier_coverage: {len(test_files())} test files, {len(uncovered)} run nowhere, "
          f"{len(problems)} allowlist problems")
    return 1 if uncovered or problems else 0


if __name__ == "__main__":
    sys.exit(main())
