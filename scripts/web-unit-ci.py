#!/usr/bin/env python3
"""The web unit suite as CI runs it: every file, and a quarantine that can only shrink.

    python3 scripts/web-unit-ci.py              run the whole suite (apps/web, vitest) and judge it
    python3 scripts/web-unit-ci.py --only-quarantined
                                                run just the quarantined files: each must fail
    python3 scripts/web-unit-ci.py --shard 2/6 --out DIR
                                                one shard (vitest --shard): judge what it ran,
                                                write DIR/results.json, DIR/vitest.json, DIR/slowest.txt
    python3 scripts/web-unit-ci.py --judge DIR [DIR...] [--shards N]
                                                CI's aggregate `web` check: the shards ran every web
                                                test file exactly once, and the whole judge on the union

The quarantine is the web suite's known-failures baseline (tests/known-failures/web.txt,
scripts/known_failures.py: BOSSAPP-1429): the files that fail on main, each with its ticket, owner,
date and reason. The run FAILS when:
  * a file fails that is not in the quarantine (a new failure), or
  * a quarantined file passes (it was fixed: delete its line, so the list only shrinks), or
  * a quarantined file no longer exists, or
  * a security guard (tests/tiers.yaml `security:`) fails — listed or not.
Nothing is hidden: every quarantined failure is printed with its ticket on every run.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps" / "web"
QUARANTINE = ROOT / "tests" / "known-failures" / "web.txt"
sys.path.insert(0, str(ROOT / "scripts"))
import known_failures as kf  # noqa: E402

#: How the baseline names a web file (repository-relative) vs how vitest does (under apps/web).
PREFIX = "apps/web/"
#: vitest's default include (apps/web has no vitest config): *.test.* / *.spec.* in js/ts(x).
TEST_FILE = re.compile(r"\.(test|spec)\.(c|m)?[jt]sx?$")


def web_test_files(root: Path = ROOT) -> list[str]:
    """Every tracked web test file, under apps/web (what the unsharded run collects)."""
    out = subprocess.run(["git", "ls-files", "-z", "apps/web"], cwd=root, capture_output=True,
                         check=True).stdout.decode()
    return sorted(p[len(PREFIX):] for p in out.split("\0")
                  if p and TEST_FILE.search(p) and "/node_modules/" not in p)


def read_quarantine(root: Path = ROOT) -> dict[str, dict[str, str]]:
    """{file under apps/web: {ticket, owner, since, reason}}. Raises ValueError on a malformed
    line (scripts/known_failures.load names it)."""
    return {e.id[len(PREFIX):]: {"ticket": e.ticket, "owner": e.owner, "since": e.since,
                                 "reason": e.reason}
            for e in kf.load("web", root).values()}


def web_security_files(root: Path = ROOT) -> set[str]:
    return {f[len(PREFIX):] for f in kf.security_files(root) if f.startswith(PREFIX)}


def run_vitest(files: list[str], shard: str | None = None,
               keep: Path | None = None) -> dict[str, str]:
    """{file under apps/web: 'passed' | 'failed'} from vitest's JSON report (kept at `keep`)."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "vitest.json"
        cmd = ["npx", "vitest", "run", "--reporter=dot", "--reporter=json",
               f"--outputFile.json={report}", *([f"--shard={shard}"] if shard else []), *files]
        subprocess.run(cmd, cwd=WEB, check=False)
        if not report.exists():
            raise SystemExit("web-unit-ci: vitest wrote no JSON report (did it start at all?)")
        text = report.read_text(encoding="utf-8")
        if keep is not None:
            keep.write_text(text, encoding="utf-8")
        data = json.loads(text)
    return results_of(data)


def results_of(data: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for suite in data.get("testResults") or []:
        name = Path(suite["name"]).resolve()
        try:
            rel = name.relative_to(WEB.resolve()).as_posix()
        except ValueError:
            rel = str(name)
        failed = suite.get("status") == "failed" or any(
            a.get("status") == "failed" for a in suite.get("assertionResults") or [])
        out[rel] = "failed" if failed else "passed"
    return out


def slowest(data: dict, limit: int = 25) -> list[str]:
    """The slowest files (wall, from the report's start/end) and tests of a vitest JSON report."""
    files, tests = [], []
    for suite in data.get("testResults") or []:
        name = Path(suite["name"]).as_posix().split("/apps/web/", 1)[-1]
        if suite.get("startTime") is not None and suite.get("endTime") is not None:
            files.append(((suite["endTime"] - suite["startTime"]) / 1000, name))
        for a in suite.get("assertionResults") or []:
            tests.append(((a.get("duration") or 0) / 1000, f"{name} > {a.get('fullName')}"))
    lines = [f"== the {min(limit, len(files))} slowest files (s)"]
    lines += [f"  {t:8.1f}  {n}" for t, n in sorted(files, reverse=True)[:limit]]
    lines += [f"== the {min(limit, len(tests))} slowest tests (s)"]
    lines += [f"  {t:8.1f}  {n}" for t, n in sorted(tests, reverse=True)[:limit]]
    return lines


def judge(results: dict[str, str], quarantine: dict[str, dict[str, str]],
          security: set[str] | None = None, partial: bool = False) -> list[str]:
    """Every reason the run fails, as sentences. `partial` (one shard): only what that shard's
    own results can show; the aggregate judges the union (a file that ran nowhere, a gone one)."""
    problems = []
    failing = {f for f, s in results.items() if s == "failed"}
    security = web_security_files() if security is None else security
    for f in sorted(failing & security):
        problems.append(f"SECURITY GUARD RED: {f} (a security guard is fixed, never baselined)")
    for f in sorted(failing - set(quarantine) - security):
        problems.append(f"NEW FAILURE: {f} (not in tests/known-failures/web.txt)")
    for f, q in sorted(quarantine.items()):
        if partial and f not in results:
            continue
        if not (WEB / f).exists():
            problems.append(f"QUARANTINED FILE IS GONE: {f} ({q['ticket']}): delete its line")
        elif results.get(f) == "passed":
            problems.append(f"QUARANTINED FILE NOW PASSES: {f} ({q['ticket']}): delete its line")
        elif f not in results:
            problems.append(f"QUARANTINED FILE DID NOT RUN: {f} ({q['ticket']})")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only-quarantined", action="store_true")
    ap.add_argument("--shard", help="i/n: run vitest's shard i of n only")
    ap.add_argument("--out", type=Path, help="with --shard: where the shard's reports go")
    ap.add_argument("--judge", nargs="+", type=Path, metavar="DIR",
                    help="judge the union of the shards' DIR/results.json")
    ap.add_argument("--shards", type=int, help="with --judge: how many shards there must be")
    args = ap.parse_args(argv)
    quarantine = read_quarantine()
    if args.judge:
        return judge_shards(args.judge, quarantine, args.shards)
    if args.only_quarantined and not quarantine:
        print("web-unit-ci: 0 quarantined files (nothing to check)")
        return 0
    files = sorted(quarantine) if args.only_quarantined else []
    if args.shard and args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    keep = args.out / "vitest.json" if args.shard and args.out else None
    results = run_vitest(files, shard=args.shard, keep=keep)
    if keep is not None:
        lines = slowest(json.loads(keep.read_text(encoding="utf-8")))
        (args.out / "slowest.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
    if not results:
        print("web-unit-ci: no test file ran", file=sys.stderr)
        return 1
    failing = sorted(f for f, s in results.items() if s == "failed")
    # ONE visible retry for an UNEXPECTED failure. The whole suite is 9,000 tests on a loaded
    # runner, and a 5 s per-test timeout trips there on files that pass alone in seconds
    # (tests/control-plane-visible.test.ts, 2026-11-10). A new failure that also fails alone is
    # real and still fails the job; a file that passes its retry is reported as FLAKY, never
    # hidden. Quarantined files get no retry: they are expected to fail.
    # A security guard gets no retry: a red one is red (BOSSAPP-1429).
    guards = web_security_files()
    unexpected = [f for f in failing if f not in quarantine and f not in guards
                  and (WEB / f).exists()]
    if unexpected and not args.only_quarantined:
        print(f"\nweb-unit-ci: retrying {len(unexpected)} unexpected failure(s) alone: "
              + ", ".join(unexpected))
        retry = run_vitest(unexpected)
        for f, status in retry.items():
            if f in unexpected and status == "passed":
                print(f"  FLAKY: {f} failed in the full run and passed alone")
                results[f] = "passed"
        failing = sorted(f for f, s in results.items() if s == "failed")
    print(f"\nweb-unit-ci: {len(results)} files ran, {len(failing)} failed, "
          f"{len(quarantine)} quarantined")
    for f in failing:
        q = quarantine.get(f)
        if q:
            print(f"  quarantined  {f}  [{q['ticket']}] {q['reason']}")
    problems = judge(results, quarantine, partial=bool(args.shard))
    if args.shard and args.out:
        (args.out / "results.json").write_text(json.dumps(results, indent=0, sort_keys=True),
                                               encoding="utf-8")
    for p in problems:
        print(f"  {p}")
    print("web-unit-ci: " + ("FAIL" if problems else "PASS (only quarantined files failed)"))
    return 1 if problems else 0


def judge_shards(dirs: list[Path], quarantine: dict[str, dict[str, str]],
                 shards: int | None = None, expected: list[str] | None = None) -> int:
    """The aggregate: every web test file ran in exactly one shard, and the union is judged
    whole (a quarantined file that ran nowhere, or is gone, fails here)."""
    problems: list[str] = []
    if shards is not None and len(dirs) != shards:
        problems.append(f"{len(dirs)} shard results, expected {shards}")
    merged: dict[str, str] = {}
    where: dict[str, str] = {}
    for d in dirs:
        try:
            part = json.loads((d / "results.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append(f"{d.name}: no results.json (the shard did not finish)")
            continue
        for f, status in part.items():
            if f in where:
                problems.append(f"{f} ran in two shards ({where[f]}, {d.name})")
            where[f] = d.name
            merged[f] = "failed" if "failed" in (status, merged.get(f)) else status
    expected = web_test_files() if expected is None else expected
    problems += [f"RAN IN NO SHARD: {f}" for f in sorted(set(expected) - set(merged))]
    problems += judge(merged, quarantine)
    print(f"web-unit-ci: {len(dirs)} shards, {len(merged)} files ran, {len(expected)} web test "
          f"files, {sum(s == 'failed' for s in merged.values())} failed")
    for p in problems:
        print(f"  {p}")
    print("web-unit-ci: " + ("FAIL" if problems else "PASS"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
