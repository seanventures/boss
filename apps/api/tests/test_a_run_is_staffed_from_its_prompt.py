"""A run started from a prompt carries who BOSS proposes for each step (BOSSAPP-1567).

Through the real doors — the start door the Add project flow and every start use
(POST /v1/delivery-workflows/start) and new work on the project page (POST /v1/projects/{id}/work)
— a UI prompt on a project with a Frontend Engineer is judged ONCE, before the start's
transaction, and the judged engineer is recorded on the run with its reason; a caller's own
`step_staffing` is never taken. Real Postgres; the model is reported connected and the judgment
is scripted (it picks the Frontend Engineer for the build).
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import shipped_cast, step_staffing

UI = ("Sales dashboard: a React screen with responsive charts, accessible forms and a dark mode "
      "for phones")


@pytest.fixture
def world(engine) -> IdentityWorld:
    """One world per door: a second project in the same world trips an unrelated Passport
    upgrade (agent_without_passport for its pm), with staffing on or off."""
    w = IdentityWorld.create(engine)
    w.owner = w.person("staff-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def project(world, client, engine, monkeypatch) -> str:
    from boss_engine.identity import grants

    monkeypatch.setattr(grants, "repo_guard_active", lambda *a, **k: False)
    monkeypatch.setattr(step_staffing, "_model_ready", lambda *a, **k: True)
    judged = []

    def judge(connection, settings, project_id, brief, close, **_):
        judged.append([c["step_id"] for c in close])
        build = next((c for c in close if c["step_id"] == "build"), None)
        assert build and "frontend_engineer" in {x["role_key"] for x in build["candidates"]}
        return {"status": "decided", "assignments": {"build": "frontend_engineer"},
                "reasons": {"build": "the screen is UI work"}}

    judge.calls = judged
    monkeypatch.setattr(step_staffing, "ask_model", judge)
    slug = f"staff-{uuid.uuid4().hex[:8]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": "Sales", "slug": slug})
    assert made.status_code == 201, made.text
    with engine.begin() as db:
        # The specialists, installed the way the cast installs them (an identity for each).
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": slug}).scalar()
        shipped_cast.install_roles(db, pid, ["engineering_captain", "frontend_engineer",
                                             "backend_engineer"])
    return slug


def _consent(client, refused) -> bool:
    body = refused.json() if refused.status_code == 409 else {}
    if body.get("error") != "consent_required":
        return False
    grant = {"agents": [a["id"] for a in body["agents"]], "permissions": body["permissions"],
             "projects": body["projects"], "kind": "standing", "days": 30, "purpose": body["task"]}
    if body.get("github"):
        grant["github"] = {"repos": body["github"]["repos"], **body["github"]["permissions"]}
    assert client.post("/v1/identity/me/delegations", json=grant).status_code in (200, 201)
    return True


def _missing(refused) -> list:
    body = refused.json() if refused.status_code == 409 else {}
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
    ready = detail.get("readiness") if isinstance(detail.get("readiness"), dict) else detail
    return [m["key"] for m in (ready.get("missing") or [])] if isinstance(ready, dict) else []


def _post(client, path, body):
    r = client.post(path, json=body)
    for _ in range(4):
        if r.status_code == 200:
            return r
        if _consent(client, r):
            r = client.post(path, json=body)
            continue
        missing = _missing(r)
        assert missing, r.text
        body = {**body, "start_anyway": missing}
        r = client.post(path, json=body)
    return r


@pytest.mark.parametrize("door", ["start", "new_work"])
def test_a_ui_prompt_puts_the_build_on_the_frontend_engineer(world, client, engine, project,
                                                             door):
    with world.acting_as(world.ctx(world.owner)):
        if door == "start":
            r = _post(client, "/v1/delivery-workflows/start", {
                "project_id": project, "workflow_key": "minor_feature",
                "input": {"directive": UI, "title": "Sales dashboard",
                          "step_staffing": {"steps": {"build": {"agent": "backend_engineer"}}}}})
        else:
            r = _post(client, f"/v1/projects/{project}/work", {"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    out = r.json()
    run_id = out.get("run_id") or (out.get("run") or {}).get("id")
    with engine.connect() as db:
        stored = db.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                            {"r": run_id}).scalar()
    staffing = stored[step_staffing.RUN_STAFFING]
    build = staffing["steps"]["build"]
    assert (build["agent"], build["how"]) == ("frontend_engineer", "model"), staffing
    assert build["why"] == "the screen is UI work" and build["default"] == "engineering_captain"
    assert staffing["steps"]["preview"]["agent"] == "frontend_engineer"
    assert staffing["model"]["asked"] is True and staffing["model"]["status"] == "decided"
    # Judged before the start's transaction; a consent 409 pressed again reuses the kept one.
    assert staffing["settled"] in ("start_door", "stored"), "settled before the start's transaction"
    assert len(step_staffing.ask_model.calls) == 1, "one judgment, even across the consent retry"
