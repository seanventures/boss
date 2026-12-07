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

Pure: the catalogue, the benchmark fixtures on disk and file lists, no database.
"""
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
