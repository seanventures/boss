"""A task's runs and reports follow S1's restricted rule (#541 review): a run whose scope
includes a restricted region group is left out of the task list's last run, the task's runs and
its reports for a caller without vigil:restricted_read, and is 404 when fetched directly."""
from __future__ import annotations

import json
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


def test_the_report_links_never_carry_a_region_outside_the_run(monkeypatch):
    """Enterprise review: the governed MCP profile's Grafana alias map named every region,
    restricted ones included, in scope.json (read by anyone with run_content:read). Only the
    run's own regions' aliases are kept, and an unrestricted run drops a restricted one's."""
    from types import SimpleNamespace

    from boss_engine.vigil import pipeline as pl
    from boss_engine.vigil import report_links
    from boss_engine.vigil.sources import governed_mcp

    profile = SimpleNamespace(grafana_url="https://grafana.example.com", grafana_org_id=1,
                              grafana_variables={}, grafana_dashboard_slugs={},
                              grafana_region_values={"eu-west-1": "EUW", "gov-1": "SECRET-GOV",
                                                     "na-east-1": "NAE"})
    monkeypatch.setattr(governed_mcp, "profile_for", lambda name, options=None: profile)
    ctx = report_links.dashboard_context({"kind": "mcp", "config": {"profile": "x"}},
                                         {"dashboard_uid": "abc"}, ["eu-west-1", "gov-1"])
    assert ctx["regions"] == {"eu-west-1": "EUW", "gov-1": "SECRET-GOV"}
    out = pl.public_scope({"dashboard": ctx, "by_group": {}, "group_tiers": {}},
                          ["Restricted"], ["gov-1"])
    assert out["dashboard"]["regions"] == {"eu-west-1": "EUW"}
    assert "SECRET-GOV" not in json.dumps(out)
    assert report_links.dashboard_context({"kind": "mcp", "config": {}},
                                          {"dashboard_uid": "abc"})["regions"] == {}


def test_the_incident_ledger_drops_unmatched_and_restricted_tickets():
    """Enterprise review: the ledger took every Sev1/Sev2 of the period, including tickets
    matching no selected region (shown "Unassigned") and tickets about a restricted region.
    Unmatched tickets are left out by default (require_region defaults to true; counted in
    unresolved_scope), and a restricted region's ticket never reaches an unrestricted run."""
    from boss_engine.vigil import impact as im

    period = (1_000_000, 1_000_000 + 7 * 86400)
    at = period[0] + 3600
    tickets = [im.Ticket("APP-1", "eu-west-1 errors", at, severity=2, provider="t"),
               im.Ticket("APP-2", "an unrelated region's outage", at, severity=1, provider="t"),
               im.Ticket("APP-3", "gov-1 and eu-west-1 data plane down", at, severity=2,
                         provider="t"),
               im.Ticket("APP-4", "Sovereign Cloud One outage", at, severity=2, provider="t",
                         region="sovereign cloud one")]
    scope = {"regions": [{"key": "eu-west-1"}], "health_model": {"skills": []}, "settings": {}}
    ctx = {"scope": scope, "tickets": tickets, "sources": [lambda *a: []],
           "restricted_regions": ["gov-1", "Sovereign Cloud One"]}
    got = im.match_problems([], period, ctx)
    assert [r["key"] for r in got["incidents"]] == ["APP-1"]
    assert [r["key"] for r in got["unresolved_scope"]] == ["APP-2"]
    assert "Unassigned" not in json.dumps(got)
    assert "gov-1" not in json.dumps(got) and "APP-3" not in json.dumps(got)
    # A skill may ask for every ticket (require_region: false); restricted ones still never show.
    loose = {**scope, "health_model": {"skills": [
        {"investigate": {"tickets": {"require_region": False}}}]}}
    got = im.match_problems([], period, {**ctx, "scope": loose})
    assert sorted(r["key"] for r in got["incidents"]) == ["APP-1", "APP-2"]
