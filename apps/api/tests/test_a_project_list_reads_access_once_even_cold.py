"""The projects list asks "may this caller read it?" of every project in one read, even cold.

core-smoke's `api.statements_per_page` (2027-01-02, PR #710 red): GET /v1/projects answered 1 row
in 3 statements and 30 rows in 64 — two per project (the caller's bindings at that project, and
the instance-admin layer). The permission cache is keyed by the identity epoch, so the first list
after ANY identity change (a grant, a cancelled run's revocation, a new agent) misses it for every
project. readable_projects now fills the cache for the whole list in one binding read and one
instance-layer read (authz.prefetch_held), so a cold big list costs what a cold small one does.
"""
from __future__ import annotations

from collections import Counter
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from apps.api.tests.identity_s1_world import (  # noqa: F401  (world is a fixture)
    HEADERS,
    fresh_client,
    make_user,
    org_id,
    promote_fresh_mfa,
    sign_in,
    world,
)
from boss_engine.config import get_settings
from boss_engine.identity import authn, authz, policy

REAL = {
    (authz, "check"): authz.check,
    (authz, "effective_permissions"): authz.effective_permissions,
    (authz, "bump_epoch"): authz.bump_epoch,
    # the real, epoch-cached policy read (the test world's stand-in reads the row every call)
    (policy, "get_policy"): policy.get_policy,
}
#: core-smoke's slack (tests/e2e/core/smoke.py STATEMENT_SLACK). One per row is the bug.
SLACK = 3
MORE = 25


@pytest.fixture
def enforced(world, engine, monkeypatch):
    for (module, name), fn in REAL.items():
        monkeypatch.setattr(module, name, fn)
    monkeypatch.setattr(get_settings(), "authz_mode", "enforce")
    monkeypatch.setattr(get_settings(), "authz_router_modes", "")
    authz.HELD_CACHE.clear()
    yield
    authz.HELD_CACHE.clear()


def _signed_in(engine, email: str, **kw):
    make_user(engine, email, **kw)
    client = fresh_client()
    assert sign_in(client, email).status_code == 200
    promote_fresh_mfa(engine, client.cookies.get(authn.SESSION_COOKIE))
    return client


def _add_projects(engine, n: int) -> list[str]:
    tag = uuid4().hex[:6]
    with engine.begin() as db:
        ws = db.execute(text("SELECT id FROM workspaces WHERE org_id = :o ORDER BY id LIMIT 1"),
                        {"o": org_id(db)}).scalar()
        ids = [f"prj_cold_{tag}_{i}" for i in range(n)]
        for pid in ids:
            db.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                            "VALUES (:id, :w, :id, :id)"), {"id": pid, "w": ws})
    return ids


def _cold_list(client) -> tuple[list[str], list[str]]:
    """GET /v1/projects right after the cache is emptied (what an epoch bump does to it)."""
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    authz.HELD_CACHE.clear()
    event.listen(Engine, "before_cursor_execute", before)
    try:
        got = client.get("/v1/projects", headers=HEADERS)
    finally:
        event.remove(Engine, "before_cursor_execute", before)
    assert got.status_code == 200, got.text
    return seen, [str(p["id"]) for p in got.json()["items"]]


def test_a_cold_projects_list_costs_the_same_whatever_it_holds(enforced, engine):
    client = _signed_in(engine, f"cold-owner-{uuid4().hex[:6]}@example.test", role="owner")
    small, before = _cold_list(client)
    added = _add_projects(engine, MORE)
    big, after = _cold_list(client)
    assert set(added) <= set(after), "the Owner must see every project in the org"
    assert len(after) >= len(before) + MORE
    grew = Counter(big) - Counter(small)
    assert len(big) - len(small) <= SLACK, (
        f"GET /v1/projects: {len(small)} statements cold for {len(before)} projects, {len(big)} "
        f"for {len(after)} — a statement per project; grew: "
        + " | ".join(f"+{n}x {' '.join(q.split())[:160]}" for q, n in grew.most_common(3)))


def test_the_list_read_answers_what_one_project_check_answers(enforced, engine):
    """The batched fill is the same decision as the one-project read: a person bound in ONE
    project sees that project and none of the others, cold or warm."""
    mine, *others = _add_projects(engine, 3)
    client = _signed_in(engine, f"cold-guest-{uuid4().hex[:6]}@example.test",
                        role="operator", project=mine)
    _, cold = _cold_list(client)
    warm = [str(p["id"]) for p in client.get("/v1/projects", headers=HEADERS).json()["items"]]
    assert mine in cold and not set(others) & set(cold), cold
    assert sorted(cold) == sorted(warm)
