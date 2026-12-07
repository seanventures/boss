"""One agent identity per role per org (BOSSAPP-1538, docs/design/AGENT_IDENTITY_PER_ROLE.md).

Every project copied ~36 role agents and each copy became its own principal and Passport: 29
projects made 1,100 "agents" for 54 roles. The copies can merge into one identity per role:

  * PROPOSED, never automatic: boot and the maintenance tick store the plan; an Owner confirms it
    (audited), and can split a seat back out exactly as it was (unmerge);
  * the identity's ceiling is the role's current preset ∩ the copies' ceilings, grown to the preset
    as every upgrade does — so the next upgrade changes nothing and the audit says what happened;
    a role whose copies sit on different presets is excluded;
  * a role any identity of which (the canonical too) a live run stands on is deferred;
  * copies holding authority of their own are kept; grants follow (active and suspended), the
    identity epoch moves; a token still naming a merged copy is refused;
  * a new project's default seat joins its role's identity — a suspended one stays suspended;
  * a project-less grant lookup never matches a project grant of a multi-project identity.
"""
from __future__ import annotations

import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.test_identity_agents_list_is_bounded import PRESETS, seed_agents

from boss_engine.identity import agent_merge, grants, maintenance, passports, runs, tokens

ROLES = ("software_engineer", "qa_engineer", "docs_writer")
BUILDER = frozenset(PRESETS["builder"].permissions)
EXTRA = "budget:read"                         # delegable, in no builder preset


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.claimed()
    return w


def _owner(world):
    owner = world.person(f"owner-{uuid.uuid4().hex[:6]}")
    world.bind(owner, "owner")
    return owner


def _projects(ids: list[str]) -> list[str]:
    """The project of each seat seed_agents made, in seat order."""
    return [f"{i[4:9]}-p{int(i[9:12])}" for i in ids]


def _merge(world, who, roles=None):
    """Confirm what the plan shows now: the ready roles (or `roles`), each by its digest."""
    shown = _plan(world)
    confirmed = {r: e["digest"] for r, e in shown.items() if e["status"] == "ready" and (roles is None or r in roles)}
    if not confirmed:
        return {"merged": {}}
    with world.engine.begin() as db:
        return agent_merge.apply(db, world.ctx(who), world.org, confirmed=confirmed)


def _plan(world):
    with world.engine.begin() as db:
        return {e["role_key"]: e for e in agent_merge.plan(db, world.org)}


def _epoch(world):
    with world.engine.begin() as db:
        return db.execute(text("SELECT max(epoch) FROM identity_settings")).scalar() or 0


def _ran(db, agent_id):
    db.execute(text("INSERT INTO identity_agent_last_run (agent_id, last_run_at) VALUES (:a, now())"), {"a": agent_id})


def _list(world, who, **params):
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(world.ctx(who)):
        r = client.get("/v1/identity/agents", params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_boot_and_the_tick_only_propose_an_owner_confirms(world):
    owner = _owner(world)
    seed_agents(world, projects=5, roles=ROLES, sponsor=owner)                # 15 copies
    with world.engine.begin() as db:
        stored = agent_merge.store_plan(db, world.org)
        tick = maintenance._agent_identities(db, org_id=world.org)           # noqa: SLF001
        merged = db.execute(text("SELECT count(*) FROM identity_agent_aliases WHERE org_id = :o"), {"o": world.org}).scalar()
        revoked = db.execute(text("SELECT count(*) FROM identity_principals WHERE org_id = :o AND kind = 'agent' "
                                  "AND status = 'revoked'"), {"o": world.org}).scalar()
    assert stored == tick == {"ready": 3, "copies_ready": 12}
    assert merged == 0 and revoked == 0                                         # nothing merged by itself
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(world.ctx(owner)):
        shown = client.get("/v1/identity/agent-merge").json()
        before = client.get("/v1/identity/agents", params={"group": "role"}).json()
        empty = client.post("/v1/identity/agent-merge", json={}, headers={"sec-fetch-site": "same-origin"})
        done = client.post("/v1/identity/agent-merge", headers={"sec-fetch-site": "same-origin"},
                           json={"roles": {r["role_key"]: r["digest"] for r in shown["roles"] if r["status"] == "ready"}})
        after = client.get("/v1/identity/agent-merge").json()
    assert shown["ready_roles"] == 3 and shown["ready_copies"] == 12 and shown["can_merge"] is True
    assert empty.status_code == 422                                     # a confirm names what was reviewed
    assert before["roles_total"] == 3 and all(r["agents"] == 5 for r in before["roles"])   # one card per role
    assert done.status_code == 200, done.text
    assert sum(len(v) for v in done.json()["merged"].values()) == 12
    assert after["ready_roles"] == 0
    body = _list(world, owner)
    assert body["total"] == 3 and len({(a["role_key"], a["name"]) for a in body["agents"]}) == 3
    assert all(a["projects"]["count"] == 5 for a in body["agents"])
    with world.engine.begin() as db:
        events = dict(db.execute(text(
            "SELECT event_type, count(*) FROM identity_security_events WHERE org_id = :o AND event_type LIKE "
            "'agent.passport.merged%' AND actor_principal_id = :a GROUP BY 1"), {"o": world.org, "a": owner.id}).all())
    assert events == {"agent.passport.merged_into": 12, "agent.passport.merged": 3}   # audited as the Owner


def test_only_an_owner_merges_and_the_opt_out_holds(world, monkeypatch):
    owner = _owner(world)
    admin = world.person(f"admin-{uuid.uuid4().hex[:6]}")
    world.bind(admin, "admin")
    seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    with pytest.raises(agent_merge.MergeRefused) as refused:
        _merge(world, admin)
    assert refused.value.code == "owner_only"
    with world.engine.begin() as db:
        assert agent_merge.can_merge(db, world.ctx(admin), world.org) is False
        assert agent_merge.can_merge(db, world.ctx(owner), world.org) is True
    monkeypatch.setenv("BOSS_AGENT_MERGE", "off")
    with pytest.raises(agent_merge.MergeRefused) as off, world.engine.begin() as db:
        agent_merge.apply(db, world.ctx(owner), world.org, confirmed={ROLES[0]: "x"})
    assert off.value.code == "merge_off" and _plan(world) == {}
    monkeypatch.delenv("BOSS_AGENT_MERGE")
    assert _merge(world, owner)["merged"] and not _merge(world, owner)["merged"]       # and again: idempotent


def test_the_ceiling_is_the_preset_of_what_the_copies_held_and_the_next_upgrade_agrees(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    with world.engine.begin() as db:
        # one copy holds something its preset does not; another never grew into ticket:read
        db.execute(text("INSERT INTO identity_agent_ceilings (agent_id, permission_key) VALUES (:a, :k)"),
                   {"a": ids[1], "k": EXTRA})
        db.execute(text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a AND permission_key = 'ticket:read'"),
                   {"a": ids[2]})
        db.execute(text("UPDATE identity_agent_passports SET max_depth = 1 WHERE agent_id = :a"), {"a": ids[2]})
    plan = _plan(world)[ROLES[0]]
    assert plan["status"] == "ready" and set(plan["ceiling"]) == BUILDER
    assert plan["differences"]["copies"][ids[1]]["removed"] == [EXTRA]
    assert plan["differences"]["copies"][ids[2]]["added"] == ["ticket:read"]
    report = _merge(world, owner)
    (canon, merged), = report["merged"].items()
    with world.engine.begin() as db:
        p = passports.get(canon, db=db)
        out = passports.upgrade_from_roles(org_id=world.org, db=db, default_sponsor=owner.id)
        again = passports.get(canon, db=db)
        snap = db.execute(text("SELECT snapshot FROM identity_agent_aliases WHERE agent_id = :a"), {"a": ids[1]}).scalar()
    assert p.ceiling == BUILDER and EXTRA not in p.ceiling and p.max_depth == 1     # never wider than the preset
    assert again.ceiling == p.ceiling and again.version == p.version                # the upgrade changes nothing
    assert out.get(canon) == "exists"
    assert EXTRA in snap["ceiling"]                                                  # what unmerge puts back


def test_a_role_on_different_presets_is_excluded(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_agent_passports SET ceiling_preset = 'analyst' WHERE agent_id = :a"), {"a": ids[2]})
    plan = _plan(world)[ROLES[0]]
    assert plan["status"] == "excluded" and "analyst" in plan["reason"] and "builder" in plan["reason"]
    assert not _merge(world, owner)["merged"]


@pytest.mark.parametrize("who", ["canonical", "copy"])
def test_a_role_a_live_run_stands_on_is_deferred(world, who):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    busy = ids[0] if who == "canonical" else ids[2]
    with world.engine.begin() as db:
        db.execute(text(
            "INSERT INTO identity_run_credentials (jti, org_id, run_id, subject_principal_id, mode, chain, depth, aud, "
            "scope_hash, cnf_jkt, issued_at, expires_at) VALUES (:j, :o, 'run_live', :u, 'obo', "
            "jsonb_build_array(CAST(:a AS TEXT) || '#run_live'), 1, 'boss:api', 'h', 'k', now(), now() + interval '1 hour')"),
            {"j": f"rt_{uuid.uuid4().hex}", "o": world.org, "u": owner.id, "a": busy})
    plan = _plan(world)[ROLES[0]]
    assert plan["canonical"] == ids[0] and plan["status"] == "deferred" and plan["live"] == [busy]
    with pytest.raises(agent_merge.PlanChanged), world.engine.begin() as db:   # a deferred role is never merged
        agent_merge.apply(db, world.ctx(owner), world.org, confirmed={ROLES[0]: plan["digest"]})
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_run_credentials SET revoked_at = now() WHERE run_id = 'run_live'"))
    assert _merge(world, owner)["merged"] == {ids[0]: [ids[1], ids[2]]}


def test_copies_with_authority_of_their_own_are_kept(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=6, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids)
    bound, suspended, custom, wide = ids[1], ids[2], ids[3], ids[4]
    world.bind(bound, "viewer")
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_principals SET status = 'suspended' WHERE id = :a"), {"a": suspended})
        db.execute(text("UPDATE identity_agent_passports SET ceiling_preset = 'custom' WHERE agent_id = :a"), {"a": custom})
        db.execute(text(
            "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
            "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p1, :p2], 'suspended')"),
            {"g": f"dlg_{uuid.uuid4().hex[:10]}", "o": world.org, "u": owner.id, "a": wide,
             "p1": projects[4], "p2": projects[0]})
    plan = _plan(world)[ROLES[0]]
    assert set(plan["kept"]) == {bound, suspended, custom, wide} and plan["copies"] == [ids[5]]
    assert _merge(world, owner)["merged"] == {ids[0]: [ids[5]]}
    names = [a["name"] for a in _list(world, owner)["agents"]]
    assert len(names) == len(set(names)) == 5                       # the identity + four kept, named apart


def test_grants_follow_the_identity_the_epoch_moves_and_history_stays(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids)
    made = {}
    with world.engine.begin() as db:
        for status in ("active", "suspended", "expired"):
            made[status] = f"dlg_{uuid.uuid4().hex[:10]}"
            db.execute(text(
                "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
                "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p], :s)"),
                {"g": made[status], "o": world.org, "u": owner.id, "a": ids[1], "p": projects[1], "s": status})
        _ran(db, ids[0])                  # run history picks the identity over a granted copy
    before = _epoch(world)
    assert _merge(world, owner)["merged"] == {ids[0]: [ids[1]]}
    with world.engine.begin() as db:
        rows = dict(db.execute(text("SELECT id, agent_ids FROM identity_delegation_grants WHERE id = ANY(:g)"),
                               {"g": list(made.values())}).all())
    assert rows[made["active"]] == [ids[0]] and rows[made["suspended"]] == [ids[0]]   # a resume still names it
    assert rows[made["expired"]] == [ids[1]]                                           # history is history
    assert _epoch(world) > before


def test_unmerge_puts_the_seat_back_exactly_and_it_is_never_proposed_again(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids)
    gid = f"dlg_{uuid.uuid4().hex[:10]}"
    with world.engine.begin() as db:
        db.execute(text("INSERT INTO identity_agent_ceilings (agent_id, permission_key) VALUES (:a, :k)"),
                   {"a": ids[2], "k": EXTRA})
        db.execute(text(
            "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
            "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p], 'active')"),
            {"g": gid, "o": world.org, "u": owner.id, "a": ids[2], "p": projects[2]})
        _ran(db, ids[0])
    _merge(world, owner)
    before = _epoch(world)
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(world.ctx(owner)):
        r = client.post(f"/v1/identity/agents/{ids[2]}/unmerge", headers={"sec-fetch-site": "same-origin"})
    assert r.status_code == 200, r.text
    with world.engine.begin() as db:
        p = passports.get(ids[2], db=db)
        agents = db.execute(text("SELECT agent_ids FROM identity_delegation_grants WHERE id = :g"), {"g": gid}).scalar()
        resolved = runs.agent_for_role(db, projects[2], ROLES[0])
        unmerged = db.execute(text("SELECT count(*) FROM identity_security_events WHERE org_id = :o AND "
                                   "event_type = 'agent.passport.unmerged'"), {"o": world.org}).scalar()
    assert p.status == "active" and EXTRA in p.ceiling and BUILDER <= p.ceiling        # its own Passport, as it was
    assert agents == [ids[2]] and resolved == ids[2]
    assert unmerged == 2 and _epoch(world) > before
    assert ROLES[0] not in _plan(world) or ids[2] in _plan(world)[ROLES[0]]["kept"]
    assert not _merge(world, owner)["merged"]


def test_a_new_seat_of_a_suspended_role_identity_stays_suspended(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    _merge(world, owner)
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_principals SET status = 'suspended' WHERE id = :a"), {"a": ids[0]})
    seat, project = _new_seat(world)
    with world.engine.begin() as db:
        out = passports.upgrade_from_roles(org_id=world.org, db=db, default_sponsor=owner.id)
        made = db.execute(text("SELECT count(*) FROM identity_principals WHERE id = :a"), {"a": seat}).scalar()
        resolved = runs.agent_for_role(db, project, ROLES[0])
        status = passports.get(resolved, db=db).status
    assert out[seat] == f"acts as {ids[0]}" and made == 0 and resolved == ids[0] and status == "suspended"


def test_a_new_seat_before_any_merge_joins_the_suspended_identity_too(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_principals SET status = 'suspended' WHERE id = ANY(:a)"), {"a": ids})
    seat, project = _new_seat(world)
    with world.engine.begin() as db:
        passports.upgrade_from_roles(org_id=world.org, db=db, default_sponsor=owner.id)
        resolved = runs.agent_for_role(db, project, ROLES[0])
        status = passports.get(resolved, db=db).status
    assert resolved in ids and status == "suspended"


def _new_seat(world):
    tag = uuid.uuid4().hex[:5]
    seat, project = f"agt_{tag}00101", f"{tag}-new"
    with world.engine.begin() as db:
        db.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, :w, 'Brand new', :p)"),
                   {"p": project, "w": world.workspace})
        db.execute(text(
            "INSERT INTO roles (id, project_id, role_key, display_name, agent_id, born_by, born_from) VALUES "
            "(:id, :p, :r, 'Software Engineer', :a, 'spec-pack', '{\"kind\": \"pack\"}')"),
            {"id": f"role-{tag}", "p": project, "r": ROLES[0], "a": seat})
    return seat, project


def test_a_new_projects_default_seat_joins_the_identity(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    _merge(world, owner)
    seat, project = _new_seat(world)
    with world.engine.begin() as db:
        out = passports.upgrade_from_roles(org_id=world.org, db=db, default_sponsor=owner.id)
        made = db.execute(text("SELECT count(*) FROM identity_principals WHERE id = :a"), {"a": seat}).scalar()
        resolved = runs.agent_for_role(db, project, ROLES[0])
    assert out[seat] == f"acts as {ids[0]}" and made == 0 and resolved == ids[0]


def test_a_new_projects_seat_is_staffed_by_its_role_identity_on_the_first_ask(world, monkeypatch):
    """The first start on a second project: consent._agents upgrades, the upgrade JOINS the new
    seat to its role's identity (no Passport of its own), and the Passport is read under that
    identity, not the bare seat (it was: 409 agent_without_passport, a retry then passed)."""
    from boss_engine.identity import consent, lineage

    owner = _owner(world)
    ids = seed_agents(world, projects=1, roles=ROLES[:1], sponsor=owner)
    monkeypatch.setattr(lineage, "_enforced", lambda: True)
    monkeypatch.setattr(consent, "_first_owner", lambda db, org: owner.id)
    seat, project = _new_seat(world)
    with world.engine.begin() as db:
        assert passports.get(seat, db=db) is None and runs.agent_for_role(db, project, ROLES[0]) == seat
        got = consent._agents(db, project, [ROLES[0]])  # noqa: SLF001
        made = db.execute(text("SELECT count(*) FROM identity_principals WHERE id = :a"), {"a": seat}).scalar()
    assert got and [p.agent_id for p in got] == [ids[0]] and made == 0


def test_a_seat_with_no_identity_and_no_sponsor_is_still_refused(world, monkeypatch):
    """The re-resolve never loosens the check: a seat that joins nothing and gets no Passport (no
    accountable person) is still refused."""
    from boss_engine.identity import consent, lineage

    monkeypatch.setattr(lineage, "_enforced", lambda: True)
    monkeypatch.setattr(consent, "_first_owner", lambda db, org: None)
    seat, project = _new_seat(world)
    with world.engine.begin() as db:
        with pytest.raises(consent.AgentWithoutPassport):
            consent._agents(db, project, [ROLES[0]])  # noqa: SLF001
        assert passports.get(seat, db=db) is None


def test_a_seat_gone_after_the_upgrade_is_still_refused(world, monkeypatch):
    """Fail closed: if the re-resolve after the upgrade finds no agent (the seat was removed in
    between), the role is refused under enforce, never read as "identity does not apply"."""
    from boss_engine.identity import consent, lineage

    owner = _owner(world)
    seed_agents(world, projects=1, roles=ROLES[:1], sponsor=owner)
    monkeypatch.setattr(lineage, "_enforced", lambda: True)
    monkeypatch.setattr(consent, "_first_owner", lambda db, org: owner.id)
    seat, project = _new_seat(world)
    calls = []
    real = runs.agent_for_role

    def first_only(db, project_id, role_key):
        calls.append(role_key)
        return real(db, project_id, role_key) if len(calls) == 1 else None

    monkeypatch.setattr(runs, "agent_for_role", first_only)
    with world.engine.begin() as db:
        with pytest.raises(consent.AgentWithoutPassport):
            consent._agents(db, project, [ROLES[0]])  # noqa: SLF001
    assert len(calls) >= 2, "the agent was resolved again after the upgrade"


def test_a_customised_seat_is_its_own_identity_and_says_so(world):
    owner = _owner(world)
    seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    mine = seed_agents(world, projects=1, roles=ROLES[:1], sponsor=owner, born_by=owner.id)
    _merge(world, owner)
    body = _list(world, owner)
    assert body["total"] == 2
    custom = next(a for a in body["agents"] if a["id"] == mine[0])
    assert "(" in custom["name"] and custom["projects"]["count"] == 1


def test_a_project_less_lookup_never_matches_a_project_grant_of_a_multi_project_identity(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids)
    _merge(world, owner)
    with world.engine.begin() as db:
        db.execute(text(
            "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
            "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p], 'active')"),
            {"g": f"dlg_{uuid.uuid4().hex[:10]}", "o": world.org, "u": owner.id, "a": ids[0], "p": projects[1]})
        find = lambda project: grants.find_covering(owner.id, agent_ids=[ids[0]], permissions=frozenset(),  # noqa: E731
                                                    project_id=project, repos=(), run_id=None, db=db)
        assert find(projects[1]) is not None
        assert find(projects[2]) is None
        assert find(None) is None


def test_a_token_still_naming_a_merged_copy_is_refused(world):
    from boss_engine.identity.principal import ActorChain, RunMode, TaskBinding

    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    _merge(world, owner)
    with world.engine.begin() as db:
        with pytest.raises(tokens.TokenError) as refused:
            tokens.live_state(db, org_id=world.org, mode=RunMode.AUTONOMOUS, sub=ids[1], chain=ActorChain(()),
                              grant_id=None, task=TaskBinding(run_id="run_x", project_id=None))
    assert refused.value.reason == "chain_inactive" and refused.value.status == 401


def test_the_merged_list_of_a_29_project_org_answers_fast(world):
    owner = _owner(world)
    roles = tuple(f"role_{i:02d}" for i in range(38))
    seed_agents(world, projects=29, roles=roles, sponsor=owner, credentials=25_000)
    with world.engine.begin() as db:      # the history of finished runs: no credential is live now
        db.execute(text("UPDATE identity_run_credentials SET expires_at = now() - interval '1 second' "
                        "WHERE org_id = :o"), {"o": world.org})
    t = time.perf_counter()
    report = _merge(world, owner)
    merge_ms = (time.perf_counter() - t) * 1000
    assert len(report["merged"]) == 38
    client = TestClient(app, raise_server_exceptions=False)
    took = []
    with world.acting_as(world.ctx(owner)):
        client.get("/v1/identity/agents")
        for _ in range(20):
            t = time.perf_counter()
            r = client.get("/v1/identity/agents")
            took.append((time.perf_counter() - t) * 1000)
        body = r.json()
        detail = client.get(f"/v1/identity/agents/{body['agents'][0]['id']}").json()
    took.sort()
    print(f"\nOwner-confirmed merge of 1,102 copies into 38 identities: {merge_ms:.0f} ms; list after: "
          f"p50 {took[10]:.0f} ms, p95 {took[18]:.0f} ms")
    assert body["total"] == 38 and all(a["projects"]["count"] == 29 for a in body["agents"])
    assert len(detail["works_in"]) == 29 and len(detail["merged"]) == 28
    assert took[18] < 300


def test_a_copy_found_after_the_identity_was_suspended_never_makes_a_second_identity(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    with world.engine.begin() as db:
        _ran(db, ids[2])                  # a run on the third copy: the plan waits for it
        db.execute(text(
            "INSERT INTO identity_run_credentials (jti, org_id, run_id, subject_principal_id, mode, chain, depth, aud, "
            "scope_hash, cnf_jkt, issued_at, expires_at) VALUES (:j, :o, 'run_l', :a, 'autonomous', '[]', 0, 'boss:api', "
            "'h', 'k', now(), now() + interval '1 hour')"), {"j": f"rt_{uuid.uuid4().hex}", "o": world.org, "a": ids[1]})
    first = _merge(world, owner)
    assert not first["merged"]                                   # the live run defers the whole role
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_run_credentials SET revoked_at = now() WHERE run_id = 'run_l'"))
    assert _merge(world, owner)["merged"] == {ids[2]: [ids[0], ids[1]]}     # run history picks the identity
    with world.engine.begin() as db:
        canon = db.execute(text("SELECT DISTINCT canonical_agent_id FROM identity_agent_aliases WHERE org_id = :o"),
                           {"o": world.org}).scalar()
        db.execute(text("UPDATE identity_principals SET status = 'suspended' WHERE id = :a"), {"a": canon})
    extra = seed_agents(world, projects=1, roles=ROLES[:1], sponsor=owner)       # an old copy elsewhere
    plan = _plan(world)[ROLES[0]]
    assert plan["status"] == "excluded" and plan["canonical"] == canon and "suspended" in plan["reason"]
    assert not _merge(world, owner)["merged"] and extra[0] in plan["copies"]


def test_the_confirm_is_bound_to_the_plan_the_owner_saw(world):
    """The plan showed one canonical and one ceiling; a run since moved the canonical. The confirm
    of the old plan merges nothing and answers the fresh plan to review (409 plan_changed)."""
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    shown = _plan(world)[ROLES[0]]
    assert shown["canonical"] == ids[0]
    with world.engine.begin() as db:
        _ran(db, ids[2])                                          # run history now picks ids[2]
        db.execute(text("UPDATE identity_agent_passports SET max_depth = 1 WHERE agent_id = :a"), {"a": ids[1]})
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(world.ctx(owner)):
        stale = client.post("/v1/identity/agent-merge", headers={"sec-fetch-site": "same-origin"},
                            json={"roles": {ROLES[0]: shown["digest"]}})
    assert stale.status_code == 409 and stale.json()["error"] == "plan_changed", stale.text
    fresh = {r["role_key"]: r for r in stale.json()["plan"]["roles"]}[ROLES[0]]
    assert fresh["canonical"] == ids[2] and fresh["digest"] != shown["digest"]
    assert {"kind": "rule", "rule": "max_depth", "label": "Max depth", "from": 3, "to": 1} in fresh["narrowing"]
    with world.engine.begin() as db:
        assert db.execute(text("SELECT count(*) FROM identity_agent_aliases WHERE org_id = :o"), {"o": world.org}).scalar() == 0
    with world.acting_as(world.ctx(owner)):
        ok = client.post("/v1/identity/agent-merge", headers={"sec-fetch-site": "same-origin"},
                         json={"roles": {ROLES[0]: fresh["digest"]}})
    assert ok.status_code == 200 and ok.json()["merged"] == {ids[2]: [ids[0], ids[1]]}


def test_the_review_names_every_narrowing(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_agent_passports SET can_spawn = true, allowed_children = ARRAY['qa'] "
                        "WHERE agent_id = :a"), {"a": ids[1]})
        db.execute(text("INSERT INTO identity_agent_ceilings (agent_id, permission_key) VALUES (:a, :k)"), {"a": ids[1], "k": EXTRA})
        agent_merge.store_plan(db, world.org)
        shown = {r["role_key"]: r for r in agent_merge.stored_plan(db, world.org)["roles"]}[ROLES[0]]
    kinds = {(n["kind"], n.get("rule")) for n in shown["narrowing"]}
    assert ("abilities", None) in kinds and ("rule", "can_spawn") in kinds and ("children", None) in kinds
    assert {"kind": "rule", "rule": "can_spawn", "label": "Starts others", "from": True, "to": False} in shown["narrowing"]


@pytest.mark.parametrize("who", ["identity", "copy"])
def test_split_out_waits_for_a_live_run(world, who):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    _merge(world, owner)
    busy = ids[0] if who == "identity" else ids[1]
    with world.engine.begin() as db:
        db.execute(text(
            "INSERT INTO identity_run_credentials (jti, org_id, run_id, subject_principal_id, mode, chain, depth, aud, "
            "scope_hash, cnf_jkt, issued_at, expires_at) VALUES (:j, :o, 'run_s', :a, 'autonomous', '[]', 0, 'boss:api', "
            "'h', 'k', now(), now() + interval '1 hour')"), {"j": f"rt_{uuid.uuid4().hex}", "o": world.org, "a": busy})
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(world.ctx(owner)):
        r = client.post(f"/v1/identity/agents/{ids[1]}/unmerge", headers={"sec-fetch-site": "same-origin"})
    assert r.status_code == 409 and r.json()["error"] == "run_in_flight" and r.json()["live"] == [busy]
    with world.engine.begin() as db:
        assert agent_merge.identity_of(db, ids[1]) == ids[0]           # still merged: nothing moved


def test_split_out_moves_the_grants_made_for_its_project_since(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids)
    _merge(world, owner)
    only, wide = f"dlg_{uuid.uuid4().hex[:10]}", f"dlg_{uuid.uuid4().hex[:10]}"
    with world.engine.begin() as db:        # made after the merge, for the identity
        for gid, scope in ((only, [projects[1]]), (wide, [projects[1], projects[2]])):
            db.execute(text(
                "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
                "VALUES (:g, :o, :u, ARRAY[:a], :p, 'active')"),
                {"g": gid, "o": world.org, "u": owner.id, "a": ids[0], "p": scope})
        out = agent_merge.unmerge(db, world.ctx(owner), ids[1])
        rows = dict(db.execute(text("SELECT id, agent_ids FROM identity_delegation_grants WHERE id = ANY(:g)"),
                               {"g": [only, wide]}).all())
    assert out["grants_moved"] == [only] and out["grants_kept_on_identity"] == [wide]
    assert rows[only] == [ids[1]] and rows[wide] == [ids[0]]


def test_a_project_less_cover_check_without_a_database_refuses(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=1, roles=ROLES[:1], sponsor=owner)
    gid = f"dlg_{uuid.uuid4().hex[:10]}"
    with world.engine.begin() as db:
        db.execute(text(
            "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
            "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p], 'active')"),
            {"g": gid, "o": world.org, "u": owner.id, "a": ids[0], "p": _projects(ids)[0]})
        g = grants.load(gid, db=db)
        args = dict(agent_ids=[ids[0]], permissions=frozenset(), repos=(), run_id=None)
        assert grants.covers(g, project_id=_projects(ids)[0], db=None, **args)
        assert not grants.covers(g, project_id=None, db=None, **args)       # fails closed
        assert grants.covers(g, project_id=None, db=db, **args)             # a one-project identity: as before
