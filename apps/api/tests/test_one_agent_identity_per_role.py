"""One agent identity per role per org (BOSSAPP-1538, docs/design/AGENT_IDENTITY_PER_ROLE.md).

Every project copied ~36 role agents and each copy became its own principal and Passport: 29
projects made 1,100 "agents" for 54 roles, all alike. The copies now merge into one identity per
role, safely:

  * every project's seat resolves to the role's identity (runs.agent_for_role), so tokens, grants
    and chains name it; the list shows one card per role, each "works in N projects";
  * the merge never widens: the canonical Passport is the narrowest of the copies, and the
    difference is recorded; copies holding authority of their own are left alone;
  * merged principals are revoked ('merged into …') with a lineage event, never deleted;
  * a copy a live run stands on is deferred, and a token still naming a merged copy is refused;
  * it is idempotent, and a new project's default seat joins the identity (no new principal).
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.test_identity_agents_list_is_bounded import seed_agents

from boss_engine.identity import agent_merge, passports, runs, tokens

ROLES = ("software_engineer", "qa_engineer", "docs_writer")


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.claimed()
    return w


def _owner(world):
    owner = world.person(f"owner-{uuid.uuid4().hex[:6]}")
    world.bind(owner, "owner")
    return owner


def _projects(ids: list[str], roles: int) -> list[str]:
    """The project of each seat seed_agents made, in seat order."""
    return [f"{i[4:9]}-p{int(i[9:12])}" for i in ids]


def _reconcile(world):
    with world.engine.begin() as db:
        return agent_merge.reconcile(db, world.org)


def _list(world, owner, **params):
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(world.ctx(owner)):
        r = client.get("/v1/identity/agents", params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_copies_merge_into_one_identity_per_role_and_every_project_resolves_to_it(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=5, roles=ROLES, sponsor=owner)          # 15 copies
    before = _list(world, owner)
    assert before["total"] == 15
    report = _reconcile(world)
    assert sum(len(v) for v in report["merged"].values()) == 12 and len(report["merged"]) == 3
    body = _list(world, owner)
    assert body["total"] == 3 and body["counts"]["all"] == 3
    cards = {(a["role_key"], a["name"]) for a in body["agents"]}
    assert len(cards) == len(body["agents"]) == 3                             # no two cards alike
    assert all(a["projects"]["count"] == 5 for a in body["agents"])
    assert all(g["agents"] == 1 and g["projects"] == 5 for g in body["by_role"])
    canonical = {a["role_key"]: a["id"] for a in body["agents"]}
    projects = _projects(ids, len(ROLES))
    with world.engine.begin() as db:
        for seat, project in zip(ids, projects):
            role = ROLES[int(seat[12:14]) - 1]
            assert runs.agent_for_role(db, project, role) == canonical[role]
            assert agent_merge.identity_of(db, seat) == canonical[role]
        merged = db.execute(text(
            "SELECT p.status, p.status_reason, x.canonical_agent_id FROM identity_agent_aliases x "
            "JOIN identity_principals p ON p.id = x.agent_id WHERE x.org_id = :o"), {"o": world.org}).all()
        events = db.execute(text(
            "SELECT event_type, count(*) FROM identity_security_events WHERE org_id = :o AND event_type LIKE "
            "'agent.passport.merged%' GROUP BY 1"), {"o": world.org}).all()
    assert len(merged) == 12 and all(s == "revoked" and r == f"merged into {c}" for s, r, c in merged)
    assert dict(events) == {"agent.passport.merged_into": 12, "agent.passport.merged": 3}


def test_the_merge_is_idempotent(world):
    owner = _owner(world)
    seed_agents(world, projects=3, roles=ROLES, sponsor=owner)
    first = _reconcile(world)
    again = _reconcile(world)
    assert first["merged"] and not again["merged"] and not again["deferred"]


def test_the_canonical_passport_is_the_narrowest_and_says_what_narrowed(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=3, roles=ROLES[:1], sponsor=owner)
    with world.engine.begin() as db:
        for i in ids:
            db.execute(text("INSERT INTO identity_agent_ceilings (agent_id, permission_key) VALUES (:a, 'code_task:create')"),
                       {"a": i})
        # the third copy never had code_task:create, and may not spawn deeper than 1
        db.execute(text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a AND permission_key = 'code_task:create'"),
                   {"a": ids[2]})
        db.execute(text("UPDATE identity_agent_passports SET max_depth = 1 WHERE agent_id = :a"), {"a": ids[2]})
    report = _reconcile(world)
    (canon, merged), = report["merged"].items()
    with world.engine.begin() as db:
        p = passports.get(canon, db=db)
        diff = db.execute(text("SELECT differences FROM identity_agent_aliases WHERE agent_id = :a"),
                          {"a": ids[0] if canon != ids[0] else ids[1]}).scalar()
    assert p.ceiling == frozenset({"code_task:read"}) and p.max_depth == 1     # never wider than any copy
    assert report["narrowed"][canon]["ceiling_removed"] == ["code_task:create"]
    assert diff["ceiling_dropped"] == ["code_task:create"]
    assert p.version >= 2


def test_copies_with_authority_of_their_own_are_left_alone(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=6, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids, 1)
    bound, suspended, custom, wide, live = ids[1], ids[2], ids[3], ids[4], ids[5]
    world.bind(bound, "viewer")                                                   # a role binding
    with world.engine.begin() as db:
        db.execute(text("UPDATE identity_principals SET status = 'suspended' WHERE id = :a"), {"a": suspended})
        db.execute(text("UPDATE identity_agent_passports SET ceiling_preset = 'custom' WHERE agent_id = :a"),
                   {"a": custom})
        # a grant naming this copy for two projects: moving it into one identity would widen it
        db.execute(text(
            "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
            "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p1, :p2], 'active')"),
            {"g": f"dlg_{uuid.uuid4().hex[:10]}", "o": world.org, "u": owner.id, "a": wide,
             "p1": projects[4], "p2": projects[0]})
        db.execute(text(
            "INSERT INTO identity_run_credentials (jti, org_id, run_id, subject_principal_id, mode, chain, depth, aud, "
            "scope_hash, cnf_jkt, issued_at, expires_at) VALUES (:j, :o, 'run_live', :u, 'obo', "
            "jsonb_build_array(CAST(:a AS TEXT) || '#run_live'), 1, 'boss:api', 'h', 'k', now(), now() + interval '1 hour')"),
            {"j": f"rt_{uuid.uuid4().hex}", "o": world.org, "u": owner.id, "a": live})
    report = _reconcile(world)
    assert report["merged"] == {}                               # nothing safe to merge yet
    assert set(report["kept"]) == {bound, suspended, custom, wide}
    assert report["deferred"] == [live]                         # a run stands on it: later
    with world.engine.begin() as db:                            # the run ends: its credential is revoked
        db.execute(text("UPDATE identity_run_credentials SET revoked_at = now() WHERE run_id = 'run_live'"))
    later = _reconcile(world)
    assert later["merged"] == {ids[0]: [live]}
    body = _list(world, owner)
    names = [a["name"] for a in body["agents"]]
    assert len(names) == len(set(names)) == 5                   # canonical + four kept, each named apart


def test_a_customised_seat_is_its_own_identity_and_says_so(world):
    owner = _owner(world)
    seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    mine = seed_agents(world, projects=1, roles=ROLES[:1], sponsor=owner, born_by=owner.id)
    _reconcile(world)
    body = _list(world, owner)
    assert body["total"] == 2
    custom = next(a for a in body["agents"] if a["id"] == mine[0])
    assert "(" in custom["name"] and custom["projects"]["count"] == 1


def test_active_grants_follow_the_identity_and_inactive_ones_stay_history(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    projects = _projects(ids, 1)
    active, expired = f"dlg_{uuid.uuid4().hex[:10]}", f"dlg_{uuid.uuid4().hex[:10]}"
    with world.engine.begin() as db:
        for gid, status in ((active, "active"), (expired, "expired")):
            db.execute(text(
                "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, status) "
                "VALUES (:g, :o, :u, ARRAY[:a], ARRAY[:p], :s)"),
                {"g": gid, "o": world.org, "u": owner.id, "a": ids[0], "p": projects[0], "s": status})
        # the copy that has run is the one that stays
        db.execute(text("INSERT INTO identity_agent_last_run (agent_id, last_run_at) VALUES (:a, now())"),
                   {"a": ids[1]})
    report = _reconcile(world)
    assert report["merged"] == {ids[1]: [ids[0]]}
    with world.engine.begin() as db:
        rows = dict(db.execute(text("SELECT id, agent_ids FROM identity_delegation_grants WHERE id = ANY(:g)"),
                               {"g": [active, expired]}).all())
    assert rows[active] == [ids[1]] and rows[expired] == [ids[0]]


def test_a_token_still_naming_a_merged_copy_is_refused(world):
    from boss_engine.identity.principal import ActorChain, RunMode, TaskBinding

    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    _reconcile(world)
    with world.engine.begin() as db:
        merged = db.execute(text("SELECT agent_id FROM identity_agent_aliases WHERE org_id = :o"),
                            {"o": world.org}).scalar()
        with pytest.raises(tokens.TokenError) as refused:
            tokens.live_state(db, org_id=world.org, mode=RunMode.AUTONOMOUS, sub=merged, chain=ActorChain(()),
                              grant_id=None, task=TaskBinding(run_id="run_x", project_id=None))
    assert refused.value.reason == "chain_inactive" and refused.value.status == 401


def test_a_new_projects_default_seat_joins_the_identity(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=2, roles=ROLES[:1], sponsor=owner)
    _reconcile(world)
    tag = uuid.uuid4().hex[:5]
    seat = f"agt_{tag}00101"
    with world.engine.begin() as db:
        db.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, :w, 'Brand new', :p)"),
                   {"p": f"{tag}-new", "w": world.workspace})
        db.execute(text(
            "INSERT INTO roles (id, project_id, role_key, display_name, agent_id, born_by, born_from) VALUES "
            "(:id, :p, :r, 'Software Engineer', :a, 'spec-pack', '{\"kind\": \"pack\"}')"),
            {"id": f"role-{tag}", "p": f"{tag}-new", "r": ROLES[0], "a": seat})
        out = passports.upgrade_from_roles(org_id=world.org, db=db, default_sponsor=owner.id)
        made = db.execute(text("SELECT count(*) FROM identity_principals WHERE id = :a"), {"a": seat}).scalar()
        resolved = runs.agent_for_role(db, f"{tag}-new", ROLES[0])
    assert out[seat] == f"acts as {ids[0]}" and made == 0 and resolved == ids[0]


def test_the_merged_list_of_a_29_project_org_answers_fast(world):
    owner = _owner(world)
    roles = tuple(f"role_{i:02d}" for i in range(38))
    seed_agents(world, projects=29, roles=roles, sponsor=owner, credentials=25_000)
    with world.engine.begin() as db:      # the history of finished runs: no credential is live now
        db.execute(text("UPDATE identity_run_credentials SET expires_at = now() - interval '1 second' "
                        "WHERE org_id = :o"), {"o": world.org})
    t = time.perf_counter()
    report = _reconcile(world)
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
    print(f"\nmerge of 1,102 copies into 38 identities: {merge_ms:.0f} ms; list after: "
          f"p50 {took[10]:.0f} ms, p95 {took[18]:.0f} ms")
    assert body["total"] == 38 and all(a["projects"]["count"] == 29 for a in body["agents"])
    assert len(detail["works_in"]) == 29 and len(detail["merged"]) == 28
    assert took[18] < 300
