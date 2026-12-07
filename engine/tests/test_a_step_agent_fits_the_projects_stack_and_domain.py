"""A step agent fits the project's stack and domain, not one word of the prompt (BOSSAPP-1567 fix).

Given the whole Agency catalogue, T4's ranker gave a web shopping-list fix (the benchmark's
pantry-ui, `ui-merge-duplicates`) to the Blender Add-on Engineer: "adding an item" shared the word
"add" with "Add-on", and the ranker read nothing but words. Now every candidate is checked first
against what the project and the catalogue already say (step_staffing.fit):

* STACK: a template tied to one language (its name and description, read by stacks' registry)
  is a mismatch on a project built in another;
* DOMAIN: a template from a division the prompt is not about is a mismatch;
* SURFACE: a template written for the Frontend (Backend) Engineer fits a web UI (backend code).

A mismatch never takes a step; a specialist needs a strong fit; with none, the plain role agent
runs the step and the proposal says `weak`, with a suggested template. Pure: the catalogue and
the benchmark fixtures on disk, no database.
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
POOL = [_as_agent(t) for t in CATALOGUE.values() if t["role_key"] in BUILDERS]


def _pick(brief: str, stack, pool=POOL) -> tuple[dict, list[dict]]:
    ranked = ss.rank(brief, IMPLEMENT, pool, weights=WEIGHTS, settings=SETTINGS, stack=stack)
    return ss.choose(ranked), ranked


# ── The bug, reproduced on the benchmark's own fixture ─────────────────────────────────────────

@pytest.mark.parametrize("stack", ["fixture", None], ids=["with-stack", "brief-only"])
def test_the_blender_template_never_builds_the_shopping_list_fix(stack):
    picked, ranked = _pick(_brief("ui-merge-duplicates"),
                           _stack("ui-merge-duplicates") if stack else None)
    blender = next(r for r in ranked if r["role_key"] == BLENDER)
    assert picked["agent"] != BLENDER
    assert blender["fit"] == "mismatch"
    assert any("Game Development specialist" in why for why in blender["mismatch"]), \
        "the domain alone rules it out, even with no stack read"
    if stack:
        assert any("written for python" in why for why in blender["mismatch"])
        assert ranked.index(blender) > max(i for i, r in enumerate(ranked) if r["fit"] != "mismatch")


def test_the_fixtures_stacks_are_read_from_their_files():
    assert _stack("ui-merge-duplicates") == {"languages": ["node"], "surfaces": ["ui"]}
    assert _stack("svc-double-booking") == {"languages": ["node"], "surfaces": ["backend"]}
    assert _stack("be-redelivery") == {"languages": ["python"], "surfaces": ["backend"]}
    assert ss.stack_of_paths([]) == {"languages": [], "surfaces": []}


# ── UI, service and backend: each gets an agent that fits ────────────────────────────────────

@pytest.mark.parametrize("task_id, surface", [("ui-merge-duplicates", "frontend_engineer"),
                                              ("ui-view-filter", "frontend_engineer"),
                                              ("svc-double-booking", "backend_engineer"),
                                              ("svc-free-time", "backend_engineer"),
                                              ("be-redelivery", "backend_engineer"),
                                              ("be-fx", "backend_engineer")])
def test_each_fixture_gets_a_template_for_its_surface_from_the_whole_catalogue(task_id, surface):
    picked, ranked = _pick(_brief(task_id), _stack(task_id))
    chosen = CATALOGUE[picked["agent"]]
    assert not picked["weak"]
    assert chosen["role_key"] == surface, f"{task_id}: {chosen['name']}"
    assert chosen["division"] == "engineering", f"{task_id}: {chosen['name']}"
    assert next(r for r in ranked if r["role_key"] == picked["agent"])["fit"] == "strong"


def _project_agents() -> list[dict]:
    """The shipped builders, the Software Engineer linked to the Blender template (an operator
    may link any template) and the Backend Engineer to the API Platform Engineer."""
    from tests.test_step_agents_are_staffed_from_the_prompt import AGENTS

    links = {"software_engineer": BLENDER,
             "backend_engineer": "agency_engineering_api_platform_engineer"}
    out = []
    for agent in copy.deepcopy(AGENTS):
        if agent["role_key"] in links:
            t = CATALOGUE[links[agent["role_key"]]]
            agent["template"] = {"template_id": t["id"], "name": t["name"],
                                 "description": t["description"],
                                 "division_label": t["division_label"],
                                 "role_key": t["role_key"], "vibe": ""}
        out.append(agent)
    return out


def _build(task_id: str, *, brief: str = "", stack=..., agents=None) -> dict:
    spec = copy.deepcopy(wc.entry_spec(next(e for e in wc.CATALOGUE
                                            if e["key"] == "standard_product_delivery")))
    got = ss.plan(spec, brief or _brief(task_id), agents or _project_agents(), settings=SETTINGS,
                  stack=_stack(task_id) if stack is ... else stack,
                  decide=lambda close: {"status": "decided", "assignments": {}, "reasons": {}})
    return got["steps"]["build"]


@pytest.mark.parametrize("task_id, builder", [("ui-merge-duplicates", "frontend_engineer"),
                                              ("svc-double-booking", "backend_engineer"),
                                              ("be-redelivery", "backend_engineer")])
def test_a_projects_own_agents_staff_each_fixture_by_its_surface(task_id, builder):
    entry = _build(task_id)
    assert entry["agent"] == builder, entry
    assert entry["how"] == "ranked" and not entry.get("weak")
    mismatch = next(a for a in entry["alternatives"] if a["role_key"] == "software_engineer")
    assert mismatch["fit"] == "mismatch", "the Blender-linked agent is listed, and says why"


# ── A mismatched specialist never wins, whatever the words ───────────────────────────────────

def test_a_specialist_of_another_stack_never_wins_even_when_the_words_are_its_own():
    brief = "Add a Blender add-on style panel for adding items to the shopping list"
    picked, ranked = _pick(brief, _stack("ui-merge-duplicates"))
    blender = next(r for r in ranked if r["role_key"] == BLENDER)
    assert blender["fit"] == "mismatch" and "written for python" in blender["mismatch"][0]
    assert picked["agent"] != BLENDER
    entry = _build("ui-merge-duplicates", brief=brief)
    assert entry["agent"] != "software_engineer", entry


@pytest.mark.parametrize("task_id", sorted(TASKS))
def test_no_suite_task_is_ever_given_a_mismatched_or_off_domain_template(task_id):
    """The class, over every benchmark task: plain web apps, services, jobs and libraries."""
    picked, ranked = _pick(_brief(task_id), _stack(task_id))
    if picked["agent"]:
        assert next(r for r in ranked if r["role_key"] == picked["agent"])["fit"] != "mismatch"
        assert CATALOGUE[picked["agent"]]["division"] not in (
            "game-development", "gis", "spatial-computing"), CATALOGUE[picked["agent"]]["name"]
    assert ss.choose([r for r in ranked if r["fit"] == "mismatch"])["agent"] is None


def test_a_prompt_about_a_specialists_domain_still_gets_that_specialist():
    """Fit is not a ban: a Blender task goes to the Blender template, a web map to Web GIS."""
    picked, _ = _pick("Write a Blender add-on that validates mesh names before glTF export",
                      {"languages": ["python"], "surfaces": ["backend"]})
    assert picked["agent"] == BLENDER
    picked, _ = _pick("Add a parcel layer to our web map from PostGIS with geospatial filtering",
                      {"languages": ["node"], "surfaces": ["ui"]})
    assert CATALOGUE[picked["agent"]]["division"] == "gis"


# ── Nothing fits: the plain role agent, flagged weak ────────────────────────────────────────

NO_FIT = "Tidy the nightly rollover so it reads more clearly"


def test_with_no_fit_the_catalogue_offers_the_plain_role_and_a_suggestion():
    picked, ranked = _pick(NO_FIT, None)
    assert picked["agent"] is None and picked["weak"] is True
    assert picked["suggested"] and \
        next(r for r in ranked if r["role_key"] == picked["suggested"])["fit"] == "weak"


def test_with_no_fit_the_default_keeps_the_step_and_the_proposal_says_weak():
    entry = _build("", brief=NO_FIT, stack=None)
    assert entry["agent"] == "engineering_captain" and entry["how"] == "default"
    assert entry["weak"] is True
    assert entry["suggested"] and entry["suggested"] != "engineering_captain"
    assert "fits this prompt's stack and domain" in entry["why"]


def test_a_rule_close_call_is_never_settled_among_mismatches():
    ranked = ss.rank(_brief("ui-merge-duplicates"), IMPLEMENT, POOL, weights=WEIGHTS,
                     settings=SETTINGS, stack=_stack("ui-merge-duplicates"))
    assert all(r["fit"] != "mismatch" for r in ss.eligible(ranked))


def test_what_the_product_is_about_never_rules_out_the_steps_own_kind_of_work():
    """A "Sales dashboard" fits the Sales division best by its words, but building it is still
    engineering: the builders' HOME division (where the catalogue's templates for their roles
    are) is never a domain mismatch; only another division's specialist must earn its domain."""
    brief = ("Sales dashboard\nA React dashboard for sales managers: responsive charts, "
             "accessible forms, dark mode and fast screens on phones")
    picked, ranked = _pick(brief, {"languages": ["node"], "surfaces": ["ui"]})
    assert not [r["mismatch"] for r in ranked
                if CATALOGUE[r["role_key"]]["division"] == "engineering"
                and any("specialist" in why for why in r["mismatch"])]
    assert CATALOGUE[picked["agent"]]["role_key"] == "frontend_engineer"
    assert next(r for r in ranked if r["role_key"] == BLENDER)["fit"] == "mismatch"
