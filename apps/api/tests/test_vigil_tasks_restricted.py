"""A task's runs and reports follow S1's restricted rule (#541 review): a run whose scope
includes a restricted region group is left out of the task list's last run, the task's runs and
its reports for a caller without vigil:restricted_read, and is 404 when fetched directly."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.vigil import runs
from boss_engine.vigil.store import LocalStore

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    for role in ("owner", "operator"):
        person = w.person(f"vigil-task-{role}")
        w.bind(person, role)
        setattr(w, role, person)
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    from apps.api.app import main as api_main

    for s in {id(get_settings()): get_settings(), id(api_main.settings): api_main.settings
              }.values():
        monkeypatch.setattr(s, "vigil_store", "local")
        monkeypatch.setattr(s, "vigil_root", str(tmp_path / "vigil"))
    return LocalStore(get_settings().vigil_root_path)


def _get(world, who, client, url):
    with world.acting_as(world.ctx(who, mfa=True)):
        return client.get(url)


def test_a_restricted_run_is_hidden_from_a_task_s_runs_and_reports(engine, world, client, store):
    tid = f"vt_{uuid.uuid4().hex[:16]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by) "
                       "VALUES (:o, :i, :p, 'Restricted weekly', 'test')"),
                  {"o": world.org, "i": tid, "p": world.project_a})
        ids = {}
        for restricted, days in ((False, 14), (True, 7)):
            folder = runs.open_run(c, store, org_id=world.org, project_id=world.project_a,
                                   task_id=tid, period_start=NOW - timedelta(days=days),
                                   period_end=NOW - timedelta(days=days - 7),
                                   restricted=restricted)
            folder.put("report/v1.html", b"<h1>Weekly</h1>")
            runs.complete(c, folder, counts={"findings": 1})
            ids[restricted] = folder.manifest.run_id
            c.execute(text(
                "INSERT INTO vigil_task_runs (workflow_run_id, org_id, task_id, task_version, "
                "vigil_run_id, trigger, dry_run, actor) VALUES (:w, :o, :t, 1, :r, 'run_now', "
                "false, 'test')"), {"w": f"wfr_{uuid.uuid4().hex[:12]}", "o": world.org,
                                    "t": tid, "r": folder.manifest.run_id})
    hidden, shown = ids[True], ids[False]

    def last_run(who):
        tasks = _get(world, who, client, "/v1/vigil/tasks").json()["tasks"]
        return next(t for t in tasks if t["id"] == tid)["last_run"]["run_id"]

    def run_ids(who, what):
        body = _get(world, who, client, f"/v1/vigil/tasks/{tid}/{what}").json()[what]
        return {r.get("vigil_run_id") or r.get("run_id") for r in body}

    # The operator (no vigil:restricted_read) never sees the restricted run.
    assert last_run(world.operator) == shown
    assert run_ids(world.operator, "runs") == {shown}
    assert run_ids(world.operator, "reports") == {shown}
    assert _get(world, world.operator, client, f"/v1/vigil/reports/{hidden}/html").status_code \
        == 404
    got = _get(world, world.operator, client, f"/v1/vigil/reports/{shown}/html")
    assert got.status_code == 200 and got.content == b"<h1>Weekly</h1>"
    # The owner sees both.
    assert last_run(world.owner) == hidden
    assert run_ids(world.owner, "runs") == {shown, hidden}
    assert run_ids(world.owner, "reports") == {shown, hidden}
    assert _get(world, world.owner, client, f"/v1/vigil/reports/{hidden}/html").status_code == 200


def test_a_group_marked_restricted_later_hides_its_older_runs(engine, world, client, store):
    """Restricted is decided when a run is READ: the groups its scope covered against the
    groups restricted NOW (#542 review)."""
    tid = f"vt_{uuid.uuid4().hex[:16]}"
    group = f"Sov-{uuid.uuid4().hex[:6]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO vigil_region_groups (org_id, name, restricted) "
                       "VALUES (:o, :n, false)"), {"o": world.org, "n": group})
        c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by) "
                       "VALUES (:o, :i, :p, 'Later', 'test')"),
                  {"o": world.org, "i": tid, "p": world.project_a})
        folder = runs.open_run(c, store, org_id=world.org, project_id=world.project_a,
                               task_id=tid, period_start=NOW - timedelta(days=7),
                               period_end=NOW)
        folder.put("report/v1.html", b"<h1>Weekly</h1>")
        runs.record_groups(c, folder.manifest.run_id, [group])
        runs.complete(c, folder, counts={"findings": 1})
    rid = folder.manifest.run_id
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}").status_code == 200
    assert _get(world, world.operator, client, f"/v1/vigil/reports/{rid}/html").status_code \
        == 200
    with engine.begin() as c:
        c.execute(text("UPDATE vigil_region_groups SET restricted = true WHERE org_id = :o "
                       "AND name = :n"), {"o": world.org, "n": group})
    assert _get(world, world.operator, client, f"/v1/vigil/runs/{rid}").status_code == 404
    assert _get(world, world.operator, client, f"/v1/vigil/reports/{rid}/html").status_code \
        == 404
    listed = _get(world, world.operator, client, f"/v1/vigil/tasks/{tid}/reports").json()
    assert listed["reports"] == []
    assert _get(world, world.owner, client, f"/v1/vigil/runs/{rid}").json()["run"]["restricted"]


def test_reading_tasks_and_runs_writes_nothing(engine, world, client, store, monkeypatch):
    """GETs are read-only: closing ended runs happens under the retention lease."""
    from boss_engine.vigil import tasks

    def boom(*_a, **_k):
        raise AssertionError("a GET tried to reconcile (write)")

    monkeypatch.setattr(tasks, "reconcile", boom)
    monkeypatch.setattr(tasks, "reconcile_all", boom)
    assert _get(world, world.owner, client, "/v1/vigil/tasks").status_code == 200
