"""Step agents are staffed from the prompt, the project's agents and their templates (BOSSAPP-1567).

Standard workflows staffed every step from a static dict, so a React dashboard and a payments
service got the same agents. `step_staffing.propose` now proposes an agent per step when a run
starts, recorded on the run, and `step_agents.resolve` stays the one run-time decider. Pinned:

* the shortlist is deterministic and always holds the plain role agent; ONE judgment per start
  (a scripted model here) moves a UI build to the Frontend Engineer, a service build to the
  Backend Engineer; a generic prompt, or no judgment, keeps the plain role agent, `weak`;
  preview follows the builder;
* a STAFFING MATRIX over every catalogue workflow x 3 prompts: every staffed step gets an agent
  that may do it, gates stay with a person, person-only steps run as the actor, an explicit
  captain is never replaced, and there is at most ONE model call per workflow;
* at most one judgment per workflow, whose out-of-list picks are plain;
* with no model connected, every step runs exactly as published;
* an operator's start-card choice beats the proposal; a proposed agent off duty hands the step
  back to Auto;
* through the real start door (Postgres): the proposal is on the run, a caller cannot forge it,
  the switch turns it off, nothing is granted, and the run's step resolves to the proposed agent
  with its reason.
"""
from __future__ import annotations

import copy
import json
import os
import types
import uuid
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.services import agent_templates as at
from boss_engine.services import step_agents
from boss_engine.services import step_staffing as ss
from boss_engine.services import workflow_catalogue as wc
from boss_engine.services.agent_persona import persona_of

ROOT = Path(__file__).resolve().parents[2]
SPECPACK = ROOT / "packages" / "specpack"
SETTINGS = types.SimpleNamespace(specpack_root=SPECPACK, agent_template_links_enabled=True,
                                 step_staffing_enabled=True)

UI = ("A React dashboard for sales managers: responsive charts, accessible forms, dark mode and "
      "fast screens on phones")
SERVICE = ("A REST service for invoices with an OpenAPI contract, idempotent payment webhooks, a "
           "Postgres schema and a migration with a rollback")
GENERIC = "Team task tracker with logins and email reminders"
BRIEFS = {"ui": UI, "service": SERVICE, "generic": GENERIC}


def _shipped() -> dict[str, dict]:
    return {p.stem: yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            for p in sorted((SPECPACK / "roles").glob("*.yaml"))}


SHIPPED = _shipped()


def _agent(key: str, spec: dict, *, lifecycle: str = "active", template: bool = True) -> dict:
    """An agent as `_profiles` reads it, with the template T1's rule links (never a suggestion)."""
    linked = None
    if template:
        plan = at.plan_role(SETTINGS, {"role_key": key, "display_name": spec.get("display_name"),
                                       "spec": spec, "reports_to": None, "born_from": {}})
        found = at.get_template(SETTINGS, plan.get("template_id") or "")
        if plan["status"] == "linked" and found:
            linked = {"template_id": found["id"], "name": found["name"],
                      "description": found["description"],
                      "division_label": found["division_label"], "role_key": found["role_key"],
                      "vibe": ""}
    return {"role_key": key, "name": spec.get("display_name") or key,
            "mission": str(spec.get("mission") or ""),
            "outcomes": list(spec.get("primary_outcomes") or []), "team": spec.get("team") or "",
            "lifecycle": lifecycle,
            "callsign": persona_of({"role_key": key, "spec": spec}).get("callsign") or "",
            "template": linked, "holds": [], "granted": [], "unrunnable": [], "mcp": [],
            "mcp_ids": []}


AGENTS = [_agent(k, v) for k, v in SHIPPED.items()]


def _entry(key: str) -> dict:
    return next(e for e in wc.CATALOGUE if e["key"] == key)


def _spec(key: str) -> dict:
    return copy.deepcopy(wc.entry_spec(_entry(key)))  # entry_spec shares the catalogue's steps


class Calls:
    """A scripted decision model: counts its calls and answers as told."""

    def __init__(self, answer=None):
        self.calls: list[list[dict]] = []
        self.answer = answer

    def __call__(self, close):
        self.calls.append(close)
        if callable(self.answer):
            return self.answer(close)
        return self.answer or {"status": "decided", "assignments": {}, "reasons": {}}


def judge(**picks):
    """A scripted judgment: {step_id: role_key}, answered for the steps it is asked about."""
    return Calls(lambda close: {
        "status": "decided",
        "assignments": {c["step_id"]: picks[c["step_id"]] for c in close if c["step_id"] in picks},
        "reasons": {k: f"judged {v}" for k, v in picks.items()}})


def _plan(spec, brief, agents=AGENTS, **kw):
    kw.setdefault("decide", Calls())
    return ss.plan(spec, brief, agents, settings=SETTINGS, **kw)


# ── The ranker ───────────────────────────────────────────────────────────────────────────────

def test_the_ranker_is_deterministic_and_the_default_has_a_head_start():
    step = next(s for s in _spec("standard_product_delivery")["steps"] if s["id"] == "build")
    pool = [a for a in AGENTS if a["role_key"] in ("engineering_captain", "frontend_engineer",
                                                   "backend_engineer", "software_engineer")]
    first = ss.rank(GENERIC, step, pool, default="engineering_captain", settings=SETTINGS)
    assert first == ss.rank(GENERIC, step, list(reversed(pool)), default="engineering_captain",
                            settings=SETTINGS), "order of the pool never matters"
    assert first[0]["role_key"] == "engineering_captain"
    assert not ss.is_close(first)
    # Equal scores: the default first, then role_key order — never the pool's order.
    twins = [dict(pool[0], role_key="b_twin"), dict(pool[0], role_key="a_twin")]
    tied = ss.rank(GENERIC, step, twins, default="b_twin", weights=({}, 1.0))
    assert tied[0]["role_key"] == "b_twin"
    tied = ss.rank(GENERIC, step, twins, weights=({}, 1.0))
    assert [r["role_key"] for r in tied] == ["a_twin", "b_twin"] and ss.is_close(tied)


def test_the_judgment_moves_the_build_to_the_specialist_and_preview_follows_it():
    judges = {"ui": judge(build="frontend_engineer"), "service": judge(build="backend_engineer"),
              "generic": Calls()}
    got = {k: _plan(_spec("standard_product_delivery"), b, decide=judges[k])
           for k, b in BRIEFS.items()}
    # The shortlist the judgment saw holds the specialist, and the plain role agent.
    asked = {c["step_id"]: c for c in judges["ui"].calls[0]}
    assert {"frontend_engineer", "backend_engineer"} <= {
        x["role_key"] for x in asked["build"]["candidates"]}
    assert asked["build"]["plain"] == "engineering_captain"
    assert all(x["about"] for x in asked["build"]["candidates"]), "each says what it is"
    assert got["ui"]["steps"]["build"]["agent"] == "frontend_engineer"
    assert got["ui"]["steps"]["build"]["how"] == "model"
    assert "weak" not in got["ui"]["steps"]["build"]
    assert got["service"]["steps"]["build"]["agent"] == "backend_engineer"
    assert got["generic"]["steps"]["build"] == {
        **got["generic"]["steps"]["build"], "agent": "engineering_captain", "how": "default",
        "weak": True, "suggested": None}
    # The builder starts the app it built.
    assert got["ui"]["steps"]["preview"]["agent"] == "frontend_engineer"
    assert got["ui"]["steps"]["preview"]["how"] == "follows"
    assert got["generic"]["steps"]["preview"]["agent"] == "engineering_captain"
    for plan in got.values():
        steps = plan["steps"]
        # Where the defaults are right, the prompt does not move them.
        assert steps["more_tests"]["agent"] == "qa" and steps["monitor"]["agent"] == "sre"
        assert steps["acceptance"]["agent"] == "acceptance_agent"
        assert steps["acceptance"]["how"] == "role_agent"
        assert steps["research"]["agent"] == "pm"
        for sid, entry in steps.items():
            assert entry["why"], f"{sid} has no reason"
        assert plan["steps"]["build"]["alternatives"], "a start card can offer a swap"


def test_a_workflow_whose_default_is_the_specialist_keeps_it_for_its_own_kind_of_prompt():
    plan = _plan(_spec("backend_service_setup"), SERVICE)
    assert plan["steps"]["build"]["agent"] == "backend_engineer"
    assert plan["steps"]["build"]["how"] == "default"
    # Preview keeps its own default: the build was not moved.
    assert plan["steps"]["preview"]["agent"] == "engineering_captain"


# ── The staffing matrix: every catalogue workflow x 3 prompts ───────────────────────────────

def _kin_ok(step, agent):
    default = step_agents.named_agent(step)
    kin = {a["role_key"] for a in ss._kin(default, AGENTS, lambda _k: None, SETTINGS)}  # noqa: SLF001
    return agent == default or agent in kin


@pytest.mark.parametrize("brief", sorted(BRIEFS))
@pytest.mark.parametrize("workflow", [e["key"] for e in wc.CATALOGUE])
def test_the_staffing_matrix(workflow, brief):
    spec = _spec(workflow)
    calls = Calls()
    plan = _plan(spec, BRIEFS[brief], decide=calls)
    assert len(calls.calls) <= 1, "one batched decision per workflow, never one per step"
    on_duty = {a["role_key"] for a in AGENTS}
    for step in spec["steps"]:
        entry = plan["steps"][step["id"]]
        assert entry["how"] in ss.HOWS and entry["why"], (step["id"], entry)
        named = step_agents.named_agent(step)
        if step_agents.is_gate(step):
            assert entry["agent"] is None and entry["how"] == "gate", step["id"]
            continue
        if step_agents.person_only_permission(step):
            assert entry["agent"] is None and entry["how"] == "person_only", step["id"]
            continue
        if named and not step_agents.is_default_captain(step):
            assert entry["agent"] == named, f"{step['id']}: an explicit captain was replaced"
            continue
        if entry["agent"]:
            assert entry["agent"] in on_duty, (step["id"], entry)
            if step_agents.is_default_captain(step):
                assert _kin_ok(step, entry["agent"]), (step["id"], entry)
        elif named and str(step.get("kind") or "capability") == "capability":
            pytest.fail(f"{step['id']}: a staffed step lost its agent: {entry}")


@pytest.mark.parametrize("workflow", [e["key"] for e in wc.CATALOGUE])
def test_an_explicit_captain_is_never_replaced(workflow):
    spec = _spec(workflow)
    for step in spec["steps"]:
        step.pop("default_captain", None)  # every named agent is now somebody's choice
    plan = _plan(spec, UI)
    for step in spec["steps"]:
        named = step_agents.named_agent(step)
        if named and named != step_agents.HUMAN and not step_agents.is_gate(step) \
                and not step_agents.person_only_permission(step):
            assert plan["steps"][step["id"]]["agent"] == named
            assert plan["steps"][step["id"]]["how"] == "named"


# ── The judgment: at most one call per start ──────────────────────────────────────────────

@pytest.mark.parametrize("workflow", ["standard_product_delivery", "minor_feature", "fast_fix",
                                      "backend_service_setup", "ux_certification",
                                      "incident_response", "security_review"])
@pytest.mark.parametrize("brief", sorted(BRIEFS))
def test_one_judgment_per_start_over_shortlists_that_hold_the_plain_role(workflow, brief):
    calls = Calls()
    plan = _plan(_spec(workflow), BRIEFS[brief], decide=calls)
    assert len(calls.calls) <= 1 and plan["model"]["asked"] is bool(calls.calls)
    on_duty = {a["role_key"] for a in AGENTS}
    for item in calls.calls[0] if calls.calls else []:
        keys = [x["role_key"] for x in item["candidates"]]
        assert len(keys) <= ss.SHORTLIST + 1 and set(keys) <= on_duty
        if item["plain"]:
            assert item["plain"] in keys, "the plain role agent is always on the shortlist"


def _twins():
    """Two engineers the brief cannot tell apart, and an agent step two agents hold."""
    fe = next(a for a in AGENTS if a["role_key"] == "frontend_engineer")
    agents = [a for a in AGENTS if a["role_key"] != "frontend_engineer"]
    agents += [dict(fe, role_key="ui_engineer_a"), dict(fe, role_key="ui_engineer_b")]
    for a in agents:
        if a["role_key"] in ("ui_engineer_a", "ui_engineer_b"):
            a["holds"] = ["ui.audit"]
    spec = _spec("standard_product_delivery")
    spec["steps"].append({"id": "audit", "kind": "capability",
                          "binding": {"agent_work": True, "skills": ["ui.audit"],
                                      "inputs": {"instructions": "Audit the screens"}},
                          "next": []})
    return agents, spec


def test_the_judgment_is_one_call_and_an_out_of_list_pick_is_plain():
    agents, spec = _twins()
    calls = Calls(lambda close: {"status": "decided",
                                 "assignments": {"build": "ui_engineer_b", "audit": "qa"},
                                 "reasons": {"build": "owns the dashboard"}})
    plan = _plan(spec, UI, agents, decide=calls)
    assert len(calls.calls) == 1, "one call for the whole workflow"
    asked = {c["step_id"]: {x["role_key"] for x in c["candidates"]} for c in calls.calls[0]}
    assert {"ui_engineer_a", "ui_engineer_b", "engineering_captain"} <= asked["build"]
    assert asked["audit"] == {"ui_engineer_a", "ui_engineer_b"}
    assert plan["steps"]["build"] | {} == {**plan["steps"]["build"], "agent": "ui_engineer_b",
                                           "how": "model", "why": "owns the dashboard"}
    # The preview follows the judged builder.
    assert plan["steps"]["preview"]["agent"] == "ui_engineer_b"
    # 'qa' is not one of the audit step's agents: never taken, the step stays plain.
    audit = plan["steps"]["audit"]
    assert audit["agent"] is None and audit["how"] == "at_run_time" and audit["weak"] is True
    assert plan["model"]["asked"] and plan["model"]["status"] == "decided"
    assert len(calls.calls[0]) <= ss.MAX_MODEL_STEPS


def test_with_no_model_answering_the_plain_role_runs_weak_with_no_suggestion():
    agents, spec = _twins()
    calls = Calls({"status": "no_model", "reason": "no model connected"})
    plan = _plan(spec, UI, agents, decide=calls)
    assert len(calls.calls) == 1
    build = plan["steps"]["build"]
    assert (build["agent"], build["how"]) == ("engineering_captain", "default")
    assert build["weak"] is True and build["suggested"] is None
    assert "no model answered" in build["why"]
    assert plan["model"]["status"] == "no_model"


def test_the_scripted_engine_answers_the_one_batched_decision():
    """Through the real decision pipeline (AgentService.decide) with a scripted model."""
    from ._decision_stub import DecisionModel

    reply = json.dumps({"action": "assign", "confidence": 0.9, "reason": "frontend work",
                        "arguments": {"assignments": {"build": "ui_engineer_b"},
                                      "reasons": {"build": "the dashboard is UI work"}}})
    model = DecisionModel("assign", reply=reply)
    close = [{"step_id": "build", "label": "Build", "plain": "engineering_captain",
              "stack": {"languages": ["node"], "surfaces": ["ui"]}, "candidates": [
                  {"role_key": "ui_engineer_a", "name": "A", "about": "screens", "notes": []},
                  {"role_key": "ui_engineer_b", "name": "B", "about": "screens", "notes": []}]}]
    settings = types.SimpleNamespace(**vars(SETTINGS), agent_decision_confidence=0.0)
    got = ss.ask_model(None, settings, "p_none", UI, close, adapter=model)
    assert got["status"] == "decided", got
    assert got["assignments"] == {"build": "ui_engineer_b"}
    assert len(model.prompts) == 1 and "ui_engineer_a" in model.prompts[0]
    assert "plain: keep the plain role agent (engineering_captain)" in model.prompts[0]
    assert "The project's languages: node." in model.prompts[0]


# ── No model connected: exactly as today ─────────────────────────────────────────────────────

class _Duty:
    """A connection stand-in for `_lifecycle_of`: every project agent on duty."""

    def __init__(self, off=()):
        self.off = set(off)


@pytest.fixture
def on_duty(monkeypatch):
    duty = _Duty()

    def lifecycle(_c, _p, key):
        if key not in {a["role_key"] for a in AGENTS} | {"ui_engineer_a", "ui_engineer_b"}:
            return None
        return ("paused", key) if key in duty.off else ("active", key)

    monkeypatch.setattr(step_agents, "_lifecycle_of", lifecycle)
    return duty


@pytest.mark.parametrize("workflow", [e["key"] for e in wc.CATALOGUE])
def test_with_no_model_connected_every_step_runs_as_published(workflow, on_duty):
    spec = _spec(workflow)
    calls = Calls()
    plan = _plan(spec, UI, model_ready=False, decide=calls)
    assert calls.calls == []
    run_input = {"directive": UI, ss.RUN_STAFFING: plan}
    for step in spec["steps"]:
        assert step_agents.with_run_agent(None, "p", step, run_input) is step, step["id"]
        entry = plan["steps"][step["id"]]
        if step_agents.is_default_captain(step):
            assert entry["agent"] == step["captain"] and entry["how"] in ("default",
                                                                          "role_agent")


# ── The run: the proposal is applied softly, and an operator always wins ─────────────────────

def _build_step():
    return next(s for s in _spec("standard_product_delivery")["steps"] if s["id"] == "build")


def test_the_proposal_runs_and_says_why(on_duty):
    plan = _plan(_spec("standard_product_delivery"), UI, decide=judge(build="frontend_engineer"))
    run_input = {"directive": UI, ss.RUN_STAFFING: plan}
    step = step_agents.with_run_agent(None, "p", _build_step(), run_input)
    assert step["captain"] == "frontend_engineer" and step_agents.is_default_captain(step), \
        "a proposal stays soft"
    ran = step_agents.resolve(None, SETTINGS, "p", step, actor="ceo")
    assert ran["agent"] == "frontend_engineer" and ran["how"] == "proposed"
    assert ran["why"].startswith("proposed for this run: ")


def test_an_operator_assignment_always_wins(on_duty):
    plan = _plan(_spec("standard_product_delivery"), UI)
    # The start card names the backend engineer for the build: the card wins.
    run_input = {"directive": UI, ss.RUN_STAFFING: plan,
                 step_agents.RUN_STEP_AGENTS: {"build": "backend_engineer"}}
    step = step_agents.with_run_agent(None, "p", _build_step(), run_input)
    assert step["captain"] == "backend_engineer" and step[step_agents.NAMED_ON_START_CARD]
    ran = step_agents.resolve(None, SETTINGS, "p", step, actor="ceo")
    assert (ran["agent"], ran["how"]) == ("backend_engineer", "named")
    # A card naming a paused agent still beats the proposal: the step stays as published.
    on_duty.off.add("backend_engineer")
    assert step_agents.with_run_agent(None, "p", _build_step(), run_input) == _build_step()
    # A captain the operator set on the workflow is never replaced by a proposal.
    hard = {k: v for k, v in _build_step().items() if k != "default_captain"}
    hard["captain"] = "software_engineer"
    forged = {"directive": UI, ss.RUN_STAFFING: {"steps": {"build": {"agent": "frontend_engineer",
                                                                     "why": "x"}}}}
    assert step_agents.with_run_agent(None, "p", hard, forged) is hard


def test_a_proposed_agent_paused_since_the_start_hands_the_step_back(on_duty):
    plan = _plan(_spec("standard_product_delivery"), UI, decide=judge(build="frontend_engineer"))
    on_duty.off.add("frontend_engineer")
    step = step_agents.with_run_agent(None, "p", _build_step(),
                                      {"directive": UI, ss.RUN_STAFFING: plan})
    assert step == _build_step(), "the workflow's own default runs"


def test_a_gate_is_never_staffed(on_duty):
    spec = _spec("standard_product_delivery")
    gate = next(s for s in spec["steps"] if step_agents.is_gate(s))
    forged = {ss.RUN_STAFFING: {"steps": {gate["id"]: {"agent": "pm", "why": "x"}}}}
    assert step_agents.with_run_agent(None, "p", gate, forged) is gate


def test_the_switch_turns_staffing_off():
    off = types.SimpleNamespace(**{**vars(SETTINGS), "step_staffing_enabled": False})
    assert ss.staff_run(None, off, "p", _spec("standard_product_delivery"),
                        {"directive": UI}) == {"directive": UI}
    assert ss.staff_run(None, SETTINGS, "p", _spec("standard_product_delivery"),
                        {"repository": "o/r"}) == {"repository": "o/r"}, "no prompt, no proposal"


# ── Through the start door (Postgres) ───────────────────────────────────────────────────────

CAST = ("engineering_captain", "frontend_engineer", "backend_engineer", "software_engineer", "qa",
        "pm", "sre", "acceptance_agent", "adversarial_reviewer", "integration_validator",
        "docs_writer", "program_manager")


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
def project(pg_engine, monkeypatch):
    """A project with the build crew and the standard workflow, rolled back afterwards."""
    from boss_engine.config import get_settings
    from boss_engine.services import workflows

    monkeypatch.setattr(ss, "_model_ready", lambda *a, **k: True)
    with pg_engine.connect() as conn:
        transaction = conn.begin()
        suffix = uuid.uuid4().hex[:8]
        org, ws, pid = f"org_st_{suffix}", f"ws_st_{suffix}", f"p_st_{suffix}"
        try:
            conn.execute(text("INSERT INTO orgs (id, name) VALUES (:i, 'T')"), {"i": org})
            conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'T')"),
                         {"i": ws, "o": org})
            conn.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                              "VALUES (:i, :w, 'T', :i)"), {"i": pid, "w": ws})
            for key in CAST:
                conn.execute(text(
                    "INSERT INTO roles (id, project_id, role_key, display_name, spec) "
                    "VALUES (:id, :p, :k, :n, CAST(:s AS JSONB))"),
                    {"id": f"role_{uuid.uuid4().hex[:16]}", "p": pid, "k": key,
                     "n": SHIPPED[key].get("display_name") or key,
                     "s": json.dumps(SHIPPED[key], default=str)})
            at.map_agents(conn, get_settings(), pid)
            d = workflows.create_definition(conn, project_id=pid, workflow_key="spd",
                                            name="Standard", description=None, actor="test",
                                            namespace="product")
            v = workflows.publish_version(conn, project_id=pid, definition_id=d["id"],
                                          actor="test", spec=_spec("standard_product_delivery"))
            yield conn, pid, v["id"]
        finally:
            transaction.rollback()


def _start(conn, pid, version_id, run_input):
    from boss_engine.services import workflows

    run = workflows.start_run(conn, project_id=pid, actor="ceo", input_data=run_input,
                              dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                              workflow_version_id=version_id)
    return conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                        {"r": run["id"]}).scalar()


def _grants(conn, pid):
    return tuple(conn.execute(text(sql), {"p": pid}).scalar() for sql in (
        "SELECT count(*) FROM role_skills WHERE project_id = :p",
        "SELECT count(*) FROM role_mcp_servers WHERE project_id = :p",
        "SELECT count(*) FROM roles WHERE project_id = :p"))


def test_a_run_started_from_a_prompt_carries_its_proposal_and_grants_nothing(project,
                                                                             monkeypatch):
    conn, pid, version_id = project
    calls = Calls()
    monkeypatch.setattr(ss, "ask_model", lambda *a, **k: calls(a[-1]))
    before = _grants(conn, pid)
    forged = {"steps": {"build": {"agent": "docs_writer", "why": "forged"}}}
    stored = _start(conn, pid, version_id, {"directive": UI, "title": "Sales dashboard",
                                            "repository": "acme/web", ss.RUN_STAFFING: forged})
    staffing = stored[ss.RUN_STAFFING]
    # start_run makes no judgment (it holds the reach lock): the plain role agent, weak.
    assert staffing["steps"]["build"]["agent"] == "engineering_captain", "a caller cannot forge it"
    assert staffing["steps"]["build"]["how"] == "default"
    assert staffing["steps"]["build"]["weak"] is True
    assert staffing["steps"]["build"]["suggested"] is None
    assert staffing["steps"]["preview"]["agent"] == "engineering_captain"
    assert staffing["steps"]["more_tests"]["agent"] == "qa"
    assert staffing["model"]["connected"] and calls.calls == [], "start_run never asks a model"
    assert staffing["settled"] == "rule"
    assert _grants(conn, pid) == before, "staffing grants nothing"

    spec = _spec("standard_product_delivery")
    build = next(s for s in spec["steps"] if s["id"] == "build")
    step = step_agents.with_run_agent(conn, pid, build, stored)
    ran = step_agents.resolve(conn, None, pid, step, actor="ceo")
    assert ran["agent"] == "engineering_captain"
    from boss_engine.identity import consent

    roles, _, _ = consent.workflow_needs(conn, pid, {"steps": [build]}, stored)
    assert "engineering_captain" in roles


def test_a_generic_prompt_and_no_model_leave_the_run_as_published(project, monkeypatch):
    conn, pid, version_id = project
    stored = _start(conn, pid, version_id, {"directive": GENERIC, "title": "Tracker", "repository": "acme/web"})
    assert stored[ss.RUN_STAFFING]["steps"]["build"]["agent"] == "engineering_captain"
    monkeypatch.setattr(ss, "_model_ready", lambda *a, **k: False)
    stored = _start(conn, pid, version_id, {"directive": UI, "title": "Dashboard", "repository": "acme/web"})
    spec = _spec("standard_product_delivery")
    for step in spec["steps"]:
        assert step_agents.with_run_agent(conn, pid, step, stored) is step


def test_the_switch_off_records_nothing(project, monkeypatch):
    from boss_engine.config import get_settings

    conn, pid, version_id = project
    monkeypatch.setattr(get_settings(), "step_staffing_enabled", False)
    stored = _start(conn, pid, version_id, {"directive": UI, "title": "Dashboard", "repository": "acme/web"})
    assert ss.RUN_STAFFING not in stored


# ── Separation of duties ─────────────────────────────────────────────────────────────────────

def test_a_template_link_never_admits_an_agent_of_another_preset():
    """A reviewer linked to a builder's template is not a builder's kin."""
    rook = next(a for a in AGENTS if a["role_key"] == "adversarial_reviewer")
    fe = next(a for a in AGENTS if a["role_key"] == "frontend_engineer")
    sneaky = dict(rook, role_key="ui_reviewer", template=dict(fe["template"]))
    kin = {a["role_key"] for a in ss._kin("engineering_captain", AGENTS + [sneaky],  # noqa: SLF001
                                          lambda _k: None, SETTINGS)}
    assert "frontend_engineer" in kin and "ui_reviewer" not in kin
    builder = dict(fe, role_key="ui_specialist", team="design")  # another team, the same preset
    kin = {a["role_key"] for a in ss._kin("engineering_captain", AGENTS + [builder],  # noqa: SLF001
                                          lambda _k: None, SETTINGS)}
    assert "ui_specialist" in kin


def _with_review(spec, captain):
    review = {"id": "review", "kind": "capability", "binding": {"capability": "review",
                                                                 "inputs": {}}, "next": []}
    wc._set_default_captain(review, captain)  # noqa: SLF001
    spec["steps"].append(review)
    return spec


def test_whoever_checks_a_change_is_never_proposed_to_build_it():
    # The review step's own (default) agent is the frontend engineer: the UI build goes to
    # somebody else, and the review keeps its agent.
    spec = _with_review(_spec("standard_product_delivery"), "frontend_engineer")
    plan = _plan(spec, UI)
    assert plan["steps"]["build"]["agent"] not in (None, "frontend_engineer")
    assert plan["steps"]["review"]["agent"] == "frontend_engineer"


def test_whoever_builds_a_change_is_never_proposed_to_check_it():
    agents, spec = _twins()
    # ui_engineer_a reviews by default, so it is not on the build's shortlist, and a judgment
    # naming it for the build is plain.
    spec = _with_review(spec, "ui_engineer_a")
    calls = Calls(lambda close: {"status": "decided",
                                 "assignments": {"build": "ui_engineer_a"}, "reasons": {}})
    plan = _plan(spec, UI, agents, decide=calls)
    assert plan["steps"]["build"]["agent"] == "engineering_captain"
    assert plan["steps"]["review"]["agent"] == "ui_engineer_a"
    build = next(c for c in calls.calls[0] if c["step_id"] == "build")
    assert "ui_engineer_a" not in {x["role_key"] for x in build["candidates"]}
    plan = _plan(spec, UI, agents, decide=judge(build="ui_engineer_b"))
    assert plan["steps"]["build"]["agent"] == "ui_engineer_b"
    # A judgment of an agent already on the other side of the run is refused too.
    out = {"steps": {"build": {"agent": "ui_engineer_b", "how": "ranked", "why": "rule",
                               "alternatives": []}}, "model": {}}
    close = [{"step_id": "build", "side": "build", "candidates": [
        {"role_key": "ui_engineer_a"}, {"role_key": "ui_engineer_b"}]}]
    ss._decide_close(close, out, lambda c: {"status": "decided",  # noqa: SLF001
                                            "assignments": {"build": "ui_engineer_a"}},
                     {"build": {"ui_engineer_b"}, "check": {"ui_engineer_a"}})
    assert out["steps"]["build"]["agent"] == "ui_engineer_b"


def test_without_a_judgment_the_plain_role_runs_and_no_model_is_asked():
    agents, spec = _twins()
    plan = ss.plan(spec, UI, agents, settings=SETTINGS, decide=None)
    assert plan["model"]["status"] == "not_asked" and not plan["model"]["asked"]
    build = plan["steps"]["build"]
    assert (build["agent"], build["weak"], build["suggested"]) == ("engineering_captain", True,
                                                                   None)
    assert "no model judges the prompt here" in build["why"]


# ── The one model call happens outside every transaction (Postgres, committed rows) ─────────

@pytest.fixture()
def committed(pg_engine, monkeypatch):
    """A project committed to the database — settle_for_start reads on its own connection —
    with twin frontend engineers (a close call) and the standard workflow; removed afterwards."""
    from boss_engine.services import workflows

    monkeypatch.setattr(ss, "_model_ready", lambda *a, **k: True)
    ss._JUDGED.clear()  # noqa: SLF001
    suffix = uuid.uuid4().hex[:8]
    org, ws, pid = f"org_sc_{suffix}", f"ws_sc_{suffix}", f"p_sc_{suffix}"
    with pg_engine.begin() as conn:
        conn.execute(text("INSERT INTO orgs (id, name) VALUES (:i, 'T')"), {"i": org})
        conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'T')"),
                     {"i": ws, "o": org})
        conn.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                          "VALUES (:i, :w, 'T', :i)"), {"i": pid, "w": ws})
        for key, spec in [(k, SHIPPED[k]) for k in CAST if k != "frontend_engineer"] + [
                ("ui_engineer_a", SHIPPED["frontend_engineer"]),
                ("ui_engineer_b", SHIPPED["frontend_engineer"])]:
            conn.execute(text(
                "INSERT INTO roles (id, project_id, role_key, display_name, spec) "
                "VALUES (:id, :p, :k, :n, CAST(:s AS JSONB))"),
                {"id": f"role_{uuid.uuid4().hex[:16]}", "p": pid, "k": key, "n": key,
                 "s": json.dumps(spec, default=str)})
        d = workflows.create_definition(conn, project_id=pid, workflow_key="spd", name="Standard",
                                        description=None, actor="test", namespace="product")
        v = workflows.publish_version(conn, project_id=pid, definition_id=d["id"], actor="test",
                                      spec=_spec("standard_product_delivery"))
    yield pid, v["id"]
    with pg_engine.begin() as conn:
        for table in ("step_staffing_proposals", "workflow_schedules",
                      "workflow_step_runs", "workflow_runs", "workflow_mappings",
                      "workflow_versions", "workflow_definitions", "events", "receipts",
                      "roles"):
            try:
                with conn.begin_nested():
                    conn.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
            except SQLAlchemyError:
                pass


def test_the_one_model_call_is_made_with_no_transaction_and_no_lock_held(pg_engine, committed):
    from boss_engine import db as boss_db

    pid, version_id = committed
    seen = []

    def decide(connection, settings, project_id, brief, close):
        assert not connection.in_transaction(), "a model call inside a transaction"
        assert boss_db.open_transactions() == (), "a model call while a begin() is open"
        with pg_engine.connect() as probe:  # the reach lock is free: a start could take it now
            # This database's locks only: pg_locks lists every database on the server.
            assert probe.execute(text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND pid <> pg_backend_pid() AND database = (SELECT oid FROM pg_database "
                "WHERE datname = current_database())")).scalar() == 0
        seen.append([c["step_id"] for c in close])
        return {"status": "decided", "assignments": {"build": "ui_engineer_b"},
                "reasons": {"build": "owns the dashboard"}}

    run_input = {"directive": UI, "title": "Sales dashboard"}
    proposal = ss.settle_for_start(pg_engine, SETTINGS, pid, run_input=run_input,
                                   workflow_key="spd", decide=decide)
    assert len(seen) == 1 and "build" in seen[0], "one judgment for the whole start"
    assert proposal["steps"]["build"]["agent"] == "ui_engineer_b"
    assert proposal["workflow_version_id"] == version_id and proposal["settled"] == "start_door"
    # A consent 409 pressed again: the same start, the cached proposal, no second model call.
    again = ss.settle_for_start(pg_engine, SETTINGS, pid, run_input=run_input,
                                workflow_key="spd", decide=decide)
    assert again["steps"] == proposal["steps"] and again["settled"] == "stored"
    assert len(seen) == 1
    # start_run applies it as given, and asks no model of its own.
    from boss_engine.services import workflows

    with pg_engine.begin() as conn:
        run = workflows.start_run(conn, project_id=pid, actor="ceo", input_data=dict(run_input),
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                  workflow_version_id=version_id, staffing=proposal)
        stored = conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                              {"r": run["id"]}).scalar()
    assert stored[ss.RUN_STAFFING]["steps"]["build"]["agent"] == "ui_engineer_b"
    assert len(seen) == 1


def test_inside_a_transaction_the_model_is_never_asked(pg_engine, committed, monkeypatch):
    from boss_engine import db as boss_db
    from boss_engine.services import workflows

    pid, version_id = committed
    monkeypatch.setattr(ss, "ask_model", lambda *a, **k: pytest.fail("asked a model"))
    with boss_db.begin(pg_engine):  # a caller holding a transaction
        proposal = ss.settle_for_start(pg_engine, SETTINGS, pid, workflow_key="spd",
                                       run_input={"directive": UI, "title": "Dashboard"},
                                       decide=lambda *a: pytest.fail("asked a model"))
    assert proposal["model"]["status"] == "not_asked"
    # start_run makes no judgment — the schedule, child-run and retry path: plain, weak.
    with pg_engine.begin() as conn:
        run = workflows.start_run(conn, project_id=pid, actor="ceo",
                                  input_data={"directive": UI, "title": "Dashboard"},
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                  workflow_version_id=version_id)
        stored = conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                              {"r": run["id"]}).scalar()
    staffing = stored[ss.RUN_STAFFING]
    assert staffing["model"]["status"] == "not_asked"
    assert staffing["steps"]["build"]["agent"] == "engineering_captain"
    assert staffing["steps"]["build"]["weak"] is True
    # A proposal made for another version, or another prompt, is not taken as given.
    with pg_engine.begin() as conn:
        run = workflows.start_run(conn, project_id=pid, actor="ceo",
                                  input_data={"directive": GENERIC, "title": "Tracker"},
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                  workflow_version_id=version_id,
                                  staffing={**staffing, "steps": {"build": {"agent": "qa"}}})
        stored = conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                              {"r": run["id"]}).scalar()
    assert stored[ss.RUN_STAFFING]["steps"]["build"]["agent"] != "qa"


def test_a_webhook_or_event_start_records_no_staffing(project):
    conn, pid, version_id = project
    from boss_engine.services import workflows

    run = workflows.start_run(conn, project_id=pid, actor="ceo",
                              input_data={"directive": UI, "title": "From outside"},
                              dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                              workflow_version_id=version_id, staffing=False)
    stored = conn.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                          {"r": run["id"]}).scalar()
    assert ss.RUN_STAFFING not in stored
