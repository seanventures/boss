"""THE WEB SHARDS RUN EVERY WEB TEST FILE, EACH ONCE (ci/shard-web).

CI runs the web unit suite as vitest shards (.github/workflows/ci.yml `web-shard`) behind one
aggregate job named `web`. A file no shard ran, or a shard that never reported, must fail `web`,
and a quarantined file that ran nowhere must be judged on the union, never silently skipped.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "web-unit-ci.py"


def _module():
    spec = importlib.util.spec_from_file_location("web_unit_ci_shards", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _shard(tmp: Path, name: str, results: dict[str, str] | None) -> Path:
    d = tmp / name
    d.mkdir()
    if results is not None:
        (d / "results.json").write_text(json.dumps(results))
    return d


def test_the_workflow_keeps_the_check_named_web_over_every_shard():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    shard = jobs["web-shard"]
    shards = shard["strategy"]["matrix"]["shard"]
    assert shards == list(range(1, len(shards) + 1))
    assert shard["strategy"].get("fail-fast") is False
    runs = "\n".join(str(s.get("run", "")) for s in shard["steps"])
    assert f'--shard "${{{{ matrix.shard }}}}/{len(shards)}"' in runs
    web = jobs["web"]
    assert web.get("name", "web") == "web", "branch protection requires the check named web"
    assert web.get("if") == "always()", "a failed shard must fail web, not skip it"
    assert set(web["needs"]) == {"web-shard", "web-checks"}
    agg = "\n".join(str(s.get("run", "")) for s in web["steps"])
    assert f"--judge shards/web-results-* --shards {len(shards)}" in agg


def test_the_web_test_files_are_what_vitest_collects():
    files = _module().web_test_files()
    assert len(files) > 100 and all(not f.startswith("apps/web/") for f in files)
    assert all((ROOT / "apps" / "web" / f).is_file() for f in files)


def test_the_union_must_be_every_file_once(tmp_path):
    mod = _module()
    every = ["a.test.ts", "b.test.tsx", "c.test.ts"]
    good = [_shard(tmp_path, "s1", {"a.test.ts": "passed"}),
            _shard(tmp_path, "s2", {"b.test.tsx": "passed", "c.test.ts": "passed"})]
    assert mod.judge_shards(good, {}, 2, expected=every) == 0
    missing = [_shard(tmp_path, "m1", {"a.test.ts": "passed"}),
               _shard(tmp_path, "m2", {"b.test.tsx": "passed"})]
    assert mod.judge_shards(missing, {}, 2, expected=every) == 1
    doubled = [_shard(tmp_path, "d1", {"a.test.ts": "passed", "b.test.tsx": "passed"}),
               _shard(tmp_path, "d2", {"b.test.tsx": "passed", "c.test.ts": "passed"})]
    assert mod.judge_shards(doubled, {}, 2, expected=every) == 1
    silent = [_shard(tmp_path, "n1", {n: "passed" for n in every}), _shard(tmp_path, "n2", None)]
    assert mod.judge_shards(silent, {}, 2, expected=every) == 1, "a shard with no results"
    assert mod.judge_shards(good, {}, 3, expected=every) == 1, "a shard missing altogether"


def test_a_new_failure_in_any_shard_fails_the_union(tmp_path):
    mod = _module()
    dirs = [_shard(tmp_path, "s1", {"a.test.ts": "failed"}), _shard(tmp_path, "s2", {"b.test.ts": "passed"})]
    assert mod.judge_shards(dirs, {}, 2, expected=["a.test.ts", "b.test.ts"]) == 1


def test_a_shard_judges_only_the_quarantined_files_it_ran():
    mod = _module()
    q = {"tests/elsewhere.test.ts": {"ticket": "T-1", "owner": "o", "since": "s", "reason": "r"}}
    assert mod.judge({"tests/mine.test.ts": "passed"}, q, security=set(), partial=True) == []
    whole = mod.judge({"tests/mine.test.ts": "passed"}, q, security=set())
    assert whole, "the union judges a quarantined file that ran nowhere"


def test_slowest_reads_the_vitest_report():
    data = {"testResults": [{"name": "/x/apps/web/tests/slow.test.ts", "startTime": 0,
                             "endTime": 90_000, "assertionResults": [
                                 {"fullName": "waits", "duration": 80_000}]}]}
    lines = _module().slowest(data)
    assert any("90.0  tests/slow.test.ts" in ln for ln in lines)
    assert any("80.0  tests/slow.test.ts > waits" in ln for ln in lines)
