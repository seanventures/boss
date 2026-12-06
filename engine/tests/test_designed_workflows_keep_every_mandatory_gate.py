"""A WORKFLOW BOSS DESIGNED OR FORKED KEEPS EVERY MANDATORY GATE (BOSSAPP-1571, T8;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.2).

`workflow_guardrails.mandatory_gate_problems` is the one check; it runs inside
`workflows.spec_problems`, so the editor's Check and `publish_version` refuse with it, and
`start_run` refuses a stored version that breaks it — all three with the same words. Pinned:

* every rule as a table: code only through builds, no lower quality bar, acceptance before
  release, a security review on a flagged brief, a person at production and at the merge, and a
  fork keeping its base's gates (an attempt to drop review is refused);
* a spec with no marker (a standard, a person's own workflow) is not judged by it;
* every shipped standard that builds and deploys passes it as its own fork;
* the same refusal, in the same words, at Check, publish and start (Postgres).
"""
from __future__ import annotations

import copy
import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.services import workflow_catalogue as wc
from boss_engine.services import workflow_guardrails as guard
from boss_engine.services import workflows


def _step(step_id, cap, nxt=(), **more):
    return {"id": step_id, "kind": "capability",
            "binding": {"capability": cap, "inputs": more.pop("inputs", {})},
            "next": list(nxt), **more}


def _good() -> dict:
    """A designed workflow that keeps every gate."""
    return {"entry_step": "build", "steps": [
        _step("build", "build", ["acceptance"],
              inputs={"title": {"from_input": "title"},
                      "instructions": {"from_input": "instructions"}}),
        _step("acceptance", "acceptance", ["security_review"]),
        _step("security_review", "security_review", ["deploy"]),
        _step("deploy", "deploy", [], inputs={"run_id": {"from_step": "build",
                                                         "field": "code_task_run_id"}},
              approval={"approver_role": "release_manager"}),
    ], "input_schema": {"type": "object", "required": ["title", "instructions"],
                        "properties": {"title": {"type": "string"},
                                       "instructions": {"type": "string"}}}}


def _marked(spec, **kw):
    kw.setdefault("origin", "designed")
    kw.setdefault("risk", ["auth"])
    return guard.mark(spec, **kw)


def _details(spec, **kw):
    return [p["detail"] for p in guard.mandatory_gate_problems(spec, **kw)]


def _without(spec, step_id):
    out = copy.deepcopy(spec)
    gone = next(s for s in out["steps"] if s["id"] == step_id)
    out["steps"] = [s for s in out["steps"] if s["id"] != step_id]
    for s in out["steps"]:
        if step_id in s.get("next", []):
            s["next"] = [t for t in s["next"] if t != step_id] + list(gone.get("next") or [])
    return out


# ── the rules, as a table ───────────────────────────────────────────────────────────────────

def test_a_workflow_that_keeps_every_gate_passes():
    assert _details(_marked(_good())) == []


def test_an_unmarked_spec_is_not_judged_here():
    assert _details(_without(_good(), "acceptance")) == []


def _with(spec, step_id, **changes):
    out = copy.deepcopy(spec)
    for s in out["steps"]:
        if s["id"] == step_id:
            s.update(changes)
    return out


BREAKS = {
    "code outside a build": (
        lambda: _marked({**_good(), "steps": [_good()["steps"][0] | {"next": ["hotfix"]}] + [
            _step("hotfix", "fix_pr", ["acceptance"], inputs={"title": "x"})]
            + _good()["steps"][1:]}),
        "step 'hotfix' is not known to be read-only or governed, so it could change code "
        "outside a build step and skip review and tests."),
    "an agent writing to the repository": (
        lambda: _marked({**_good(), "steps": _good()["steps"][:3] + [
            _good()["steps"][3] | {"next": ["patch"]},
            {"id": "patch", "kind": "capability", "next": [],
             "binding": {"agent_work": True, "mcp": ["github"],
                         "inputs": {"instructions": "patch it"}}}]}),
        "step 'patch' is not known to be read-only or governed"),
    "an agent step scoped to nothing (its agent's whole holding)": (
        lambda: _marked({**_good(), "steps": _good()["steps"][:3] + [
            _good()["steps"][3] | {"next": ["think"]},
            {"id": "think", "kind": "capability", "next": [],
             "binding": {"agent_work": True, "inputs": {"instructions": "think"}}}]}),
        "step 'think' is not known to be read-only or governed"),
    "a step kind that is not allowlisted (a subworkflow)": (
        lambda: _marked({**_good(), "steps": _good()["steps"][:3] + [
            _good()["steps"][3] | {"next": ["sub"]},
            {"id": "sub", "kind": "subworkflow", "next": [],
             "binding": {"workflow_version_id": "wfv_x"}}]}),
        "step 'sub' is not known to be read-only or governed"),
    "a built-in that writes outside a build (monitoring pack)": (
        lambda: _marked({**_good(), "steps": _good()["steps"][:3] + [
            _good()["steps"][3] | {"next": ["pack"]},
            _step("pack", "monitoring_pack", [], inputs={
                "run_id": {"from_step": "build", "field": "code_task_run_id"}})]}),
        "step 'pack' is not known to be read-only or governed"),
    "dropping review (the review gate set to follow up)": (
        lambda: _marked({**_good(), "quality_bar_gates": {"code_review_passed": "follow_up"}}),
        "A designed workflow cannot lower the quality bar."),
    "a lower quality bar": (
        lambda: _marked({**_good(), "quality_bar": "prototype"}),
        "A designed workflow cannot lower the quality bar."),
    "no acceptance": (
        lambda: _marked(_without(_good(), "acceptance")),
        "step 'build': nothing checks the build against the brief before release. Add an "
        "acceptance step after it, before any deploy."),
    "acceptance after the release": (
        lambda: _marked({**_good(), "steps": [
            _good()["steps"][0] | {"next": ["deploy"]},
            _good()["steps"][3] | {"next": ["acceptance"]},
            _good()["steps"][1] | {"next": ["security_review"]},
            _good()["steps"][2] | {"next": []}]}),
        "step 'build': nothing checks the build against the brief before release."),
    "no security review on a flagged brief": (
        lambda: _marked(_without(_good(), "security_review")),
        "This brief handles auth; add a security review before release."),
    "a deploy with nobody": (
        lambda: _marked(_with(_good(), "deploy", approval={"mode": "auto"})),
        "step 'deploy' would ship to production without a person."),
    "a deploy following the policy to production": (
        lambda: _marked(_with(_good(), "deploy", approval={"follows_policy": True})),
        "step 'deploy' would ship to production without a person."),
    "a merge with nobody": (
        lambda: _marked({**_good(), "steps": _good()["steps"][:3] + [
            _good()["steps"][3] | {"next": ["merge"]},
            _step("merge", "merge", [], approval={"mode": "auto"})]}),
        "step 'merge': a person merges. A designed workflow cannot merge on its own."),
    "a merge left to its default": (
        lambda: _marked({**_good(), "steps": _good()["steps"][:3] + [
            _good()["steps"][3] | {"next": ["merge"]}, _step("merge", "merge", [])]}),
        "step 'merge': a person merges. A designed workflow cannot merge on its own."),
    "a fork that drops its base's gate": (
        lambda: _marked(_without(_good(), "security_review"), origin="forked",
                        base_key="std", base_spec={"steps": [
                            _step("security_review", "security_review", [])]}, risk=[]),
        "The fork removes the security_review gate from std."),
    "a fork that loosens its base's approver": (
        lambda: _marked(_with(_good(), "deploy", approval={}), origin="forked",
                        base_key="std", base_spec=_good(), risk=[]),
        "step 'deploy': the fork removes the deploy gate from std."),
}


@pytest.mark.parametrize("name", sorted(BREAKS))
def test_each_mandatory_gate_is_refused_when_broken(name):
    make, words = BREAKS[name]
    found = _details(make())
    assert any(d.startswith(words) or d == words for d in found), (name, found)


def test_a_stricter_bar_and_a_non_production_policy_are_allowed():
    assert _details(_marked({**_good(), "quality_bar": "production"})) == []
    staging = _with(_good(), "deploy", approval={"follows_policy": True},
                    binding={"capability": "deploy", "inputs": {
                        "run_id": {"from_step": "build", "field": "code_task_run_id"},
                        "environment": "staging"}})
    assert _details(_marked(staging)) == []


def test_the_brief_flags_what_makes_a_security_review_mandatory():
    assert guard.risk_flags("Minor feature that touches login and session handling") == ["auth"]
    assert guard.risk_flags("Checkout with card data") == ["payments"]
    assert guard.risk_flags("Regulated data pipeline") == ["regulated data"]
    assert guard.risk_flags("Mask PII before load") == ["personal data"]
    assert guard.risk_flags("A recipe site") == []
    assert guard.risk_flags("A recipe site", ["security_review"]) != []


def test_every_shipped_standard_that_checks_its_builds_passes_as_its_own_fork():
    from boss_engine.services.acceptance import placement

    for entry in wc.CATALOGUE:
        if entry["key"] in placement.NOT_PLACED:
            continue
        spec, _ = workflows.normalise_workflow_spec(copy.deepcopy(wc.entry_spec(entry)), None,
                                                    check_agents=False)
        forked = guard.mark(spec, origin="forked", base_key=entry["key"], base_spec=spec)
        merges = [p for p in guard.mandatory_gate_problems(forked)
                  if "a person merges" not in p["detail"]]
        assert merges == [], (entry["key"], [p["detail"] for p in merges])


# ── the same refusal at Check, publish and start (Postgres) ─────────────────────────────────

@pytest.fixture(scope="module")
def pg_engine():
    url = os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not url:
        pytest.skip("DATABASE_URL must be set to a reachable postgres for these tests")
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        pytest.skip(f"postgres is not reachable: {exc.__class__.__name__}")
    from boss_engine.db import ensure_schema

    ensure_schema(engine)
    return engine


@pytest.fixture()
def project(pg_engine):
    with pg_engine.connect() as conn:
        transaction = conn.begin()
        suffix = uuid.uuid4().hex[:8]
        org, ws, pid = f"org_mg_{suffix}", f"ws_mg_{suffix}", f"p_mg_{suffix}"
        try:
            conn.execute(text("INSERT INTO orgs (id, name) VALUES (:i, 'T')"), {"i": org})
            conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'T')"),
                         {"i": ws, "o": org})
            conn.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                              "VALUES (:i, :w, 'T', :i)"), {"i": pid, "w": ws})
            yield conn, pid
        finally:
            transaction.rollback()


@pytest.mark.parametrize("name", sorted(BREAKS))
def test_check_publish_and_start_refuse_with_the_same_words(project, name):
    conn, pid = project
    make, words = BREAKS[name]
    bad = make()
    # The editor's Check.
    checked = workflows.check_spec(conn, pid, bad)
    said_check = [p["detail"] for p in checked["problems"] if p["detail"].startswith(words)
                  or p["detail"] == words]
    assert not checked["ok"] and said_check, (name, checked["problems"])
    # The publish.
    d = workflows.create_definition(conn, project_id=pid, workflow_key=f"wf_{uuid.uuid4().hex[:6]}",
                                    name=f"Designed {uuid.uuid4().hex[:6]}", description=None,
                                    actor="ceo", namespace="product")
    with pytest.raises(workflows.WorkflowValidationError) as refused:
        workflows.publish_version(conn, project_id=pid, definition_id=d["id"], spec=bad,
                                  actor="ceo")
    said_publish = [p["detail"] for p in refused.value.problems if p["detail"] in said_check]
    assert said_publish == said_check
    # The start: a version stored with the gate (published while good), then broken in place.
    good = {**_good(), guard.MARKER: bad[guard.MARKER]}
    assert guard.mandatory_gate_problems(good) == []
    version = workflows.publish_version(conn, project_id=pid, definition_id=d["id"], spec=good,
                                        actor="ceo")
    conn.execute(text("UPDATE workflow_versions SET spec = CAST(:s AS JSONB) WHERE id = :v"),
                 {"s": json.dumps(bad), "v": version["id"]})
    with pytest.raises(workflows.WorkflowValidationError) as at_start:
        workflows.start_run(conn, project_id=pid, actor="ceo",
                            input_data={"title": "t", "instructions": "i"},
                            dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                            workflow_version_id=version["id"])
    said_start = [p["detail"] for p in at_start.value.problems if p["detail"] in said_check]
    assert said_start == said_check, (name, at_start.value.problems)


def test_a_draft_definition_is_hidden_from_the_library_and_cannot_start(project):
    conn, pid = project
    d = workflows.create_definition(conn, project_id=pid, workflow_key="designed_one",
                                    name="Designed one", description=None, actor="boss",
                                    namespace="product", status="draft", made_by_boss=True)
    assert d["id"] not in {x["id"] for x in workflows.list_definitions(conn, pid,
                                                                       namespace="product")}
    assert d["id"] in {x["id"] for x in workflows.list_definitions(
        conn, pid, namespace="product", include_drafts=True)}
    # Its name does not block a person's own workflow of the same name.
    workflows.refuse_name_in_use(conn, pid, "Designed one")


# ── review M4: an allowlist, not a denylist ─────────────────────────────────────────────────

CTX = {"skills": {"read-docs": 0, "post-chat": 1, "edit-code": 2},
       "custom_steps": {"lookup": {"binding_kind": "skill", "skill_id": "read-docs"},
                        "poster": {"binding_kind": "skill", "skill_id": "post-chat"},
                        "via_mcp": {"binding_kind": "mcp_tool", "skill_id": None}}}


def _with_step(step):
    good = _good()
    return _marked({**good, "steps": good["steps"][:3] + [
        good["steps"][3] | {"next": [step["id"]]}, {**step, "next": []}]}, risk=[])


def _agent_step(step_id, skills=(), mcp=()):
    return {"id": step_id, "kind": "capability",
            "binding": {"agent_work": True, "skills": list(skills), "mcp": list(mcp),
                        "inputs": {"instructions": "x"}}}


@pytest.mark.parametrize("step,field", [
    (_agent_step("a", ["edit-code"]), "binding"),          # a skill that can change things
    (_agent_step("a", ["post-chat"]), "binding"),          # tier 1: not provably read-only
    (_agent_step("a", ["read-docs"], ["github"]), "binding"),   # any MCP server
    (_agent_step("a", [], ["docs-reader"]), "binding"),
    ({"id": "a", "kind": "capability", "binding": {"custom_step": "via_mcp"}}, "binding"),
    ({"id": "a", "kind": "capability", "binding": {"custom_step": "poster"}}, "binding"),
    ({"id": "a", "kind": "capability", "binding": {"custom_step": "nobody_knows"}}, "binding"),
    ({"id": "a", "kind": "skill", "binding": {}}, "binding"),
    ({"id": "a", "kind": "external_agent", "binding": {}}, "binding"),
    ({"id": "a", "kind": "capability", "binding": {"capability": "fix_pr"}}, "binding"),
    ({"id": "a", "kind": "capability", "binding": {"capability": "github_comment"}}, "binding"),
    (_agent_step("a", ["nobody-holds-this"]), "grant"),
])
def test_anything_not_known_to_be_read_only_or_governed_is_refused(step, field):
    found = [p for p in guard.mandatory_gate_problems(_with_step(step), context=CTX)
             if p["step_id"] == "a"]
    assert [p["field"] for p in found] == [field], found


@pytest.mark.parametrize("step", [
    _agent_step("a", ["read-docs"]),
    {"id": "a", "kind": "capability", "binding": {"custom_step": "lookup"}},
    {"id": "a", "kind": "timer", "wait_seconds": 60, "binding": {}},
    _step("a", "notify", inputs={"message": "done"}),
])
def test_read_only_and_control_steps_are_allowed(step):
    assert [p for p in guard.mandatory_gate_problems(_with_step(step), context=CTX)
            if p["step_id"] == "a"] == []


def test_a_release_is_found_by_what_it_does_whatever_the_step_kind():
    # A deploy hidden behind another kind is refused as not governed; one as a capability is
    # held to the release rules (a person approves it).
    hidden = _with_step({"id": "a", "kind": "integration", "binding": {"capability": "deploy"}})
    assert [p["field"] for p in guard.mandatory_gate_problems(hidden, context=CTX)
            if p["step_id"] == "a"] == ["binding"]
    redeploy = _with_step(_step("a", "redeploy", approval={"mode": "auto"}))
    assert any(p["detail"] == "step 'a' would ship to production without a person."
               for p in guard.mandatory_gate_problems(redeploy, context=CTX))


def test_a_forks_unchanged_base_steps_are_its_standards_own_but_a_changed_one_is_judged():
    base = {"steps": [_step("pack", "monitoring_pack", ["acceptance"]),
                      _step("acceptance", "acceptance", [])]}
    kept = guard.mark(copy.deepcopy(base), origin="forked", base_key="std", base_spec=base)
    assert guard.mandatory_gate_problems(kept, context=CTX) == []
    changed = copy.deepcopy(base)
    changed["steps"][0]["binding"]["capability"] = "fix_pr"
    changed = guard.mark(changed, origin="forked", base_key="std", base_spec=base)
    assert any(p["step_id"] == "pack" and p["field"] == "binding"
               for p in guard.mandatory_gate_problems(changed, context=CTX))
