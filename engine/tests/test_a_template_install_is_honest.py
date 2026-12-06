"""Installing an agent template means what it says (BOSSAPP-1566).

THE CLASS. "Installed" did not mean "used as intended":
  * every Agency template names a SHARED role key (20+ sit on `software_engineer`), and the
    model policy was "the newest Studio version on the role", so whichever template an operator
    installed last silently chose the model for every step that role runs;
  * no test proved a workflow step ever received a template's playbook at run time — only that
    a row was written at install;
  * the install result said "installed" whether or not the playbook attached.

THE RULES these tests hold:
  1. A role's model policy comes from the profile LINKED to the agent, else the profile an
     operator built for it, else its own shipped profile chosen by key — never install order.
     A library template sets the model only when it is the linked one.
  2. An agent step whose agent holds a template playbook is handed it — in the tools, named in
     the brief, recorded on the step as "Playbooks in context" — even when the step scopes the
     agent's tools; and reading it is recorded too.
  3. The install result says which agent it landed on, whether the playbook attached, and
     whether it set the model.
"""
from __future__ import annotations

import json
import os

import pytest
from sqlalchemy import create_engine, text

from boss_engine.config import Settings, get_settings
from boss_engine.services import agent_steps
from boss_engine.services.agent_studio import AgentStudioService
from boss_engine.services.model_router.store import (agent_model_policy,
                                                     agent_model_policy_source)

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="no database configured")

ROLE = "software_engineer"
CORE = "backend_engineer"  # a shipped core profile on software_engineer
LIB_A = "agency_engineering_ai_engineer"
LIB_B = "agency_engineering_cms_developer"
PLAYBOOK = "agency_engineering_ai_engineer"  # the playbook skill key (snake-cased slug)
PINNED = {"selection_mode": "pinned", "pinned_model": "a-pinned-model"}


@pytest.fixture()
def db():
    engine = create_engine(DATABASE_URL)
    with engine.connect() as connection:
        outer = connection.begin()
        try:
            yield connection
        finally:
            outer.rollback()
    engine.dispose()


@pytest.fixture()
def project():
    return get_settings().default_project_id


@pytest.fixture()
def studio():
    return AgentStudioService(get_settings())


def _pin(db, project_id: str, agent_key: str, policy: dict) -> None:
    db.execute(text(
        "UPDATE agent_versions v SET model_policy = CAST(:m AS JSONB) FROM agent_definitions d "
        "WHERE d.id = v.agent_definition_id AND d.project_id = :p AND d.agent_key = :k"),
        {"m": json.dumps(policy), "p": project_id, "k": agent_key})


def _link(db, project_id: str, template_id: str) -> None:
    """A template link as BOSSAPP-1564 records it (the table may not exist yet on this base)."""
    db.execute(text("CREATE TABLE IF NOT EXISTS agent_template_links ("
                    "project_id TEXT NOT NULL, role_key TEXT NOT NULL, template_id TEXT NOT NULL)"))
    db.execute(text("DELETE FROM agent_template_links WHERE project_id = :p AND role_key = :r"),
               {"p": project_id, "r": ROLE})
    db.execute(text("INSERT INTO agent_template_links (project_id, role_key, template_id) "
                    "VALUES (:p, :r, :t)"), {"p": project_id, "r": ROLE, "t": template_id})


# ── 1. model policy per profile ────────────────────────────────────────────────────────────


def test_installing_library_templates_never_chooses_the_model(db, project, studio):
    first = studio.seed_template(db, project, LIB_A, "test")
    # A library template that wants a pinned model does not get it by being installed.
    _pin(db, project, LIB_A, PINNED)
    assert agent_model_policy(db, project, ROLE) is None
    assert first["model_policy"]["set_by_this_template"] is False

    second = studio.seed_template(db, project, LIB_B, "test")
    _pin(db, project, LIB_B, {**PINNED, "pinned_model": "another-model"})
    assert agent_model_policy(db, project, ROLE) is None, (
        "the last template installed chose the role's model")
    assert second["model_policy"]["set_by_this_template"] is False


def test_the_shipped_profile_holds_whatever_is_installed_after_it(db, project, studio):
    studio.seed_template(db, project, CORE, "test")
    before = agent_model_policy_source(db, project, ROLE)
    assert before and before["agent_key"] == CORE and before["how"] == "shipped"

    for template in (LIB_A, LIB_B):
        studio.seed_template(db, project, template, "test")
        _pin(db, project, template, PINNED)
        after = agent_model_policy_source(db, project, ROLE)
        assert after["agent_key"] == CORE, f"installing {template} changed the role's model"
        assert after["policy"] == before["policy"]


def test_the_linked_template_sets_the_model_and_says_so(db, project, studio):
    studio.seed_template(db, project, CORE, "test")
    studio.seed_template(db, project, LIB_A, "test")
    studio.seed_template(db, project, LIB_B, "test")
    _pin(db, project, LIB_A, PINNED)
    _link(db, project, LIB_A)

    source = agent_model_policy_source(db, project, ROLE)
    assert source["agent_key"] == LIB_A and source["how"] == "linked"
    assert agent_model_policy(db, project, ROLE) == PINNED
    assert "linked" in source["label"]
    # Re-installing the OTHER template changes nothing; the linked one reports that it sets it.
    again = studio.seed_template(db, project, LIB_B, "test")
    assert again["model_policy"]["set_by"] == LIB_A
    assert again["model_policy"]["set_by_this_template"] is False
    assert studio.seed_template(db, project, LIB_A, "test")["model_policy"][
        "set_by_this_template"] is True


def test_an_operators_own_profile_beats_a_shipped_one_but_not_the_link(db, project, studio):
    studio.seed_template(db, project, CORE, "test")
    mine = studio.create_agent(db, project_id=project, agent_key="my_engineer", name="Mine",
                               description="", owner="test", actor="test")
    studio.create_agent_version(db, mine["id"], project_id=project, role_key=ROLE,
                                model_policy=PINNED, actor="test")
    assert agent_model_policy_source(db, project, ROLE)["how"] == "operator"
    assert PINNED.items() <= agent_model_policy(db, project, ROLE).items()

    studio.seed_template(db, project, LIB_B, "test")
    assert agent_model_policy_source(db, project, ROLE)["agent_key"] == "my_engineer"

    _link(db, project, LIB_B)
    assert agent_model_policy_source(db, project, ROLE)["agent_key"] == LIB_B


# ── 2. the playbook reaches the step ───────────────────────────────────────────────────────


class _ReadsItsPlaybook:
    """A scripted model: first turn reads the playbook it was pointed at, second turn ends."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create_chat_completion(self, messages, tools=None, **kwargs):
        self.calls.append({"messages": list(messages), "tools": [
            str((t.get("function") or {}).get("name") or "") for t in (tools or [])]})
        if len(self.calls) == 1:
            name = next(n for n in self.calls[0]["tools"] if "agency_engineering_ai_engineer" in n)
            body = json.dumps({})
            return ({"content": None, "tool_calls": [{"id": "c1", "name": name, "arguments": body}],
                     "raw": {"role": "assistant", "content": None, "tool_calls": [
                         {"id": "c1", "type": "function",
                          "function": {"name": name, "arguments": body}}]}},
                    {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
        done = 'Read the playbook. {"outcome": "completed"}'
        return ({"content": done, "raw": {"role": "assistant", "content": done},
                 "tool_calls": []},
                {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})


def _grant_a_tool(db, project: str) -> str:
    """One ordinary (non-guide) skill for the step to scope to."""
    from boss_engine.services.skill_definitions import assign_skill_to_role, save_skill

    save_skill(db, project_id=project, actor="test", skill_key="t3_scoped_guide",
               label="Scoped tool", behaviour_kind="guide", summary="A scoped tool.",
               knowledge="Do the scoped thing.", risk_tier=0, mode="create", origin="person")
    assign_skill_to_role(db, project_id=project, actor="test", role_key=ROLE,
                         skill_id="t3_scoped_guide")
    return "t3_scoped_guide"


def test_a_step_is_handed_the_template_playbook_and_reads_it(db, project, studio, monkeypatch):
    from boss_engine.services import agent_loop

    installed = studio.seed_template(db, project, LIB_A, "test")
    assert installed["playbook"] == {"skill_key": PLAYBOOK, "granted_to": ROLE, "missing": False}

    model = _ReadsItsPlaybook()
    monkeypatch.setattr(agent_loop, "project_chat_adapter", lambda *_a, **_k: model)
    # The scripted model has no budget of its own; the guide the agent reads runs for real.
    monkeypatch.setattr(agent_loop, "governed", lambda adapter, *_a, **_k: adapter)
    result = agent_steps.run(db, Settings(), project, role_key=ROLE, actor="test",
                             instructions="Add an evaluation harness for the ranking model.")

    assert len(model.calls) >= 2, {k: result.get(k) for k in ("status", "summary", "transcript")}
    first = model.calls[0]
    assert any("agency_engineering_ai_engineer" in n for n in first["tools"]), first["tools"]
    brief = next(m["content"] for m in first["messages"] if m.get("role") == "user")
    assert "YOUR PLAYBOOKS" in brief and PLAYBOOK in brief
    # The run turns hold the playbook's own text, returned by the guide the agent read.
    later = model.calls[1]["messages"]
    assert any(m.get("role") == "tool" and "AI Engineer" in str(m.get("content")) for m in later)
    assert result["ran_as"]["playbooks"] == [PLAYBOOK]
    assert result["ran_as"]["playbooks_read"] == [PLAYBOOK]


def test_a_scoped_step_keeps_the_agents_playbooks(db, project, studio, monkeypatch):
    from boss_engine.services import agent_loop

    studio.seed_template(db, project, LIB_A, "test")
    scoped = _grant_a_tool(db, project)
    model = _ReadsItsPlaybook()
    monkeypatch.setattr(agent_loop, "project_chat_adapter", lambda *_a, **_k: model)
    result = agent_steps.run(db, Settings(), project, role_key=ROLE, actor="test",
                             skills=[scoped], instructions="Do only the scoped thing.")
    assert PLAYBOOK in result["ran_as"]["playbooks"]
    assert scoped in result["skills_offered"] and PLAYBOOK in result["skills_offered"]


def test_a_playbook_is_knowledge_not_authority():
    assert agent_steps.is_playbook({"policy": {"behaviour_kind": "guide"}})
    assert agent_steps.is_playbook({"kind": "authored.guide"})
    assert not agent_steps.is_playbook({"policy": {"behaviour_kind": "mcp_tool"}})
    assert not agent_steps.is_playbook({"kind": "builtin"})
    assert agent_steps.playbooks_block([]) == ""


# ── 3. the install result is honest ────────────────────────────────────────────────────────


def test_the_install_says_what_it_did_to_the_agent(db, project, studio):
    out = studio.seed_template(db, project, LIB_A, "test")
    assert out["role_key"] == ROLE
    assert out["playbook"]["skill_key"] == PLAYBOOK
    assert set(out["model_policy"]) == {"set_by_this_template", "set_by", "how", "why"}
    assert out["model_policy"]["why"]
