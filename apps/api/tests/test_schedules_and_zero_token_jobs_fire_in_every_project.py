"""Workflow schedules fire in every project; zero-token jobs run on their cadence (BOSSAPP-1671/1672).

* BOSSAPP-1671: the worker ticked `/v1/delivery-workflows/schedules/tick` for its default project
  only, so a schedule made in any other project never fired. The tick now names no project and
  the API fires what is due in every live project the caller may operate in, project by project.
* BOSSAPP-1672: `zero_token_jobs.due_jobs` had no caller, so a job ran only when somebody
  pressed Run. `/v1/zero-token-jobs/tick` (the worker, once a minute) now runs what is due.

Both must fire ONCE however many workers or API processes tick at the same moment: the races
here run in real separate processes (api_process_child, the BOSSAPP-1643 helpers).

Real Postgres; no model, no network.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from apps.api.app.config import get_settings
from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers
from boss_engine.services import workflow_schedules as schedules
from boss_engine.services import workflows, zero_token_jobs
from boss_engine.services.members import MemberDirectoryService


def _default_project() -> str:
    return get_settings().default_project_id


def _new_project(engine, *, members: bool = True) -> str:
    """A live project in the default project's workspace (same org), with the baseline members
    (so `system` may operate there). `members=False`: a project in an org of its own, where
    `system` is neither a project nor an org member."""
    pid = f"p_sched_{uuid.uuid4().hex[:10]}"
    with engine.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects WHERE id = :p"),
                        {"p": _default_project()}).scalar()
        if not members:
            wid = f"ws_{pid}"
            c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'closed') "
                           "ON CONFLICT DO NOTHING"), {"o": f"org_{pid}"})
            c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'closed') "
                           "ON CONFLICT DO NOTHING"), {"w": wid, "o": f"org_{pid}"})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, :i, :i)"), {"i": pid, "w": wid})
        if members:
            MemberDirectoryService(get_settings()).seed_default_members(c, pid)
    return pid


def _scheduled(engine, project_id: str) -> str:
    """A published one-timer-step workflow and an hourly schedule for it, due now."""
    key = f"sched_probe_{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        made = workflows.create_definition(
            c, project_id=project_id, workflow_key=key, name=key, description=None,
            actor="test", namespace=workflows.PRODUCT_NAMESPACE, is_catalogue=False)
        workflows.publish_version(
            c, project_id=project_id, definition_id=made["id"], actor="test",
            spec={"entry_step": "hold",
                  "steps": [{"id": "hold", "kind": "timer", "wait_seconds": 60,
                             "binding": {}, "next": []}]})
        sid = schedules.create(c, project_id=project_id, workflow_key=key, name=f"s {key}",
                               cadence="hourly", minute=0, actor="test")["id"]
        c.execute(text("UPDATE workflow_schedules SET next_run_at = now() - interval '1 minute' "
                       "WHERE id = :i"), {"i": sid})
    return sid


def _started(engine, sid: str) -> int:
    with engine.begin() as c:
        return int(c.execute(text(
            "SELECT count(*) FROM workflow_schedule_runs WHERE schedule_id = :s "
            "AND outcome = 'started'"), {"s": sid}).scalar() or 0)


@pytest.fixture()
def projects(engine):
    made: list[str] = []
    yield made
    with engine.begin() as c:
        for pid in made:
            for table in ("zero_token_job_runs", "zero_token_jobs", "workflow_schedule_runs",
                          "workflow_schedules", "workflow_step_runs", "workflow_runs",
                          "workflow_versions", "workflow_definitions", "receipts", "events",
                          "project_members", "projects"):
                column = "id" if table == "projects" else "project_id"
                try:
                    with c.begin_nested():
                        if table == "workflow_step_runs":
                            c.execute(text(
                                "DELETE FROM workflow_step_runs WHERE workflow_run_id IN "
                                "(SELECT id FROM workflow_runs WHERE project_id = :p)"), {"p": pid})
                        else:
                            c.execute(text(f"DELETE FROM {table} WHERE {column} = :p"), {"p": pid})
                except Exception:  # noqa: BLE001 — best effort; a fresh DB per run anyway
                    pass
        c.execute(text("DELETE FROM workflow_schedules WHERE project_id = :p "
                       "AND workflow_key LIKE 'sched_probe_%'"), {"p": _default_project()})


# ── BOSSAPP-1671: schedules ──────────────────────────────────────────────────────────────────

def test_the_install_wide_tick_fires_a_schedule_outside_the_default_project(
        client, engine, projects):
    other = _new_project(engine)
    projects.append(other)
    here = _scheduled(engine, _default_project())
    there = _scheduled(engine, other)

    response = client.post("/v1/delivery-workflows/schedules/tick", json={"actor": "system"})
    assert response.status_code == 200, response.text
    fired = {e["schedule_id"]: e for e in response.json()["started"]}
    assert fired[there].get("run_id") and fired[there]["project_id"] == other, fired
    assert fired[here].get("run_id") and fired[here]["project_id"] == _default_project()
    assert _started(engine, there) == 1 and _started(engine, here) == 1

    # Nothing is due now: a second tick starts nothing more.
    again = client.post("/v1/delivery-workflows/schedules/tick", json={"actor": "system"})
    assert not [e for e in again.json()["started"] if e.get("run_id")]
    assert _started(engine, there) == 1


def test_the_tick_skips_a_project_the_caller_may_not_operate_in(client, engine, projects):
    """Per-project authority: `system` is no member of this project, so its schedule stays
    due and untouched (not fired, not advanced) rather than run on the worker's say-so."""
    closed = _new_project(engine, members=False)
    projects.append(closed)
    sid = _scheduled(engine, closed)
    with engine.begin() as c:
        before = c.execute(text("SELECT next_run_at FROM workflow_schedules WHERE id = :i"),
                           {"i": sid}).scalar()
    response = client.post("/v1/delivery-workflows/schedules/tick", json={"actor": "system"})
    assert response.status_code == 200, response.text
    assert sid not in {e["schedule_id"] for e in response.json()["started"]}
    with engine.begin() as c:
        after = c.execute(text("SELECT next_run_at FROM workflow_schedules WHERE id = :i"),
                          {"i": sid}).scalar()
    assert after == before and _started(engine, sid) == 0


def test_an_archived_project_is_not_ticked(client, engine, projects):
    gone = _new_project(engine)
    projects.append(gone)
    sid = _scheduled(engine, gone)
    with engine.begin() as c:
        c.execute(text("UPDATE projects SET archived_at = now() WHERE id = :p"), {"p": gone})
        assert gone not in schedules.due_project_ids(c)
    client.post("/v1/delivery-workflows/schedules/tick", json={"actor": "system"})
    assert _started(engine, sid) == 0


def tick_schedules_in_child(engine, project_ids):
    """Run in a sibling API process: one tick, held open a moment so the race is real."""
    import time

    with engine.begin() as c:
        out = schedules.run_due(c, project_ids=list(project_ids))
        time.sleep(0.5)
    return [e.get("run_id") for e in out if e.get("run_id")]


def test_two_racing_ticks_in_two_processes_fire_each_schedule_once(engine, projects):
    a, b = _new_project(engine), _new_project(engine)
    projects.extend([a, b])
    sids = [_scheduled(engine, a), _scheduled(engine, a), _scheduled(engine, b)]
    me = f"{__name__}:tick_schedules_in_child"
    with api_workers(2) as workers:
        for _, commands, _ in workers:
            commands.put(("call", me, [a, b]))
        runs = []
        for _, _, answers in workers:
            got = answers.get(timeout=120)
            assert not (isinstance(got, str) and got.startswith("error:")), got
            runs.extend(got)
    assert len(runs) == len(set(runs)) == 3, runs
    assert [_started(engine, s) for s in sids] == [1, 1, 1]


# ── BOSSAPP-1672: zero-token jobs ────────────────────────────────────────────────────────────

def _job(engine, project_id: str, **kw) -> str:
    with engine.begin() as c:
        return zero_token_jobs.create_job(
            c, project_id, name="echo", kind="command", interval_minutes=1,
            command_spec={"argv": ["echo", "vigil"]}, created_by="test",
            **{"cadence": "interval", **kw})["id"]


def _job_runs(engine, job_id: str) -> int:
    with engine.begin() as c:
        return int(c.execute(text("SELECT count(*) FROM zero_token_job_runs WHERE job_id = :j"),
                             {"j": job_id}).scalar() or 0)


def test_a_due_zero_token_job_runs_on_its_cadence_through_the_tick(client, engine, projects):
    other = _new_project(engine)
    projects.append(other)
    job = _job(engine, other)
    response = client.post("/v1/zero-token-jobs/tick", json={"actor": "system"})
    assert response.status_code == 200, response.text
    ran = [e for e in response.json()["ran"] if e["job_id"] == job]
    assert ran and ran[0]["status"] == "ok" and ran[0]["project_id"] == other, response.json()
    assert _job_runs(engine, job) == 1

    # Not due again inside its minute.
    client.post("/v1/zero-token-jobs/tick", json={"actor": "system"})
    assert _job_runs(engine, job) == 1
    # Its cadence comes round: it runs again.
    with engine.begin() as c:
        c.execute(text("UPDATE zero_token_jobs SET last_checked_at = now() - interval '2 minutes' "
                       "WHERE id = :j"), {"j": job})
    client.post("/v1/zero-token-jobs/tick", json={"actor": "system"})
    assert _job_runs(engine, job) == 2


def test_a_daily_job_waits_a_day_and_disabled_or_archived_jobs_never_run(engine, projects):
    p = _new_project(engine)
    projects.append(p)
    daily = _job(engine, p, cadence="daily")
    off = _job(engine, p, enabled=False)
    with engine.begin() as c:
        c.execute(text("UPDATE zero_token_jobs SET last_checked_at = now() - interval '2 hours' "
                       "WHERE id = :j"), {"j": daily})
    zero_token_jobs.run_due(engine, project_ids=[p])
    assert _job_runs(engine, daily) == 0 and _job_runs(engine, off) == 0

    gone = _new_project(engine)
    projects.append(gone)
    job = _job(engine, gone)
    with engine.begin() as c:
        c.execute(text("UPDATE projects SET archived_at = now() WHERE id = :p"), {"p": gone})
        assert not zero_token_jobs.claim(c, job)
    zero_token_jobs.run_due(engine)
    assert _job_runs(engine, job) == 0


def test_the_zero_token_tick_skips_a_project_the_caller_may_not_operate_in(
        client, engine, projects):
    closed = _new_project(engine, members=False)
    projects.append(closed)
    job = _job(engine, closed)
    client.post("/v1/zero-token-jobs/tick", json={"actor": "system"})
    assert _job_runs(engine, job) == 0


def tick_zero_token_in_child(engine, project_ids):
    out = zero_token_jobs.run_due(engine, project_ids=list(project_ids))
    return [e["run_id"] for e in out["ran"] if e.get("run_id")]


def test_two_racing_zero_token_ticks_in_two_processes_run_each_job_once(engine, projects):
    p = _new_project(engine)
    projects.append(p)
    jobs = [_job(engine, p) for _ in range(3)]
    me = f"{__name__}:tick_zero_token_in_child"
    with api_workers(2) as workers:
        for _, commands, _ in workers:
            commands.put(("call", me, [p]))
        runs = []
        for _, _, answers in workers:
            got = answers.get(timeout=120)
            assert not (isinstance(got, str) and got.startswith("error:")), got
            runs.extend(got)
    assert len(runs) == len(set(runs)) == 3, runs
    assert [_job_runs(engine, j) for j in jobs] == [1, 1, 1]


def test_a_claim_is_taken_once(engine, projects):
    p = _new_project(engine)
    projects.append(p)
    job = _job(engine, p)
    now = datetime.now(timezone.utc)
    with engine.begin() as c:
        assert zero_token_jobs.claim(c, job, now=now)
        assert not zero_token_jobs.claim(c, job, now=now)
        assert not zero_token_jobs.claim(c, job, now=now + timedelta(seconds=30))
        assert zero_token_jobs.claim(c, job, now=now + timedelta(minutes=1, seconds=1))


def test_a_job_created_without_a_cadence_is_manual_and_never_runs_by_itself(client, engine, projects):
    p = _new_project(engine)
    projects.append(p)
    with engine.begin() as c:
        job = zero_token_jobs.create_job(c, p, name="by hand", kind="command",
                                         command_spec={"argv": ["echo", "x"]}, created_by="test")
        assert job["cadence"] == "manual"
        assert not zero_token_jobs.claim(c, job["id"])
    made = client.post("/v1/zero-token-jobs", json={
        "project_id": p, "name": "by hand too", "kind": "command",
        "command_spec": {"argv": ["echo", "y"]}, "actor": "ceo"})
    assert made.status_code == 201, made.text
    assert made.json()["job"]["cadence"] == "manual"
    client.post("/v1/zero-token-jobs/tick", json={"actor": "system"})
    assert _job_runs(engine, job["id"]) == 0 and _job_runs(engine, made.json()["job"]["id"]) == 0
    # Run by hand still works.
    ran = client.post(f"/v1/zero-token-jobs/{job['id']}/run", json={"project_id": p, "actor": "ceo"})
    assert ran.status_code == 200, ran.text
    assert _job_runs(engine, job["id"]) == 1


def test_the_upgrade_starts_every_existing_jobs_clock_so_nothing_bursts(engine, projects):
    """The one-time backfill in db/schema.sql: a job that existed before the tick (clock NULL,
    the old default cadence) waits one cadence instead of running on the first tick."""
    from pathlib import Path

    schema = (Path(__file__).resolve().parents[3] / "db" / "schema.sql").read_text()
    block = re.search(r"DO \$\$\nDECLARE changed INTEGER;\nBEGIN\n  IF NOT EXISTS \(SELECT 1 FROM "
                      r"schema_backfills WHERE key = 'zero_token_jobs_clock_starts_at_upgrade'\).*?"
                      r"END \$\$;", schema, re.S)
    assert block, "the one-time clock backfill is missing from db/schema.sql"
    p = _new_project(engine)
    projects.append(p)
    job = _job(engine, p)
    with engine.begin() as c:
        c.execute(text("UPDATE zero_token_jobs SET interval_minutes = 15 WHERE id = :j"), {"j": job})
        assert c.execute(text("SELECT last_checked_at FROM zero_token_jobs WHERE id = :j"),
                         {"j": job}).scalar() is None
        c.execute(text("DELETE FROM schema_backfills "
                       "WHERE key = 'zero_token_jobs_clock_starts_at_upgrade'"))
        c.exec_driver_sql(block.group(0))
        assert c.execute(text("SELECT last_checked_at FROM zero_token_jobs WHERE id = :j"),
                         {"j": job}).scalar() is not None
        assert c.execute(text("SELECT 1 FROM schema_backfills "
                              "WHERE key = 'zero_token_jobs_clock_starts_at_upgrade'")).scalar()
    zero_token_jobs.run_due(engine, project_ids=[p])
    assert _job_runs(engine, job) == 0


def test_a_database_error_in_one_projects_firing_does_not_stop_the_others(
        client, engine, projects, monkeypatch):
    """THE REVIEW PROBE: project A's start_run hits a database error. A's failure is recorded
    (moved on, counted) and B's schedule still fires — on this tick and the next."""
    from boss_engine.services import workflows as wf

    a, b = _new_project(engine), _new_project(engine)
    projects.extend([a, b])
    bad = _scheduled(engine, a)
    good = _scheduled(engine, b)
    with engine.begin() as c:   # A is the oldest due row, so it is claimed first
        c.execute(text("UPDATE workflow_schedules SET next_run_at = now() - interval '2 hours' "
                       "WHERE id = :i"), {"i": bad})
    real = wf.start_run

    def start_run(connection, *args, **kwargs):
        if kwargs.get("project_id") == a:
            connection.execute(text("SELECT 1/0"))
        return real(connection, *args, **kwargs)

    monkeypatch.setattr(wf, "start_run", start_run)
    response = client.post("/v1/delivery-workflows/schedules/tick", json={"actor": "system"})
    assert response.status_code == 200, response.text
    out = {e["schedule_id"]: e for e in response.json()["started"]}
    assert out[good].get("run_id"), out
    assert out[bad].get("error"), out
    assert _started(engine, good) == 1
    with engine.begin() as c:
        row = c.execute(text("SELECT consecutive_failures, last_error, next_run_at > now() AS moved "
                             "FROM workflow_schedules WHERE id = :i"), {"i": bad}).mappings().one()
        failed = c.execute(text("SELECT count(*) FROM workflow_schedule_runs WHERE schedule_id = :s "
                                "AND outcome = 'failed'"), {"s": bad}).scalar()
    assert row["consecutive_failures"] == 1 and row["last_error"] and row["moved"], dict(row)
    assert failed == 1
    # The next tick, with both due again: B fires again; A fails again and is counted again.
    with engine.begin() as c:
        c.execute(text("UPDATE workflow_schedules SET next_run_at = now() - interval '1 minute' "
                       "WHERE id = ANY(:i)"), {"i": [bad, good]})
    client.post("/v1/delivery-workflows/schedules/tick", json={"actor": "system"})
    assert _started(engine, good) == 2
    with engine.begin() as c:
        assert c.execute(text("SELECT consecutive_failures FROM workflow_schedules WHERE id = :i"),
                         {"i": bad}).scalar() == 2
