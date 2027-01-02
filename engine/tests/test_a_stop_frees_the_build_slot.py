"""A STOP ENDS THE BUILD AND GIVES BACK ITS SLOT (demo run, 2027-01-02).

Two builds kept running after Stop, each holding the laptop's one build slot:
- crun_a4bbaefb: the stop was finalized at once (`cancelled`), but its agent worked on for
  seven minutes. The stop watch that kills a stopped build's processes ran only in the API,
  and builds run in a build host process.
- crun_72980ef5: the stop was a request; the executor honoured it, but `_finalize_cancel`
  updated the run row and THEN the job row, deadlocked with the worker's heartbeat (job row,
  then the run), and the error was swallowed. The run stayed `running`, its job kept the slot,
  and every lease reclaim started the stopped build again.

Enforced here: one lock order (jobs first), a stop honoured through lock contention, a stopped
build never started again by a redelivery, and the stop watch running in whichever process
executes the build. The state is the database's alone: a second engine (another process)
reads the stop the first one wrote.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PG_URL = os.environ.get("BOSS_TEST_DATABASE_URL", "")
PROJECT = "p_stopslot"


@pytest.fixture(scope="module")
def pg():
    if not PG_URL.startswith("postgres"):
        pytest.skip("needs BOSS_TEST_DATABASE_URL")
    from sqlalchemy import create_engine, text

    from boss_engine.db import ensure_schema

    eng = create_engine(PG_URL, future=True)
    ensure_schema(eng)
    with eng.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_ss', 'ss') ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('ws_ss', 'org_ss', 'ss') "
                       "ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, 'ws_ss', "
                       "'ss', 'p-stopslot') ON CONFLICT DO NOTHING"), {"p": PROJECT})
    yield eng
    with eng.begin() as c:
        c.execute(text("DELETE FROM code_task_stop_requests WHERE project_id = :p"), {"p": PROJECT})
        c.execute(text("DELETE FROM jobs WHERE project_id = :p"), {"p": PROJECT})
        c.execute(text("DELETE FROM code_task_runs WHERE project_id = :p"), {"p": PROJECT})
    eng.dispose()


def _build(pg, *, stop: bool = True) -> tuple[str, str]:
    """A running build with its live job (the slot) and, when `stop`, a pending Stop."""
    from sqlalchemy import text

    rid = f"crun_ss{uuid.uuid4().hex[:10]}"
    jid = f"job_ss{uuid.uuid4().hex[:10]}"
    with pg.begin() as c:
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, phase) VALUES "
                       "(:i, :p, 'ss', 'running', 'implement')"), {"i": rid, "p": PROJECT})
        c.execute(text("INSERT INTO jobs (id, project_id, kind, status, payload) VALUES "
                       "(:j, :p, 'code.task', 'running', CAST(:pl AS jsonb))"),
                  {"j": jid, "p": PROJECT, "pl": '{"run_id": "%s"}' % rid})
        if stop:
            c.execute(text("INSERT INTO code_task_stop_requests (run_id, project_id, actor, reason, "
                           "phase) VALUES (:i, :p, 'usr_ss', 'stop it', 'implement')"),
                      {"i": rid, "p": PROJECT})
    return rid, jid


def _state(engine, rid: str, jid: str) -> tuple[str, str, bool]:
    from sqlalchemy import text

    with engine.begin() as c:
        run = c.execute(text("SELECT status FROM code_task_runs WHERE id = :i"), {"i": rid}).scalar()
        job = c.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": jid}).scalar()
        honoured = c.execute(text("SELECT honoured_at IS NOT NULL FROM code_task_stop_requests "
                                  "WHERE run_id = :i"), {"i": rid}).scalar()
    return run, job, bool(honoured)


def test_the_honour_takes_the_job_row_before_the_run_row_so_a_heartbeat_never_deadlocks(pg):
    """The heartbeat's order: lock the job, then touch the run. The stop waits behind it
    instead of deadlocking with it, and both finish."""
    from sqlalchemy import text

    from boss_engine.services import code_task_service as cts

    rid, jid = _build(pg)
    holding = threading.Event()
    errors: list[BaseException] = []

    def heartbeat() -> None:
        try:
            with pg.begin() as c:
                c.execute(text("SELECT id FROM jobs WHERE id = :j FOR UPDATE"), {"j": jid})
                holding.set()
                time.sleep(1.0)        # the stop starts while the job row is held
                c.execute(text("UPDATE code_task_runs SET updated_at = now() WHERE id = :i"),
                          {"i": rid})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    beat = threading.Thread(target=heartbeat)
    beat.start()
    assert holding.wait(5)
    out = cts.honour_stop_durably(pg, rid, pause_s=0.1)
    beat.join(10)
    assert not errors, f"the heartbeat deadlocked with the stop: {errors[0]}"
    assert out and out["status"] == "cancelled" and out["jobs_cancelled"] == [jid]
    assert _state(pg, rid, jid) == ("cancelled", "cancelled", True)


def test_a_stop_is_honoured_through_lock_timeouts_not_swallowed(pg):
    """The rows busy past the lock timeout: tried again in a fresh transaction until done."""
    from sqlalchemy import create_engine, text

    from boss_engine.services import code_task_service as cts

    impatient = create_engine(PG_URL, future=True,
                              connect_args={"options": "-c lock_timeout=200ms"})
    rid, jid = _build(pg)
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with pg.begin() as c:
            c.execute(text("SELECT id FROM jobs WHERE id = :j FOR UPDATE"), {"j": jid})
            holding.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(5)
    threading.Timer(0.8, release.set).start()
    try:
        out = cts.honour_stop_durably(impatient, rid, attempts=8, pause_s=0.1)
    finally:
        release.set()
        holder.join(10)
        impatient.dispose()
    assert out and out["status"] == "cancelled"
    assert _state(pg, rid, jid) == ("cancelled", "cancelled", True)


def test_a_redelivered_stopped_build_is_finished_never_started_again(pg, monkeypatch):
    """The lease lapsed while the stop could not be written: the next delivery (in another
    process: a second engine) finishes the stop and runs no stage."""
    from sqlalchemy import create_engine

    from boss_engine.services import code_task_service as cts
    from boss_engine.services import run_liveness

    rid, jid = _build(pg)
    other = create_engine(PG_URL, future=True)       # the build host that gets the redelivery
    monkeypatch.setattr(run_liveness, "run_once",
                        lambda engine, run_id, execute, on_join=None: execute())

    def must_not_run(*_a, **_k):
        raise AssertionError("a stopped build was started again")

    monkeypatch.setattr(cts, "_run_code_task_once", must_not_run)
    try:
        out = cts.run_code_task(other, None, None, rid)
    finally:
        other.dispose()
    assert out["status"] == "cancelled"
    assert _state(pg, rid, jid) == ("cancelled", "cancelled", True)


def test_the_process_that_executes_a_build_runs_the_stop_watch(pg, monkeypatch):
    """Stop kills mid-stage only where the build's processes live: the executing process."""
    from boss_engine.services import code_task_service as cts
    from boss_engine.services import run_liveness, stop_watch

    rid, _jid = _build(pg, stop=False)
    monkeypatch.setattr(run_liveness, "run_once",
                        lambda engine, run_id, execute, on_join=None: execute())
    monkeypatch.setattr(stop_watch, "_THREAD", None)
    seen: list[bool] = []

    def stage(*_a, **_k):
        seen.append(stop_watch._THREAD is not None and stop_watch._THREAD.is_alive())
        return {"status": "completed", "done": True}

    monkeypatch.setattr(cts, "_run_code_task_once", stage)
    assert cts.run_code_task(pg, None, None, rid)["status"] == "completed"
    assert seen == [True], "the build ran without a stop watch in its process"
