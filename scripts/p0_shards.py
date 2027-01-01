#!/usr/bin/env python3
"""THE P0 TIER RUNS IN SHARDS (ci/shard-p0, 2026-12-31).

One p0 job ran every P0 file in ~24m50s against its 25-minute timeout, and every Phase 2-6 PR
adds P0 files, so CI runs the tier as N matrix jobs (.github/workflows/ci.yml `p0-shard`), each
on its own Postgres, behind one aggregate job that keeps the required check name `p0`.

The split is deterministic, longest-processing-time first over the recorded durations
(tests/p0-durations.json: seconds per file, and per test for the slow files; a file it does not
name weighs the median of its suite, or 1 s with no data). Its UNITS are files, except that a
file recorded over SPLIT_OVER seconds is cut BY TEST into parts (`<file>::part=k/m`): every
shard that holds a part of it collects the whole file and keeps only its part's tests
(scripts/pytest_p0_parts.py assigns the collected node ids the same way in every shard), so each
test runs exactly once. A file a known-failures baseline names is never cut (its lines are
judged where the whole file runs). A shard's cost is its serial suites plus the makespan of its
API files over the API suite's parallel runs inside it (shard_cost).

The P0 guard engine/tests/test_p0_shards_cover_every_file.py proves the cover on the real tier
and at node level, and the aggregate job checks the shards' own units.txt files.

    scripts/p0_shards.py split --shard 2/4 --dir OUT --api-shards 3
        rewrite OUT/<suite>.files to shard 2's files, OUT/parts.json to its parts
        (OUT/all.files and OUT/all.units keep the whole tier, OUT/units.txt the shard's)
    scripts/p0_shards.py units --dir OUT
        the whole tier's units (what the shards must add up to)
    scripts/p0_shards.py api-split --dir OUT --n 3
        OUT/api.files -> OUT/api.shard0..shard2, balanced the same way
    scripts/p0_shards.py slowest --dir OUT [--budget 900 --elapsed S] [--limit 25]
        the slowest tests of a run (its pytest junit XML); exit 1 when elapsed > budget
    scripts/p0_shards.py verify DIR [DIR...] [--shards N]
        the shards' units.txt files: disjoint, and their union is all.units
    scripts/p0_shards.py durations DIR [DIR...] [--write tests/p0-durations.json]
        seconds per file and per test from the runs' junit XML (the p0-logs-* artifacts)
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DURATIONS = ROOT / "tests" / "p0-durations.json"
#: A file recorded slower than this is cut by test into ceil(seconds / SPLIT_OVER) parts.
SPLIT_OVER = 180.0
#: Per-test seconds are kept for files at least this slow (the ones that may be cut).
KEEP_TESTS_OVER = 60.0
#: The suites test-tier.sh writes a <suite>.files list for, in its order.
SUITES = ("engine", "api", "worker", "scripts", "tools", "runner", "web")
PART = "::part="


def suite_of(path: str) -> str:
    for s, prefix in (("api", "apps/api/tests/"), ("worker", "apps/worker/tests/"),
                      ("scripts", "scripts/tests/"), ("tools", "tools/tests/"),
                      ("runner", "apps/runner/tests/"), ("web", "apps/web/")):
        if path.startswith(prefix):
            return s
    return "engine"


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_durations(path: Path = DURATIONS) -> dict[str, float]:
    data = _load(path)
    files = data.get("files", data)
    return {str(k): float(v) for k, v in files.items() if isinstance(v, (int, float))}


def load_test_durations(path: Path = DURATIONS) -> dict[str, float]:
    tests = _load(path).get("tests") or {}
    return {str(k): float(v) for k, v in tests.items() if isinstance(v, (int, float))}


def weights(files: list[str], durations: dict[str, float], api_shards: int = 1) -> dict[str, float]:
    """Each file's expected cost (an API file's over `api_shards` parallel runs)."""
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


def file_of_unit(unit: str) -> str:
    return unit.split(PART, 1)[0]


def part_of_unit(unit: str) -> tuple[int, int] | None:
    if PART not in unit:
        return None
    k, m = unit.split(PART, 1)[1].split("/")
    return int(k), int(m)


def plan_units(files: list[str], durations: dict[str, float], tests: dict[str, float],
               *, keep_whole: set[str] = frozenset(), split_over: float = SPLIT_OVER
               ) -> dict[str, float]:
    """{unit: seconds}: each file, or, for a file recorded over `split_over` seconds with its
    tests recorded, its parts (no more parts than recorded tests). Web files and files in
    `keep_whole` (a baseline names them) are never cut."""
    w = weights(sorted(set(files)), durations)
    out: dict[str, float] = {}
    for f in sorted(set(files)):
        recorded = [k for k in tests if k.startswith(f + "::")]
        m = min(math.ceil(w[f] / split_over), len(recorded)) if w[f] > split_over else 1
        if m < 2 or f in keep_whole or suite_of(f) == "web":
            out[f] = w[f]
            continue
        for k in range(1, m + 1):
            out[f"{f}{PART}{k}/{m}"] = w[f] / m
    return out


def shard_cost(units: list[str] | dict[str, float], durations: dict[str, float],
               api_shards: int, unit_weight: dict[str, float] | None = None) -> float:
    """A shard's expected wall time: its serial suites one after another, then its API files
    spread over the API suite's parallel runs (a file's parts in one shard run as one file)."""
    if unit_weight is None:
        unit_weight = weights([file_of_unit(u) for u in units], durations)
        unit_weight = {u: unit_weight[file_of_unit(u)] for u in units}
    per_file: dict[str, float] = {}
    for u in units:
        per_file[file_of_unit(u)] = per_file.get(file_of_unit(u), 0.0) + unit_weight[u]
    serial = sum(v for f, v in per_file.items() if suite_of(f) != "api")
    api = {f: v for f, v in per_file.items() if suite_of(f) == "api"}
    bins = partition(list(api), max(api_shards, 1), api)
    return serial + max((sum(api[f] for f in b) for b in bins), default=0.0)


def partition_tier(files: list[str], n: int, durations: dict[str, float],
                   api_shards: int = 1, unit_weight: dict[str, float] | None = None
                   ) -> list[list[str]]:
    """Split a whole tier's units (`files`, or the keys of `unit_weight`) into n shards:
    heaviest first, each into the shard whose cost (shard_cost) grows least (the emptier, then
    the lower index, on a tie). Deterministic; each unit once."""
    if n < 1:
        raise ValueError("n must be >= 1")
    if unit_weight is None:
        unit_weight = weights(sorted(set(files)), durations)
    unique = sorted(set(unit_weight))
    bins: list[list[str]] = [[] for _ in range(n)]
    for u in sorted(unique, key=lambda u: (-unit_weight[u], u)):
        costs = [shard_cost(b + [u], durations, api_shards, unit_weight) for b in bins]
        i = min(range(n), key=lambda j: (costs[j], len(bins[j]), j))
        bins[i].append(u)
    return [sorted(b) for b in bins]


def assign_nodes(nodeids: list[str], m: int, tests: dict[str, float]) -> dict[str, int]:
    """{node id: part 1..m} for one file's collected tests: heaviest first into the lightest
    part (a test with no recorded time weighs the file's median). Every shard collects the same
    node ids, so every shard computes the same assignment: each test in exactly one part."""
    known = [tests[n] for n in nodeids if n in tests]
    default = statistics.median(known) if known else 1.0
    w = {n: tests.get(n, default) for n in nodeids}
    load = [0.0] * m
    out: dict[str, int] = {}
    for n in sorted(set(nodeids), key=lambda n: (-w[n], n)):
        j = min(range(m), key=lambda j: (load[j], j))
        out[n] = j + 1
        load[j] += w[n]
    return out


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


def _baselined() -> set[str]:
    sys.path.insert(0, str(ROOT / "scripts"))
    import known_failures as kf

    return {e.file for b in kf.load_all().values() for e in b.values()}


def tier_units(out: Path, durations_path: Path = DURATIONS) -> dict[str, float]:
    every = sorted({f for s in SUITES for f in _read(out / f"{s}.files")})
    return plan_units(every, load_durations(durations_path), load_test_durations(durations_path),
                      keep_whole=_baselined())


def split(out: Path, i: int, n: int, api_shards: int, durations_path: Path = DURATIONS
          ) -> list[str]:
    lists = {s: _read(out / f"{s}.files") for s in SUITES}
    every = sorted({f for fs in lists.values() for f in fs})
    units = tier_units(out, durations_path)
    _write(out / "all.files", every)
    _write(out / "all.units", sorted(units))
    mine = partition_tier([], n, load_durations(durations_path), api_shards, units)[i - 1]
    _write(out / "units.txt", mine)
    files = {file_of_unit(u) for u in mine}
    for s, fs in lists.items():
        _write(out / f"{s}.files", [f for f in fs if f in files])
    tests = load_test_durations(durations_path)
    parts: dict[str, dict] = {}
    for u in mine:
        p = part_of_unit(u)
        if p:
            f = file_of_unit(u)
            e = parts.setdefault(f, {"of": p[1], "keep": [], "tests": {
                k: v for k, v in tests.items() if k.startswith(f + "::")}})
            e["keep"].append(p[0])
    (out / "parts.json").write_text(json.dumps(parts, indent=1, sort_keys=True) + "\n",
                                    encoding="utf-8")
    (out / "shard.txt").write_text(f"{i}/{n}\n", encoding="utf-8")
    return mine


def api_split(out: Path, n: int, durations: dict[str, float]) -> None:
    files = _read(out / "api.files")
    w = weights(files, durations)
    # A cut file weighs only the parts this shard runs.
    for f, e in (_load(out / "parts.json") or {}).items():
        if f in w:
            w[f] *= len(e.get("keep") or []) / max(int(e.get("of") or 1), 1)
    for j, b in enumerate(partition(files, n, w)):
        _write(out / f"api.shard{j}", b)


def junit_cases(dirs: list[Path]) -> list[tuple[str, str, float]]:
    """(file, test id, seconds) for every testcase in the dirs' *.xml (pytest --junit-xml).
    The test id is `<file>::[Class::]name`, the key scripts/pytest_p0_parts.py looks up."""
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
                f, rest = _file_of(cls, known)
                tid = "::".join([f or cls, *rest, name])
                out.append((f, tid, t))
    return out


def _file_of(classname: str, known: list[str] = ()) -> tuple[str, list[str]]:
    # The dotted module path plus any class: tests.test_x.TestY -> (.../tests/test_x.py, [TestY]).
    parts = [p for p in classname.split(".") if p]
    for k in range(len(parts), 0, -1):
        cand = "/".join(parts[:k]) + ".py"
        hits = [f for f in known if f == cand or f.endswith("/" + cand)]
        if len(hits) == 1:
            return hits[0], parts[k:]
        if (ROOT / cand).is_file():
            return cand, parts[k:]
    return "", []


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
    un = sub.add_parser("units")
    un.add_argument("--dir", required=True, type=Path)
    un.add_argument("--durations", type=Path, default=DURATIONS)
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
        mine = split(a.dir, i, n, a.api_shards, a.durations)
        print(f"shard {i}/{n}: {len(mine)} of {len(_read(a.dir / 'all.units'))} units",
              file=sys.stderr)
        return 0
    if a.cmd == "units":
        print("\n".join(sorted(tier_units(a.dir, a.durations))))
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
        alls = {tuple(_read(d / "all.units")) for d in a.dirs}
        if len(alls) != 1:
            problems.append("the shards disagree on the whole tier (all.units differs)")
        every = set(next(iter(alls), ()))
        seen: dict[str, Path] = {}
        for d in a.dirs:
            for u in _read(d / "units.txt"):
                if u in seen:
                    problems.append(f"{u} ran in two shards ({seen[u].name}, {d.name})")
                seen[u] = d
            ran = set(_read(d / "ran.txt"))
            took = {file_of_unit(u) for u in _read(d / "units.txt")}
            problems += [f"{d.name}: {f} was its to run but did not" for f in sorted(took - ran)]
        problems += [f"{u} ran in no shard" for u in sorted(every - set(seen))]
        problems += [f"{u} ran but is not in the tier" for u in sorted(set(seen) - every)]
        for p in problems:
            print(f"::error::P0 shards: {p}")
        print(f"P0 shards: {len(a.dirs)} shards, {len(seen)} units, {len(every)} in the tier, "
              f"{len(problems)} problems")
        return 1 if problems else 0
    if a.cmd == "durations":
        cases = junit_cases(a.dirs)
        files: dict[str, float] = {}
        for f, _, t in cases:
            if f:
                files[f] = files.get(f, 0.0) + t
        tests = {tid: round(t, 2) for f, tid, t in sorted(cases, key=lambda c: c[1])
                 if f and files[f] >= KEEP_TESTS_OVER}
        text = json.dumps({"_doc": "seconds per P0 test file (and per test for files over "
                           f"{KEEP_TESTS_OVER:.0f} s), from CI's junit XML: scripts/p0_shards.py "
                           "durations <p0-logs dirs> --write tests/p0-durations.json",
                           "files": {k: round(v, 1) for k, v in sorted(files.items())},
                           "tests": tests}, indent=1) + "\n"
        if a.write:
            a.write.write_text(text, encoding="utf-8")
            print(f"wrote {len(files)} files, {len(tests)} tests to {a.write}")
        else:
            sys.stdout.write(text)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
