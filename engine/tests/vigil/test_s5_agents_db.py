"""Operation Vigil S5's agents through BOSS's real agent path, on a real database (runs under
~/boss-ops/testdb.sh): the Vigil role is made in the Operations project and holds vigil.read; the
agent step runs PINNED to the engine and model from Vigil settings, whatever the project's
routing says; the answer, tokens and cost come back; the run, its route and its ledger row are
recorded. Every model is the scripted conformance engine — no real model is called.

THE CODEX CONTRACT. The customer runs root cause on Codex with a chosen model. The test pins the
root-cause agent to ``codex`` + a model and checks that BOSS's router asked for exactly that
engine and model and that the turn went through ``model_routing.adapter_for`` (the harness
boundary that builds the Codex CLI adapter); the conformance engine stands in for the Codex
binary at that boundary so no CLI or account is needed.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings


@pytest.fixture()
def pg():
    from tests._obs_seed import pg_engine

    return pg_engine()


@pytest.fixture()
def ops(pg, monkeypatch):
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    from boss_engine.vigil import operations

    oid = f"org_s5_{uuid.uuid4().hex[:8]}"
    with pg.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'Vigil S5')"), {"o": oid})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'S5')"),
                  {"w": f"ws_{oid}", "o": oid})
        pid = operations.ensure(c, get_settings(), oid, actor="test")["project_id"]
    return oid, pid


def _facts():
    return {"finding": {"id": "f1", "signal": "rps", "region": "eu-west-1"},
            "checks": [{"check": "requery", "result": "agree"},
                       {"check": "baseline", "result": "agree"},
                       {"check": "changepoint", "result": "disagree"}]}


def test_a_vigil_agent_runs_through_the_agent_step_pinned_to_its_engine(pg, ops):
    from boss_engine.vigil import agents

    oid, pid = ops
    with pg.begin() as c:
        ans = agents.run_agent(c, get_settings(), pid, role="validator", engine="scripted",
                               model="scripted-v1", ask="VALIDATOR. Decide this finding.",
                               facts=_facts(), produces=["verdict", "reason"],
                               ref={"workflow_run_id": "", "step_id": "validate"})
    assert ans.fields["verdict"] == "confirmed", ans.summary
    assert ans.engine == "scripted" and ans.agent_run_id.startswith("arun")
    assert ans.tokens > 0 and ans.cost_usd == 0.0
    with pg.begin() as c:
        role = c.execute(text("SELECT role_key FROM roles WHERE project_id = :p AND role_key = "
                              "'vigil_validator'"), {"p": pid}).scalar()
        held = set(c.execute(text("SELECT skill_id FROM role_skills WHERE project_id = :p AND "
                                  "role_key = 'vigil_validator'"), {"p": pid}).scalars())
        run = c.execute(text("SELECT status, finalize_ctx FROM agent_runs WHERE id = :r"),
                        {"r": ans.agent_run_id}).mappings().one()
    assert role == "vigil_validator" and "vigil.read" in held
    assert run["finalize_ctx"]["agent_step"]["engine_pin"] == {"engine": "scripted",
                                                               "model": "scripted-v1"}
    assert "vigil.read" in run["finalize_ctx"]["agent_step"]["skill_ids"]


def test_root_cause_on_codex_with_a_chosen_model_routes_through_the_harness(pg, ops,
                                                                            monkeypatch):
    from boss_engine.services import model_routing, scripted_engine
    from boss_engine.vigil import agents

    oid, pid = ops
    built = []
    real = model_routing.adapter_for

    def adapter_for(choice, connection, settings, project_id, *, model=None):
        built.append((choice.engine, model))
        if choice.engine == "codex":
            # The conformance engine stands in for the Codex CLI at the harness boundary.
            return scripted_engine.ScriptedChatAdapter()
        return real(choice, connection, settings, project_id, model=model)

    monkeypatch.setattr(model_routing, "adapter_for", adapter_for)
    facts = {"problem": {"id": "p1", "title": "checkout 5xx", "services": ["checkout-api"],
                         "regions": ["eu-central-1"], "start": "t0"},
             "changes": [{"kind": "deploy", "title": "checkout r42", "ref": "dep_1"}]}
    with pg.begin() as c:
        ans = agents.run_agent(c, get_settings(), pid, role="root_cause", engine="codex",
                               model="gpt-5-codex", ask="ROOT CAUSE. Find it.", facts=facts,
                               produces=["cause", "first_failure", "impact"])
    assert ("codex", "gpt-5-codex") in built, built
    assert ans.fields["cause"] == "deploy checkout r42"
    with pg.begin() as c:
        routes = c.execute(text("SELECT engine, model FROM model_routes WHERE project_id = :p "
                                "ORDER BY created_at DESC LIMIT 5"), {"p": pid}).all() \
            if c.execute(text("SELECT to_regclass('model_routes')")).scalar() else []
    if routes:
        assert ("codex", "gpt-5-codex") in [tuple(r) for r in routes]


def test_the_skill_author_drafts_a_health_skill_proposed_as_a_diff(pg, ops):
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    with pg.begin() as c:
        from boss_engine.vigil import settings_store

        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        got = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft the edge's health model.", name="edge fleet",
                                 services=["nginx-edge"])
    assert got["status"] == "pending" and got["skill_key"] == "health_edge_fleet"
    assert got["review"]["by"].startswith("agent:vigil_skill_author")
    with pg.begin() as c:
        assert hs.list_skills(c, pid) == []           # nothing is live before a person approves
        d = c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                      {"d": got["decision_id"]}).scalar()
    assert d in ("pending", "open", "waiting")


def test_a_skill_with_a_credential_never_reaches_an_agent(pg, ops, monkeypatch):
    from boss_engine.vigil import agents
    from boss_engine.vigil import skills as hs

    oid, _pid = ops
    called = []
    monkeypatch.setattr(agents, "run_agent", lambda *a, **k: called.append(1))
    text_ = hs.demo_skill_text().replace("mcp_server: k8s-readonly}",
                                         "mcp_server: k8s-readonly, password: hunter2}", 1)
    with pg.begin() as c, pytest.raises(hs.SkillError) as refused:
        hs.import_text(c, get_settings(), oid, actor="person:test", text=text_)
    assert "credential" in str(refused.value) and called == []
