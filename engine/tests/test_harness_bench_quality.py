"""The harness benchmark's test-quality measures (BOSSAPP-1578, harness_bench/quality.py).

  * the pieces: the diff is read right, test cases are counted on added test lines only, mutants
    are never made inside strings or comments, the mutant pick is capped and deterministic, and a
    seeded bug that does not apply exactly once is refused;
  * the measures DISCRIMINATE, on every new fixture task: the scripted solution's tests catch
    every seeded bug and kill mutants, while the same implementation with only the fixture's
    original tests catches no seeded bug — so the numbers measure the tests, not the code;
  * the new metrics aggregate and compare as stated (mutation score is a ratio of summed parts,
    tests_added never makes a verdict, test iterations are 1 + fix rounds), and two arms are
    compared only on purpose.
"""
from __future__ import annotations

import copy
import shutil
import subprocess
from pathlib import Path

import pytest

from boss_engine.harness_bench import ARMS, compare as cmp_mod, metrics as metrics_mod, quality
from boss_engine.harness_bench.suite import load_suite, resolve, rules_for, select_tasks, tree_files

# ── the pieces ───────────────────────────────────────────────────────────────────────────────

DIFF = """diff --git a/src/list.js b/src/list.js
--- a/src/list.js
+++ b/src/list.js
@@ -10,1 +10,2 @@ export function x() {
-  return a < b;
+  return a <= b;
+  // a comment
diff --git a/test/x.test.js b/test/x.test.js
new file mode 100644
--- /dev/null
+++ b/test/x.test.js
@@ -0,0 +1,4 @@
+import { test } from "node:test";
+test("one", () => {});
+  it("two", () => {});
+test.skip("three", () => {});
diff --git a/old.js b/old.js
deleted file mode 100644
--- a/old.js
+++ /dev/null
@@ -1 +0,0 @@
-gone
"""


def test_the_diff_is_read_by_new_line_numbers_and_deleted_files_are_left_out():
    d = quality.parse_diff(DIFF)
    assert set(d) == {"src/list.js", "test/x.test.js"}
    assert d["src/list.js"]["added"] == {10: "  return a <= b;", 11: "  // a comment"}
    assert sorted(d["test/x.test.js"]["added"]) == [1, 2, 3, 4]


def test_test_cases_are_counted_on_added_lines_of_test_files_only():
    d = quality.parse_diff(DIFF)
    assert quality.count_tests_added(d, ["test/"]) == 3
    assert quality.count_tests_added(d) == 3          # by name when no test_paths are given
    assert quality.count_tests_added(d, ["spec/"]) == 0
    py = quality.parse_diff("+++ b/tests/test_a.py\n@@ -0,0 +1,3 @@\n+def test_a(self):\n"
                            "+    async def test_b():\n+def helper():\n")
    assert quality.count_tests_added(py, ["tests/"]) == 2


@pytest.mark.parametrize("rel, paths, expected", [
    ("test/a.test.js", ["test/"], True), ("src/a.js", ["test/"], False),
    ("tests/_files.py", ["tests/"], True), ("./test/x.js", ["test"], True),
    ("src/a.test.js", None, True), ("tests/test_x.py", None, True), ("pkg/mod.py", None, False),
])
def test_what_counts_as_a_test_file(rel, paths, expected):
    assert quality.is_test_path(rel, paths) is expected


def test_mutants_are_never_made_inside_strings_or_comments():
    py = 'x = 1  # a < b\ns = """doc and\nmore or less"""\ny = a <= b and not c\nz = "a == b"\n'
    assert quality.code_mask(py, ".py").count("\n") == py.count("\n")
    got = [(m.line, m.original, m.replacement) for m in quality.find_mutants("a.py", py)]
    assert got == [(4, "<=", "<"), (4, "and", "or"), (4, "not ", "")]
    js = ("const a = b < c; // x > y\n/* a && b\n c || d */ const s = `${a > b}`;\n"
          "f((x) => x >= 1, 'p || q');\n")
    got = [(m.line, m.original) for m in quality.find_mutants("a.js", js)]
    assert got == [(1, "<"), (4, ">=")], "no arrow, no comment, no template, no string"


def test_a_mutant_changes_exactly_its_operator():
    text = "def f(a, b):\n    return a < b\n"
    (m,) = quality.find_mutants("f.py", text, [2])
    assert m.apply(text) == "def f(a, b):\n    return a <= b\n"
    assert quality.find_mutants("f.txt", text) == [], "an unknown language makes no mutant"


def test_the_mutant_pick_is_capped_spread_and_deterministic():
    ms = [quality.Mutant("a.py", i, 0, "x", "<", "<=") for i in range(1, 31)]
    pick = quality.select_mutants(ms, 6)
    assert len(pick) == 6 and pick == quality.select_mutants(ms, 6)
    assert pick[0].line == 1 and pick[-1].line > 20
    assert quality.select_mutants(ms[:3], 6) == ms[:3]
    assert quality.select_mutants(ms, 0) == []


def test_a_seeded_bug_must_apply_exactly_once():
    ref = {"a.py": b"x = 1\nx = 1\ny = 2\n"}
    bug = {"id": "b", "edits": [{"file": "a.py", "find": "y = 2", "replace": "y = 3"}]}
    assert quality.apply_bug(ref, bug)["a.py"] == b"x = 1\nx = 1\ny = 3\n"
    assert ref["a.py"].endswith(b"y = 2\n"), "the reference is never changed"
    with pytest.raises(quality.SeededBugError, match="2 times"):
        quality.apply_bug(ref, {"id": "b", "edits": [{"file": "a.py", "find": "x = 1",
                                                      "replace": "x = 2"}]})
    with pytest.raises(quality.SeededBugError, match="not in the reference"):
        quality.apply_bug(ref, {"id": "b", "edits": [{"file": "b.py", "find": "x", "replace": "y"}]})


@pytest.mark.parametrize("body, words", [
    ("bugs: []\n", "non-empty"),
    ("bugs:\n- {id: a, about: x, edits: [{file: f, find: a, replace: a}]}\n", "change something"),
    ("bugs:\n- {id: a, edits: [{file: f, find: a, replace: b}]}\n", "about"),
    ("bugs:\n- {id: a, about: x, edits: [{file: f, find: a, replace: b}]}\n"
     "- {id: a, about: y, edits: [{file: f, find: a, replace: b}]}\n", "twice"),
])
def test_a_careless_seeded_bugs_file_is_refused(tmp_path, body, words):
    path = tmp_path / "bugs.yaml"
    path.write_text(body)
    with pytest.raises(quality.SeededBugError, match=words):
        quality.load_bugs(path)


# A tiny Python project: two rules, a test file that pins them down, and one that does not.
_SRC = ("def grade(score):\n    if score >= 50:\n        return 'pass'\n    return 'fail'\n\n\n"
        "def both(a, b):\n    return a and b\n")
_STRONG = ("import unittest\nfrom pkg.rule import both, grade\n\n\nclass T(unittest.TestCase):\n"
           "    def test_rules(self):\n        self.assertEqual(grade(50), 'pass')\n"
           "        self.assertEqual(grade(49), 'fail')\n        self.assertIs(both(True, False), False)\n"
           "        self.assertIs(both(True, True), True)\n")
_WEAK = ("import unittest\nfrom pkg.rule import both, grade\n\n\nclass T(unittest.TestCase):\n"
         "    def test_rules(self):\n        self.assertEqual(grade(80), 'pass')\n"
         "        self.assertIs(both(True, True), True)\n")
_BUGS = [{"id": "never-fails", "about": "x", "edits": [{"file": "pkg/rule.py", "find": "    return 'fail'",
                                                        "replace": "    return 'pass'"}]},
         {"id": "edge", "about": "x", "edits": [{"file": "pkg/rule.py", "find": "score >= 50",
                                                 "replace": "score > 50"}]}]
_CMD = ["python3 -m unittest discover -s tests -t ."]


def _tiny(tests: str) -> dict[str, bytes]:
    return {"pkg/__init__.py": b"", "pkg/rule.py": _SRC.encode(), "tests/__init__.py": b"",
            "tests/test_rule.py": tests.encode()}


def test_seeded_bugs_are_caught_by_strong_tests_and_missed_by_weak_ones(tmp_path):
    ref = quality.reference_tree(_tiny(_STRONG), {}, ["tests/"])
    assert set(ref) == {"pkg/__init__.py", "pkg/rule.py"}
    strong = quality.seeded_bug_check(reference=ref, tests={k: v for k, v in _tiny(_STRONG).items()
                                                            if k.startswith("tests/")},
                                      bugs=_BUGS, commands=_CMD, work=tmp_path)
    assert (strong["valid"], strong["caught"], strong["total"]) == (True, 2, 2), strong
    assert {b["id"]: b["caught"] for b in strong["bugs"]} == {"never-fails": True, "edge": True}
    weak = quality.seeded_bug_check(reference=ref, tests={"tests/__init__.py": b"",
                                                          "tests/test_rule.py": _WEAK.encode()},
                                    bugs=_BUGS, commands=_CMD, work=tmp_path)
    assert (weak["valid"], weak["caught"]) == (True, 0)


def test_tests_bound_to_their_own_implementation_measure_nothing(tmp_path):
    ref = quality.reference_tree(_tiny(_STRONG), {}, ["tests/"])
    own = {"tests/__init__.py": b"", "tests/test_rule.py":
           b"import unittest\nfrom pkg.rule import bound\n\n\nclass T(unittest.TestCase):\n"
           b"    def test_it(self):\n        self.assertTrue(bound)\n"}
    out = quality.seeded_bug_check(reference=ref, tests=own, bugs=_BUGS, commands=_CMD, work=tmp_path)
    assert out["valid"] is False and out["caught"] == 0 and "reference" in out["reason"]


def test_mutation_score_rewards_the_tests_that_pin_the_rule_down(tmp_path):
    diff = {"pkg/rule.py": {"added": {i: "" for i in range(1, 9)}}}
    strong = quality.mutation_check(tree=_tiny(_STRONG), diff=diff, test_paths=["tests/"],
                                    commands=_CMD, work=tmp_path)
    weak = quality.mutation_check(tree=_tiny(_WEAK), diff=diff, test_paths=["tests/"],
                                  commands=_CMD, work=tmp_path)
    assert strong["total"] == weak["total"] == 2
    assert strong["score"] == 1.0 and weak["score"] == 0.0
    assert len(weak["survivors"]) == 2
    nothing = quality.mutation_check(tree=_tiny(_STRONG), diff={}, test_paths=["tests/"],
                                     commands=_CMD, work=tmp_path)
    assert nothing["score"] is None and nothing["total"] == 0


def test_a_failing_suite_makes_no_mutation_score(tmp_path):
    broken = {**_tiny(_STRONG), "tests/test_broken.py": b"raise SystemExit(3)\n"}
    out = quality.mutation_check(tree=broken, diff={"pkg/rule.py": {"added": {2: ""}}},
                                 test_paths=["tests/"], commands=_CMD, work=tmp_path)
    assert out["score"] is None and "fail without any mutant" in out["reason"]


# ── the measures discriminate on every new fixture task ──────────────────────────────────────

SUITE = load_suite()
NEW_TASKS = [t["id"] for t in select_tasks(SUITE, "ui-*,svc-*,be-*")]


def _needs(task) -> str:
    return "node" if any(c.startswith(("node", "npm")) for c in task["test_commands"]) else "python3"


def _branch(tmp: Path, task, *, with_solution_tests: bool) -> tuple[Path, str]:
    """A git checkout of the fixture, then a commit of the scripted solution (its tests only when
    asked): what a build's branch looks like."""
    repo = tmp / "repo"
    for rel, data in tree_files(resolve(SUITE, SUITE["fixtures"][task["fixture"]]["path"])).items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(data)

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                              cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "fixture")
    base = git("rev-parse", "HEAD")
    paths = SUITE["fixtures"][task["fixture"]].get("test_paths")
    for rel, data in tree_files(resolve(SUITE, task["scripted"]["solution"])).items():
        if not with_solution_tests and quality.is_test_path(rel, paths):
            continue
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(data)
    git("add", "-A")
    git("commit", "-qm", "the change")
    return repo, base


@pytest.mark.parametrize("task_id", NEW_TASKS)
def test_the_measures_tell_good_tests_from_none_on_every_new_task(task_id, tmp_path):
    task = next(t for t in SUITE["tasks"] if t["id"] == task_id)
    if not shutil.which(_needs(task)):
        pytest.skip(f"{_needs(task)} is not installed")
    assert task.get("quality", {}).get("seeded_bugs") and task["quality"].get("mutation")
    good_repo, base = _branch(tmp_path / "good", task, with_solution_tests=True)
    good = quality.measure_quality(SUITE, task, checkout=good_repo, base_sha=base,
                                   work=tmp_path / "w1")
    m = good["metrics"]
    assert good["detail"]["seeded_bugs"]["valid"], good["detail"]["seeded_bugs"]
    assert m["seeded_bugs_total"] >= 3
    assert m["seeded_bugs_caught"] == m["seeded_bugs_total"], good["detail"]["seeded_bugs"]
    assert m["tests_added"] >= 3

    none_repo, base2 = _branch(tmp_path / "none", task, with_solution_tests=False)
    none = quality.measure_quality(SUITE, task, checkout=none_repo, base_sha=base2,
                                   work=tmp_path / "w2")
    n = none["metrics"]
    assert n["tests_added"] == 0
    assert none["detail"]["seeded_bugs"]["valid"], "the fixture's own tests pass on the reference"
    assert n["seeded_bugs_caught"] == 0, \
        f"{task_id}: the fixture's original tests already catch a seeded bug, so it measures nothing"
    if m["mutation_score"] is not None:
        assert n["mutation_score"] is not None and n["mutation_score"] < m["mutation_score"]


def test_quality_never_reads_the_held_tests(tmp_path):
    task = next(t for t in SUITE["tasks"] if t["id"] == "be-redelivery")
    tree = {"ledgerjob/x.py": b"", "bench_acceptance/test_x.py": b"", "tests/test_y.py": b"",
            ".git/HEAD": b"", "node_modules/a/index.js": b""}
    quality.write_tree(tree, tmp_path)
    assert set(quality.tree_of(tmp_path)) == {"ledgerjob/x.py", "tests/test_y.py"}
    assert quality.quality_config(SUITE, task)["test_paths"] == ["tests/"]


# ── aggregation, comparison and the arm ──────────────────────────────────────────────────────

def _report(metrics_per_task: dict[str, dict], *, arm: str | None = None, success=True) -> dict:
    run = {"status": "completed", "suite_sha256": "s", "engine": "scripted", "level": "delegate"}
    if arm:
        run["arm"] = arm
    return {"run": run, "results": [{"task_id": t, "iteration": 1, "success": success, "metrics": m}
                                    for t, m in metrics_per_task.items()]}


def test_mutation_score_is_a_ratio_of_summed_parts():
    vals = cmp_mod.pass_values(_report({
        "a": {"mutants_killed": 1, "mutants_total": 4},
        "b": {"mutants_killed": 5, "mutants_total": 6},
        "c": {"mutants_killed": 0, "mutants_total": 0, "mutation_score": None},
    })["results"], ["a", "b", "c"])
    assert vals["mutation_score"] == [0.6]
    assert vals["seeded_bugs_caught"] == [0.0]


def test_tests_added_is_reported_but_never_a_verdict():
    assert metrics_mod.METRIC_BY_NAME["tests_added"].informational
    rules = rules_for(SUITE, "scripted")
    base = _report({"a": {"tests_added": 2}})
    cand = _report({"a": {"tests_added": 20}})
    out = cmp_mod.compare(base, cand, rules)
    assert out["metrics"]["tests_added"]["verdict"] == "info"
    assert out["verdict"] == "same"


def test_fewer_seeded_bugs_caught_fails_the_scripted_guard():
    rules = rules_for(SUITE, "scripted")
    base = _report({"a": {"seeded_bugs_caught": 3, "mutants_killed": 4, "mutants_total": 4}})
    cand = _report({"a": {"seeded_bugs_caught": 2, "mutants_killed": 4, "mutants_total": 4}})
    out = cmp_mod.compare(base, cand, rules)
    assert out["verdict"] == "worse"
    assert [g["metric"] for g in out["guards"] if g["status"] == "fail"] == ["seeded_bugs_caught"]
    more_iterations = cmp_mod.compare(_report({"a": {"test_iterations_to_green": 1}}),
                                      _report({"a": {"test_iterations_to_green": 2}}), rules)
    assert more_iterations["verdict"] == "worse"


def test_test_iterations_are_one_plus_the_fix_rounds():
    assert metrics_mod.test_iterations(0) == 1
    assert metrics_mod.test_iterations(2) == 3
    record = {"run": {"status": "completed", "pull_request_url": "u", "phase": "done"}, "calls": [],
              "agent_turn_rows": 0, "tool_calls": 0, "events": [
                  {"event_type": "code_task.inrun_convergence_round"}],
              "decisions": [], "gate_row": {"status": "pass", "tests_passed": True,
                                            "gates_passed": [], "gates_failed": [],
                                            "evidence": {"repair_attempts": 1}}}
    m = metrics_mod.measure(record, wall_s=1, acceptance={"passed": True})["metrics"]
    assert (m["repair_rounds"], m["test_iterations_to_green"], m["tests_green"]) == (2, 3, True)


def test_two_arms_are_compared_only_on_purpose():
    assert ARMS == ("core", "templates")
    rules = rules_for(SUITE, "scripted")
    core, templates = _report({"a": {}}), _report({"a": {}}, arm="templates")
    refused = cmp_mod.compare(core, templates, rules)
    assert refused["verdict"] == "not_comparable"
    assert any("--cross-arm" in r for r in refused["reasons"])
    allowed = cmp_mod.compare(core, templates, rules, allow_cross_arm=True)
    assert allowed["verdict"] == "same"
    assert any("different arms" in n for n in allowed["notes"])
    assert cmp_mod.compare(core, _report({"a": {}}, arm="core"), rules)["verdict"] == "same", \
        "a report from before arms existed is the core arm"
    assert "arm=templates" in cmp_mod.render(allowed)


def test_the_new_metrics_are_known_to_the_suite():
    from boss_engine.harness_bench.suite import METRIC_NAMES

    assert {m.name for m in metrics_mod.METRICS} == set(METRIC_NAMES)
    rules = rules_for(copy.deepcopy(SUITE), "scripted")
    for name in ("seeded_bugs_caught", "mutation_score", "test_iterations_to_green"):
        assert name in rules["guards"], name


# ── the runner's switches (no database is opened: each is refused or a dry run) ─────────────

_ROOT = Path(__file__).resolve().parents[2]
_FAKE_DB = "postgresql+psycopg://u:p@localhost:5432/boss_test_x"


def _bench(*args, extra_env=None) -> subprocess.CompletedProcess:
    import os

    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "BOSS_TEST_DATABASE_URL")}
    env["BOSS_BENCH_DATABASE_URL"] = _FAKE_DB
    env.update(extra_env or {})
    return subprocess.run([str(_ROOT / "scripts" / "harness-bench"), *args], cwd=_ROOT, env=env,
                          capture_output=True, text=True, timeout=300)


def test_the_arm_is_a_recorded_switch():
    unknown = _bench("run", "--engine", "scripted", "--arm", "bogus", "--dry-run")
    assert unknown.returncode == 2 and "--arm 'bogus'" in unknown.stderr
    dry = _bench("run", "--engine", "scripted", "--tasks", "svc-*,be-*", "--arm", "templates",
                 "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "arm templates, 4 task(s)" in dry.stdout and '"arm": "templates"' in dry.stdout
    core = _bench("run", "--engine", "scripted", "--tasks", "svc-*,be-*", "--dry-run")
    fp = lambda out: out.split("config ")[1].split(",")[0]  # noqa: E731
    assert fp(core.stdout) != fp(dry.stdout), "the arm is part of the config fingerprint"


def test_a_real_engine_is_refused_in_the_templates_arm_until_it_is_wired():
    done = _bench("run", "--engine", "claude_code", "--arm", "templates", "--budget-usd", "1",
                  "--allow-unisolated")
    assert done.returncode == 2 and "BOSSAPP-1579" in done.stderr


def test_a_host_that_cannot_start_a_browser_is_refused_for_the_ui_tasks(tmp_path):
    no_browser = {"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "no-browsers")}
    done = _bench("run", "--engine", "scripted", "--tasks", "ui-*", extra_env=no_browser)
    assert done.returncode == 2
    assert "browser" in done.stderr and "playwright install chromium" in done.stderr
    dry = _bench("run", "--engine", "scripted", "--tasks", "ui-*", "--dry-run", extra_env=no_browser)
    assert dry.returncode == 0 and "a real run would stop here" in dry.stdout
    others = _bench("run", "--engine", "scripted", "--tasks", "svc-*,be-*", "--dry-run",
                    extra_env=no_browser)
    assert others.returncode == 0 and "stop here" not in others.stdout


# ── a timeout ends the whole tree; the agent's tests never see the real HOME; isolation ─────

_FORKS = ("import subprocess, sys, time\n"
          "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
          "open(sys.argv[1], 'w').write(str(child.pid))\n"
          "time.sleep(60)\n")


def _gone(pid: int, within: float = 5.0) -> bool:
    import os
    import time

    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        # A zombie still answers kill(0); `ps` says whether it is merely unreaped.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                               text=True).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def test_a_timed_out_suite_leaves_no_child_running(tmp_path):
    script, pidfile = tmp_path / "forks.py", tmp_path / "child.pid"
    script.write_text(_FORKS)
    r = quality.default_runner(f"python3 {script} {pidfile}", tmp_path, 2)
    assert r["ok"] is False and "timed out" in r["tail"]
    assert _gone(int(pidfile.read_text())), "the forked child outlived the timeout"


def test_the_acceptance_runner_also_ends_the_whole_tree(tmp_path):
    script, pidfile = tmp_path / "forks.py", tmp_path / "child.pid"
    script.write_text(_FORKS)
    probe = ("import sys, json; sys.path.insert(0, 'scripts'); import harness_bench as hb; "
             f"print(json.dumps(hb._run_command('python3 {script} {pidfile}', "
             f"__import__('pathlib').Path('{tmp_path}'), 2)))")
    done = subprocess.run(["python3", "-c", probe], cwd=_ROOT, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    import json

    assert json.loads(done.stdout.strip().splitlines()[-1])["ok"] is False
    assert _gone(int(pidfile.read_text())), "the forked child outlived the timeout"


def test_every_run_gets_its_own_throwaway_home(tmp_path):
    import os

    iso = quality.Isolation(tmp_path / "work")
    cmd = "python3 -c \"import os; print(os.environ['HOME'])\""
    a, b = iso.run(cmd, tmp_path, 30), iso.run(cmd, tmp_path, 30)
    homes = {a["tail"].strip(), b["tail"].strip()}
    assert len(homes) == 2, "each run has its own HOME"
    assert os.environ.get("HOME") not in homes
    assert all(not Path(h).exists() for h in homes), "a run's HOME is removed after it"


def test_unisolated_is_refused_when_isolation_is_required(tmp_path, monkeypatch):
    from boss_engine.services import sandbox_identity

    monkeypatch.setattr(sandbox_identity, "acquire", lambda *a, **k: None)
    with pytest.raises(quality.IsolationRequired, match="--allow-unisolated"):
        with quality.isolation(tmp_path, require=True):
            pass
    with quality.isolation(tmp_path, require=False) as iso:
        assert iso.isolated is False
    task = next(t for t in SUITE["tasks"] if t["id"] == "be-redelivery")
    with pytest.raises(quality.IsolationRequired):
        quality.measure_quality(SUITE, task, checkout=tmp_path, base_sha="x", work=tmp_path,
                                require_isolation=True, diff_text="")


class _FakeSandbox:
    """Stands in for a leased sandbox uid: wraps every command so the test can see it ran
    through the sandbox, with the sandbox's own HOME."""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "sbx-home"
        self.home.mkdir(parents=True)
        self.n = 0

    def wrap(self, args, *, shell=False):
        return ["env", "BENCH_SANDBOXED=1", *[str(a) for a in args]]

    def env(self, env):
        return {**(env or {}), "HOME": str(self.home)}

    def cwd(self, cwd):
        return cwd

    def workspace(self, prefix):
        self.n += 1
        d = self.root / f"{prefix}{self.n}"
        d.mkdir()
        return d

    def killall(self):
        pass


def test_the_agents_tests_run_through_the_sandbox_when_there_is_one(tmp_path, monkeypatch):
    from boss_engine.services import sandbox_identity

    fake = _FakeSandbox(tmp_path / "sandbox")
    released = []

    def acquire(owner_id, **_kw):
        monkeypatch.setitem(sandbox_identity._ACTIVE, owner_id, fake)
        return fake

    def release(owner_id, **_kw):
        sandbox_identity._ACTIVE.pop(owner_id, None)
        released.append(owner_id)

    monkeypatch.setattr(sandbox_identity, "acquire", acquire)
    monkeypatch.setattr(sandbox_identity, "release", release)
    cmd = "python3 -c \"import os; print(os.environ.get('BENCH_SANDBOXED'), os.environ['HOME'])\""
    with quality.isolation(tmp_path / "work", require=True) as iso:
        assert iso.isolated
        d = iso.new_dir("ref-")
        assert fake.root in d.parents, "trees are made inside the sandbox's run directory"
        r = iso.run(cmd, d, 30)
    assert r["ok"], r
    assert r["tail"].split() == ["1", str(fake.home)]
    assert len(released) == 1, "the lease is released after the measurement"
