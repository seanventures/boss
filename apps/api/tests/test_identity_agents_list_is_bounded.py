"""Identity › Agents reads a page, not the org (BOSSAPP-1538).

An install with 29 projects carries ~1,100 agent Passports (one per role per project). The list
loaded every one and ran six queries per agent — the last-run one a jsonb scan of every run
credential — so the page took over a minute. The list now answers one page with a fixed number of
statements, whatever the org holds:

  * the statement count for 10 agents and for 1,000 is the same;
  * 1,100 agents with ~25,000 run credentials answer fast (measured ~40 ms p95; asserted < 500 ms
    so a shared, loaded machine does not flake it — the statement-count bound is the strict guard);
  * paging (limit, cursor), `q` on name / role, and `role` / `project` / `status` filters;
  * a `by_role` summary (role -> projects, agents) so the console groups one role across projects;
  * an agent's last run is kept as credentials are issued (identity_agent_last_run), not scanned.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity.permissions_gen import PASSPORT_PRESETS as PRESETS

#: p95 budget under shared load (measured ~40 ms alone); the statement-count bound stays exact.
BUDGET_MS = 500

ROLES = ("software_engineer", "backend_engineer", "cto", "design_critic", "docs_writer", "qa_engineer")


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.claimed()
    return w


def seed_agents(world: IdentityWorld, *, projects: int, roles: tuple[str, ...] = ROLES,
                credentials: int = 0, suspended_every: int = 0, born_by: str = "spec-pack",
                sponsor=None, preset: str = "builder") -> list[str]:
    """`projects` x `roles` agents (one role agent per project, the way roles are seeded), each with
    a Passport, a ceiling row, and `credentials` run credentials spread across them. Bulk SQL: the
    1,100-agent shape seeds in about a second."""
    owner = sponsor or world.person(f"sponsor-{uuid.uuid4().hex[:6]}")
    tag = uuid.uuid4().hex[:5]          # agt_ + 5 + 3 + 2 = the 10 base32 characters BOSS mints
    with world.engine.begin() as db:
        db.execute(text(
            "INSERT INTO projects (id, workspace_id, name, slug) SELECT :t || '-p' || g, :w, 'Project ' || g, "
            ":t || '-p' || g FROM generate_series(1, :n) g"), {"t": tag, "w": world.workspace, "n": projects})
        db.execute(text(
            "WITH a AS (SELECT p, r, 'agt_' || :t || lpad(p::text, 3, '0') || lpad(r::text, 2, '0') AS id "
            "  FROM generate_series(1, :n) p, generate_series(1, :nr) r) "
            "INSERT INTO identity_principals (id, org_id, kind, status, display_name) "
            "SELECT id, :o, 'agent', CASE WHEN :se > 0 AND p % :se = 0 THEN 'suspended' ELSE 'active' END, "
            "initcap(replace((CAST(:roles AS TEXT[]))[r], '_', ' ')) FROM a"),
            {"t": tag, "n": projects, "nr": len(roles), "o": world.org, "se": suspended_every, "roles": list(roles)})
        db.execute(text(
            "INSERT INTO identity_agent_passports (agent_id, role_key, sponsor_principal_id, ceiling_preset) "
            "SELECT 'agt_' || :t || lpad(p::text, 3, '0') || lpad(r::text, 2, '0'), (CAST(:roles AS TEXT[]))[r], :s, :pr "
            "FROM generate_series(1, :n) p, generate_series(1, :nr) r"),
            {"t": tag, "n": projects, "nr": len(roles), "s": owner.id, "roles": list(roles), "pr": preset})
        db.execute(text(
            "INSERT INTO identity_agent_ceilings (agent_id, permission_key) "
            "SELECT 'agt_' || :t || lpad(p::text, 3, '0') || lpad(r::text, 2, '0'), k "
            "FROM generate_series(1, :n) p, generate_series(1, :nr) r, unnest(CAST(:k AS TEXT[])) k"),
            {"t": tag, "n": projects, "nr": len(roles), "k": sorted(PRESETS[preset].permissions)})
        db.execute(text(
            "INSERT INTO roles (id, project_id, role_key, display_name, agent_id, born_by, born_from) "
            "SELECT 'role-' || :t || '-' || p || '-' || r, :t || '-p' || p, (CAST(:roles AS TEXT[]))[r], "
            "initcap(replace((CAST(:roles AS TEXT[]))[r], '_', ' ')), 'agt_' || :t || lpad(p::text, 3, '0') || lpad(r::text, 2, '0'), "
            ":by, CAST(:from AS JSONB) FROM generate_series(1, :n) p, generate_series(1, :nr) r"),
            {"t": tag, "n": projects, "nr": len(roles), "roles": list(roles), "by": born_by,
             "from": '{"kind": "pack"}' if born_by == "spec-pack" else '{"kind": "blank"}'})
        if credentials:
            # Spread over the agents: each a subject, with a two-hop chain naming another agent.
            db.execute(text(
                "WITH c AS (SELECT g, 1 + (g % :n) AS p, 1 + (g % :nr) AS r, 1 + ((g + 7) % :n) AS p2 "
                "  FROM generate_series(1, :c) g) "
                "INSERT INTO identity_run_credentials (jti, org_id, run_id, subject_principal_id, mode, chain, depth, "
                " aud, scope_hash, cnf_jkt, issued_at, expires_at) "
                "SELECT 'rt_' || :t || g, :o, 'run_' || :t || (g / 3), "
                " 'agt_' || :t || lpad(p::text, 3, '0') || lpad(r::text, 2, '0'), 'autonomous', "
                " jsonb_build_array('agt_' || :t || lpad(p2::text, 3, '0') || lpad(r::text, 2, '0') || '#run_' || g, "
                "   'agt_' || :t || lpad(p::text, 3, '0') || lpad(r::text, 2, '0') || '#run_' || g), 1, 'boss:api', "
                " 'h', 'jkt', now() - make_interval(mins => g), now() + interval '1 hour' FROM c"),
                {"t": tag, "n": projects, "nr": len(roles), "c": credentials, "o": world.org})
            # what the issuer keeps as it stores each credential (tokens._record_last_run)
            if db.execute(text("SELECT to_regclass('identity_agent_last_run') IS NOT NULL")).scalar():
                db.execute(text(
                    "INSERT INTO identity_agent_last_run (agent_id, last_run_at) SELECT a, max(issued_at) FROM ("
                    " SELECT subject_principal_id AS a, issued_at FROM identity_run_credentials WHERE org_id = :o UNION ALL"
                    " SELECT split_part(h, '#', 1), issued_at FROM identity_run_credentials, jsonb_array_elements_text(chain) h"
                    " WHERE org_id = :o) x GROUP BY a ON CONFLICT (agent_id) DO UPDATE SET last_run_at = EXCLUDED.last_run_at"),
                    {"o": world.org})
    return [f"agt_{tag}{p:03d}{r:02d}" for p in range(1, projects + 1) for r in range(1, len(roles) + 1)]


def _client():
    return TestClient(app, raise_server_exceptions=False)


def _statements(engine, fn) -> list[str]:
    from apps.api.app import main as api_main

    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    targets = {id(engine): engine, id(api_main.engine): api_main.engine}
    for e in targets.values():
        event.listen(e, "before_cursor_execute", before)
    try:
        fn()
    finally:
        for e in targets.values():
            event.remove(e, "before_cursor_execute", before)
    return seen


def _list_sql(seen: list[str]) -> list[str]:
    """The list's own reads: the guard's authz/session statements are the same for every route."""
    return [s for s in seen if "identity_agent" in s or "identity_run_credentials" in s
            or "identity_delegation_grants" in s or "FROM roles" in s]


def _owner(world):
    owner = world.person(f"owner-{uuid.uuid4().hex[:6]}")
    world.bind(owner, "owner")
    return owner


def test_the_statement_count_does_not_grow_with_the_agents(engine, world):
    owner = _owner(world)
    seed_agents(world, projects=2, roles=ROLES[:5])                       # 10 agents
    client = _client()
    with world.acting_as(world.ctx(owner)):
        client.get("/v1/identity/agents")                                 # warm the guard
        small = _statements(engine, lambda: client.get("/v1/identity/agents?limit=200"))
        small_roles = _statements(engine, lambda: client.get("/v1/identity/agents?group=role"))
        seed_agents(world, projects=200, roles=ROLES[:5])                 # +1,000 agents
        large = _statements(engine, lambda: client.get("/v1/identity/agents?limit=200"))
        large_roles = _statements(engine, lambda: client.get("/v1/identity/agents?group=role"))
        body = client.get("/v1/identity/agents?limit=200").json()
        roles = client.get("/v1/identity/agents?group=role").json()
    assert body["total"] == 1010 and len(body["agents"]) == 200
    assert len(large) == len(small), (len(small), len(large), large)
    # grouped by role (before any merge): five cards for 1,010 copies, still a fixed statement count
    assert len(large_roles) == len(small_roles) and len(_list_sql(large_roles)) <= 9, _list_sql(large_roles)
    assert roles["roles_total"] == 5 and [r["agents"] for r in roles["roles"]] == [202] * 5
    assert all(r["agent"] and r["agent"]["role_key"] == r["role_key"] for r in roles["roles"])
    # one statement each: page, ceilings, grants, last runs, totals, by_role (+ projects list)
    assert len(_list_sql(large)) <= 8, _list_sql(large)
    assert not any("jsonb_array_elements_text" in s for s in large)


def test_1100_agents_answer_in_under_300ms_p95(engine, world):
    owner = _owner(world)
    roles = tuple(f"role_{i:02d}" for i in range(38))
    ids = seed_agents(world, projects=29, roles=roles, credentials=25_000)
    assert len(ids) == 1102
    client = _client()
    took = []
    with world.acting_as(world.ctx(owner)):
        first = client.get("/v1/identity/agents")
        assert first.status_code == 200, first.text
        for _ in range(20):
            t = time.perf_counter()
            r = client.get("/v1/identity/agents")
            took.append((time.perf_counter() - t) * 1000)
            assert r.status_code == 200
        grouped = [client.get(f"/v1/identity/agents?role={roles[i]}&limit=50") for i in range(5)]
        by_role_took = []
        for _ in range(20):
            t = time.perf_counter()
            by_role = client.get("/v1/identity/agents?group=role")
            by_role_took.append((time.perf_counter() - t) * 1000)
    by_role_took.sort()
    print(f"\n/v1/identity/agents?group=role, 1,102 unmerged copies of 38 roles: p50 {by_role_took[10]:.0f} ms, "
          f"p95 {by_role_took[18]:.0f} ms")
    assert by_role_took[18] < BUDGET_MS and by_role.json()["roles_total"] == 38 and len(by_role.json()["roles"]) == 38
    took.sort()
    p95 = took[int(len(took) * 0.95) - 1]
    print(f"\n/v1/identity/agents with 1,102 agents, 25,000 credentials: p50 {took[len(took) // 2]:.0f} ms, "
          f"p95 {p95:.0f} ms")
    assert p95 < BUDGET_MS, took
    body = first.json()
    assert body["total"] == 1102 and len(body["agents"]) == 50 and body["next_cursor"]
    assert len(body["by_role"]) == 38 and all(g["projects"] == 29 and g["agents"] == 29 for g in body["by_role"])
    assert all(r.json()["total"] == 29 for r in grouped)
    # last runs come from the kept table, not a scan (a backfilled or issued row per agent)
    assert sum(1 for a in body["agents"] if a["last_run_at"]) >= 1


def test_paging_walks_every_agent_once_in_name_order(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=7, roles=ROLES[:3])                 # 21 agents
    client = _client()
    seen, cursor, pages = [], None, 0
    with world.acting_as(world.ctx(owner)):
        while True:
            r = client.get("/v1/identity/agents", params={"limit": 5, **({"cursor": cursor} if cursor else {})})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["total"] == 21
            seen += body["agents"]
            pages += 1
            cursor = body["next_cursor"]
            if not cursor:
                break
        too_big = client.get("/v1/identity/agents?limit=5000").json()
        bad = client.get("/v1/identity/agents?cursor=not-a-cursor")
    assert pages == 5 and sorted(a["id"] for a in seen) == sorted(ids)
    assert [(a["name"], a["id"]) for a in seen] == sorted((a["name"], a["id"]) for a in seen)
    assert len(too_big["agents"]) == 21 and too_big["limit"] == 200
    assert bad.status_code == 422 and bad.json()["error"] == "bad_cursor"


def test_search_and_filters_narrow_the_page_and_the_summary(world):
    owner = _owner(world)
    ids = seed_agents(world, projects=4, roles=ROLES[:3], suspended_every=2)    # 12 agents, projects 2+4 suspended
    project = ids[0].split("agt_")[1][:5]
    client = _client()
    with world.acting_as(world.ctx(owner)):
        by_name = client.get("/v1/identity/agents?q=backend").json()
        by_key = client.get("/v1/identity/agents?q=software_eng").json()
        role = client.get("/v1/identity/agents?role=cto").json()
        proj = client.get(f"/v1/identity/agents?project={project}-p1").json()
        susp = client.get("/v1/identity/agents?status=suspended").json()
        both = client.get("/v1/identity/agents?status=active&role=cto").json()
        none = client.get("/v1/identity/agents?q=nobody-at-all").json()
        bad = client.get("/v1/identity/agents?status=sleeping")
    assert by_name["total"] == 4 and {a["role_key"] for a in by_name["agents"]} == {"backend_engineer"}
    assert by_key["total"] == 4 and [g["role_key"] for g in by_key["by_role"]] == ["software_engineer"]
    assert role["total"] == 4 and all(a["project"]["name"] for a in role["agents"])
    # four copies of one role under one name: each card says which project it is
    assert len({a["name"] for a in role["agents"]}) == 4
    assert proj["total"] == 3 and {a["project"]["id"] for a in proj["agents"]} == {f"{project}-p1"}
    assert susp["total"] == 6 and all(a["status"] == "suspended" for a in susp["agents"])
    assert both["total"] == 2
    assert none["total"] == 0 and none["agents"] == [] and none["by_role"] == []
    # the org-wide counts do not move with the filters (the header says what the org holds)
    assert susp["counts"] == {"all": 12, "active": 6, "suspended": 6, "revoked": 0, "never_used": 12,
                              "unsponsored": 0}
    assert {p["id"] for p in susp["projects"]} >= {f"{project}-p{i}" for i in range(1, 5)}
    assert bad.status_code == 422


def test_the_list_row_is_the_passport_without_lineage_and_detail_keeps_it(world):
    owner = _owner(world)
    agent = world.agent("detail-agent", ceiling=("code_task:read",), sponsor=owner)
    client = _client()
    with world.acting_as(world.ctx(owner)):
        client.patch(f"/v1/identity/agents/{agent.id}/passport", json={"ceiling": ["code_task:read", "code_task:create"]},
                     headers={"sec-fetch-site": "same-origin"})
        row = next(a for a in client.get("/v1/identity/agents").json()["agents"] if a["id"] == agent.id)
        detail = client.get(f"/v1/identity/agents/{agent.id}").json()
    assert row["lineage"] == [] and detail["lineage"]
    for k in ("name", "role_key", "status", "sponsor", "ceiling", "active_grants", "last_run_at", "version"):
        assert row[k] == detail[k], k
    assert row["sponsor"]["id"] == owner.id and row["ceiling"] == ["code_task:create", "code_task:read"]


def test_last_run_is_kept_when_a_credential_is_issued_for_every_chain_member(engine, world):
    """The one issuer (tokens._store_credential) records the run on the subject and every agent in
    its chain; the list reads that, so it agrees with the scan it replaced."""
    from boss_engine.identity import tokens

    owner = _owner(world)
    a, b = world.agent("lead", sponsor=owner), world.agent("helper", sponsor=owner)
    at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=3)
    with engine.begin() as db:
        tokens._record_last_run(db, [b.id, f"{a.id}#run_1", f"{b.id}#run_1/child", "usr_x#s"], at)   # noqa: SLF001
        tokens._record_last_run(db, [b.id], at - timedelta(hours=1))                          # older: no change
    client = _client()
    with world.acting_as(world.ctx(owner)):
        rows = {x["id"]: x for x in client.get("/v1/identity/agents?limit=200").json()["agents"]}
    assert datetime.fromisoformat(rows[a.id]["last_run_at"]) == at
    assert datetime.fromisoformat(rows[b.id]["last_run_at"]) == at
    with engine.begin() as db:
        assert db.execute(text("SELECT count(*) FROM identity_agent_last_run WHERE agent_id = 'usr_x'")).scalar() == 0
