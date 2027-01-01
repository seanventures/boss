#!/usr/bin/env python3
"""THE P0 TIER RUNS IN SHARDS (ci/shard-p0, 2026-12-31).

One p0 job ran every P0 file in ~24m50s against its 25-minute timeout, and every Phase 2-6 PR
adds P0 files, so CI runs the tier as N matrix jobs (.github/workflows/ci.yml `p0-shard`), each
on its own Postgres, behind one aggregate job that keeps the required check name `p0`.

The split is by FILE and deterministic: longest-processing-time first over the recorded
durations (tests/p0-durations.json, seconds per file; a file it does not name weighs the median
of its suite, or 1 s with no data). A shard's cost is its serial suites plus the makespan of its
API files over the API suite's parallel runs inside it (shard_cost): one slow file is a floor. Every file lands in exactly one shard; the
P0 guard engine/tests/test_p0_shards_cover_every_file.py proves it on the real tier, and the
aggregate job checks the shards' own ran.txt files the same way.

    scripts/p0_shards.py split --shard 2/4 --dir OUT --api-shards 3
        rewrite OUT/<suite>.files to shard 2's files (OUT/all.files keeps the whole tier)
    scripts/p0_shards.py api-split --dir OUT --n 3
        OUT/api.files -> OUT/api.shard0..shard2, balanced the same way
    scripts/p0_shards.py slowest --dir OUT [--budget 900 --elapsed S] [--limit 25]
        the slowest tests of a run (its pytest junit XML); exit 1 when elapsed > budget
    scripts/p0_shards.py verify DIR [DIR...]
        the shards' ran.txt files: disjoint, and their union is all.files
    scripts/p0_shards.py durations DIR [DIR...] [--write tests/p0-durations.json]
        per-file seconds from the runs' junit XML (download the p0-logs-* artifacts first)
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DURATIONS = ROOT / "tests" / "p0-durations.json"
#: The suites test-tier.sh writes a <suite>.files list for, in its order.
SUITES = ("engine", "api", "worker", "scripts", "tools", "runner", "web")


def suite_of(path: str) -> str:
    for s, prefix in (("api", "apps/api/tests/"), ("worker", "apps/worker/tests/"),
                      ("scripts", "scripts/tests/"), ("tools", "tools/tests/"),
                      ("runner", "apps/runner/tests/"), ("web", "apps/web/")):
        if path.startswith(prefix):
            return s
    return "engine"


def load_durations(path: Path = DURATIONS) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = data.get("files", data) if isinstance(data, dict) else {}
    return {str(k): float(v) for k, v in files.items() if isinstance(v, (int, float))}


def weights(files: list[str], durations: dict[str, float], api_shards: int = 1) -> dict[str, float]:
    """Each file's expected wall-clock cost inside one shard."""
    medians: dict[str, float] = {}
    for s in SUITES:
        known = [v for k, v in durations.items() if suite_of(k) == s]
        medians[s] = statistics.median(known) if known else 1.0
    out = {}
    for f in files:
        s = suite_of(f)
        w = durations.get(f, medians[s])
        out[f] = w / max(api_shards, 1) if s == "api" else w
    return out


def partition(files: list[str], n: int, weight: dict[str, float] | None = None) -> list[list[str]]:
    """Split `files` into n bins: heaviest first, each into the lightest bin (lowest index on a
    tie). Deterministic for the same input; every file in exactly one bin."""
    if n < 1:
        raise ValueError("n must be >= 1")
    unique = sorted(set(files))
    w = weight or {}
    bins: list[list[str]] = [[] for _ in range(n)]
    load = [0.0] * n
    for f in sorted(unique, key=lambda f: (-w.get(f, 1.0), f)):
        i = min(range(n), key=lambda j: (load[j], j))
        bins[i].append(f)
        load[i] += w.get(f, 1.0)
    return [sorted(b) for b in bins]


def parse_shard(spec: str) -> tuple[int, int]:
    try:
        i, n = (int(x) for x in spec.split("/"))
    except ValueError:
        raise SystemExit(f"--shard wants i/n (1-based), not {spec!r}") from None
    if n < 1 or not 1 <= i <= n:
        raise SystemExit(f"--shard {spec}: need 1 <= i <= n")
    return i, n


def _read(p: Path) -> list[str]:
    try:
        return [x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    except OSError:
        return []


def _write(p: Path, lines: list[str]) -> None:
    p.write_text("".join(f"{x}\n" for x in lines), encoding="utf-8")


def shard_cost(files: list[str], durations: dict[str, float], api_shards: int) -> float:
    """A shard's expected wall time: its serial suites one after another, then its API files
    spread over the API suite's parallel runs (a file never splits, so one slow file is a floor)."""
    w = weights(files, durations)
    serial = sum(w[f] for f in files if suite_of(f) != "api")
    api = [f for f in files if suite_of(f) == "api"]
    bins = partition(api, max(api_shards, 1), w)
    return serial + max((sum(w[f] for f in b) for b in bins), default=0.0)


def partition_tier(files: list[str], n: int, durations: dict[str, float],
                   api_shards: int = 1) -> list[list[str]]:
    """Split a whole tier into n shards: heaviest file first, each into the shard whose cost
    (shard_cost) grows least-high (lowest index on a tie). Deterministic; each file once."""
    if n < 1:
        raise ValueError("n must be >= 1")
    unique = sorted(set(files))
    w = weights(unique, durations)
    bins: list[list[str]] = [[] for _ in range(n)]
    for f in sorted(unique, key=lambda f: (-w[f], f)):
        costs = [shard_cost(b + [f], durations, api_shards) for b in bins]
        i = min(range(n), key=lambda j: (costs[j], len(bins[j]), j))
        bins[i].append(f)
    return [sorted(b) for b in bins]


def split(out: Path, i: int, n: int, api_shards: int, durations: dict[str, float]) -> list[str]:
    lists = {s: _read(out / f"{s}.files") for s in SUITES}
    every = sorted({f for fs in lists.values() for f in fs})
    _write(out / "all.files", every)
    mine = set(partition_tier(every, n, durations, api_shards)[i - 1])
    for s, fs in lists.items():
        _write(out / f"{s}.files", [f for f in fs if f in mine])
    (out / "shard.txt").write_text(f"{i}/{n}\n", encoding="utf-8")
    return sorted(mine)


def api_split(out: Path, n: int, durations: dict[str, float]) -> None:
    files = _read(out / "api.files")
    for j, b in enumerate(partition(files, n, weights(files, durations))):
        _write(out / f"api.shard{j}", b)


def junit_cases(dirs: list[Path]) -> list[tuple[str, str, float]]:
    """(file, test id, seconds) for every testcase in the dirs' *.xml (pytest --junit-xml)."""
    out = []
    for d in dirs:
        # pytest's classname is relative to its rootdir (engine/ has its own: "tests.test_x"), so
        # it is matched against the files the run took (<suite>.files), by path suffix.
        known = sorted({f for p in d.glob("*.files") for f in _read(p)})
        for x in sorted(d.rglob("*.xml")):
            try:
                tree = ET.parse(x)
            except (ET.ParseError, OSError):
                continue
            for tc in tree.iter("testcase"):
                cls, name = tc.get("classname") or "", tc.get("name") or ""
                t = float(tc.get("time") or 0)
                f = tc.get("file") or _file_of(cls, known)
                out.append((f, f"{f}::{name}" if f else f"{cls}::{name}", t))
    return out


def _file_of(classname: str, known: list[str] = ()) -> str:
    # The dotted module path plus any class: tests.test_x.TestY -> .../tests/test_x.py.
    parts = [p for p in classname.split(".") if p]
    for k in range(len(parts), 0, -1):
        cand = "/".join(parts[:k]) + ".py"
        hits = [f for f in known if f == cand or f.endswith("/" + cand)]
        if len(hits) == 1:
            return hits[0]
        if (ROOT / cand).is_file():
            return cand
    return ""


def per_file(dirs: list[Path]) -> dict[str, float]:
    total: dict[str, float] = {}
    for f, _, t in junit_cases(dirs):
        if f:
            total[f] = total.get(f, 0.0) + t
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("split")
    sp.add_argument("--shard", required=True)
    sp.add_argument("--dir", required=True, type=Path)
    sp.add_argument("--api-shards", type=int, default=1)
    sp.add_argument("--durations", type=Path, default=DURATIONS)
    ap_ = sub.add_parser("api-split")
    ap_.add_argument("--dir", required=True, type=Path)
    ap_.add_argument("--n", required=True, type=int)
    ap_.add_argument("--durations", type=Path, default=DURATIONS)
    sl = sub.add_parser("slowest")
    sl.add_argument("--dir", required=True, type=Path)
    sl.add_argument("--limit", type=int, default=25)
    sl.add_argument("--budget", type=int)
    sl.add_argument("--elapsed", type=int)
    vf = sub.add_parser("verify")
    vf.add_argument("dirs", nargs="+", type=Path)
    vf.add_argument("--shards", type=int, help="how many shard directories there must be")
    du = sub.add_parser("durations")
    du.add_argument("dirs", nargs="+", type=Path)
    du.add_argument("--write", type=Path)
    a = ap.parse_args(argv)

    if a.cmd == "split":
        i, n = parse_shard(a.shard)
        mine = split(a.dir, i, n, a.api_shards, load_durations(a.durations))
        print(f"shard {i}/{n}: {len(mine)} of {len(_read(a.dir / 'all.files'))} files",
              file=sys.stderr)
        return 0
    if a.cmd == "api-split":
        api_split(a.dir, max(a.n, 1), load_durations(a.durations))
        return 0
    if a.cmd == "slowest":
        over = a.budget is not None and a.elapsed is not None and a.elapsed > a.budget
        cases = sorted(junit_cases([a.dir]), key=lambda c: -c[2])[: a.limit]
        files = sorted(per_file([a.dir]).items(), key=lambda kv: -kv[1])[: a.limit]
        if over:
            print(f"::error::this P0 shard took {a.elapsed}s, over its {a.budget}s budget: "
                  "rebalance (scripts/p0_shards.py durations, then commit tests/p0-durations.json),"
                  " add a shard, or make the slowest tests below faster")
        print(f"== the {len(files)} slowest files")
        for f, t in files:
            print(f"  {t:8.1f}s  {f}")
        print(f"== the {len(cases)} slowest tests")
        for _, tid, t in cases:
            print(f"  {t:8.1f}s  {tid}")
        return 1 if over else 0
    if a.cmd == "verify":
        problems: list[str] = []
        if a.shards is not None and len(a.dirs) != a.shards:
            problems.append(f"{len(a.dirs)} shard outputs, expected {a.shards}")
        alls = {tuple(_read(d / "all.files")) for d in a.dirs}
        if len(alls) != 1:
            problems.append("the shards disagree on the whole tier (all.files differs)")
        every = set(next(iter(alls), ()))
        seen: dict[str, Path] = {}
        for d in a.dirs:
            for f in _read(d / "ran.txt"):
                if f in seen:
                    problems.append(f"{f} ran in two shards ({seen[f].name}, {d.name})")
                seen[f] = d
        problems += [f"{f} ran in no shard" for f in sorted(every - set(seen))]
        problems += [f"{f} ran but is not in the tier" for f in sorted(set(seen) - every)]
        for p in problems:
            print(f"::error::P0 shards: {p}")
        print(f"P0 shards: {len(a.dirs)} shards, {len(seen)} files, {len(every)} in the tier, "
              f"{len(problems)} problems")
        return 1 if problems else 0
    if a.cmd == "durations":
        data = {k: round(v, 1) for k, v in sorted(per_file(a.dirs).items())}
        text = json.dumps({"_doc": "seconds per P0 test file, from CI's junit XML: "
                           "scripts/p0_shards.py durations <p0-logs dirs> --write "
                           "tests/p0-durations.json", "files": data}, indent=1) + "\n"
        if a.write:
            a.write.write_text(text, encoding="utf-8")
            print(f"wrote {len(data)} files to {a.write}")
        else:
            sys.stdout.write(text)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
