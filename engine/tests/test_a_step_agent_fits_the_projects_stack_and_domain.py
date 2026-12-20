"""Words shortlist, a model judges who runs a step (BOSSAPP-1567 fix, reviews of #473).

Given the whole Agency catalogue, T4's ranker gave a web shopping-list fix (the benchmark's
pantry-ui, `ui-merge-duplicates`) to the Blender Add-on Engineer: "adding an item" shared the word
"add" with "Add-on". Two rounds of re-weighting the words each opened another hole, so words now
only SHORTLIST (recall), the plain role agent is always on the shortlist, and ONE model judgment
per start picks a shortlisted agent or "plain" (step_staffing.ask_model). Pinned here:

* RECALL: for each reviewer prompt, the shortlist holds the right specialist;
* PLUMBING, with a scripted judgment: one call per start; a pick outside the shortlist is plain;
  the judgment is cached per (prompt, stack, shortlists); no model, an error or the switch off
  give the plain role agent, `weak`, with NO suggestion; a suggestion is only ever a shortlisted
  agent;
* the stack is read from the project's files (Flutter, Terraform, server code).

The pure tests read the catalogue, the benchmark fixtures on disk and file lists. The last
ones run on Postgres (skipped without it): a judgment kept and reused, a stale one never, a slow
one landing after the commit, the re-staff of steps not started, a child run inheriting, and a
schedule judged when it is saved.
"""
# ruff: noqa: F811 — the Postgres fixtures are imported from the T4 tests and requested by name
from __future__ import annotations

import copy
import types
from pathlib import Path

import pytest
import yaml

from boss_engine.services import agent_templates as at
from boss_engine.services import step_staffing as ss
from boss_engine.services import workflow_catalogue as wc

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = types.SimpleNamespace(specpack_root=ROOT / "packages" / "specpack",
                                 agent_template_links_enabled=True, step_staffing_enabled=True)
BENCH = ROOT / "bench" / "harness"
SUITE = yaml.safe_load((BENCH / "suite.yaml").read_text(encoding="utf-8"))
TASKS = {t["id"]: t for t in SUITE["tasks"]}
BUILDERS = ("software_engineer", "backend_engineer", "frontend_engineer")
BLENDER = "agency_game_development_blender_addon_engineer"
IMPLEMENT = {"id": "implement", "label": "implement the change"}
WEIGHTS = ss._idf(SETTINGS)  # noqa: SLF001 — the ranker's own catalogue weights


def _brief(task_id: str) -> str:
    task = TASKS[task_id]
    return f"{task['title']}\n{task['instructions']}"


def _stack(task_id: str) -> dict:
    fixture = SUITE["fixtures"][TASKS[task_id]["fixture"]]
    return ss.stack_of_tree(BENCH / fixture["path"])


def _as_agent(t: dict) -> dict:
    """A catalogue template standing as an agent, exactly as the T16 bench's arm S passes it."""
    return {"role_key": t["id"], "name": t["name"], "team": t["division_label"],
            "template": {"name": t["name"], "description": t["description"],
                         "division_label": t["division_label"], "vibe": t["vibe"]}}


CATALOGUE = {t["id"]: t for t in at.catalogue(SETTINGS)}
EVERY = [_as_agent(t) for t in CATALOGUE.values()]
BUILDER_POOL = [_as_agent(t) for t in CATALOGUE.values() if t["role_key"] in BUILDERS]


def _short(brief: str, stack, pool=BUILDER_POOL) -> list[str]:
    ranked = ss.rank(brief, IMPLEMENT, pool, weights=WEIGHTS, settings=SETTINGS, stack=stack)
    return [r["role_key"] for r in ss.shortlist(ranked)]


# ── Recall: the shortlist holds the right specialist ─────────────────────────────────────────

def _e(name: str) -> str:
    return f"agency_{name}"


#: The reviewers' prompts: (file list or fixture, prompt, the pool, the specialists that fit).
RECALL = {
    "swiftui": (["App.xcodeproj/project.pbxproj", "Sources/App/SettingsView.swift"],
                "Build a SwiftUI settings screen with a dark mode toggle",
                BUILDER_POOL, {_e("engineering_mobile_app_builder")}),
    "terraform-s3": (["main.tf", "variables.tf", "modules/s3/main.tf"],
                     "Write a Terraform module for an encrypted S3 bucket with versioning",
                     EVERY, {_e("engineering_devops_automator")}),
    "pricing-mobile": (["index.html", "src/app.js", "styles.css", "package.json"],
                       "The pricing page looks broken on mobile phones; make it responsive",
                       BUILDER_POOL, {_e("engineering_frontend_developer")}),
    "pantry-duplicates": ("pantry-ui", _brief("ui-merge-duplicates"), BUILDER_POOL,
                          {_e("engineering_frontend_developer")}),
    "airflow-etl": (["requirements.txt", "dags/daily_sales.py", "etl/transform.py"],
                    "Add an Airflow DAG that loads daily sales into the warehouse",
                    BUILDER_POOL, {_e("engineering_data_engineer")}),
    "sales-leaderboard": (["index.html", "src/app.js", "package.json"],
                          "Build a sales leaderboard page with a chart of the top reps",
                          BUILDER_POOL, {_e("engineering_data_visualization_engineer"),
                                         _e("engineering_frontend_developer")}),
    "flutter": (["pubspec.yaml", "lib/main.dart", "lib/cart.dart"],
                "Let users swipe to delete a cart item in the Flutter app",
                BUILDER_POOL, {_e("engineering_mobile_app_builder")}),
    "kotlin-android": (["app/build.gradle.kts", "app/src/main/java/com/acme/MainActivity.kt"],
                       "Show an offline banner in the Android app when the network drops",
                       BUILDER_POOL, {_e("engineering_mobile_app_builder")}),
    "blender": (["addon/__init__.py"],
                "Write a Blender add-on that validates mesh names before glTF export",
                BUILDER_POOL, {BLENDER}),
    "web-map": (["index.html", "src/map.js", "package.json"],
                "Add a parcel layer to our web map from PostGIS with geospatial filtering",
                BUILDER_POOL, {_e("gis_web_gis_developer")}),
}


def _stack_of(files) -> dict:
    if isinstance(files, str):
        return ss.stack_of_tree(BENCH / "fixtures" / files)
    return ss.stack_of_paths(files)


@pytest.mark.parametrize("case", sorted(RECALL))
def test_the_shortlist_holds_the_right_specialist(case):
    files, brief, pool, right = RECALL[case]
    short = _short(brief, _stack_of(files), pool)
    assert len(short) <= ss.SHORTLIST
    assert right & set(short), (case, short)


def test_the_plain_role_agent_is_always_on_the_shortlist():
    pool = BUILDER_POOL + [{"role_key": "engineering_captain", "name": "Engineering Captain",
                            "mission": "Builds whatever the project needs"}]
    ranked = ss.rank("Fix the race in the Go order service", IMPLEMENT, pool,
                     default="engineering_captain", weights=WEIGHTS, settings=SETTINGS)
    short = ss.shortlist(ranked, "engineering_captain")
    assert "engineering_captain" in [r["role_key"] for r in short]
    assert len(short) == ss.SHORTLIST + 1


def test_soft_signals_are_shown_and_never_exclude():
    """A Game Development template on a shopping list is said to be off its domain, and a
    template naming another language says so; neither is ever dropped from a ranking."""
    ranked = ss.rank(_brief("ui-merge-duplicates"), IMPLEMENT, BUILDER_POOL, weights=WEIGHTS,
                     settings=SETTINGS, stack=_stack("ui-merge-duplicates"))
    assert len(ranked) == len(BUILDER_POOL)
    blender = next(r for r in ranked if r["role_key"] == BLENDER)
    assert any("Game Development specialist" in n for n in blender["notes"])
    assert any("names python; this project is node" in n for n in blender["notes"])
    assert BLENDER not in _short(_brief("ui-merge-duplicates"), _stack("ui-merge-duplicates"))


def test_the_fixtures_and_other_stacks_are_read_from_their_files():
    assert _stack("ui-merge-duplicates") == {"languages": ["node"], "surfaces": ["ui"]}
    assert _stack("svc-double-booking") == {"languages": ["node"], "surfaces": ["backend"]}
    assert _stack("be-redelivery") == {"languages": ["python"], "surfaces": ["backend"]}
    assert ss.stack_of_paths(["pubspec.yaml", "lib/main.dart"]) == {"languages": ["dart"],
                                                                    "surfaces": []}
    assert ss.stack_of_paths(["main.tf"]) == {"languages": ["terraform"], "surfaces": []}
    assert ss.stack_of_paths(["Sources/App.swift"])["surfaces"] == []
    assert ss.stack_of_paths(["services/api/main.go", "apps/web/src/index.ts",
                              "jobs/etl/job.py"]) == {"languages": ["go", "node", "python"],
                                                      "surfaces": ["backend"]}
    assert ss.stack_of_paths([]) == {"languages": [], "surfaces": []}


# ── The judgment's plumbing, with a scripted model ──────────────────────────────────────────

def _project_agents() -> list[dict]:
    """The shipped builders, the Software Engineer linked to the Blender template."""
    from tests.test_step_agents_are_staffed_from_the_prompt import AGENTS

    out = []
    for agent in copy.deepcopy(AGENTS):
        if agent["role_key"] == "software_engineer":
            t = CATALOGUE[BLENDER]
            agent["template"] = {"template_id": t["id"], "name": t["name"],
                                 "description": t["description"],
                                 "division_label": t["division_label"],
                                 "role_key": t["role_key"], "vibe": ""}
        out.append(agent)
    return out


class Judge:
    """A scripted judgment: counts its calls and answers each with `answer(close)`."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, close):
        self.calls.append(close)
        return self.answer(close) if callable(self.answer) else self.answer


def _picks(**picks):
    return lambda close: {"status": "decided", "assignments": picks,
                          "reasons": {k: f"judged {v}" for k, v in picks.items()},
                          "suggestions": {}}


def _build(brief: str, decide, *, stack=None, cache=False) -> tuple[dict, dict]:
    spec = copy.deepcopy(wc.entry_spec(next(e for e in wc.CATALOGUE
                                            if e["key"] == "standard_product_delivery")))
    got = ss.plan(spec, brief, _project_agents(), settings=SETTINGS, stack=stack,
                  decide=decide, cache=cache)
    return got["steps"]["build"], got


PANTRY = _brief("ui-merge-duplicates")


def test_the_judgment_sees_the_prompt_stack_and_each_shortlisted_agent():
    judge = Judge(_picks(build="frontend_engineer"))
    entry, got = _build(PANTRY, judge, stack=_stack("ui-merge-duplicates"))
    assert len(judge.calls) == 1, "one judgment for the whole start"
    item = next(c for c in judge.calls[0] if c["step_id"] == "build")
    assert item["plain"] == "engineering_captain"
    assert item["stack"] == {"languages": ["node"], "surfaces": ["ui"]}
    assert {"frontend_engineer", "engineering_captain"} <= {c["role_key"]
                                                           for c in item["candidates"]}
    assert all(c["about"] for c in item["candidates"])
    assert (entry["agent"], entry["how"], entry["why"]) == ("frontend_engineer", "model",
                                                            "judged frontend_engineer")
    assert "weak" not in entry and got["steps"]["preview"]["agent"] == "frontend_engineer"


def test_without_a_judgment_the_blender_linked_agent_never_takes_the_build():
    """The bug's shape on a project's own agents: words never move the build any more."""
    entry, _ = _build(PANTRY, None, stack=_stack("ui-merge-duplicates"))
    assert entry["agent"] == "engineering_captain" and entry["weak"] is True


@pytest.mark.parametrize("answer", [
    {"status": "decided", "assignments": {"build": "docs_writer"}, "reasons": {}},
    {"status": "decided", "assignments": {"build": "made_up_agent"}, "reasons": {}},
    {"status": "decided", "assignments": {}, "reasons": {}},
], ids=["outside-the-shortlist", "unknown", "no-answer"])
def test_a_pick_outside_the_shortlist_is_plain_and_weak_with_no_suggestion(answer):
    entry, _ = _build(PANTRY, Judge(answer))
    assert (entry["agent"], entry["how"]) == ("engineering_captain", "default")
    assert entry["weak"] is True and entry["suggested"] is None


def test_plain_with_a_suggestion_offers_only_a_shortlisted_agent():
    judge = Judge(lambda close: {"status": "decided", "assignments": {"build": "plain"},
                                 "reasons": {"build": "a small fix any engineer can make"},
                                 "suggestions": {"build": "frontend_engineer"}})
    entry, _ = _build(PANTRY, judge)
    assert entry["agent"] == "engineering_captain" and entry["weak"] is True
    assert entry["suggested"] == "frontend_engineer"
    assert entry["suggested_template"] == "Frontend Developer"
    assert entry["why"] == "the plain role agent: a small fix any engineer can make"
    judge = Judge(lambda close: {"status": "decided", "assignments": {"build": "plain"},
                                 "reasons": {}, "suggestions": {"build": "docs_writer"}})
    entry, _ = _build(PANTRY, judge)
    assert entry["suggested"] is None, "a suggestion outside the shortlist is dropped"


def _raises(close):
    raise RuntimeError("provider down")


@pytest.mark.parametrize("decide", [
    None,
    Judge({"status": "no_model", "reason": "no model connected"}),
    Judge(_raises),
], ids=["not-asked", "no-model", "error"])
def test_with_no_judgment_the_plain_role_runs_weak_with_no_suggestion(decide):
    entry, got = _build(PANTRY, decide, stack=_stack("ui-merge-duplicates"))
    assert (entry["agent"], entry["how"]) == ("engineering_captain", "default")
    assert entry["weak"] is True and entry["suggested"] is None
    assert got["steps"]["preview"]["agent"] == "engineering_captain"


def test_with_no_model_connected_the_plain_role_runs_weak():
    spec = copy.deepcopy(wc.entry_spec(next(e for e in wc.CATALOGUE
                                            if e["key"] == "standard_product_delivery")))
    judge = Judge(_picks(build="frontend_engineer"))
    got = ss.plan(spec, PANTRY, _project_agents(), settings=SETTINGS, model_ready=False,
                  decide=judge)
    assert judge.calls == [] and got["steps"]["build"]["weak"] is True
    assert got["steps"]["build"]["suggested"] is None


def test_the_judgment_is_cached_per_prompt_stack_and_shortlists():
    ss._JUDGED.clear()  # noqa: SLF001
    judge = Judge(_picks(build="frontend_engineer"))
    stack = _stack("ui-merge-duplicates")
    first, _ = _build(PANTRY, judge, stack=stack, cache=True)
    second, got = _build(PANTRY, judge, stack=stack, cache=True)
    assert len(judge.calls) == 1, "the same start pays once"
    assert first["agent"] == second["agent"] == "frontend_engineer"
    assert got["model"].get("cached") is True and "cost_usd_micros" not in got["model"]
    _build(PANTRY, judge, stack={"languages": ["python"], "surfaces": ["backend"]}, cache=True)
    _build(PANTRY + " Also keep the list sorted.", judge, stack=stack, cache=True)
    assert len(judge.calls) == 3, "another stack or prompt is judged again"
    failing = Judge({"status": "no_model", "reason": "down"})
    _build("Another prompt", failing, stack=stack, cache=True)
    _build("Another prompt", failing, stack=stack, cache=True)
    assert len(failing.calls) == 2, "a missing model is never cached"
    ss._JUDGED.clear()  # noqa: SLF001


def test_the_switch_turns_the_judgment_off(monkeypatch):
    """`propose` hands no judgment over when step_staffing_judgment_enabled is off."""
    off = types.SimpleNamespace(**vars(SETTINGS), step_staffing_judgment_enabled=False)
    assert ss.judgment_enabled(SETTINGS) and not ss.judgment_enabled(off)
    seen = {}

    def plan(spec, brief, agents, **kw):
        seen.update(kw)
        return {}

    monkeypatch.setattr(ss, "plan", plan)
    monkeypatch.setattr(ss, "_profiles", lambda *a, **k: [])
    monkeypatch.setattr(ss, "project_stack", lambda *a, **k: {})
    monkeypatch.setattr(ss, "_experience", lambda *a, **k: {})
    monkeypatch.setattr(ss, "_Passports", lambda *a, **k: None)
    ss.propose(None, off, "p", {"steps": []}, PANTRY, decide=lambda *a: {}, model_ready=True)
    assert seen["decide"] is None
    ss.propose(None, SETTINGS, "p", {"steps": []}, PANTRY, decide=lambda *a: {},
               model_ready=True)
    assert seen["decide"] is not None and seen["cache"] is True


def test_the_scripted_engine_judges_with_plain_and_the_stack_in_the_prompt():
    """Through the real decision pipeline (AgentService.decide) with a scripted model."""
    import json

    from ._decision_stub import DecisionModel

    reply = json.dumps({"action": "assign", "confidence": 0.9, "reason": "mobile work",
                        "arguments": {"assignments": {"build": "plain"},
                                      "reasons": {"build": "no mobile specialist fits"},
                                      "suggestions": {"build": "mobile"}}})
    model = DecisionModel("assign", reply=reply)
    close = [{"step_id": "build", "label": "Build", "plain": "engineering_captain",
              "stack": {"languages": ["swift"], "surfaces": []}, "candidates": [
                  {"role_key": "mobile", "name": "Mobile App Builder",
                   "about": "Builds native iOS and Android apps.", "notes": []}]}]
    settings = types.SimpleNamespace(**vars(SETTINGS), agent_decision_confidence=0.0)
    got = ss.ask_model(None, settings, "p_none", "A SwiftUI settings screen", close,
                       adapter=model)
    assert got["status"] == "decided" and got["assignments"] == {"build": "plain"}
    assert got["suggestions"] == {"build": "mobile"}
    prompt = model.prompts[0]
    assert "The project's languages: swift." in prompt
    assert "mobile: Mobile App Builder — Builds native iOS and Android apps." in prompt


def test_the_why_is_plain_text():
    judge = Judge(lambda close: {"status": "decided", "assignments": {"build": "plain"},
                                 "reasons": {"build": "<b>keep</b> it\n<script>x()</script>"}})
    entry, _ = _build(PANTRY, judge)
    assert entry["why"] == "the plain role agent: keep it x()"
    assert ss.plain_text("a\x00b  <i>c</i>") == "a b c"


# ── Starts that cannot ask a model (Postgres, committed rows; DB only via testdb.sh) ────────

import time  # noqa: E402
import uuid  # noqa: E402

from sqlalchemy import text  # noqa: E402

from tests.test_step_agents_are_staffed_from_the_prompt import (  # noqa: E402,F401
    UI, committed, pg_engine)


def _ui_b(c, s, p, b, close):
    return {"status": "decided", "assignments": {"build": "ui_engineer_b"},
            "reasons": {"build": "owns the dashboard"}}


def _real():
    from boss_engine.config import get_settings

    return get_settings()


def _start(pg_engine, pid, version_id, run_input, **kw):
    from boss_engine.services import workflows

    run_input = dict(run_input)
    # A start card's swaps go in as the door passes them (input.step_agents is server-only).
    card = run_input.pop(step_agents_key(), None)
    with pg_engine.begin() as conn:
        run = workflows.start_run(conn, project_id=pid, actor="ceo", input_data=run_input,
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                  workflow_version_id=version_id, card_agents=card, **kw)
    return run["id"]


def _staffing(pg_engine, run_id):
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                            {"r": run_id}).scalar()[ss.RUN_STAFFING]


def _until(check, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.1)
    return check()


BRIEF = {"directive": UI, "title": "Sales dashboard"}


def run_staffing_job(pg_engine, pid, run_id, *, decide=None):
    """Lease the run's queued `workflow.staffing.judge` job and run it, as the worker does."""
    return run_job(pg_engine, pid, f"staffing:run:{run_id}", decide=decide)


def run_job(pg_engine, pid, dedupe_key, *, decide=None):
    from boss_engine.services.jobs import JobLeaseService

    with pg_engine.begin() as conn:
        job_id = conn.execute(text("SELECT id FROM jobs WHERE project_id = :p AND kind = :k "
                                   "AND dedupe_key = :d"),
                              {"p": pid, "k": ss.JOB_KIND, "d": dedupe_key}).scalar()
        assert job_id, f"the judgment was queued with its write: {dedupe_key}"
        leased = JobLeaseService(_real()).lease_owned_job(
            conn, project_id=pid, job_id=job_id, worker_id="w_staff", lease_ttl_seconds=60)
    return ss.execute_job(pg_engine, _real(), job_id=job_id, worker_id="w_staff",
                          lease_token=leased["lease_token"], decide=decide)


def test_a_judged_start_is_kept_and_reused_where_no_model_may_be_asked(pg_engine, committed,
                                                                        monkeypatch):
    pid, version_id = committed
    monkeypatch.setattr(ss, "after_start", lambda *a, **k: None)
    judged = ss.settle_for_start(pg_engine, _real(), pid, run_input=BRIEF, workflow_key="spd",
                                 decide=_ui_b)
    assert judged["steps"]["build"]["agent"] == "ui_engineer_b"
    # A start inside a transaction (a schedule, an internal door) reuses it.
    staffing = _staffing(pg_engine, _start(pg_engine, pid, version_id, BRIEF))
    assert staffing["settled"] == "stored" and staffing["steps"]["build"]["agent"] == "ui_engineer_b"


def test_a_stale_judgment_is_never_reused(pg_engine, committed, monkeypatch):
    pid, version_id = committed
    monkeypatch.setattr(ss, "after_start", lambda *a, **k: None)
    ss.settle_for_start(pg_engine, _real(), pid, run_input=BRIEF, workflow_key="spd",
                        decide=_ui_b)
    with pg_engine.begin() as conn:  # the agents changed: a link, a pause
        conn.execute(text("UPDATE roles SET lifecycle = 'paused' WHERE project_id = :p "
                          "AND role_key = 'ui_engineer_a'"), {"p": pid})
    staffing = _staffing(pg_engine, _start(pg_engine, pid, version_id, BRIEF))
    assert staffing["settled"] == "rule" and staffing["restaff"] == "pending"
    assert staffing["steps"]["build"]["agent"] == "engineering_captain"


def test_a_slow_judgment_starts_plain_and_lands_after_the_commit(pg_engine, committed,
                                                                 monkeypatch):
    pid, version_id = committed
    calls = []

    def slow(c, s, p, b, close):
        calls.append(1)
        time.sleep(1.5)
        return _ui_b(c, s, p, b, close)

    monkeypatch.setattr(ss, "ask_model", slow)
    monkeypatch.setattr(ss, "_covered", lambda *a: True)  # the person's grant covers them
    began = time.monotonic()
    given = ss.settle_for_start(pg_engine, _real(), pid, run_input=BRIEF, workflow_key="spd",
                                wait_s=0.2)
    assert given is None and time.monotonic() - began < 1.0, "the person never waits it out"
    run_id = _start(pg_engine, pid, version_id, BRIEF, staffing=given)
    first = _staffing(pg_engine, run_id)
    assert first["steps"]["build"]["agent"] == "engineering_captain"
    assert first["restaff"] == "pending"
    # The re-staff is a worker job queued with the run (BOSSAPP-1586): run it as a worker would.
    assert run_staffing_job(pg_engine, pid, run_id)["status"] == "succeeded"
    landed = _staffing(pg_engine, run_id)
    assert landed["restaff"] == "done"
    assert landed and landed["steps"]["build"]["agent"] == "ui_engineer_b"
    assert "build" in landed["restaffed"]
    assert len(calls) == 1, "the re-staff used the judgment in flight, never a second call"


def _plain_run(pg_engine, pid, version_id, monkeypatch, run_input=BRIEF):
    monkeypatch.setattr(ss, "after_start", lambda *a, **k: None)
    monkeypatch.setattr(ss, "_covered", lambda *a: True)  # the person's grant covers them
    run_id = _start(pg_engine, pid, version_id, run_input)
    assert _staffing(pg_engine, run_id)["restaff"] == "pending"
    return run_id


def test_the_restaff_fills_steps_not_started_and_leaves_started_ones(pg_engine, committed,
                                                                      monkeypatch):
    pid, version_id = committed
    run_id = _plain_run(pg_engine, pid, version_id, monkeypatch)
    got = ss.restaff_run(pg_engine, _real(), pid, run_id, decide=_ui_b)
    assert got["moved"] and _staffing(pg_engine, run_id)["steps"]["build"]["agent"] == \
        "ui_engineer_b"
    # The build has started on another run: the re-staff leaves it with its agent.
    run_id = _plain_run(pg_engine, pid, version_id, monkeypatch,
                        {**BRIEF, "title": "Sales dashboard, again"})
    with pg_engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, step_kind, "
            "status, started_at) VALUES (:i, :p, :r, 'build', 'capability', 'running', now()) "
            "ON CONFLICT (workflow_run_id, step_id, iteration) DO UPDATE SET status = 'running', "
            "started_at = now()"), {"i": f"wsr_{uuid.uuid4().hex[:12]}", "p": pid, "r": run_id})
    got = ss.restaff_run(pg_engine, _real(), pid, run_id, decide=_ui_b)
    staffing = _staffing(pg_engine, run_id)
    assert "build" not in got["moved"]
    assert staffing["steps"]["build"]["agent"] == "engineering_captain"
    assert staffing["restaff"] == "done"
    # Nothing pending: a second re-staff does nothing.
    assert ss.restaff_run(pg_engine, _real(), pid, run_id, decide=_ui_b)["status"] == "skipped"


def test_a_start_card_pick_is_never_restaffed(pg_engine, committed, monkeypatch):
    pid, version_id = committed
    run_id = _plain_run(pg_engine, pid, version_id, monkeypatch,
                        {**BRIEF, step_agents_key(): {"build": "backend_engineer"}})
    got = ss.restaff_run(pg_engine, _real(), pid, run_id, decide=_ui_b)
    assert "build" not in got["moved"]


def step_agents_key():
    from boss_engine.services import step_agents

    return step_agents.RUN_STEP_AGENTS


def test_a_child_run_inherits_its_parents_judgment(pg_engine, committed, monkeypatch):
    pid, version_id = committed
    monkeypatch.setattr(ss, "after_start", lambda *a, **k: None)
    given = ss.settle_for_start(pg_engine, _real(), pid, run_input=BRIEF, workflow_key="spd",
                                decide=_ui_b)
    parent = _start(pg_engine, pid, version_id, BRIEF, staffing=given)
    child = _start(pg_engine, pid, version_id, {"directive": "Follow-up: tidy the charts", "title": "Tidy the charts"},
                   parent_run_id=parent)
    staffing = _staffing(pg_engine, child)
    assert staffing["settled"] == "inherited" and staffing["inherited_from"] == parent
    assert staffing["steps"]["build"]["agent"] == "ui_engineer_b"


def test_a_schedule_is_judged_when_saved_and_its_firing_uses_it(pg_engine, committed,
                                                                monkeypatch):
    from boss_engine.services import workflow_schedules

    pid, version_id = committed
    monkeypatch.setattr(ss, "ask_model", _ui_b)
    with pg_engine.begin() as conn:
        made = workflow_schedules.create(conn, project_id=pid, workflow_key="spd",
                                         name="Weekly dashboard", cadence="daily", minute=0,
                                         hour=6, actor="ceo", input_data=dict(BRIEF))
    # The judgment is a worker job queued with the save (BOSSAPP-1586): run it as a worker would.
    assert run_job(pg_engine, pid, f"staffing:schedule:{made['id']}:"
                   f"{ss._brief_hash(ss.brief_of(BRIEF))}")["judged"] is True
    kept = _kept_for_schedule(pg_engine, pid, version_id, made["id"])
    assert kept and kept["steps"]["build"]["agent"] == "ui_engineer_b"
    with pg_engine.begin() as conn:
        staffing = ss.for_schedule(conn, _real(), pid, made["id"], version_id, dict(BRIEF))
    assert staffing["steps"]["build"]["agent"] == "ui_engineer_b"
    monkeypatch.setattr(ss, "after_start", lambda *a, **k: None)
    fired = _staffing(pg_engine, _start(pg_engine, pid, version_id, BRIEF, staffing=staffing))
    assert fired["steps"]["build"]["agent"] == "ui_engineer_b"


def _kept_for_schedule(pg_engine, pid, version_id, schedule_id):
    with pg_engine.connect() as conn:
        return ss.stored_proposal(conn, pid, version_id, ss.schedule_key(schedule_id),
                                  ss.current_fingerprint(conn, _real(), pid))


def test_a_judged_specialist_runs_as_proposed_and_is_consented_to(pg_engine, committed,
                                                                   monkeypatch):
    from boss_engine.identity import consent
    from boss_engine.services import step_agents

    pid, version_id = committed
    monkeypatch.setattr(ss, "after_start", lambda *a, **k: None)
    given = ss.settle_for_start(pg_engine, _real(), pid, run_input=BRIEF, workflow_key="spd",
                                decide=_ui_b)
    run_id = _start(pg_engine, pid, version_id, BRIEF, staffing=given)
    spec = copy.deepcopy(wc.entry_spec(next(e for e in wc.CATALOGUE
                                            if e["key"] == "standard_product_delivery")))
    build = next(s for s in spec["steps"] if s["id"] == "build")
    with pg_engine.connect() as conn:
        stored = conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                              {"r": run_id}).scalar()
        step = step_agents.with_run_agent(conn, pid, build, stored)
        ran = step_agents.resolve(conn, None, pid, step, actor="ceo")
        roles, _, _ = consent.workflow_needs(conn, pid, {"steps": [build]}, stored)
    assert (ran["agent"], ran["how"]) == ("ui_engineer_b", "proposed")
    assert "ui_engineer_b" in roles


# ── The re-staff's apply: separation of duties on the agents steps will FINALLY have ─────────

SOD_SPEC = {"steps": [{"id": "build", "kind": "capability", "binding": {"capability": "build"}},
                      {"id": "review", "kind": "capability", "binding": {"capability": "review"}},
                      {"id": "research", "kind": "capability",
                       "binding": {"capability": "research"}}]}
PLAIN_STEPS = {"build": {"agent": "engineering_captain", "how": "default", "weak": True},
               "review": {"agent": "qa", "how": "default", "weak": True},
               "research": {"agent": "pm", "how": "default", "weak": True}}
SWAP = {"build": {"agent": "frontend_engineer", "how": "model"},
        "review": {"agent": "engineering_captain", "how": "model"},
        "research": {"agent": "first_principles_researcher", "how": "model"}}


def _apply(*, started=(), card=None, refuse=()):
    return ss.apply_judgment(SOD_SPEC, dict(PLAIN_STEPS), SWAP, started=set(started),
                             card=card or {}, covered=lambda agent: agent not in refuse)


def test_the_judgment_applies_whole_when_nothing_crosses():
    steps, moved = _apply()
    assert moved == ["build", "research", "review"]
    assert steps["review"]["agent"] == "engineering_captain"
    assert steps["build"]["agent"] == "frontend_engineer"


def test_a_build_that_started_mid_judgment_keeps_its_reviewer_off_it():
    """The build started with the plain captain while the judgment ran: the judged review by
    that same captain would check its own build, so it is dropped."""
    steps, moved = _apply(started={"build"})
    assert steps["build"]["agent"] == "engineering_captain"
    assert steps["review"]["agent"] == "qa" and "review" not in moved
    assert "research" in moved, "a step on neither side still moves"


def test_a_refused_move_never_lets_the_plain_builder_review():
    steps, moved = _apply(refuse={"frontend_engineer"})
    assert steps["build"]["agent"] == "engineering_captain"
    assert steps["review"]["agent"] == "qa" and moved == ["research"]


def test_a_start_card_builder_is_never_the_judged_reviewer():
    steps, moved = _apply(card={"build": "engineering_captain"})
    assert "build" not in moved and steps["review"]["agent"] == "qa"


def test_applying_twice_changes_nothing():
    once, _ = _apply()
    twice, moved = ss.apply_judgment(SOD_SPEC, once, SWAP, started=set(), card={},
                                     covered=lambda agent: True)
    assert twice == once and moved == []


class _Grant:
    def __init__(self, agents):
        self.agent_ids = agents


@pytest.mark.parametrize("authority, agent, grant, ok", [
    (None, "agt_fe", None, False),                       # no authority recorded on the run
    ("no_grant", "agt_fe", None, False),                 # a run with no grant
    ("grant", None, _Grant(["agt_fe"]), False),          # an agent with no identity
    ("grant", "agt_fe", _Grant(["agt_qa"]), False),      # the agent left (was never in) the grant
    ("grant", "agt_fe", _Grant(["agt_fe"]), True),
], ids=["no-authority", "no-grant", "no-identity", "outside-the-grant", "covered"])
def test_a_step_moves_only_to_an_agent_the_person_consented_to(monkeypatch, authority, agent,
                                                              grant, ok):
    from boss_engine.identity import consent, grants, runs
    from boss_engine.identity.lineage import Acting

    acting = None if authority is None else Acting(
        principal_id="usr_1", org_id="org_1",
        grant_id="grt_1" if authority == "grant" else None)
    monkeypatch.setattr(consent, "recorded_authority", lambda db, run_id: acting)
    monkeypatch.setattr(runs, "agent_for_role", lambda db, p, r: agent)
    monkeypatch.setattr(grants, "load", lambda gid, db=None: grant)
    monkeypatch.setattr(grants, "is_live", lambda g: True)
    assert ss._covered(None, "p", "wfr_1", "frontend_engineer") is ok  # noqa: SLF001


def _input_becomes_unreadable(pg_engine, run_id):
    """Another writer leaves the run's input as something other than an object."""
    def corrupt(*_a, **_k):
        with pg_engine.begin() as conn:
            conn.execute(text("UPDATE workflow_runs SET input = CAST(:v AS JSONB) WHERE id = :r"),
                         {"v": '["not", "an", "object"]', "r": run_id})
        return True
    return corrupt


def _raw_input(pg_engine, run_id):
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                            {"r": run_id}).scalar()


@pytest.mark.parametrize("hook", ["_stale_pending", "_wait_inflight"])
def test_a_run_input_read_as_no_object_is_never_written_whole(pg_engine, committed,
                                                               monkeypatch, hook):
    """Review of #481: the re-staff writes the run's input WHOLE (sealed at rest). A value read
    under the lock that is not an object was treated as {} and the write kept only the staffing
    key: every other input of the run was wiped. Now nothing is written."""
    pid, version_id = committed
    run_id = _plain_run(pg_engine, pid, version_id, monkeypatch)
    monkeypatch.setattr(ss, hook, _input_becomes_unreadable(pg_engine, run_id))
    got = ss.restaff_run(pg_engine, _real(), pid, run_id, decide=_ui_b)
    assert got == {"status": "skipped", "reason": "run input unreadable"}
    assert _raw_input(pg_engine, run_id) == ["not", "an", "object"]


def test_the_input_object_reads_only_an_object():
    assert ss._input_object({"a": 1}) == {"a": 1}  # noqa: SLF001
    assert ss._input_object('{"a": 1}') == {"a": 1}  # noqa: SLF001
    for value in (None, [], "x", '["a"]', 3):
        assert ss._input_object(value) is None  # noqa: SLF001


def test_a_pending_restaff_left_by_a_restart_ages_out():
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(minutes=ss.STALE_PENDING_MINUTES + 1))
    assert ss._stale_pending({"restaff": "pending", "at": old.isoformat()})  # noqa: SLF001
    assert not ss._stale_pending({"restaff": "pending",  # noqa: SLF001
                                  "at": datetime.now(timezone.utc).isoformat()})
    assert not ss._stale_pending({"restaff": "done", "at": old.isoformat()})  # noqa: SLF001


def test_kept_judgments_age_out_with_their_prompt_text():
    from boss_engine.services import telemetry_retention

    policy = telemetry_retention.POLICY_BY_KEY["step_staffing_proposals"]
    assert (policy.table, policy.ts, policy.default_days) == ("step_staffing_proposals",
                                                              "used_at", 30)
