"""The run's live log (GET /v1/vigil/runs/{run}/log, vigil/runlog.py) through the REAL enforcement
point: lines from the run's folder by cursor; run content, so run_content:read, the restricted
check and the read audit, written once per session and not on every poll."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.vigil import runlog, runs
from boss_engine.vigil.store import LocalStore

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    for role in ("owner", "operator", "viewer"):
        person = w.person(f"vigil-log-{role}")
        w.bind(person, role)
        setattr(w, role, person)
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    from apps.api.app import main as api_main

    for settings in {id(get_settings()): get_settings(), id(api_main.settings): api_main.settings
                     }.values():
        monkeypatch.setattr(settings, "vigil_store", "local")
        monkeypatch.setattr(settings, "vigil_root", str(tmp_path / "vigil"))
    return LocalStore(get_settings().vigil_root_path)


def _running(engine, store, world, *, restricted=False):
    with engine.begin() as c:
        folder = runs.open_run(c, store, org_id=world.org, project_id=world.project_a,
                               task_id=f"vt_{uuid.uuid4().hex[:8]}",
                               period_start=NOW - timedelta(days=7), period_end=NOW,
                               restricted=restricted)
    return folder


def _get(world, who, client, url):
    with world.acting_as(world.ctx(who, mfa=True)):
        return client.get(url)


def test_the_log_is_read_by_cursor_while_the_run_writes(engine, world, client, store):
    folder = _running(engine, store, world)
    rid = folder.manifest.run_id
    a = runlog.for_folder(folder, "collect_region", region="us-east-1")
    a.line("collect us-east-1 · started")
    a.line("collect us-east-1 · 36 series · 4 findings")
    a.flush()
    first = _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/log")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["running"] is True
    assert [ln["msg"] for ln in body["lines"]] == ["collect us-east-1 · started",
                                                    "collect us-east-1 · 36 series · 4 findings"]
    assert all(ln["region"] == "us-east-1" for ln in body["lines"])
    b = runlog.for_folder(folder, "validate")
    b.line("validate F-7 → agent (claude_code/sonnet)")
    b.flush()
    with world.acting_as(world.ctx(world.operator, mfa=True)):
        nxt = client.get(f"/v1/vigil/runs/{rid}/log", params={"after": body["cursor"]}).json()
    # The cursor marks what was returned: exactly the new line, nothing twice.
    assert [ln["msg"] for ln in nxt["lines"]] == ["validate F-7 → agent (claude_code/sonnet)"]
    with world.acting_as(world.ctx(world.operator, mfa=True)):
        assert client.get(f"/v1/vigil/runs/{rid}/log", params={"after": nxt["cursor"]}).json()["lines"] == []


def test_the_log_is_run_content(engine, world, client, store):
    folder = _running(engine, store, world)
    rid = folder.manifest.run_id
    runlog.for_folder(folder, "scope").line("scope · 12 regions")
    assert _get(world, world.viewer, client, f"/v1/vigil/runs/{rid}/log").status_code in (403, 404)
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/log").status_code == 200


def test_a_restricted_runs_log_needs_restricted_read(engine, world, client, store):
    folder = _running(engine, store, world, restricted=True)
    rid = folder.manifest.run_id
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/log").status_code == 404
    assert _get(world, world.owner, client, f"/v1/vigil/runs/{rid}/log").status_code == 200


def test_reading_the_log_is_audited_once_not_on_every_poll(engine, world, client, store):
    folder = _running(engine, store, world)
    rid = folder.manifest.run_id
    log = runlog.for_folder(folder, "render")
    log.line("render v1 · secret-looking value 42")
    log.flush()
    ctx = world.ctx(world.operator, mfa=True)          # one session, polling
    with world.acting_as(ctx):
        for _ in range(4):
            assert client.get(f"/v1/vigil/runs/{rid}/log").status_code == 200
    with engine.connect() as c:
        rows = c.execute(text(
            "SELECT details FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'vigil.content.read' AND target_id = :r"),
            {"o": world.org, "r": rid}).all()
    assert [r[0]["path"] for r in rows] == ["log"]
    assert "42" not in str(rows)                     # never the content
    # Another session of the same person is audited again.
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}/log").status_code == 200
    with engine.connect() as c:
        n = c.execute(text(
            "SELECT count(*) FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'vigil.content.read' AND target_id = :r"),
            {"o": world.org, "r": rid}).scalar()
    assert n == 2
