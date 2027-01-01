"""THE P0 SHARDS RUN THE WHOLE TIER, EACH TEST ONCE (ci/shard-p0).

CI runs P0 as a matrix of shards (.github/workflows/ci.yml `p0-shard`) behind one aggregate job
named `p0`. A file that no shard takes would never run, and a green `p0` would hide it, the same
blind spot test_every_test_file_runs_somewhere.py closes for the tiers: so the union of the
shards' units (files, and the parts of a file cut by test) must be exactly the unsharded tier,
with none in two shards; and a cut file's parts, collected through scripts/pytest_plugins/
pytest_p0_parts.py, must together keep every one of its tests exactly once.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import p0_shards  # noqa: E402

CI = ROOT / ".github" / "workflows" / "ci.yml"


def _ci() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _shard_job() -> dict:
    return _ci()["jobs"]["p0-shard"]


def _listed(tmp: Path, *extra: str) -> list[str]:
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (_shard_job().get("env") or {}).items()
                if k in ("TEST_TIER_SUITES", "TEST_TIER_SHARDS")})
    env["TEST_TIER_OUT"] = str(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    out = subprocess.run([str(ROOT / "scripts" / "test-tier.sh"), "P0", "--list", *extra],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return [line for line in out.stdout.splitlines() if line.strip()]


def test_the_shards_together_are_the_tier_each_file_once(tmp_path):
    n = len(_shard_job()["strategy"]["matrix"]["shard"])
    whole = _listed(tmp_path / "whole")
    assert whole, "the P0 tier lists no files"
    shards = [_listed(tmp_path / f"s{i}", "--shard", f"{i}/{n}") for i in range(1, n + 1)]
    flat = [f for s in shards for f in s]
    dupes = sorted({f for f in flat if flat.count(f) > 1})
    assert not dupes, f"in two shards: {dupes}"
    assert sorted(flat) == sorted(whole), (
        f"missing: {sorted(set(whole) - set(flat))}; extra: {sorted(set(flat) - set(whole))}")
    assert all(shards), "a shard with no files: fewer shards, or the split is broken"


def test_the_matrix_and_the_aggregate_keep_the_check_named_p0():
    jobs = _ci()["jobs"]
    shard = jobs["p0-shard"]
    shards = shard["strategy"]["matrix"]["shard"]
    assert shards == list(range(1, len(shards) + 1))
    assert shard["strategy"].get("fail-fast") is False, "one red shard must not hide the others"
    steps = "\n".join(str(s.get("run", "")) for s in shard["steps"])
    assert re.search(r'scripts/test-tier\.sh P0 --shard "?\$\{\{ matrix\.shard \}\}/' + str(len(shards)), steps)
    assert shard["timeout-minutes"] == 20
    agg = jobs["p0"]
    assert agg.get("name", "p0") == "p0", "branch protection requires the check named p0"
    assert agg["needs"] == "p0-shard" or agg["needs"] == ["p0-shard"]
    assert agg.get("if") == "always()", "a failed shard must fail p0, not skip it"
    agg_steps = "\n".join(str(s.get("run", "")) for s in agg["steps"])
    assert f"p0_shards.py verify" in agg_steps and f"--shards {len(shards)}" in agg_steps


def test_partition_is_deterministic_and_balanced():
    files = [f"engine/tests/test_{i:02d}.py" for i in range(20)] + ["apps/api/tests/test_big.py"]
    d = {f: float(i + 1) for i, f in enumerate(files)}
    d["apps/api/tests/test_big.py"] = 300.0
    w = p0_shards.weights(files, d, api_shards=3)
    assert w["apps/api/tests/test_big.py"] == 100.0
    a = p0_shards.partition(files, 4, w)
    assert a == p0_shards.partition(list(reversed(files)), 4, w)
    assert sorted(f for b in a for f in b) == sorted(files)
    loads = [sum(w[f] for f in b) for b in a]
    assert max(loads) - min(loads) <= max(w.values())


def test_one_slow_api_file_is_a_floor_not_a_third():
    # An API file never splits across the suite's parallel runs: a 600 s file alone costs 600 s.
    d = {"apps/api/tests/test_slow.py": 600.0,
         **{f"engine/tests/test_{i:02d}.py": 20.0 for i in range(30)}}
    shards = p0_shards.partition_tier(list(d), 4, d, api_shards=3)
    assert ["apps/api/tests/test_slow.py"] in shards
    assert p0_shards.shard_cost(["apps/api/tests/test_slow.py"], d, 3) == 600.0
    assert sorted(f for b in shards for f in b) == sorted(d)
    assert shards == p0_shards.partition_tier(list(reversed(list(d))), 4, d, api_shards=3)


def test_an_unrecorded_file_weighs_its_suites_median():
    d = {"engine/tests/test_a.py": 2.0, "engine/tests/test_b.py": 10.0, "engine/tests/test_c.py": 4.0}
    assert p0_shards.weights(["engine/tests/test_new.py"], d)["engine/tests/test_new.py"] == 4.0
    assert p0_shards.weights(["tools/tests/test_new.py"], {})["tools/tests/test_new.py"] == 1.0


@pytest.mark.parametrize("spec", ["0/4", "5/4", "x", "1/0"])
def test_a_bad_shard_spec_is_refused(spec):
    with pytest.raises(SystemExit):
        p0_shards.parse_shard(spec)


def test_verify_catches_a_missing_and_a_doubled_unit(tmp_path):
    every = "x.py\ny.py::part=1/2\ny.py::part=2/2\nz.py\n"
    for name, units in (("a", ["x.py", "y.py::part=1/2"]), ("b", ["y.py::part=1/2"])):
        d = tmp_path / name
        d.mkdir()
        (d / "all.units").write_text(every)
        (d / "units.txt").write_text("".join(f"{u}\n" for u in units))
        (d / "ran.txt").write_text("".join(f"{p0_shards.file_of_unit(u)}\n" for u in units))
    assert p0_shards.main(["verify", str(tmp_path / "a"), str(tmp_path / "b")]) == 1
    (tmp_path / "b" / "units.txt").write_text("y.py::part=2/2\nz.py\n")
    (tmp_path / "b" / "ran.txt").write_text("y.py\nz.py\n")
    assert p0_shards.main(["verify", str(tmp_path / "a"), str(tmp_path / "b"), "--shards", "2"]) == 0
    # A shard that was given a file but did not run it is caught too.
    (tmp_path / "b" / "ran.txt").write_text("y.py\n")
    assert p0_shards.main(["verify", str(tmp_path / "a"), str(tmp_path / "b")]) == 1


def test_a_slow_file_is_cut_by_test_and_a_baselined_one_never():
    f, g = "apps/api/tests/test_slow.py", "apps/api/tests/test_listed.py"
    durations = {f: 700.0, g: 700.0, "engine/tests/test_a.py": 5.0}
    tests = {**{f"{f}::test_{i}": 70.0 for i in range(10)},
             **{f"{g}::test_{i}": 70.0 for i in range(10)}}
    units = p0_shards.plan_units(list(durations), durations, tests, keep_whole={g})
    assert [u for u in units if u.startswith(f)] == [f"{f}::part={k}/4" for k in range(1, 5)]
    assert units[g] == 700.0 and units["engine/tests/test_a.py"] == 5.0
    # Never more parts than recorded tests; no recorded tests, no cut.
    few = p0_shards.plan_units([f], durations, {f"{f}::a": 1.0, f"{f}::b": 1.0})
    assert sorted(few) == [f"{f}::part=1/2", f"{f}::part=2/2"]
    assert list(p0_shards.plan_units([f], durations, {})) == [f]


def test_the_parts_of_a_cut_file_keep_every_test_once(tmp_path):
    src = tmp_path / "test_cut_file.py"
    src.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('chunk', range(6))\n"
        "def test_sweep(chunk):\n    pass\n\n"
        "class TestGroup:\n    def test_one(self):\n        pass\n\n"
        "    def test_two(self):\n        pass\n\n"
        "def test_alone():\n    pass\n")
    key = src.resolve().as_posix()
    tests = {f"{key}::test_sweep[{i}]": 50.0 for i in range(6)}
    m = 3

    def collect(keep: list[int] | None) -> list[str]:
        env = dict(os.environ, PYTHONPATH=str(ROOT / "scripts" / "pytest_plugins"))
        args = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                "--rootdir", str(tmp_path), str(src)]
        if keep is not None:
            parts = tmp_path / f"parts{keep}.json"
            parts.write_text(json.dumps({key: {"of": m, "keep": keep, "tests": tests}}))
            env["P0_PARTS"] = str(parts)
            args[3:3] = ["-p", "pytest_p0_parts"]
        out = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True,
                             timeout=120)
        assert out.returncode == 0, out.stdout + out.stderr
        return [line for line in out.stdout.splitlines() if "::" in line]

    whole = collect(None)
    assert len(whole) == 9
    parts = [collect([k]) for k in range(1, m + 1)]
    flat = [n for p in parts for n in p]
    assert sorted(flat) == sorted(whole), "the parts together must be the whole file"
    assert len(flat) == len(set(flat)), "a test in two parts"
    assert all(parts), "an empty part"
    # Two parts in one shard keep both parts' tests.
    assert sorted(collect([1, 3])) == sorted(parts[0] + parts[2])
    # The slow, recorded tests spread evenly: two of the six sweeps per part.
    assert [sum("test_sweep" in n for n in p) for p in parts] == [2, 2, 2]


def test_a_shard_over_budget_fails_and_names_the_slowest(tmp_path, capsys):
    (tmp_path / "engine.xml").write_text(
        '<testsuites><testsuite><testcase classname="engine.tests.test_p0_shards_cover_every_file"'
        ' name="test_slow" time="42.5"/></testsuite></testsuites>')
    assert p0_shards.main(["slowest", "--dir", str(tmp_path), "--budget", "900", "--elapsed", "901"]) == 1
    out = capsys.readouterr().out
    assert "over its 900s budget" in out
    assert "engine/tests/test_p0_shards_cover_every_file.py::test_slow" in out
    assert p0_shards.main(["slowest", "--dir", str(tmp_path), "--budget", "900", "--elapsed", "100"]) == 0
