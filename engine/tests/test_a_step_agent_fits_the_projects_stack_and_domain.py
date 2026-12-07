"""A step agent fits the project's stack and domain, not one word of the prompt (BOSSAPP-1567 fix).

Given the whole Agency catalogue, T4's ranker gave a web shopping-list fix (the benchmark's
pantry-ui, `ui-merge-duplicates`) to the Blender Add-on Engineer: "adding an item" shared the word
"add" with "Add-on", and the ranker read nothing but words. Now (step_staffing.fit):

* DOMAIN excludes: a template from a division the prompt is not about is a mismatch;
* STACK is a hint only: a template's languages are read partially, so a conflict never bans;
* SURFACE only tie-breaks, scaled by the brief fit;
* STRONG needs a real brief fit. A specialist takes a step only when strong; with none, the plain
  role agent runs it and the proposal says `weak`, with a suggested template.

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
    assert ranked.index(blender) > max(i for i, r in enumerate(ranked) if r["fit"] != "mismatch")


def test_the_fixtures_stacks_are_read_from_their_files():
    assert _stack("ui-merge-duplicates") == {"languages": ["node"], "surfaces": ["ui"]}
    assert _stack("svc-double-booking") == {"languages": ["node"], "surfaces": ["backend"]}
    assert _stack("be-redelivery") == {"languages": ["python"], "surfaces": ["backend"]}
    assert ss.stack_of_paths([]) == {"languages": [], "surfaces": []}


# ── UI, service and backend: each gets an agent that fits ────────────────────────────────────

def _fits_or_plain(picked: dict, ranked: list[dict]) -> None:
    """A specialist only on a real brief fit, never a mismatch; else the plain role, weak."""
    if picked["agent"] is None:
        assert picked["weak"] is True
        assert picked["suggested"] is None or next(
            r for r in ranked if r["role_key"] == picked["suggested"])["fit"] != "mismatch"
        return
    chosen = next(r for r in ranked if r["role_key"] == picked["agent"])
    assert chosen["fit"] == "strong" and chosen["brief_fit"] >= ss.STRONG_FIT, chosen
    assert all(r["brief_fit"] >= ss.STRONG_FIT for r in ranked if r["fit"] == "strong")


@pytest.mark.parametrize("task_id", ["ui-merge-duplicates", "ui-view-filter", "svc-double-booking",
                                     "svc-free-time", "be-redelivery", "be-fx"])
def test_each_fixture_gets_a_fitting_template_or_the_plain_role(task_id):
    picked, ranked = _pick(_brief(task_id), _stack(task_id))
    _fits_or_plain(picked, ranked)
    if picked["agent"]:
        assert CATALOGUE[picked["agent"]]["division"] == "engineering"


def test_the_service_fixture_gets_the_api_platform_engineer():
    picked, _ = _pick(_brief("svc-double-booking"), _stack("svc-double-booking"))
    assert picked == {"agent": "agency_engineering_api_platform_engineer", "weak": False,
                      "suggested": None}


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


@pytest.mark.parametrize("task_id", ["ui-merge-duplicates", "svc-double-booking",
                                     "be-redelivery"])
def test_a_projects_own_agents_staff_each_fixture_without_the_blender_link(task_id):
    entry = _build(task_id)
    assert entry["agent"] != "software_engineer", entry
    if entry["agent"] == "engineering_captain":
        assert entry["how"] == "default" and entry["weak"] is True
    else:
        assert entry["how"] == "ranked" and not entry.get("weak")
    blender = next(a for a in entry["alternatives"] if a["role_key"] == "software_engineer")
    assert blender["fit"] == "mismatch", "the Blender-linked agent is listed, and says why"


def test_a_ui_prompt_on_a_web_ui_goes_to_the_frontend_engineer():
    from tests.test_step_agents_are_staffed_from_the_prompt import UI

    entry = _build("ui-merge-duplicates", brief=UI)
    assert (entry["agent"], entry["how"]) == ("frontend_engineer", "ranked")


# ── A mismatched specialist never wins, whatever the words ───────────────────────────────────

#: Other stacks (BOSSAPP-1567 review): a file list and a prompt, and the templates a near-zero
#: brief fit used to make "strong" through the surface alone.
STACKS = {
    "go-service": (["go.mod", "cmd/orders/main.go", "internal/orders/store.go"],
                   "Add an endpoint to cancel an order and refund the payment in the orders service"),
    "spring-boot": (["pom.xml", "src/main/java/com/acme/Application.java",
                     "src/main/resources/application.yml"],
                    "Add a GET /accounts/{id}/statements endpoint returning the last 12 statements"),
    "python-etl": (["requirements.txt", "etl/extract.py", "etl/load.py"],
                   "Make the nightly ETL job skip rows with a missing customer id and log how "
                   "many it skipped"),
    "swift-ios": (["App.xcodeproj/project.pbxproj", "Sources/App/ContentView.swift"],
                  "Add a settings screen with a dark mode toggle to the iOS app"),
    "kotlin-android": (["app/build.gradle.kts", "app/src/main/java/com/acme/MainActivity.kt"],
                       "Show an offline banner in the Android app when the network drops"),
    "flutter": (["pubspec.yaml", "lib/main.dart", "lib/cart.dart"],
                "Let users swipe to delete a cart item in the Flutter app"),
    "terraform": (["main.tf", "variables.tf", "modules/vpc/main.tf"],
                  "Add a private subnet and NAT gateway to the VPC module"),
    "monorepo": (["services/api/go.mod", "services/api/main.go", "apps/web/package.json",
                  "apps/web/src/index.ts", "jobs/etl/job.py"],
                 "Add a retry with backoff when the billing webhook fails"),
}
WRONG_BEFORE = {"agency_engineering_wordpress_shopping_cart", "agency_engineering_rag_pipeline_engineer",
                "agency_engineering_video_streaming_engineer", "agency_engineering_uswds_developer",
                BLENDER}


@pytest.mark.parametrize("case", sorted(STACKS))
def test_no_near_zero_fit_template_is_strong_on_any_stack(case):
    paths, brief = STACKS[case]
    picked, ranked = _pick(brief, ss.stack_of_paths(paths))
    _fits_or_plain(picked, ranked)
    assert picked["agent"] not in WRONG_BEFORE, (case, picked)


def test_other_stacks_are_read_and_only_server_code_is_backend():
    read = {k: ss.stack_of_paths(v[0]) for k, v in STACKS.items()}
    assert read["flutter"] == {"languages": ["dart"], "surfaces": []}
    assert read["terraform"] == {"languages": ["terraform"], "surfaces": []}
    assert read["swift-ios"]["surfaces"] == [] and read["kotlin-android"]["surfaces"] == []
    assert read["go-service"] == {"languages": ["go"], "surfaces": ["backend"]}
    assert read["monorepo"] == {"languages": ["go", "node", "python"], "surfaces": ["backend"]}


@pytest.mark.parametrize("case", ["swift-ios", "kotlin-android"])
def test_a_partial_language_read_never_bans_the_mobile_app_builder(case):
    paths, brief = STACKS[case]
    _, ranked = _pick(brief, ss.stack_of_paths(paths))
    mobile = next(r for r in ranked if r["role_key"] == "agency_engineering_mobile_app_builder")
    assert mobile["fit"] != "mismatch"


def test_a_language_conflict_is_said_but_never_a_mismatch():
    brief = "Add a Blender add-on style panel for adding items to the shopping list"
    _, ranked = _pick(brief, _stack("ui-merge-duplicates"))
    for r in ranked:
        assert not any("names " in why for why in r["mismatch"])
    blender = next(r for r in ranked if r["role_key"] == BLENDER)
    assert any("names python; this project is node" in s for s in blender["signals"])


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


def test_one_rare_word_in_common_is_never_a_strong_fit():
    """"Add a GET endpoint" shares only "add" with the Blender "Add-on" Engineer."""
    paths, brief = STACKS["spring-boot"]
    _, ranked = _pick(brief, ss.stack_of_paths(paths))
    blender = next(r for r in ranked if r["role_key"] == BLENDER)
    assert blender["fit"] != "strong"


def test_a_plain_role_agent_works_on_its_surface_too():
    plain = [{"role_key": "backend_engineer", "name": "Backend Engineer", "mission":
              "Build and test server code: services, jobs and their data"},
             {"role_key": "frontend_engineer", "name": "Frontend Engineer", "mission":
              "Build and test web pages and components"}]
    ranked = ss.rank(_brief("svc-double-booking"), IMPLEMENT, plain, weights=WEIGHTS,
                     settings=SETTINGS, stack=_stack("svc-double-booking"))
    backend = next(r for r in ranked if r["role_key"] == "backend_engineer")
    assert any("works on backend code" in s for s in backend["signals"])
