"""The first Start on a SECOND project in an org has its agents' Passports.

THE CASE: since one identity per role per org (BOSSAPP-1538), a new project's default seat has no
Passport of its own: the Passport upgrade JOINS it to its role's identity. consent._agents resolved
the seat before that upgrade and read the Passport under the bare seat id afterwards, so the first
Start on any second project was refused with 409 `agent_without_passport` (a retry, resolving the
now-joined seat, passed). Through the real start door, real Postgres, identity enforced.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity import passports, runs


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("second-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def client(monkeypatch):
    from boss_engine.identity import grants

    monkeypatch.setattr(grants, "repo_guard_active", lambda *a, **k: False)
    return TestClient(main.app, raise_server_exceptions=False)


def _project(world, client, name) -> str:
    slug = f"{name.lower()}-{uuid.uuid4().hex[:8]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": name, "slug": slug})
    assert made.status_code == 201, made.text
    return slug


def _error(r) -> str:
    body = r.json() if r.status_code == 409 else {}
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
    return str(body.get("error") or detail.get("error") or detail.get("code") or "")


def _start(world, client, slug):
    """Start a run the way a person does: grant consent / start anyway when asked. Returns every
    response, first one first."""
    body = {"project_id": slug, "workflow_key": "minor_feature",
            "input": {"directive": "Add a CSV export to the orders list", "title": "CSV export"},
            # What this test world lacks (no model, repository or host): the person starts anyway,
            # so the very first POST reaches the identity check.
            "start_anyway": ["model", "repository", "deployment_target"]}
    seen = []
    with world.acting_as(world.ctx(world.owner)):
        r = client.post("/v1/delivery-workflows/start", json=body)
        seen.append(r)
        for _ in range(4):
            if r.status_code == 200:
                break
            got = r.json() if r.status_code == 409 else {}
            if got.get("error") == "consent_required":
                grant = {"agents": [a["id"] for a in got["agents"]], "permissions": got["permissions"],
                         "projects": got["projects"], "kind": "standing", "days": 30,
                         "purpose": got["task"]}
                if got.get("github"):
                    grant["github"] = {"repos": got["github"]["repos"], **got["github"]["permissions"]}
                assert client.post("/v1/identity/me/delegations", json=grant).status_code in (200, 201)
            else:
                detail = got.get("detail") if isinstance(got.get("detail"), dict) else got
                ready = detail.get("readiness") if isinstance(detail.get("readiness"), dict) else detail
                missing = [m["key"] for m in (ready.get("missing") or [])] if isinstance(ready, dict) else []
                assert missing, r.text
                body = {**body, "start_anyway": missing}
            r = client.post("/v1/delivery-workflows/start", json=body)
            seen.append(r)
    return seen


def test_the_first_start_on_a_second_project_is_not_refused_for_a_passport(world, client, engine):
    first = _project(world, client, "Orders")
    assert _start(world, client, first)[-1].status_code == 200
    second = _project(world, client, "Billing")
    seen = _start(world, client, second)
    assert all(_error(r) != "agent_without_passport" for r in seen), [r.text for r in seen]
    # The first POST is the start itself, or the ordinary consent ask: never a Passport refusal.
    assert seen[0].status_code == 200 or _error(seen[0]) == "consent_required", seen[0].text
    assert seen[-1].status_code == 200, seen[-1].text
    with engine.connect() as db:
        pid1, pid2 = (db.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": s}).scalar()
                      for s in (first, second))
        roles = [r for (r,) in db.execute(text(
            "SELECT role_key FROM roles WHERE project_id = :p AND agent_id IS NOT NULL"), {"p": pid2})]
        assert roles
        for rk in roles:
            aid = runs.agent_for_role(db, pid2, rk)
            assert passports.get(aid, db=db) is not None, f"{rk} acts as {aid} with no Passport"
        # The second project's default seats act as the org's one identity per role.
        shared = [rk for rk in roles if runs.agent_for_role(db, pid1, rk)]
        assert shared and all(runs.agent_for_role(db, pid2, rk) == runs.agent_for_role(db, pid1, rk)
                              for rk in shared)
