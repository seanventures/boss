"""The template A/B harness (BOSSAPP-1579, T16) measures what each arm claims to, and decides by
stated rules, never on noise. No database, no model, no network: everything here is pure.

* An arm's text is what it says: B is persona only, C procedural only (plus skills and MCP), D
  is the project at the same budget, A and S carry none.
* The text reaches every model call through ONE seam (the shared task context, and the
  acceptance check that does not send it), and only while the bench sets it.
* Review findings are true or false only where a task has a key.
* The estimate runs nothing, and a real run is refused without the operator's spend key.
* The decision table keeps only a gain beyond its noise band that is worth its added tokens.
"""
from __future__ import annotations

import copy
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "engine") not in sys.path:
    sys.path.insert(0, str(ROOT / "engine"))

from boss_engine.config import get_settings  # noqa: E402
from boss_engine.harness_bench import arms, matrix  # noqa: E402
from boss_engine.harness_bench.suite import load_suite, resolve  # noqa: E402

STAFFING = {"build_roles": ["software_engineer", "backend_engineer", "frontend_engineer"],
            "review_roles": ["adversarial_reviewer", "security_reviewer", "qa"],
            "panel_roles": ["software_engineer", "backend_engineer", "qa"]}
TASK = "svc-double-booking"


@pytest.fixture(scope="module")
def suite():
    return load_suite()


@pytest.fixture(scope="module")
def plans(suite):
    task = next(t for t in suite["tasks"] if t["id"] == TASK)
    fx = suite["fixtures"][task["fixture"]]
    return {a: arms.arm_plan(a, settings=get_settings(), task=task,
                             fixture_root=resolve(suite, fx["path"]), fixture=fx,
                             staffing_cfg=STAFFING) for a in arms.ARMS}


# ── the arms' text ───────────────────────────────────────────────────────────────────────────

def test_persona_and_procedure_never_mix():
    t = arms.load_template(get_settings().specpack_root, "agency_engineering_backend_architect")
    parts = arms.template_parts(t)
    assert "Identity" in " ".join(parts["sections"]["persona"])
    assert any("Critical Rules" in s for s in parts["sections"]["procedural"])
    assert any("Success Metrics" in s for s in parts["sections"]["procedural"])
    assert "## Critical Rules" not in parts["persona"]
    assert "## Your Identity" not in parts["procedural"]
    assert "You are the BOSS Backend Architect" in parts["persona"]
    assert "You are the BOSS Backend Architect" not in parts["procedural"]
    assert "architecture.draft" in parts["skills"] and "github" in parts["mcp"]
    # Governance boilerplate and capability claims are in neither arm, and the record says so.
    assert any("Governance" in s for s in parts["sections"]["left_out"])


def test_each_arm_carries_only_its_own_text(plans):
    assert plans["A"]["block"] == "" and plans["S"]["block"] == ""
    for a in ("B", "C", "D"):
        assert plans[a]["block"].startswith(f"\n=== AGENT GUIDANCE (benchmark arm {a}) ===")
    assert "Rules:" in plans["C"]["block"] and "MCP tools:" in plans["C"]["block"]
    assert "Rules:" not in plans["B"]["block"]
    assert "PROJECT CODE GRAPH" in plans["D"]["block"] and "Rules:" not in plans["D"]["block"]
    # D is the project at the budget of the larger template arm, never more.
    assert 0 < plans["D"]["budget_tokens"] <= max(plans["B"]["block_tokens"],
                                                  plans["C"]["block_tokens"])
    assert plans["D"]["block_tokens"] <= plans["D"]["budget_tokens"] + 30
    # Only the staffed arms run as the template's agent; S and C use the same pick.
    assert plans["A"]["role_template"] is None and plans["B"]["role_template"] is None
    assert plans["S"]["role_template"] == plans["C"]["role_template"] == plans["S"]["staffing"]["build"]
    assert plans["S"]["staffing"]["panel"]["core"] == ["pm", "chief_architect", "acceptance_agent",
                                                       "security_reviewer"]


def test_project_context_never_reads_what_the_benchmark_holds(suite, plans):
    held = resolve(suite, f"acceptance/{TASK}")
    for path in held.rglob("*"):
        if path.is_file():
            assert path.name not in plans["D"]["block"]
    solution = resolve(suite, f"solutions/{TASK}") / "src" / "bookings.js"
    clash_line = "return a.start < b.end && b.start < a.end;"
    assert clash_line in solution.read_text() and clash_line not in plans["D"]["block"]


# ── the one seam ─────────────────────────────────────────────────────────────────────────────

def test_the_text_reaches_every_stage_only_while_the_bench_sets_it():
    from boss_engine.services import acceptance_gate
    from boss_engine.services.governed_code_task_service import _render_ctx_block

    before = _render_ctx_block("t", "do it", ["c"])
    accept_before = acceptance_gate.acceptance_prompt([], title="t", stack={}, tree="a.js")
    block = arms.render_block("B", "MARKER-1579")
    with arms.injecting(block):
        assert "MARKER-1579" in _render_ctx_block("t", "do it", ["c"])
        assert "MARKER-1579" in acceptance_gate.acceptance_prompt([], title="t", stack={},
                                                                  tree="a.js")
    # Unset, the context is byte for byte what it was: an install never sees an arm.
    assert _render_ctx_block("t", "do it", ["c"]) == before
    assert "AGENT GUIDANCE" not in before and "AGENT GUIDANCE" not in accept_before
    assert arms.active_block() == ""


# ── findings against a key ───────────────────────────────────────────────────────────────────

def test_findings_are_true_or_false_only_against_a_key():
    key = [{"id": "overlap", "match": "overlap", "path": "src/bookings.js"}]
    comments = [
        {"severity": "major", "body": "an enclosing overlap is missed", "path": "src/bookings.js"},
        {"severity": "blocker", "body": "scripted fault: the change", "path": "src/app.js"},
        {"severity": "nit", "body": "rename x", "path": "src/app.js"},
        {"severity": "major", "body": "overlap", "path": "src/other.js"},
    ]
    got = arms.score_findings(comments, key)
    assert got == {"review_findings": 4, "review_true": 1, "review_false": 2,
                   "review_key_hits": ["overlap"]}
    assert arms.score_findings(comments, None)["review_true"] is None


# ── the estimate and the approval ────────────────────────────────────────────────────────────

def test_the_estimate_prices_each_cell_and_keys_the_plan():
    cfg = matrix.load_matrix()
    lanes = cfg["models"]
    tasks = cfg["tasks"]
    blocks = {(t, a): {"A": 0, "B": 1000, "C": 3000, "D": 3000, "S": 0}[a]
              for t in tasks for a in cfg["arms"]}
    est = matrix.estimate(cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3,
                          block_tokens=blocks)
    assert est["builds"] == len(tasks) * len(cfg["arms"]) * len(lanes) * 3
    cell = {(r["model"], r["arm"]): r for r in est["rows"]}
    for lane in lanes:
        name = lane["name"]
        assert cell[(name, "A")]["usd"] == cell[(name, "S")]["usd"]
        assert cell[(name, "A")]["usd"] < cell[(name, "B")]["usd"] < cell[(name, "C")]["usd"]
        assert cell[(name, "A")]["price_known"]
    again = matrix.estimate(cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3,
                            block_tokens=blocks)
    other = matrix.estimate(cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=4,
                            block_tokens=blocks)
    assert again["spend_key"] == est["spend_key"] != other["spend_key"]


def test_the_matrix_names_real_tasks_and_at_least_two_open_models():
    cfg = matrix.load_matrix()
    ids = {t["id"] for t in load_suite()["tasks"]}
    assert set(cfg["tasks"]) <= ids
    assert {"ui", "svc", "be"} == {t.split("-")[0] for t in cfg["tasks"]}
    assert sum(1 for m in cfg["models"] if m["engine"] == "openrouter") >= 2
    assert any(m["engine"] == "claude_code" for m in cfg["models"])


def _bench(*args, tmp_path):
    env = {k: v for k, v in os.environ.items()
           if k not in ("DATABASE_URL", "BOSS_BENCH_DATABASE_URL", "BOSS_TEST_DATABASE_URL")}
    env["HOME"] = str(tmp_path)
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "harness_bench.py"), "ab", *args],
                          capture_output=True, text=True, env=env, cwd=ROOT, timeout=300)


def test_a_real_run_needs_the_operators_spend_key(tmp_path):
    est = _bench("--estimate", "--models", "deepseek", "--arms", "A,B", "--repeat", "1",
                 tmp_path=tmp_path)
    assert est.returncode == 0, est.stderr
    key = next(line.split()[2].rstrip(":") for line in est.stdout.splitlines()
               if line.startswith("spend key"))
    refused = _bench("--models", "deepseek", "--arms", "A,B", "--repeat", "1", tmp_path=tmp_path)
    assert refused.returncode == 2 and f"--approve-spend {key}" in refused.stderr
    wrong = _bench("--models", "deepseek", "--arms", "A,B", "--repeat", "1",
                   "--approve-spend", "000000000000", tmp_path=tmp_path)
    assert wrong.returncode == 2 and "approve" in wrong.stderr
    no_budget = _bench("--models", "deepseek", "--arms", "A,B", "--repeat", "1",
                       "--approve-spend", key, tmp_path=tmp_path)
    assert no_budget.returncode == 2 and "--budget-usd" in no_budget.stderr


# ── the decision table ───────────────────────────────────────────────────────────────────────

RULES = {"k_stdev": 2.0, "metrics": {}, "guards": {"success_rate": {"max_drop": 0.0}}}
RULE = {"abs_floor_pp": 0.0, "max_usd_per_pp": 0.10, "max_tokens_per_pp": 20000}
TASKS = ("t1", "t2", "t3")


def _report(arm, passes, *, tokens=10_000, cost=1.0):
    """`passes`: per pass, how many of the three tasks pass acceptance."""
    results = []
    for it, n in enumerate(passes, start=1):
        for i, t in enumerate(TASKS):
            ok = i < n
            results.append({"task_id": t, "iteration": it, "success": ok,
                            "components": {"acceptance_passed": ok},
                            "metrics": {"tokens_in": tokens, "cost_usd": cost},
                            "t16": {"block_tokens": 0, "review_findings": 0}})
    return {"run": {"id": f"hbr_{arm}", "engine": "claude_code", "level": "delegate",
                    "arm": f"t16-{arm}", "suite_sha256": "s", "status": "completed",
                    "config": {}}, "results": results}


def _decide(cells):
    reports = {("m", a): r for a, r in cells.items()}
    return {row["place"]: row for row in matrix.decide(reports, models=["m"], arms=list(cells),
                                                       rules=RULES, rule=RULE)}


def test_a_gain_beyond_noise_worth_its_tokens_is_kept():
    rows = _decide({"A": _report("A", [1, 1, 1]), "B": _report("B", [1, 1, 1], tokens=12_000),
                    "C": _report("C", [3, 3, 3], cost=1.05, tokens=20_000),
                    "D": _report("D", [1, 1, 1]), "S": _report("S", [1, 1, 1])})
    assert rows["run_time"]["decision"] == "keep C"
    assert rows["run_time"]["arms"]["C"]["gain_pp"] == pytest.approx(66.67, abs=0.01)
    assert rows["design_time"]["decision"] == "drop"


def test_a_gain_inside_the_noise_is_dropped_and_said_so():
    rows = _decide({"A": _report("A", [1, 2, 1]), "C": _report("C", [2, 1, 3])})
    c = rows["run_time"]["arms"]["C"]
    assert rows["run_time"]["decision"] == "drop"
    assert c["gain_pp"] > 0 and not c["beyond_noise"] and "inside the noise" in c["why"]


def test_a_gain_not_worth_its_cost_is_dropped():
    rows = _decide({"A": _report("A", [1, 1, 1]), "B": _report("B", [2, 2, 2], cost=10.0)})
    assert rows["run_time"]["decision"] == "drop"
    assert rows["run_time"]["arms"]["B"]["beyond_noise"]


def test_project_context_that_beats_the_template_wins():
    rows = _decide({"A": _report("A", [0, 0, 0]), "C": _report("C", [1, 1, 1]),
                    "D": _report("D", [3, 3, 3])})
    assert rows["run_time"]["decision"] == "use project context instead"
    rows = _decide({"A": _report("A", [0, 0, 0]), "B": _report("B", [0, 0, 0]),
                    "D": _report("D", [2, 2, 2])})
    assert rows["run_time"]["decision"] == "use project context instead"


def test_staffing_is_judged_apart_at_design_time():
    rows = _decide({"A": _report("A", [1, 1, 1]), "S": _report("S", [2, 2, 2])})
    assert rows["design_time"]["decision"] == "keep S" and "run_time" not in rows
    text = matrix.render_decisions(list(rows.values()))
    assert "design_time" in text and "KEEP S" in text


def test_the_injection_check_names_a_stage_the_text_missed():
    base = _report("A", [3])
    cand = copy.deepcopy(_report("B", [3]))
    for r in base["results"]:
        r["calls"] = {"by_stage": {"implement": {"calls": 2, "tokens_in": 1000},
                                   "acceptance_check": {"calls": 1, "tokens_in": 500}}}
    for r in cand["results"]:
        r["t16"]["block_tokens"] = 300
        r["calls"] = {"by_stage": {"implement": {"calls": 2, "tokens_in": 1300},
                                   "acceptance_check": {"calls": 1, "tokens_in": 500}}}
    got = matrix.injection_check(base["results"], cand["results"])
    assert got["stages"]["implement"] == {"calls": 2, "carried": 1.0}
    assert got["missed"] == ["acceptance_check"]
    # A stage that resumes the implementer's session carries the text in that session.
    for r in base["results"]:
        r["calls"]["by_stage"]["quality"] = {"calls": 1, "tokens_in": 200}
    for r in cand["results"]:
        r["calls"]["by_stage"]["quality"] = {"calls": 1, "tokens_in": 200}
    got = matrix.injection_check(base["results"], cand["results"])
    assert got["resumed"] == ["quality"] and got["missed"] == ["acceptance_check"]
