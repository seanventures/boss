"""The template A/B harness (BOSSAPP-1579, T16) measures what each arm claims to, and decides by
stated rules, never on noise. No database, no model, no network: the staffing judgment is a
stand-in callable here, and everything else is pure.

* B, C and S take their templates from T4's pick (shortlist + one judgment), kept once per task;
  with no judgment they refuse, never falling back to the words' top pick.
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
                             staffing_cfg=STAFFING, decide=_second_pick)
            for a in arms.ARMS}


def _second_pick(close):
    """A judgment that picks each seat's SECOND shortlisted template (so it is visibly not the
    words' top pick), with a reason."""
    picks = {c["step_id"]: [x["role_key"] for x in c["candidates"]
                            if x["role_key"] != c["plain"]][1] for c in close}
    return {"status": "decided", "assignments": picks,
            "reasons": {sid: f"{sid}: judged" for sid in picks}, "suggestions": {},
            "reason": "judged", "cost_usd_micros": 1500}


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
    assert staffed["role"] in STAFFING["build_roles"]


# ── staffing: the pick T4 ships ──────────────────────────────────────────────────────────────

def _task(suite, tid=TASK):
    task = next(t for t in suite["tasks"] if t["id"] == tid)
    fx = suite["fixtures"][task["fixture"]]
    return task, fx, resolve(suite, fx["path"])


def test_b_c_and_s_take_the_judged_pick_over_the_shipped_shortlist(suite, plans):
    """B's and C's templates and S's build agent are T4's pick: the word SHORTLIST (at most
    step_staffing.SHORTLIST templates plus the plain role agent), then ONE judgment over both
    seats, given the fixture's stack. Not the words' top pick."""
    from boss_engine.services import step_staffing

    task, fx, root = _task(suite)
    seen = []

    def judge(close):
        seen.append(close)
        return _second_pick(close)

    crew = arms.staff(get_settings(), arms.task_brief(task), build_roles=STAFFING["build_roles"],
                      review_roles=STAFFING["review_roles"], tree=root, decide=judge)
    assert len(seen) == 1 and [c["step_id"] for c in seen[0]] == ["build", "review"]
    for item in seen[0]:
        keys = [c["role_key"] for c in item["candidates"]]
        assert len(keys) <= step_staffing.SHORTLIST + 1 and keys[-1] == item["plain"]
        assert item["stack"] == step_staffing.stack_of_tree(root)
    assert item["plain"] == "adversarial_reviewer" and seen[0][0]["plain"] == "engineering_captain"
    build = crew["build_seat"]
    assert build["pick"] == build["shortlist"][1] != build["shortlist"][0]
    assert build["why"] == "build: judged" and not build["weak"]
    assert crew["available"] and crew["judgment"]["cost_usd_micros"] == 1500
    assert plans["B"]["templates"] == plans["C"]["templates"] == {
        "build": crew["build"], "review": crew["review"]}
    assert plans["S"]["templates"] == {"build": crew["build"]}
    assert plans["S"]["run_as"] == crew["build_role"]
    assert all(p["staffing_unavailable"] is None for p in plans.values())


def test_a_pick_off_the_shortlist_or_plain_runs_the_plain_agent_weak(suite):
    task, fx, root = _task(suite)

    def judge(close):
        return {"status": "decided", "reasons": {"build": "nothing fits", "review": "made up"},
                "assignments": {"build": "plain", "review": "agency_not_on_the_list"},
                "suggestions": {}}

    plan = {a: arms.arm_plan(a, settings=get_settings(), task=task, fixture_root=root,
                             fixture=fx, staffing_cfg=STAFFING, decide=judge)
            for a in ("A", "B", "S")}
    crew = plan["S"]["staffing"]
    assert crew["build"] is None and crew["build_seat"]["weak"]
    assert "nothing fits" in crew["build_seat"]["why"]
    assert crew["review"] is None and crew["review_seat"]["weak"]
    # The plain agent is BOSS's default builder: S runs as A does, and B carries no template.
    assert plan["S"]["run_as"] is None and plan["B"]["templates"] == {}
    assert plan["B"]["block"] == "" and plan["B"]["staffing_unavailable"] is None


@pytest.mark.parametrize("decide", [None, lambda close: {"status": "no_model",
                                                         "reason": "no model answered"}])
def test_without_a_judgment_every_templated_arm_says_so(suite, decide):
    """No judgment: B, C, DB, DC and S refuse, in words, and never take the words' top pick."""
    task, fx, root = _task(suite)
    plan = {a: arms.arm_plan(a, settings=get_settings(), task=task, fixture_root=root,
                             fixture=fx, staffing_cfg=STAFFING, decide=decide)
            for a in arms.ARMS}
    assert plan["A"]["staffing_unavailable"] is None
    for a in ("B", "C", "DB", "DC", "S"):
        assert "no staffing judgment" in plan[a]["staffing_unavailable"]
        assert plan[a]["templates"] in ({}, {"build": None})
    assert plan["S"]["run_as"] is None
    text = matrix.render_staffing({TASK: plan["S"]["staffing"]})
    assert "UNAVAILABLE" in text


def test_a_judgment_is_asked_once_and_kept(tmp_path, suite):
    task, fx, root = _task(suite)
    from boss_engine.services import step_staffing

    cache = arms.JudgmentCache(tmp_path / "judged.json")
    asked = []

    def ask(close):
        asked.append(1)
        return _second_pick(close)

    brief, stack = arms.task_brief(task), step_staffing.stack_of_tree(root)
    runs = [arms.staff(get_settings(), brief, build_roles=STAFFING["build_roles"],
                       review_roles=STAFFING["review_roles"], tree=root,
                       decide=cache.wrap(brief, stack, ask)) for _ in range(2)]
    assert len(asked) == 1 and runs[1]["judgment"]["cached"]
    assert runs[0]["build"] == runs[1]["build"]
    # What the pick cost when it was made stays its cost, so the estimate's key holds.
    assert runs[1]["judgment"]["cost_usd_micros"] == 1500
    # A missing model and the dry run's stand-in are never kept.
    other = arms.JudgmentCache(tmp_path / "other.json")
    arms.staff(get_settings(), brief, build_roles=STAFFING["build_roles"],
               review_roles=STAFFING["review_roles"], tree=root,
               decide=other.wrap(brief, stack, None, fallback=arms.scripted_stand_in))
    arms.staff(get_settings(), brief, build_roles=STAFFING["build_roles"],
               review_roles=STAFFING["review_roles"], tree=root,
               decide=other.wrap(brief, stack, lambda c: {"status": "no_model"}))
    assert not (tmp_path / "other.json").exists()


def _judged(build, review):
    def judge(close):
        out = {}
        for c in close:
            want = build if c["step_id"] == "build" else review
            out[c["step_id"]] = (want if want == "plain" else
                                 [x["role_key"] for x in c["candidates"]
                                  if x["role_key"] != c["plain"]][0])
        return {"status": "decided", "assignments": out, "reasons": {}, "suggestions": {},
                "by": {"engine": "claude_code", "model": "m-1"}}
    return judge


@pytest.mark.parametrize("build,review,same", [
    ("plain", "plain", {"B", "C", "DB", "DC", "S"}),
    ("plain", "pick", {"S"}),
    ("pick", "plain", set()),
])
def test_an_arm_with_no_template_fit_is_the_baseline_and_is_not_built(suite, build, review,
                                                                       same):
    task, fx, root = _task(suite)
    plan = {a: arms.arm_plan(a, settings=get_settings(), task=task, fixture_root=root,
                             fixture=fx, staffing_cfg=STAFFING, decide=_judged(build, review))
            for a in arms.ARMS}
    assert {a for a, p in plan.items() if p["same_as_baseline"]} == same
    for a in same:
        assert plan[a]["block"] == "" and plan[a]["run_as"] is None
    # Not priced, so not in the spend, and the key moves.
    cfg = matrix.load_matrix()
    lanes = cfg["models"][:1]
    blocks = {(TASK, a): p["block_tokens"] for a, p in plan.items()}
    skip = {(TASK, a) for a in same}
    est = matrix.estimate(cfg, lanes=lanes, arms=list(arms.ARMS), tasks=[TASK], repeat=1,
                          block_tokens=blocks, skip=skip)
    cells = {r["arm"]: r for r in est["rows"]}
    assert all(cells[a]["builds"] == 0 and cells[a]["usd"] == 0 for a in same)
    assert cells["A"]["builds"] == 1
    if same:
        assert est["spend_key"] != matrix.estimate(
            cfg, lanes=lanes, arms=list(arms.ARMS), tasks=[TASK], repeat=1,
            block_tokens=blocks)["spend_key"]
        assert "no template fit" in matrix.render_estimate(est, list(arms.ARMS))


def test_tasks_with_no_fit_are_left_out_of_the_gain_and_said():
    base = _report("A", [1] * 5)
    cand = _report("S", [3] * 5)
    for r in cand["results"]:
        if r["task_id"] == "t3":
            r.update(skipped=True, same_as_baseline=True)
    rows = {r["place"]: r for r in matrix.decide({("m", "A"): base, ("m", "S"): cand},
                                                 models=["m"], arms=["A", "S"], rules=RULES,
                                                 rule=RULE)}
    s = rows["design_time"]["arms"]["S"]
    assert s["tasks"] == ["t1", "t2"]
    assert rows["design_time"]["no_fit"] == {"S": "1 of 3 tasks had no template fit"}
    assert "1 of 3 tasks had no template fit" in matrix.render_decisions(list(rows.values()))


def test_the_estimate_counts_judgment_calls_only_for_judged_tasks():
    cfg = matrix.load_matrix()
    est = matrix.estimate(cfg, lanes=cfg["models"][:1], arms=["A"], tasks=cfg["tasks"],
                          repeat=1, block_tokens={}, staffing={})
    assert est["staffing_calls"] == 0 and "staffing judgment" not in matrix.render_estimate(
        est, ["A"])


def test_the_staffing_record_names_the_model_that_judged(suite):
    task, fx, root = _task(suite)
    crew = arms.staff(get_settings(), arms.task_brief(task), build_roles=STAFFING["build_roles"],
                      review_roles=STAFFING["review_roles"], tree=root,
                      decide=_judged("pick", "pick"))
    assert crew["judgment"]["by"] == {"engine": "claude_code", "model": "m-1"}
    assert "by engine claude_code, model m-1" in matrix.render_staffing({TASK: crew})


def test_a_real_run_never_asks_the_model_before_the_key(tmp_path):
    """The real run reads kept judgments only: a missing one refuses before anything is paid."""
    done = _bench("--models", "deepseek", "--arms", "A,B", "--repeat", "1", "--approve-spend",
                  "000000000000", "--budget-usd", "1", tmp_path=tmp_path)
    assert done.returncode == 2 and "run --estimate first" in done.stderr


@pytest.mark.parametrize("assignments,said", [
    ({}, "deterministic CSV dedup fix; no specialist matches"),
    ({"build": "agency_not_on_the_list", "review": "plain"},
     "the judgment named no agent from this step's list"),
])
def test_an_empty_answer_says_the_models_reason_and_only_an_off_list_one_says_so(suite,
                                                                                 assignments,
                                                                                 said):
    task, fx, root = _task(suite)
    crew = arms.staff(get_settings(), arms.task_brief(task), build_roles=STAFFING["build_roles"],
                      review_roles=STAFFING["review_roles"], tree=root,
                      decide=lambda close: {"status": "decided", "assignments": assignments,
                                            "reasons": {}, "suggestions": {},
                                            "reason": "deterministic CSV dedup fix; no "
                                                      "specialist matches"})
    assert crew["build"] is None and crew["build_seat"]["weak"]
    assert said in crew["build_seat"]["why"]
    if not assignments:
        assert "named no agent" not in matrix.render_staffing({TASK: crew})


def test_the_dry_runs_stand_in_says_it_is_not_a_judgment(suite):
    task, fx, root = _task(suite)
    crew = arms.staff(get_settings(), arms.task_brief(task), build_roles=STAFFING["build_roles"],
                      review_roles=STAFFING["review_roles"], tree=root,
                      decide=arms.scripted_stand_in)
    assert crew["available"] and crew["judgment"]["stand_in"]
    assert "not a judgment" in matrix.render_staffing({TASK: crew})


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
    # The picks are part of the plan: another pick is another key, and the judgment's cost is
    # in the total.
    picks = {t: {"build": "agency_x", "review": "agency_y", "staffed_role": "backend_engineer",
                 "cost_usd_micros": 20_000} for t in tasks}
    staffed = matrix.estimate(cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3,
                              block_tokens=blocks, block_sha256=texts, budget_usd=100,
                              staffing=picks)
    assert staffed["staffing_usd"] == pytest.approx(0.02 * len(tasks))
    assert staffed["total_usd"] == pytest.approx(keyed["total_usd"] + 0.02 * len(tasks), abs=0.011)
    moved = {**picks, tasks[0]: {**picks[tasks[0]], "build": None}}
    assert staffed["spend_key"] != keyed["spend_key"] != matrix.estimate(
        cfg, lanes=lanes, arms=cfg["arms"], tasks=tasks, repeat=3, block_tokens=blocks,
        block_sha256=texts, budget_usd=100, staffing=moved)["spend_key"]
    assert "staffing judgment: " in matrix.render_estimate(staffed, cfg["arms"])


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
    env["XDG_CACHE_HOME"] = str(tmp_path / ".cache")
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "harness_bench.py"), "ab", *args],
                          capture_output=True, text=True, env=env, cwd=ROOT, timeout=300)


def _keep_judgments(tmp_path):
    """Judgments kept where the bench looks for them, as an earlier --estimate would have."""
    from boss_engine.services import step_staffing

    suite, cfg = load_suite(), matrix.load_matrix()
    cache = arms.JudgmentCache(tmp_path / ".cache" / "boss-harness-bench"
                               / "staffing-judgments.json")
    for tid in cfg["tasks"]:
        task, fx, root = _task(suite, tid)
        brief, stack = arms.task_brief(task), step_staffing.stack_of_tree(root)
        arms.staff(get_settings(), brief, build_roles=cfg["staffing"]["build_roles"],
                   review_roles=cfg["staffing"]["review_roles"], tree=root,
                   decide=cache.wrap(brief, stack, _second_pick))


def test_the_estimate_refuses_without_a_judgment(tmp_path):
    """No kept judgment and no bench database to ask through: refused, naming the tasks,
    and no spend key is shown."""
    est = _bench("--estimate", "--models", "deepseek", "--arms", "A,B", "--repeat", "1",
                 tmp_path=tmp_path)
    assert est.returncode == 2
    assert "no staffing judgment for" in est.stderr and "spend key" not in est.stdout


def test_a_real_run_needs_the_operators_spend_key(tmp_path):
    _keep_judgments(tmp_path)
    est = _bench("--estimate", "--models", "deepseek", "--arms", "A,B", "--repeat", "1",
                 tmp_path=tmp_path)
    assert est.returncode == 0, est.stderr
    assert "staffing per task" in est.stdout and "judged (kept from an earlier ask)" in est.stdout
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


def test_staffing_is_decided_and_c_says_what_it_does_not_grant():
    cells = {"A": _report("A", [1] * 5), "C": _report("C", [1] * 5), "S": _report("S", [3] * 5)}
    reports = {("m", a): r for a, r in cells.items()}
    rows = {r["place"]: r for r in matrix.decide(reports, models=["m"], arms=list(cells),
                                                 rules=RULES, rule=RULE)}
    assert rows["design_time"]["decision"] == "keep S"
    assert "not granted" in rows["run_time"]["not_covered"]
    text = matrix.render_decisions(list(rows.values()))
    assert "KEEP S" in text and "skills and MCP tools are named" in text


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


def test_a_build_carries_only_its_agents_own_setup_never_the_memory_pack():
    """What S may send beyond A (BOSSAPP-1585): a build carries the setup of the agent it runs
    as through ONE composition, agent_instructions.for_build (its boundaries and work
    instructions: no persona, no mission), and never pe_memory's pack (mission, guide skills,
    steers). If a build ever starts calling pe_memory, this fails, and S must then be labelled
    as staffing plus the role's memory pack."""
    import subprocess as sp

    def callers(name):
        hits = sp.run(["git", "grep", "-n", f"{name}(", "--", "engine/boss_engine", "apps"],
                      cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
        return [h for h in hits if f"def {name}(" not in h and "/pe_memory.py:" not in h
                and "/tests/" not in h]

    assert callers("build_prompt_with_agent_setup") == []
    assert callers("recall_for_build") == []
    assert callers("_load_guide_skills") == []
    built = callers("for_build")
    assert any("code_task_service.py" in h and "governed" not in h for h in built), built
    held = callers("hold_for_build")
    assert len(held) == 1 and "governed_code_task_service.py" in held[0], held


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
