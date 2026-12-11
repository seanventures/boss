"""Who may open Operation Vigil's run content, and what a project delete does to its runs
(BOSSAPP-1675, #540 review), through the REAL enforcement point with real bindings.

* vigil:read covers the catalogue, settings and the run INDEX; a run's manifest and files need
  run_content:read (owner, admin, operator; never viewer or auditor).
* A run whose scope includes a restricted region group also needs vigil:restricted_read.
* Legal hold needs a fresh second factor (step-up).
* A file that no longer matches its manifest is refused, never streamed.
* Deleting a project with a held run is refused, naming the runs, and the files stay; once the
  hold is released the delete removes the folders and audits each in the org's security log.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.services import projects_delete as pd
from boss_engine.vigil import runs
from boss_engine.vigil.store import LocalStore

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    for role in ("owner", "operator", "viewer", "auditor"):
        person = w.person(f"vigil-{role}")
        w.bind(person, role)
        setattr(w, role, person)
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    from apps.api.app import main as api_main

    # The API's routers read get_settings(); the project delete route passes main.settings.
    for settings in {id(get_settings()): get_settings(), id(api_main.settings): api_main.settings
                     }.values():
        monkeypatch.setattr(settings, "vigil_store", "local")
        monkeypatch.setattr(settings, "vigil_root", str(tmp_path / "vigil"))
    return LocalStore(get_settings().vigil_root_path)


def _run(engine, store, world, project, *, restricted=False):
    with engine.begin() as c:
        folder = runs.open_run(c, store, org_id=world.org, project_id=project,
                               task_id=f"vt_{uuid.uuid4().hex[:8]}",
                               period_start=NOW - timedelta(days=7), period_end=NOW,
                               restricted=restricted)
        folder.put("report/v1.html", b"<h1>Weekly</h1>")
        runs.complete(c, folder, counts={"findings": 1})
    return folder


def _get(world, who, client, url, *, mfa=True):
    with world.acting_as(world.ctx(who, mfa=mfa)):
        return client.get(url)


def test_the_index_is_vigil_read_and_content_is_run_content_read(engine, world, client, store):
    run = _run(engine, store, world, world.project_a)
    rid = run.manifest.run_id
    for who in (world.owner, world.operator, world.viewer, world.auditor):
        listed = _get(world, who, client, "/v1/vigil/runs")
        assert listed.status_code == 200, (who.id, listed.text)
        assert [r["run_id"] for r in listed.json()["runs"]] == [rid]
        assert _get(world, who, client, f"/v1/vigil/runs/{rid}").status_code == 200
    for who in (world.owner, world.operator):
        assert _get(world, who, client, f"/v1/vigil/runs/{rid}/manifest").status_code == 200
        got = _get(world, who, client, f"/v1/vigil/runs/{rid}/files/report/v1.html")
        assert got.status_code == 200 and got.content == b"<h1>Weekly</h1>"
    # Refused (the enforcement point answers 404 for an object a role may not open).
    for who in (world.viewer, world.auditor):
        assert _get(world, who, client, f"/v1/vigil/runs/{rid}/manifest").status_code in (403, 404)
        assert _get(world, who, client,
                    f"/v1/vigil/runs/{rid}/files/report/v1.html").status_code in (403, 404)


def test_a_restricted_run_needs_restricted_read_too(engine, world, client, store):
    run = _run(engine, store, world, world.project_a, restricted=True)
    rid = run.manifest.run_id
    # The operator may open content, but not restricted regions: the run's content is hidden.
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/manifest").status_code == 404
    assert _get(world, world.operator, client,
                f"/v1/vigil/runs/{rid}/files/report/v1.html").status_code == 404
    assert _get(world, world.owner, client, f"/v1/vigil/runs/{rid}/manifest").status_code == 200
    got = _get(world, world.owner, client, f"/v1/vigil/runs/{rid}/files/report/v1.html")
    assert got.status_code == 200 and got.content == b"<h1>Weekly</h1>"
    # The index leaves it out too, for the same caller: the list omits it, the row is 404.
    listed = _get(world, world.operator, client, "/v1/vigil/runs").json()["runs"]
    assert rid not in [r["run_id"] for r in listed]
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}").status_code == 404
    assert _get(world, world.viewer, client, f"/v1/vigil/runs/{rid}").status_code == 404
    # The owner (vigil:restricted_read) sees it, flagged.
    listed = _get(world, world.owner, client, "/v1/vigil/runs").json()["runs"]
    assert rid in [r["run_id"] for r in listed]
    row = _get(world, world.owner, client, f"/v1/vigil/runs/{rid}").json()["run"]
    assert row["restricted"] is True


def test_every_opening_of_run_content_is_audited_without_content(engine, world, client, store):
    run = _run(engine, store, world, world.project_a)
    rid = run.manifest.run_id
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/manifest").status_code == 200
    for _ in range(2):                          # every opening, not one per window
        got = _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/files/report/v1.html")
        assert got.status_code == 200
    # Reading the index is not content: no event for it.
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}").status_code == 200
    with engine.connect() as c:
        rows = c.execute(text(
            "SELECT actor_principal_id, permission, details FROM identity_security_events "
            "WHERE org_id = :o AND event_type = 'vigil.content.read' AND target_id = :r "
            "ORDER BY seq"), {"o": world.org, "r": rid}).all()
    assert [r[2]["path"] for r in rows] == ["manifest.json", "report/v1.html", "report/v1.html"]
    assert all(r[0] == world.operator.id and r[1] == "run_content:read" for r in rows)
    assert all(r[2]["run_id"] == rid and r[2]["bytes"] > 0 for r in rows)
    assert "Weekly" not in str([r[2] for r in rows])          # never the content


def test_a_truncated_file_is_refused_not_streamed(engine, world, client, store):
    run = _run(engine, store, world, world.project_a)
    path = store.root / run.prefix / "report" / "v1.html"
    path.write_bytes(b"<h1>Wee")
    got = _get(world, world.owner, client,
                f"/v1/vigil/runs/{run.manifest.run_id}/files/report/v1.html")
    assert got.status_code == 409 and got.json()["detail"]["error"] == "vigil_file_damaged"


def test_legal_hold_needs_a_fresh_second_factor(engine, world, client, store):
    run = _run(engine, store, world, world.project_a)
    url = f"/v1/vigil/runs/{run.manifest.run_id}/legal-hold"
    with world.acting_as(world.ctx(world.owner, mfa=False)):
        lapsed = client.put(url, json={"on": True, "reason": "audit"})
    assert lapsed.status_code == 401 and lapsed.json()["error"] == "step_up_required", lapsed.text
    with world.acting_as(world.ctx(world.operator)):
        assert client.put(url, json={"on": True}).status_code == 403
    with world.acting_as(world.ctx(world.owner)):
        held = client.put(url, json={"on": True, "reason": "audit"})
    assert held.status_code == 200 and held.json()["run"]["legal_hold"] is True
    with engine.connect() as c:
        audited = c.execute(text(
            "SELECT count(*) FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'vigil.legal_hold.set' AND target_id = :r"),
            {"o": world.org, "r": run.manifest.run_id}).scalar()
    assert audited == 1


@pytest.fixture
def no_hosts(monkeypatch):
    monkeypatch.setattr(pd, "HOST_REMOVER", lambda *_a: {"status": "nothing"})
    monkeypatch.setattr(pd, "PREVIEW_STOPPER", lambda *_a: None)


def test_a_project_with_a_held_run_is_not_deleted_until_the_hold_is_released(
        engine, world, client, store, no_hosts):
    slug = f"vigil-del-{uuid.uuid4().hex[:6]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": f"Vigil Del {slug[-6:]}", "slug": slug})
    assert made.status_code == 201, made.text
    name = made.json().get("name") or f"Vigil Del {slug[-6:]}"
    held = _run(engine, store, world, slug)
    free = _run(engine, store, world, slug)
    with world.acting_as(world.ctx(world.owner)):
        assert client.put(f"/v1/vigil/runs/{held.manifest.run_id}/legal-hold",
                          json={"on": True, "reason": "litigation"}).status_code == 200
        refused = client.post(f"/v1/projects/{slug}/delete",
                              json={"confirm_name": name, "step_up": "confirmed"})
    assert refused.status_code == 409, refused.text
    body = refused.json()
    detail = body.get("detail", body)
    assert detail["error"] == "vigil_legal_hold" and detail["held_runs"] == [held.manifest.run_id]
    assert held.manifest.run_id in detail["message"] and "release" in detail["message"]
    # Nothing was touched: the project, both runs and both folders are there.
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM vigil_runs WHERE project_id = :p"),
                         {"p": slug}).scalar() == 2
    assert store.list(held.prefix) and store.list(free.prefix)

    with world.acting_as(world.ctx(world.owner)):
        assert client.put(f"/v1/vigil/runs/{held.manifest.run_id}/legal-hold",
                          json={"on": False}).status_code == 200
        done = client.post(f"/v1/projects/{slug}/delete",
                           json={"confirm_name": name, "step_up": "confirmed"})
    assert done.status_code == 200, done.text
    assert store.list(held.prefix) == [] and store.list(free.prefix) == []
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM vigil_runs WHERE project_id = :p"),
                         {"p": slug}).scalar() == 0
        audited = c.execute(text(
            "SELECT target_id, details FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'vigil.run.deleted' AND target_id = ANY(:ids)"),
            {"o": world.org, "ids": [held.manifest.run_id, free.manifest.run_id]}).all()
    assert sorted(a[0] for a in audited) == sorted([held.manifest.run_id, free.manifest.run_id])
    assert all(a[1]["reason"] == "project_deleted" and a[1]["folder"].startswith("vigil+local:")
               for a in audited)
