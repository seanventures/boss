"""Vigil's agents get what an MCP-sourced run needs with NO setup (v1.5.3, operator decision),
on a real database with real identity: Passports, server grants, the person's delegation, the
scheduled run's authority, and every restriction a person makes staying made.

    "Vigil agents should by default get all the permissions to run the MCP server without
    additional effort in configuration ... if they need to restrict, they can."
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.identity import grants, lineage, passports
from boss_engine.identity.permissions_gen import PASSPORT_PRESETS
from boss_engine.services import agents as agents_svc
from boss_engine.services import connection_credentials as credentials
from boss_engine.services import mcp_registry
from boss_engine.vigil import access, operations, tasks


@pytest.fixture()
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    for name in ("alice", "bob"):
        person = w.person(f"vigil-{name}-{uuid.uuid4().hex[:6]}")
        w.bind(person, "owner")
        setattr(w, name, person)
    with engine.begin() as c:
        w.ops = operations.ensure(c, get_settings(), w.org, actor="test")["project_id"]
    return w


def _register(engine, world, who, name="metrics"):
    """A person registers an MCP server in Operations (per-person accounts), with a read and a
    write tool reviewed."""
    with engine.begin() as c, lineage.acting(world.ctx(who)):
        server = mcp_registry.register_mcp_server(
            c, world.ops, f"{name}-{uuid.uuid4().hex[:6]}", f"https://{name}.example.com/mcp",
            actor=who.id, risk_tier=0, tool_risk_overrides={"query_metrics": 0, "silence_alert": 2})
        c.execute(text(
            "UPDATE mcp_servers SET credential_policy = 'per_user', tools = CAST(:t AS jsonb) "
            "WHERE id = :i"), {"i": server["id"], "t": json.dumps([
                {"name": "query_metrics", "description": "Read metrics.",
                 "inputSchema": {"type": "object"}},
                {"name": "silence_alert", "description": "Silence an alert.",
                 "x-boss-access": "write", "inputSchema": {"type": "object"}}])})
    return server["id"]


def _connect(engine, world, who, server_id):
    """The person's own account on the server (a sign-in row; no token is needed here)."""
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO connection_credentials (id, project_id, server_id, subject_kind, "
            "subject_id, vault_item_id, kind, status, created_by) VALUES (:i, :p, :s, 'user', :u, "
            "'vlt_test', 'oauth', 'active', :u)"),
            {"i": f"ccred_{uuid.uuid4().hex[:10]}", "p": world.ops, "s": server_id, "u": who.id})


def _agent_ids(c, world):
    from boss_engine.identity import runs

    return [runs.agent_for_role(c, world.ops, k) for k in ("vigil_validator", "vigil_root_cause")]


def _auto_grants(c, who):
    return [g for g in grants.for_person(who.id, db=c)
            if str(g.purpose or "").startswith(access.AUTO_MARK)]


def _task(c, world, who, *, schedule_id=None):
    tid = f"vt_{uuid.uuid4().hex[:12]}"
    c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by, "
                   "schedule_id) VALUES (:o, :i, :p, 'egress', :by, :s)"),
              {"o": world.org, "i": tid, "p": world.ops, "by": who.id, "s": schedule_id})
    c.execute(text("INSERT INTO vigil_task_versions (task_id, version, definition, created_by) "
                   "VALUES (:t, 1, CAST(:d AS jsonb), :by)"),
              {"t": tid, "d": json.dumps({"name": "egress", "source_id": "vsrc_x"}), "by": who.id})
    return tid


def test_fresh_install_register_then_run_now_needs_nothing_else(engine, world, monkeypatch):
    server = _register(engine, world, world.alice)
    with engine.begin() as c:
        ids = _agent_ids(c, world)
        assert all(ids), ids
        for agent_id in ids:
            p = passports.get(agent_id, db=c)
            assert p.ceiling_preset == "vigil" and {"skill:invoke", "mcp_server:read"} <= p.ceiling
        held = {r for r, s in c.execute(text(
            "SELECT role_key, mcp_server_id FROM role_mcp_servers WHERE project_id = :p"),
            {"p": world.ops}).all() if s == server}
        assert {"vigil_validator", "vigil_root_cause"} <= held
        auto = _auto_grants(c, world.alice)
        assert len(auto) == 1 and set(auto[0].agent_ids) == set(ids)
        assert auto[0].project_ids == (world.ops,) and "skill:invoke" in auto[0].permissions
        assert auto[0].resources["mcp"] == {"as_user": True}
        audited = c.execute(text(
            "SELECT count(*) FROM identity_security_events WHERE org_id = :o AND event_type = "
            "'delegation.created' AND target_id = :g"), {"o": world.org, "g": auto[0].id}).scalar()
        assert audited == 1
    # Run now, with nothing else set up: before the account is connected it says how, with the
    # link; once connected it starts, acting under the delegation made for the person.
    monkeypatch.setattr(tasks, "_connector_id", lambda *_a, **_k: server)
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)):
        tid = _task(c, world, world.alice)
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)), \
            pytest.raises(tasks.TaskError, match="Connect your account") as refused:
        tasks.start(c, get_settings(), world.org, tid, actor=world.alice.id)
    assert refused.value.status == 409 and "/?area=skills&section=mcp&server=" in str(refused.value)
    _connect(engine, world, world.alice, server)
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)):
        got = tasks.start(c, get_settings(), world.org, tid, actor=world.alice.id)
        row = c.execute(text("SELECT on_behalf_of, grant_id FROM vigil_task_runs "
                             "WHERE workflow_run_id = :w"), {"w": got["workflow_run_id"]}).one()
        auto = _auto_grants(c, world.alice)
        # The governed read's own checks pass: the grant covers the validator with skill:invoke
        # and lends this person's account on this server.
        holder = credentials.CredentialPrincipal(world.alice.id, "vigil_validator",
                                                 _agent_ids(c, world)[0], auto[0].id)
        assert credentials.may_lend(c, holder, target=server)
    assert tuple(row) == (world.alice.id, auto[0].id)


def test_an_existing_install_on_the_baseline_is_fixed_on_upgrade(engine, world):
    with engine.begin() as c:
        access.ensure_agents(c, world.ops, actor="test")
        ids = _agent_ids(c, world)
        baseline = PASSPORT_PRESETS["baseline"].permissions
        for agent_id in ids:            # as v1.5.2 made them
            c.execute(text("UPDATE identity_agent_passports SET ceiling_preset = 'baseline' "
                           "WHERE agent_id = :a"), {"a": agent_id})
            c.execute(text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a AND NOT "
                           "(permission_key = ANY(:b))"), {"a": agent_id, "b": list(baseline)})
        assert "skill:invoke" not in passports.get(ids[0], db=c).ceiling
    access.sync_all(engine)             # the leased reconcile pass (and boot's own upgrade)
    with engine.begin() as c:
        for agent_id in ids:
            p = passports.get(agent_id, db=c)
            assert p.ceiling_preset == "vigil" and "skill:invoke" in p.ceiling


def test_a_scheduled_run_acts_under_the_task_owners_delegation(engine, world):
    from boss_engine.services import workflow_schedules as ws
    from boss_engine.vigil import jobs

    server = _register(engine, world, world.alice)
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)):
        tasks.ensure_workflow(c, world.ops)
        sched = ws.create(c, project_id=world.ops, workflow_key=tasks.WORKFLOW_KEY,
                          name="Vigil: egress", cadence="daily", minute=0, actor=world.alice.id,
                          input_data={"task_id": "vt_x", "fired_at": "{{fired_at}}"},
                          enabled=False)
        tasks._link_schedule(c, world.ops, sched["id"], server)       # what a task save does
        tid = _task(c, world, world.alice, schedule_id=sched["id"])
        vrid = f"vr_{uuid.uuid4().hex[:20]}"
        c.execute(text("INSERT INTO vigil_task_runs (workflow_run_id, org_id, task_id, "
                       "task_version, vigil_run_id, trigger, dry_run, actor) VALUES (:w, :o, :t, "
                       "1, :v, 'schedule', false, 'schedule')"),
                  {"w": f"wfr_{uuid.uuid4().hex[:12]}", "o": world.org, "t": tid, "v": vrid})
        auto = _auto_grants(c, world.alice)
        acting = jobs.acting_for_run(c, vrid)
    assert acting is not None and acting.principal_id == world.alice.id
    assert acting.grant_id == auto[0].id


def test_a_persons_restrictions_stay_made_across_sync_and_resync(engine, world):
    server = _register(engine, world, world.alice)
    with engine.begin() as c:
        ids = _agent_ids(c, world)
        auto = _auto_grants(c, world.alice)
        # Alice revokes the delegation BOSS made; Bob takes the server off the root cause; an
        # Admin narrows the validator's Passport.
        c.execute(text("UPDATE identity_delegation_grants SET status = 'revoked' WHERE id = :g"),
                  {"g": auto[0].id})
        agents_svc.revoke_mcp(c, world.ops, actor=world.bob.id, role_key="vigil_root_cause",
                              mcp_server_id=server)
        narrowed = sorted(passports.get(ids[0], db=c).ceiling - {"skill:invoke"})
        c.execute(text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a AND "
                       "permission_key = 'skill:invoke'"), {"a": ids[0]})
        c.execute(text("UPDATE identity_agent_passports SET ceiling_preset = 'custom' "
                       "WHERE agent_id = :a"), {"a": ids[0]})
    access.sync_all(engine)
    _register(engine, world, world.bob, name="logs")            # a resync-like registration
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)):
        assert access.ensure_delegation(c, world.ops) is None        # never re-made
        assert [g.id for g in _auto_grants(c, world.alice)] == [auto[0].id]
        words = access.missing_words(c, world.ops, world.alice.id, server)
        assert "you revoked Vigil's delegation" in words and access.AGENTS_FOR_ME in words
        held = c.execute(text("SELECT 1 FROM role_mcp_servers WHERE project_id = :p AND "
                              "role_key = 'vigil_root_cause' AND mcp_server_id = :s"),
                         {"p": world.ops, "s": server}).first()
        assert held is None                                          # never granted back
        p = passports.get(ids[0], db=c)
        assert p.ceiling_preset == "custom" and sorted(p.ceiling) == narrowed


def test_writes_still_wait_for_a_person_and_only_reads_are_read(engine, world):
    from boss_engine.tools.mcp_read_tools import _available

    server = _register(engine, world, world.alice)
    with engine.begin() as c:
        # A server's own review (is it what it says it is) is the tool-governance step it always
        # was, not an agent permission: once reviewed, its read tools are usable at once.
        mcp_registry.review_mcp_server(c, world.ops, server, actor=world.alice.id)
        grant = c.execute(text("SELECT tools FROM role_mcp_servers WHERE project_id = :p AND "
                               "role_key = 'vigil_validator' AND mcp_server_id = :s"),
                          {"p": world.ops, "s": server}).scalar()
        assert grant in ([], None)                       # the whole server, resyncs included
        blocked: list = []
        available, _ = _available(c, world.ops, "vigil_validator", blocked)
        names = {t["name"] for s, t in available if s["id"] == server}
        assert names == {"query_metrics"}, blocked        # the write is never a Vigil read
        srv = mcp_registry.get_mcp_server(c, world.ops, server)
        assert mcp_registry.tool_tier(srv, "silence_alert") >= 2     # a person approves each call


def test_no_other_agent_is_widened(engine, world):
    assert passports.preset_for_role("vigil_skill_author") is None
    assert "skill:invoke" not in PASSPORT_PRESETS["baseline"].permissions
    assert set(PASSPORT_PRESETS["vigil"].agents) == {"vigil_validator", "vigil_root_cause"}
    with engine.begin() as c:
        agents_svc.create_agent(c, world.ops, actor="test", name="Helper", role_key="ops_helper",
                                purpose="Helps.", born_from={"kind": "blank"})
    _register(engine, world, world.alice)
    access.sync_all(engine)
    with engine.begin() as c:
        from boss_engine.identity import runs

        other = runs.agent_for_role(c, world.ops, "ops_helper")
        p = passports.get(other, db=c) if other else None
        assert p is None or "skill:invoke" not in p.ceiling
        assert c.execute(text("SELECT 1 FROM role_mcp_servers WHERE project_id = :p AND "
                              "role_key = 'ops_helper'"), {"p": world.ops}).first() is None


def test_exceeds_ceiling_names_the_agent_and_links_its_passport(engine, world):
    from boss_engine.identity.delegation import GrantRequest

    with engine.begin() as c:
        access.ensure_agents(c, world.ops, actor="test")
        ids = _agent_ids(c, world)
        with pytest.raises(grants.GrantRefused) as refused:
            grants.create_grant(world.ctx(world.alice), GrantRequest(
                agent_ids=(ids[0],), permissions=frozenset({"skill:invoke", "code_task:create"}),
                project_ids=(world.ops,)), db=c)
    detail = refused.value.detail
    assert refused.value.code == "exceeds_ceiling"
    assert detail["agents"][0]["name"] == "Vigil Validator"
    assert detail["agents"][0]["missing"] == ["code_task:create"]
    assert detail["passport"] == f"/identity/agents/{ids[0]}"
