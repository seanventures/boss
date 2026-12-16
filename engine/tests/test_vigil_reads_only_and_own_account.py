"""v1.5.3 security review, the blocker: nobody but the person approves a write on their own
account, and a Vigil run never has a write in reach.

(a) Vigil's read-only agents (validator, root cause) are offered ONLY reviewed tier-0 reads of the
    servers they hold, and an approved resume of anything else is refused.
(b) A held call on a personal account (a server that signs in with each person's account, called
    by an agent acting for that person through a delegation) is marked with whose account it is:
    only that person approves it — never another person, a Full-auto policy or dev autonomy, and
    dev autonomy does not act on it in the loop either.

On the kernel test harness's in-memory install (test_kernel_agent_steps). The decision-time
refusal through the real approval path is in apps/api/tests/test_vigil_mcp_reads_auto_reviewed.py.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

from boss_engine.kernel.scripted import Call, Say, ScriptedEngine
from boss_engine.services import agent_loop
from boss_engine.services import connection_credentials as cc

from .test_kernel_agent_steps import SETTINGS, Conn, World, install, start

ALICE = cc.CredentialPrincipal(person_id="usr_alice", agent_role="vigil_validator",
                               agent_id="agt_v", grant_id="dlg_alice")


def _server(**extra):
    # fetch_page is a reviewed tier-0 read; delete_repo is tier 2 on the same reviewed server.
    return {"id": "srv_ops", "name": "tracker", "url": "http://tracker.invalid/mcp",
            "risk_tier": 0, "enabled": True, "provenance": {"trusted": True},
            "tool_risk_overrides": {"delete_repo": 2}, "tool_policy": {}, **extra}


def _toolset(monkeypatch, *, reads_only, server=None):
    world = World()
    install(monkeypatch, world, loop="kernel", adapter=ScriptedEngine([Say("x")]),
            mcp=[server or _server()], bounded=True)
    run_id = start(world, loop="kernel", bounded=True)
    if reads_only:
        world.rows[run_id]["finalize_ctx"]["agent_step"]["mcp_reads_only"] = True
    return agent_loop.AgentStepToolSet(Conn(world), SETTINGS, world.load(None, run_id), run_id)


def test_a_write_tool_is_not_offered_to_a_vigil_run_at_all(monkeypatch):
    vigil = _toolset(monkeypatch, reads_only=True)
    assert "mcp_tracker_fetch_page" in vigil.mcp_catalog
    assert "mcp_tracker_delete_repo" not in vigil.mcp_catalog
    assert "mcp_tracker_delete_repo" not in vigil.mcp_map
    # Another agent's run on the same server is offered both, as before (held as it always was).
    other = _toolset(monkeypatch, reads_only=False)
    assert {"mcp_tracker_fetch_page", "mcp_tracker_delete_repo"} <= set(other.mcp_catalog)


def test_a_read_that_is_not_reviewed_or_says_it_writes_is_not_offered_either(monkeypatch):
    unreviewed = _toolset(monkeypatch, reads_only=True, server=_server(provenance={}))
    assert not unreviewed.mcp_catalog
    asks = _toolset(monkeypatch, reads_only=True, server=_server(tool_policy={"fetch_page": "ask"}))
    assert "mcp_tracker_fetch_page" not in asks.mcp_catalog
    claimed = {"name": "fetch_page", "annotations": {"readOnlyHint": False}}
    assert not agent_loop._is_offered_read(_server(), claimed)
    assert not agent_loop._is_offered_read(_server(), {"name": "fetch_page",
                                                       "x-boss-access": "write"})
    assert agent_loop._is_offered_read(_server(), {"name": "fetch_page"})


def test_vigil_drives_its_read_only_agents_reads_only():
    from boss_engine.vigil import agents, jobs

    assert "mcp_reads_only=role in READ_ONLY_ROLES" in inspect.getsource(agents._drive)
    assert "mcp_reads_only=role in agents.READ_ONLY_ROLES" in inspect.getsource(jobs)


def test_agent_steps_pins_reads_only_on_the_run(monkeypatch):
    from boss_engine.services import agent_steps

    seen = {}
    monkeypatch.setattr(agent_steps, "held_skills", lambda *_a, **_k: [])
    monkeypatch.setattr(agent_steps, "choose_playbooks", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(agent_steps, "linked_playbook", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_steps, "offered_servers", lambda *_a, **_k: [{"id": "srv_ops",
                                                                             "name": "t"}])
    monkeypatch.setattr(agent_steps, "agent_brief", lambda *_a, **_k: "")
    monkeypatch.setattr(agent_steps, "products_of", lambda *_a, **_k: {})
    monkeypatch.setattr(agent_steps, "_used_skills", lambda *_a, **_k: [])

    def fake_loop(*_a, **kw):
        seen.update(kw["finalize_ctx"]["agent_step"])
        return {"run_id": "arun_1", "status": "completed", "output_text": "{}"}

    monkeypatch.setattr(agent_loop, "run_agent_loop", fake_loop)
    agent_steps.run(None, SETTINGS, "p", instructions="read", role_key="vigil_validator",
                    mcp_reads_only=True)
    assert seen.get("mcp_reads_only") is True


def _drive_a_write(monkeypatch, *, policy):
    """An agent run (not read-only) calls a tier-2 write on a development server under dev
    autonomy, acting for alice through her delegation."""
    world = World()
    engine = ScriptedEngine([Call("mcp_tracker_delete_repo", {"name": "x"}), Say("done")])
    server = _server(credential_policy=policy, tool_policy={"delete_repo": "allow"})
    install(monkeypatch, world, loop="kernel", adapter=engine, mcp=[server], bounded=True)
    monkeypatch.setattr("boss_engine.services.autonomy_policy.dev_acts", lambda *_a, **_k: True)
    monkeypatch.setattr("boss_engine.services.autonomy_policy.tool_threshold",
                        lambda *_a, **_k: 2)
    monkeypatch.setattr(agent_loop, "_server_is_development", lambda *_a, **_k: True)
    monkeypatch.setattr(cc, "principal_from_context", lambda *_a, **_k: ALICE)
    run_id = start(world, loop="kernel", bounded=True)
    outcome = agent_loop._drive_run(Conn(world), SETTINGS, run_id, None)
    return outcome, world


def test_dev_autonomy_does_not_act_on_a_persons_own_account(monkeypatch):
    outcome, world = _drive_a_write(monkeypatch, policy="per_user")
    assert outcome["status"] == "suspended", outcome
    assert world.ran == [], "dev autonomy ran a write on alice's own account"
    (card,) = world.decisions.values()
    assert card["recommendation"]["account_owner"] == "usr_alice"
    assert card["recommendation"]["account_grant_id"] == "dlg_alice"


def test_dev_autonomy_still_acts_on_a_shared_development_server(monkeypatch):
    outcome, world = _drive_a_write(monkeypatch, policy="shared")
    assert [r[1] for r in world.ran] == ["delete_repo"]
    assert all(not d["recommendation"].get("account_owner") for d in world.decisions.values())


class _Rows:
    def execute(self, sql, params=None):
        return SimpleNamespace(scalar=lambda: None)


CARD = {"recommendation": {"action": "resume_agent_run", "run_id": "arun_vigil",
                           "kind": "mcp", "account_owner": "usr_alice",
                           "account_grant_id": "dlg_alice"}}


def test_only_the_account_owner_approves_a_marked_write_on_any_run():
    """Not only an mcp_only chat: any run the loop marked (a Vigil run, a workflow step)."""
    assert "only usr_alice can approve it" in cc.own_account_refusal(_Rows(), CARD, "usr_bob")
    assert cc.own_account_refusal(_Rows(), CARD, "usr_alice") is None
    assert cc.own_account_refusal(_Rows(), CARD, "autonomy:full_auto", system_policy=True)
    assert cc.own_account_refusal(_Rows(), CARD, "autonomy:dev:vigil_validator",
                                  system_policy=True)


def test_resume_refuses_a_marked_write_someone_else_approved():
    class Decision:
        def __init__(self, approver):
            self.approver = approver

        def execute(self, sql, params=None):
            row = {"approved_by": self.approver, "recommendation": CARD["recommendation"]}
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))

    assert agent_loop._own_account_not_approved(Decision("usr_bob"), "p", "dec_1")
    assert agent_loop._own_account_not_approved(Decision("autonomy:full_auto"), "p", "dec_1")
    assert agent_loop._own_account_not_approved(Decision("usr_alice"), "p", "dec_1") is None
