"""WHERE THE ACCEPTANCE STEP GOES (AA-L, BOSSAPP-1227; boss-acceptance-agent-lld.md §6.4, §11.2).

Pinned here, without a database:
  * every standard either carries the step at its place (after the build/preview/deploy it
    checks, before the report, the release and production) or is listed as not placed;
  * the step is bound to the build it checks and the running app it exercises;
  * API onboarding (Onboard a config file) checks its onboarding checklist against staging,
    after the contract tests and before production;
  * the "Add acceptance" suggestion and the order rule;
  * the step's ticket setting reaches the policy.
And with one (`eng`): the project upgrade adds the step to an UNEDITED seeded copy, records it
once, and only offers it to an edited one.
"""
from __future__ import annotations

import copy
import os
import uuid
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from boss_engine.services import two_pass
from boss_engine.services import workflow_catalogue as catalogue
from boss_engine.services import workflow_precheck as wp
from boss_engine.services import workflow_standards as standards
from boss_engine.services import workflows
from boss_engine.services.acceptance import filing, placement, policy

REPO = Path(__file__).resolve().parents[2]
TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"
)
#: What the verdict must be read before.
_RELEASE = {"report", "deploy", "release_approval", "promote_config", "ux_review"}


def _entry(key: str) -> dict:
    return next(e for e in catalogue.CATALOGUE if e["key"] == key)


def _by_id(steps):
    return {s["id"]: s for s in steps}


def _cap(step) -> str:
    return str((step.get("binding") or {}).get("capability") or "")


def _reachable(steps, start: str) -> set[str]:
    by_id, seen, stack = _by_id(steps), set(), [start]
    while stack:
        sid = stack.pop()
        if sid in seen or sid not in by_id:
            continue
        seen.add(sid)
        stack.extend(workflows._targets(by_id[sid]))  # noqa: SLF001
    return seen


def _without_acceptance(steps):
    """The standard as it shipped before AA-L: the step out, its predecessor led on."""
    steps = copy.deepcopy(steps)
    acc = next(s for s in steps if _cap(s) == "acceptance")
    for s in steps:
        if acc["id"] in (s.get("next") or []):
            s["next"] = [n for n in s["next"] if n != acc["id"]] + list(acc["next"])
    return [s for s in steps if s["id"] != acc["id"]]


# ── the standards ───────────────────────────────────────────────────────────────────────────

def test_acceptance_placed_in_each_standard_workflow():
    keys = {e["key"] for e in catalogue.CATALOGUE}
    assert set(placement.PLACEMENT) <= keys
    undecided = keys - set(placement.PLACEMENT) - placement.NOT_PLACED
    assert not undecided, f"a standard with no placement decision: {sorted(undecided)}"
    for key, rule in placement.PLACEMENT.items():
        steps = _entry(key)["steps"]
        accs = [s for s in steps if _cap(s) == "acceptance"]
        assert len(accs) == 1, key
        acc = accs[0]
        by_id = _by_id(steps)
        assert by_id[rule["after"]]["next"] == [acc["id"]], key
        # The verdict is read before the report and the release, never after them.
        after = _reachable(steps, acc["id"])
        before = set(placement.ancestors(steps, acc["id"]))
        assert {s["id"] for s in steps if _cap(s) in _RELEASE} & after, key
        assert not {s["id"] for s in steps if _cap(s) in _RELEASE} & before, key
        assert acc["captain"] == acc["default_captain"] == "acceptance_agent", key
        assert placement.misplaced(steps) == [], key
        inputs = acc["binding"]["inputs"]
        made = by_id[inputs["run_id"]["from_step"]]
        assert "code_task_run_id" in catalogue.CAPABILITIES[_cap(made)].produces, key
    for key in placement.NOT_PLACED & keys:
        assert not placement.has_acceptance(_entry(key)["steps"]), key


def test_every_standard_with_the_step_still_validates_and_keeps_its_two_passes():
    for key in placement.PLACEMENT:
        entry = _entry(key)
        spec = {"entry_step": entry["steps"][0]["id"], "steps": copy.deepcopy(entry["steps"])}
        workflows.validate_workflow_spec(spec)
        # The run resolves the same shape (two_pass is applied again at resolution).
        again = {"steps": entry["steps"], **({"more_tests": entry["more_tests"]}
                                              if "more_tests" in entry else {})}
        assert two_pass.with_more_tests(again)["steps"] == entry["steps"], key


def test_the_step_runs_before_the_pass_two_split_so_more_tests_never_races_a_send_back():
    steps = _entry("standard_product_delivery")["steps"]
    acc = _by_id(steps)["acceptance"]
    assert acc["next"] == ["pass_2"]
    assert acc["binding"]["inputs"]["run_id"] == {"from_step": "plrr", "field": "code_task_run_id"}
    assert acc["binding"]["inputs"]["preview_url"] == {"from_step": "preview",
                                                       "field": "preview_url"}


def test_incident_response_checks_quickly_before_the_person_approves():
    steps = _entry("incident_response")["steps"]
    acc = _by_id(steps)["acceptance"]
    assert _by_id(steps)["ci"]["next"] == ["acceptance"] and acc["next"] == ["report"]
    assert acc["binding"]["inputs"]["budget_minutes"] == 5


def test_api_onboarding_checks_its_checklist_on_staging_before_production():
    entry = _entry("onboard_config_file")
    by_id = _by_id(entry["steps"])
    acc = by_id["acceptance"]
    assert by_id["contract_tests"]["next"] == ["acceptance"]
    assert acc["next"] == ["production"]
    # The contract tests' failure still rolls staging back; it is never "accepted".
    assert by_id["contract_tests"]["on_error"] == "roll_back"
    inputs = acc["binding"]["inputs"]
    assert inputs["mode"] == "environment"
    assert inputs["deployed_url"] == {"from_step": "staging", "field": "deployed_url"}
    assert inputs["deployment_id"] == {"from_step": "staging", "field": "deployment_id"}
    assert inputs["run_id"] == {"from_step": "fix", "field": "code_task_run_id"}
    # The example's onboarding checklist is the contract the step checks.
    example = catalogue.BRIEFS["onboard_config_file"]["example"]
    assert example["acceptance_criteria"] == catalogue.ONBOARDING_CHECKLIST
    assert len(catalogue.ONBOARDING_CHECKLIST) >= 5
    schema = catalogue.input_schema_for(entry)
    assert "acceptance_criteria" in schema["properties"]
    # The outcome said on the partner's PR leads with the verdict when the step ran.
    assert "{steps.acceptance.output.note}" in catalogue.ONBOARD_REPORTS["live"][0]


def test_the_flag_turns_the_step_off():
    assert placement.step_enabled({})
    assert placement.step_enabled({"BOSS_ACCEPTANCE_STEP": "on"})
    assert not placement.step_enabled({"BOSS_ACCEPTANCE_STEP": "off"})
    assert not placement.step_enabled({"BOSS_ACCEPTANCE_STEP": "0"})


def test_core_cast_role_agents_ship_in_the_core_packs_and_are_never_installed_by_a_seed():
    for pack in ("core_v1.yaml", "core_v2.yaml"):
        roles = (yaml.safe_load((REPO / "packages/specpack/packs" / pack).read_text())
                 or {}).get("installs", {}).get("roles") or []
        assert catalogue.CORE_CAST_ROLE_AGENTS <= set(roles), pack
    for key in placement.PLACEMENT:
        assert "acceptance_agent" not in catalogue.roles_needed(_entry(key)), key


# ── placing in any spec ─────────────────────────────────────────────────────────────────────

def _spec(*steps, **extra):
    return {"steps": [dict(s) for s in steps], **extra}


def _s(sid, cap, nxt=(), **more):
    return {"id": sid, "kind": "capability", "binding": {"capability": cap, "inputs": {}},
            "next": list(nxt), **more}


def test_insert_before_rewires_branches_and_arms_but_not_error_paths():
    steps = [
        _s("build", "build", ["fork"], on_error="report"),
        {"id": "fork", "kind": "parallel", "branches": ["more", "report"], "join": "joined",
         "next": []},
        _s("more", "more_tests", ["joined"]),
        {"id": "gate", "kind": "condition", "expression": {"path": "x", "op": "eq", "value": 1},
         "on_true": "report", "on_false": "end", "next": []},
        _s("report", "report", ["joined"]),
        {"id": "joined", "kind": "join", "wait_for": ["more", "report"], "next": []},
        _s("end", "notify"),
    ]
    out = placement.insert_before(steps, "report", placement.new_step())
    by_id = _by_id(out)
    assert by_id["fork"]["branches"] == ["more", "acceptance"]
    assert by_id["gate"]["on_true"] == "acceptance"
    assert by_id["build"]["on_error"] == "report"            # a failure is reported, not checked
    assert by_id["acceptance"]["next"] == ["report"]
    assert [s["id"] for s in out].index("acceptance") == [s["id"] for s in out].index("report") - 1
    assert steps[4]["next"] == ["joined"]                     # the input is never mutated


def test_an_edited_standard_is_suggested_the_step_where_the_standard_puts_it():
    entry = _entry("standard_product_delivery")
    edited = {"entry_step": "research", "steps": _without_acceptance(entry["steps"])}
    edited["steps"][0]["title"] = "Read the brief twice"
    found = placement.suggest(edited, workflow_key="standard_product_delivery")
    assert found and found["id"] == "add_acceptance" and found["after"] == "plrr"
    assert found["title"] == "Add Acceptance after Production launch readiness"
    applied = found["spec"]
    assert _by_id(applied["steps"])["plrr"]["next"] == ["acceptance"]
    assert applied["steps"][0]["title"] == "Read the brief twice"    # their edit kept
    workflows.validate_workflow_spec(applied)
    # Nothing to suggest once it is there.
    assert placement.suggest(applied, workflow_key="standard_product_delivery") is None


def test_a_teams_own_api_onboarding_is_suggested_an_environment_check_before_the_sign_off():
    spec = _spec(
        _s("validate_and_fix", "build", ["staging"]),
        _s("staging", "config_deploy", ["contract_test"]),
        _s("contract_test", "contract_test", ["approve"]),
        _s("approve", "release_approval", ["production"]),
        _s("production", "promote_config", ["smoke"]),
        _s("smoke", "smoke_test"),
        entry_step="validate_and_fix")
    found = placement.suggest(spec, workflow_key="api_onboarding")
    assert found["before"] == "approve"
    assert found["title"] == "Add Acceptance before Approve the release"
    acc = _by_id(found["spec"]["steps"])["acceptance"]
    assert _by_id(found["spec"]["steps"])["contract_test"]["next"] == ["acceptance"]
    assert acc["next"] == ["approve"]
    inputs = acc["binding"]["inputs"]
    assert inputs["mode"] == "environment"
    assert inputs["deployed_url"] == {"from_step": "staging", "field": "deployed_url"}
    assert inputs["run_id"] == {"from_step": "validate_and_fix", "field": "code_task_run_id"}


def test_nothing_is_suggested_for_a_workflow_that_builds_and_deploys_nothing():
    spec = _spec(_s("research", "research", ["document"]), _s("document", "document"))
    assert placement.suggest(spec) is None
    assert wp.suggestions(spec) == []


def test_an_acceptance_step_with_nothing_before_it_is_misplaced_and_the_precheck_says_so():
    spec = _spec({**placement.new_step(), "next": ["build"]}, _s("build", "build", ["report"]),
                 _s("report", "report"), entry_step="acceptance")
    assert placement.misplaced(spec) == ["acceptance"]
    ctx = wp.Context(connection=None, settings=None, project_id="p", actor="ceo", spec=spec,
                     run_input={})
    found = wp.CHECKS["acceptance.placement"].fn(ctx, spec["steps"][0])
    assert found["verdict"] == "fixable" and "Move the Acceptance step" in found["fix"]["action"]
    good = placement.suggest(_spec(_s("build", "build", ["report"]), _s("report", "report")))
    placed = _by_id(good["spec"]["steps"])["acceptance"]
    assert wp.CHECKS["acceptance.placement"].fn(
        wp.Context(connection=None, settings=None, project_id="p", actor="ceo",
                   spec=good["spec"], run_input={}), placed)["verdict"] == "ready"
    assert "acceptance.placement" in wp.precheck_for("acceptance").checks


def test_the_steps_ticket_setting_reaches_the_policy_and_on_click_files_nothing():
    pol = policy.for_run(None, "", step_inputs={"file": "on_click", "profile": "lean"},
                         profile_override="lean")
    assert pol.profile == "lean" and pol.file == "on_click" and pol.on_not_met == "label"
    assert not filing._auto_file_enabled({"configuration": {}}, pol)  # noqa: SLF001
    assert filing._auto_file_enabled(  # noqa: SLF001
        {"configuration": {}}, policy.for_run(None, "", step_inputs={}))
    assert "file" in catalogue.CAPABILITIES["acceptance"].optional_inputs


# ── the project upgrade ─────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT 1 FROM workflow_definitions LIMIT 1"))
    except Exception as error:                      # pragma: no cover
        pytest.skip(f"boss_test unavailable: {error}")
    return engine


@pytest.fixture()
def project(eng):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("boss_test has no workspace")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'acceptance placement test', :s)"),
                  {"i": pid, "w": wid, "s": pid})
    yield pid
    with eng.begin() as c:
        for table in ("workflow_step_runs", "workflow_runs", "workflow_mappings",
                      "workflow_versions", "workflow_definitions", "events", "receipts"):
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id=:p"), {"p": pid})
            except Exception:
                pass
        c.execute(text("DELETE FROM projects WHERE id=:p"), {"p": pid})


def _definition(c, project, key):
    return dict(c.execute(text("SELECT * FROM workflow_definitions WHERE project_id=:p "
                               "AND workflow_key=:k"), {"p": project, "k": key}).mappings().one())


def _active(c, definition):
    return c.execute(text("SELECT spec FROM workflow_versions WHERE id=:v"),
                     {"v": definition["active_version_id"]}).scalar()


def _ship_old(c, project, key):
    """The copy as a project seeded it before AA-L: the old standard, active and its baseline."""
    d = _definition(c, project, key)
    current = _active(c, d)
    old = {**{k: v for k, v in current.items() if k != workflows.AGENT_RULES_KEY},
           "steps": _without_acceptance(current["steps"])}
    standards.record_shipped(c, d["id"], old, "boss")
    return _definition(c, project, key)


def test_upgrade_seeded_adds_step_only_to_unedited_copies(eng, project):
    unedited, edited = "minor_feature", "fast_fix"
    with eng.begin() as c:
        catalogue.seed(c, project, only=frozenset({unedited, edited}))
        for key in (unedited, edited):
            d = _ship_old(c, project, key)
            assert not placement.has_acceptance(_active(c, d))
        # The operator edits one copy (in place: the standard's next version).
        d = _definition(c, project, edited)
        spec = copy.deepcopy(_active(c, d))
        spec["steps"][0]["title"] = "Build the fix"
        workflows.publish_from_editor(c, project_id=project, actor="test", name=d["name"],
                                      spec={k: v for k, v in spec.items()
                                            if k != workflows.AGENT_RULES_KEY},
                                      definition_id=d["id"])
        edited_active = _definition(c, project, edited)["active_version_id"]

        out = catalogue.upgrade_seeded(c, project)
        assert out == {"upgraded": [unedited], "offered": [edited]}

        up = _definition(c, project, unedited)
        assert placement.has_acceptance(_active(c, up))
        assert up["active_version_id"] == up["standard_version_id"]
        state = standards.state(c, up)
        assert state["modified"] is False and state["boss_added"] == ["acceptance"]

        ed = _definition(c, project, edited)
        assert ed["active_version_id"] == edited_active           # never overwritten
        assert not placement.has_acceptance(_active(c, ed))
        offer = standards.state(c, ed)["new_standard"]
        assert offer and any("Acceptance" in line["text"] for line in offer["changes"])
        assert standards.state(c, ed)["boss_added"] == []
        # The edited copy is suggested the step where the standard puts it.
        assert placement.suggest(_active(c, ed), workflow_key=edited)["after"] == "preview"

        # Once: a second sync records nothing new.
        assert catalogue.upgrade_seeded(c, project) == {"upgraded": [], "offered": [edited]}
        receipts = c.execute(text("SELECT count(*) FROM receipts WHERE project_id=:p AND "
                                  "dedupe_key LIKE 'workflow-upgrade:acceptance:%'"),
                             {"p": project}).scalar()
        events = c.execute(text("SELECT count(*) FROM events WHERE project_id=:p AND "
                                "event_type='workflow.upgraded'"), {"p": project}).scalar()
        assert receipts == 1 and events == 1


def test_upgrade_seeded_does_nothing_with_the_flag_off(eng, project, monkeypatch):
    with eng.begin() as c:
        catalogue.seed(c, project, only=frozenset({"minor_feature"}))
        _ship_old(c, project, "minor_feature")
        monkeypatch.setenv("BOSS_ACCEPTANCE_STEP", "off")
        assert catalogue.upgrade_seeded(c, project) == {"upgraded": [], "offered": []}
        d = _definition(c, project, "minor_feature")
        assert not placement.has_acceptance(_active(c, d))


def test_not_now_on_a_suggestion_is_kept_on_the_workflow(eng, project):
    with eng.begin() as c:
        catalogue.seed(c, project, only=frozenset({"fast_fix"}))
        d = _definition(c, project, "fast_fix")
        old = {"steps": _without_acceptance(_active(c, d)["steps"])}
        assert [s["id"] for s in wp.suggestions(old, "fast_fix")] == ["add_acceptance"]
        out = wp.dismiss_suggestion(c, project, d["id"], "add_acceptance", "test")
        assert out["dismissed_suggestions"] == ["add_acceptance"]
        wp.dismiss_suggestion(c, project, d["id"], "add_acceptance", "test")   # idempotent
        d = _definition(c, project, "fast_fix")
        assert d["dismissed_suggestions"] == ["add_acceptance"]
        assert wp.suggestions(old, "fast_fix", dismissed=d["dismissed_suggestions"]) == []
