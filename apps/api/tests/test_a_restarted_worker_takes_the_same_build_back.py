"""A worker restart never cancels a build that is still executing (enterprise validation REC-34).

Builds execute in the API container: the worker leases the `code.task` job and POSTs
/v1/code-tasks/step, which runs the attempt in the API. A worker restart drops only that request;
the attempt goes on, the lease lapses, the restarted worker reclaims the SAME job and its
redelivery joins the live execution (run_liveness.run_once). On the enterprise QA install the
build went on and finished, yet its job was cancelled twice and a third one made: the Shepherd's
"restart the step" judged the quiet build stuck and replaced its job, and nothing recorded the
restarted worker taking it back.

Here, through Postgres and the real endpoint:
  * the Shepherd's reading of an executing build is "running inside BOSS", its move is wait;
  * no job-replacing move is carried out while the attempt executes, whoever chose it;
  * the restarted worker's redelivery records who picked the build up, which job, when, and
    whether the attempt was still executing.
Breaks if a remedy cancels a live execution's job again, or a pickup goes unrecorded.
"""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from boss_engine.config import get_settings
from boss_engine.services import run_liveness, stuck_work


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _quiet_build(engine, *, lease_token: str = "") -> tuple[str, str]:
    """A build quiet for 40 minutes (no agent turn), its job leased by a restarted worker."""
    rid, jid = f"crun_rw_{uuid.uuid4().hex[:10]}", f"job_rw_{uuid.uuid4().hex[:10]}"
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, state, "
            "finalize_ctx, created_at, updated_at) VALUES (:id, 'boss-dogfood', 'running', "
            "'implement', 'Invoice desk', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, "
            "now() - interval '2 hours', now() - interval '40 minutes')"), {"id": rid})
        db.execute(text(
            "INSERT INTO jobs (id, project_id, kind, status, payload, attempt, max_attempts, "
            "lease_owner, lease_token_hash, lease_expires_at, heartbeat_at, on_behalf_of, chain, "
            "on_behalf_system) VALUES (:j, 'boss-dogfood', 'code.task', 'running', "
            "CAST(:pl AS jsonb), 2, 5, 'w-restarted', :h, now() + interval '4 minutes', "
            "now() - interval '20 minutes', 'sys_worker', '[]'::jsonb, true)"),
            {"j": jid, "pl": json.dumps({"run_id": rid}),
             "h": main.jobs._hash_token(lease_token) if lease_token else None})
    return rid, jid


def _jobs(engine, rid):
    with engine.connect() as db:
        return db.execute(text(
            "SELECT status FROM jobs WHERE kind = 'code.task' AND payload->>'run_id' = :r "
            "ORDER BY created_at"), {"r": rid}).scalars().all()


def test_the_shepherd_reads_an_executing_build_as_running_and_waits(engine, monkeypatch):
    rid, _ = _quiet_build(engine)
    with engine.begin() as db:
        quiet = stuck_work.triage(stuck_work.evidence(db, rid))
    assert quiet["pick"] == "restart_step"          # without the fact, the quiet rule acts
    monkeypatch.setattr(run_liveness, "executing_here", lambda r: str(r) == rid)
    monkeypatch.setattr(stuck_work, "_turn_horizon_minutes", lambda: 600)   # inside one turn
    with engine.begin() as db:
        ev = stuck_work.evidence(db, rid)
        tri = stuck_work.triage(ev)
    assert ev["executing"] is True
    assert tri["cause_code"] == "executing" and tri["moves"] == ["wait"]
    with engine.begin() as db:
        stuck_work.diagnose(db, get_settings(), rid, use_model=False)
    assert _jobs(engine, rid) == ["running"], "the live execution's job was replaced"


@pytest.mark.parametrize("move", sorted(stuck_work.REPLACES_THE_JOB))
def test_no_move_replaces_the_job_of_an_executing_build(engine, monkeypatch, move):
    rid, _ = _quiet_build(engine)
    monkeypatch.setattr(run_liveness, "executing_here", lambda r: str(r) == rid)
    with engine.begin() as db:
        ev = stuck_work.evidence(db, rid)
        done, said = stuck_work._act(db, get_settings(), rid, move, ev)
    assert done is False and "executing" in said
    assert _jobs(engine, rid) == ["running"]


def test_a_restarted_workers_redelivery_records_the_pickup(engine, client, monkeypatch):
    token = f"lease_{uuid.uuid4().hex}"
    rid, jid = _quiet_build(engine, lease_token=token)
    monkeypatch.setattr(main, "require_worker_principal", lambda: None)
    monkeypatch.setattr(run_liveness, "executing_here", lambda r: str(r) == rid)
    said = client.post(f"/v1/code-tasks/{rid}/redelivered",
                       json={"worker_id": "w-restarted", "job_id": jid,
                             "lease_token": token, "attempt": 2})
    assert said.status_code == 200, said.text
    with engine.connect() as db:
        ev = db.execute(text(
            "SELECT data, created_at FROM events WHERE entity_id = :r "
            "AND event_type = 'code_task.picked_up'"), {"r": rid}).mappings().one()
    assert ev["data"]["worker_id"] == "w-restarted" and ev["data"]["job_id"] == jid
    assert ev["data"]["attempt"] == 2 and ev["data"]["still_executing"] is True
    assert ev["created_at"] is not None


def test_every_job_replacing_path_asks_the_one_guard(engine, monkeypatch):
    """Review of #387: a manager's takeover (org_chain) cancelled and re-enqueued a live
    execution's job with no check. Every path that replaces a build's job goes through
    run_liveness.end_build_jobs, which refuses while the attempt executes."""
    from boss_engine.services import org_chain

    rid, _ = _quiet_build(engine)
    monkeypatch.setattr(run_liveness, "executing_here", lambda r: str(r) == rid)
    with engine.begin() as db:
        with pytest.raises(run_liveness.StillExecuting):
            run_liveness.end_build_jobs(db, rid, reason="test")
        assert org_chain._resume(db, {"id": rid, "project_id": "boss-dogfood", "status": "running",
                                      "task_id": None}, {"origin": "stuck"}) is False
    assert _jobs(engine, rid) == ["running"]
    monkeypatch.setattr(run_liveness, "executing_here", lambda r: False)
    monkeypatch.setattr(run_liveness, "runner_alive", lambda *_: False)
    with engine.begin() as db:
        assert run_liveness.end_build_jobs(db, rid, reason="test") == 1
    assert _jobs(engine, rid) == ["cancelled"]
    src = "".join(open(p).read() for p in (stuck_work.__file__, org_chain.__file__))
    assert "('queued', 'leased', 'running', 'failed_retryable')\"),\n            {\"r\": run" not in src


def test_a_live_execution_silent_past_one_turn_asks_a_person(engine, monkeypatch):
    """Review of #387: "running inside BOSS" waited for ever. Past one agent turn's horizon
    with no progress it asks a person; BOSS still never ends a live execution itself."""
    rid, _ = _quiet_build(engine)
    monkeypatch.setattr(run_liveness, "executing_here", lambda r: str(r) == rid)
    with engine.begin() as db:
        ev = stuck_work.evidence(db, rid)
    inside = {**ev, "run": {**ev["run"], "minutes_without_progress": 5}}
    assert stuck_work.triage(inside)["pick"] == "wait"        # inside one turn: it waits
    wedged = {**ev, "run": {**ev["run"], "minutes_without_progress": ev["executing_horizon_minutes"]}}
    tri = stuck_work.triage(wedged)
    assert tri["cause_code"] == "executing_wedged" and tri["moves"] == ["ask_person"]
    assert tri["who"] == "you"
