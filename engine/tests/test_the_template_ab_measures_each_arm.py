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
    for a in ("B", "C", "DB", "DC"):
        # One shape for every arm, and nothing telling the model it is being measured.
        assert plans[a]["block"].startswith("\n=== AGENT GUIDANCE ===\n")
        assert plans[a]["block"].endswith("\n=== END AGENT GUIDANCE ===\n")
        assert "benchmark" not in plans[a]["block"].lower()
    assert "Rules:" in plans["C"]["block"] and "MCP tools:" in plans["C"]["block"]
    assert "Rules:" not in plans["B"]["block"] and "MCP tools:" not in plans["B"]["block"]
    for a in ("DB", "DC"):
        assert "PROJECT CODE GRAPH" in plans[a]["block"] and "Rules:" not in plans[a]["block"]
    # Each context arm is token-matched to ITS template arm.
    for ctx, tmpl in arms.CONTEXT_FOR.items():
        assert plans[ctx]["budget_tokens"] == arms.estimate_tokens(
            plans[tmpl]["block"][len("\n=== AGENT GUIDANCE ===\n"):-len("\n=== END AGENT GUIDANCE ===\n")])
        assert plans[ctx]["block_tokens"] <= plans[ctx]["budget_tokens"] + 20
    assert plans["DB"]["budget_tokens"] < plans["DC"]["budget_tokens"]
    # Only S changes who builds: the shipped role its staffed template was written for.
    for a in ("A", "B", "C", "DB", "DC"):
        assert plans[a]["run_as"] is None
    staffed = plans["S"]["staffing"]["staffed"]
    assert plans["S"]["run_as"] == staffed["role"]
    assert staffed["role"] is None or staffed["role"] in STAFFING["build_roles"]
    assert staffed["ranker_fix"] in ("present", "absent")


def test_arm_s_uses_the_ranker_fix_when_the_base_has_it(monkeypatch, suite):
    """With step_staffing.choose and stack_of_tree (PR #473) S passes the fixture's stack and
    picks with choose(); without them it keeps the best-ranked template and says so."""
    from boss_engine.services import step_staffing

    task = next(t for t in suite["tasks"] if t["id"] == TASK)
    fx = suite["fixtures"][task["fixture"]]
    seen = {}
    real_rank = step_staffing.rank

    def rank(*a, stack=None, **k):
        seen["stack"] = stack
        return real_rank(*a, **k)

    monkeypatch.setattr(step_staffing, "rank", rank)
    monkeypatch.setattr(step_staffing, "stack_of_tree", lambda root: {"languages": ["js"]},
                        raising=False)
    monkeypatch.setattr(step_staffing, "choose",
                        lambda ranked, default="": {"agent": None, "weak": True,
                                                    "suggested": ranked[0]["role_key"]},
                        raising=False)
    plan = arms.arm_plan("S", settings=get_settings(), task=task,
                         fixture_root=resolve(suite, fx["path"]), fixture=fx,
                         staffing_cfg=STAFFING)
    assert seen["stack"] == {"languages": ["js"]}
    assert plan["staffing"]["staffed"]["ranker_fix"] == "present"
    # The fix's fallback is the plain agent: S then runs as BOSS's default builder, like A.
    assert plan["run_as"] is None and plan["staffing"]["staffed"]["weak"] is True
    monkeypatch.delattr(step_staffing, "choose")
    plan = arms.arm_plan("S", settings=get_settings(), task=task,
                         fixture_root=resolve(suite, fx["path"]), fixture=fx,
                         staffing_cfg=STAFFING)
    assert plan["staffing"]["staffed"]["ranker_fix"] == "absent" and plan["run_as"]


def test_every_arm_sends_exactly_its_own_text_and_installs_nothing(plans):
    """The prompt each arm's build sends, exactly: A's context plus the arm's block, nothing
    else. And the A/B installs nothing on the bench project (no template, no playbook guide
    skill), so no arm's or task's text can reach another's prompts through the project."""
    from boss_engine.services import acceptance_gate
    from boss_engine.services.governed_code_task_service import _render_ctx_block

    def ctx():
        return _render_ctx_block("t", "do it", ["c"])

    def acc():
        return acceptance_gate.acceptance_prompt([], title="t", stack={}, tree="a.js")

    base_ctx, base_acc = ctx(), acc()
    end = "\n=== END TASK CONTEXT ===\n\n"
    for a, plan in plans.items():
        with arms.injecting(plan["block"]):
            got_ctx, got_acc = ctx(), acc()
        assert got_ctx == base_ctx[:-len(end)] + plan["block"] + end, a
        assert got_acc == base_acc + plan["block"], a
        if a in ("A", "S"):
            assert got_ctx == base_ctx and got_acc == base_acc
    runner = (ROOT / "scripts" / "harness_bench.py").read_text()
    body = runner[runner.index("def cmd_ab("):runner.index("def build_parser(")]
    assert "seed_template" not in runner and "seed_template" not in body
    assert "_install_role" in body and "_upsert_role_spec" in runner


def test_project_context_never_reads_what_the_benchmark_holds(suite, plans):
    held = resolve(suite, f"acceptance/{TASK}")
    for path in held.rglob("*"):
        if path.is_file():
            assert path.name not in plans["DC"]["block"]
    solution = resolve(suite, f"solutions/{TASK}") / "src" / "bookings.js"
    clash_line = "return a.start < b.end && b.start < a.end;"
    assert clash_line in solution.read_text() and clash_line not in plans["DC"]["block"]


# ── the one seam ─────────────────────────────────────────────────────────────────────────────

def test_the_text_reaches_every_stage_only_while_the_bench_sets_it():
    from boss_engine.services import acceptance_gate
    from boss_engine.services.governed_code_task_service import _render_ctx_block

    before = _render_ctx_block("t", "do it", ["c"])
    accept_before = acceptance_gate.acceptance_prompt([], title="t", stack={}, tree="a.js")
    block = arms.render_block("MARKER-1579")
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
    blocks = {(t, a): {"A": 0, "B": 1000, "C": 3000, "DB": 1000, "DC": 3000, "S": 0}[a]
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
    # The key names the text and the budget too.
    texts = {k: "a" * 64 for k in blocks}
    keyed = matrix.estimate(cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3,
                            block_tokens=blocks, block_sha256=texts, budget_usd=100)
    changed = {**texts, (tasks[0], "C"): "b" * 64}
    assert keyed["spend_key"] != matrix.estimate(
        cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3, block_tokens=blocks,
        block_sha256=changed, budget_usd=100)["spend_key"]
    assert keyed["spend_key"] != matrix.estimate(
        cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3, block_tokens=blocks,
        block_sha256=texts, budget_usd=200)["spend_key"]


def test_claude_cache_writes_cost_more_than_reads():
    prof = {"tokens_in": 1_000_000, "tokens_out": 0, "cache_share": 0.8, "cache_write_share": 0.1}
    # 100k plain + 800k read at 0.1x + 100k written at 1.25x = 305k input-rate tokens.
    assert matrix.build_cost(prof, 4.0, 20.0) == pytest.approx(0.305 * 4.0)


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
    wrong = _bench("--models", "deepseek", "--arms", "A,B", "--repeat", "1",
                   "--approve-spend", "000000000000", tmp_path=tmp_path)
    for done in (refused, wrong):
        # A refusal never echoes the key: an agent must not be able to copy it and approve
        # its own spend. Only --estimate shows it, to the operator.
        assert done.returncode == 2
        assert "run --estimate to see the cost and key" in done.stderr
        assert key not in done.stderr and key not in done.stdout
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


def test_a_gain_beyond_noise_worth_its_tokens_is_kept_only_after_five_passes():
    cells = {"A": [1] * 5, "B": [1] * 5, "C": [3] * 5, "DB": [1] * 5, "DC": [1] * 5, "S": [1] * 5}
    rows = _decide({a: _report(a, p, cost=1.05 if a == "C" else 1.0) for a, p in cells.items()})
    assert rows["run_time"]["decision"] == "keep C"
    assert rows["run_time"]["arms"]["C"]["gain_pp"] == pytest.approx(66.67, abs=0.01)
    assert rows["design_time"]["decision"] == "drop"
    three = _decide({"A": _report("A", [1, 1, 1]), "C": _report("C", [3, 3, 3], cost=1.05)})
    assert three["run_time"]["decision"] == "provisional keep C -> re-run at N>=5"


def test_one_task_flipping_is_never_a_gain():
    rows = _decide({"A": _report("A", [1] * 5), "B": _report("B", [2] * 5, cost=1.0)})
    b = rows["run_time"]["arms"]["B"]
    assert rows["run_time"]["decision"] == "drop" and not b["beyond_noise"]
    assert b["band_pp"] == pytest.approx(100 / 3, abs=0.01)


def test_a_gain_inside_the_noise_is_dropped_and_said_so():
    rows = _decide({"A": _report("A", [0, 3, 0]), "C": _report("C", [3, 0, 3])})
    c = rows["run_time"]["arms"]["C"]
    assert rows["run_time"]["decision"] == "drop"
    assert c["gain_pp"] > 0 and not c["beyond_noise"] and "inside the noise" in c["why"]


def test_cost_is_judged_once_by_the_matrix_rule():
    # +66pp for +$5/build: under the matrix rule ($0.10/pp -> $6.67) it is worth it, though the
    # suite's +15% cost guard would have failed it. That guard is not applied twice.
    rows = _decide({"A": _report("A", [1] * 5), "B": _report("B", [3] * 5, cost=6.0)})
    assert rows["run_time"]["decision"] == "keep B"
    rows = _decide({"A": _report("A", [1] * 5), "B": _report("B", [3] * 5, cost=10.0)})
    assert rows["run_time"]["decision"] == "drop" and rows["run_time"]["arms"]["B"]["beyond_noise"]


def test_project_context_is_judged_at_its_template_arms_tokens():
    rows = _decide({"A": _report("A", [0] * 5), "C": _report("C", [2] * 5),
                    "DC": _report("DC", [3] * 5), "DB": _report("DB", [0] * 5)})
    assert rows["run_time"]["decision"] == "keep C"   # DC's +33pp over C is one flip: noise
    rows = _decide({"A": _report("A", [0] * 5), "C": _report("C", [2] * 5),
                    "DB": _report("DB", [3] * 5), "DC": _report("DC", [2] * 5)})
    assert rows["run_time"]["decision"] == "keep C"   # DB is B's budget, not C's
    rows = _decide({"A": _report("A", [0] * 5), "B": _report("B", [0] * 5),
                    "DB": _report("DB", [2] * 5)})
    assert rows["run_time"]["decision"] == "use project context instead"


def test_staffing_waits_for_the_ranker_fix_and_c_says_what_it_does_not_grant():
    cells = {"A": _report("A", [1] * 5), "C": _report("C", [1] * 5), "S": _report("S", [3] * 5)}
    reports = {("m", a): r for a, r in cells.items()}
    rows = {r["place"]: r for r in matrix.decide(reports, models=["m"], arms=list(cells),
                                                 rules=RULES, rule=RULE, ranker_fix="absent")}
    assert rows["design_time"]["decision"] == "waits for the ranker fix (#473): not decided"
    assert "not granted" in rows["run_time"]["not_covered"]
    text = matrix.render_decisions(list(rows.values()))
    assert "WAITS FOR THE RANKER FIX" in text and "skills and MCP tools are named" in text


def test_the_text_free_check_is_judged_only_where_token_counts_are_exact():
    base, cand = _report("A", [3]), _report("S", [3])
    for r in base["results"] + cand["results"]:
        r["calls"] = {"by_stage": {"implement": {"calls": 1, "tokens_in": 1000}}}
    cand["results"][0]["calls"]["by_stage"]["implement"]["tokens_in"] = 1900
    got = matrix.injection_check(base["results"], cand["results"], exact=False)
    assert got["text_free"] is None
    assert "not checked" in matrix.render_decisions(
        [{"place": "design_time", "model": "m", "decision": "drop",
          "arms": {"S": {"injection": got}}}])


def test_the_code_task_pipeline_never_reads_the_roles_memory_pack():
    """Why S may run as the shipped role and still be compared with A: the governed build never
    calls pe_memory (the role's mission, guide skills and steers), so the role's own text cannot
    reach its prompts. If a build ever starts calling it, this fails, and S must then be
    labelled as staffing plus the role's shipped instructions."""
    import subprocess as sp

    def callers(name):
        hits = sp.run(["git", "grep", "-n", f"{name}(", "--", "engine/boss_engine", "apps"],
                      cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
        return [h for h in hits if f"def {name}(" not in h and "/pe_memory.py:" not in h]

    # The one call into pe_memory is inside build_prompt_with_agent_setup, which nothing calls.
    assert callers("build_prompt_with_agent_setup") == []
    recall = callers("recall_for_build")
    assert len(recall) == 1 and "governed_code_task_service.py" in recall[0], recall
    assert callers("_load_guide_skills") == []


def test_the_table_shows_the_tokens_each_arm_sent(plans):
    text = matrix.render_text_tokens({(TASK, a): p for a, p in plans.items()}, [TASK],
                                     list(plans))
    assert f"{plans['DC']['block_tokens']} of {plans['DC']['budget_tokens']}" in text


def test_staffing_is_judged_apart_and_the_panel_is_not_claimed():
    rows = _decide({"A": _report("A", [1] * 5), "S": _report("S", [3] * 5)})
    assert rows["design_time"]["decision"] == "keep S" and "run_time" not in rows
    assert "design-panel seats" in rows["design_time"]["not_covered"]
    text = matrix.render_decisions(list(rows.values()))
    assert "design_time" in text and "KEEP S" in text and "not covered" in text
    assert "approximate" in text


def test_an_arm_without_text_must_send_as_prompts():
    base, cand = _report("A", [3]), _report("S", [3])
    for r in base["results"] + cand["results"]:
        r["calls"] = {"by_stage": {"implement": {"calls": 1, "tokens_in": 1000}}}
    assert matrix.injection_check(base["results"], cand["results"])["text_free"]
    cand["results"][0]["calls"]["by_stage"]["implement"]["tokens_in"] = 1900
    got = matrix.injection_check(base["results"], cand["results"])
    assert not got["text_free"] and got["leaked"] == ["implement"]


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
