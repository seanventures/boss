"""A build that is still executing keeps its job, however long its step or its host's sleep.

The laptop, 2026-12-27: two overnight builds (crun_f7740690 boss-dogfood, crun_d5d0a6a9
marquee-retail) ended "Every attempt (3 of 3) stopped without reporting back: its worker lost
the lease each time". Neither had failed. The heartbeat thread renewed the 300 s lease every
60 s while the host was awake; the laptop then slept for 30-74 min at a time, Docker's VM froze
with it, and on each wake the lease had run out. Another worker slot reclaimed the job and the
API JOINED the still-live execution ("code_task.redelivery_joined": nothing redone) — but the
reclaim counted an attempt. After the third sleep the next reclaim retired the job, which
cancelled the live build ("claude code agent exited 143").

The rule now: a reclaim (or a reap) of a code.task whose run an API process is still executing
costs no attempt and never retires it; a build nobody executes is taken over and counted, as
before. And a lease is never born expired: a claim frozen mid-transaction by the sleep counts its
TTL from when the row is written, not from before the sleep.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.services import jobs as jobs_module
from boss_engine.services import run_liveness
from boss_engine.services.core import now_utc
from boss_engine.services.jobs import JobLeaseService

from ._ambient_support import eng, make_project, project, purge  # noqa: F401


def _run(c, pid) -> str:
    rid = f"crun_ls_{uuid4().hex[:12]}"
    c.execute(text("INSERT INTO code_task_runs (id, project_id, status, phase, title) "
                   "VALUES (:id, :p, 'running', 'implement', 'Transactional email set')"),
              {"id": rid, "p": pid})
    return rid


def _job(c, pid, run_id, *, attempt=1, max_attempts=3, expired_minutes=6,
         status="running") -> str:
    jid = f"job_ls_{uuid4().hex[:12]}"
    c.execute(text(
        "INSERT INTO jobs (id, project_id, kind, status, payload, attempt, max_attempts, "
        "lease_owner, lease_expires_at, heartbeat_at, on_behalf_of, chain, on_behalf_system) "
        "VALUES (:j, :p, 'code.task', :s, CAST(:pl AS jsonb), :a, :m, 'community-worker-1-s4', "
        ":exp, :exp, 'sys_worker', '[]'::jsonb, true)"),
        {"j": jid, "p": pid, "s": status, "a": attempt, "m": max_attempts,
         "pl": json.dumps({"run_id": run_id}),
         "exp": now_utc() - timedelta(minutes=expired_minutes)})
    return jid


def _expire(eng, jid, minutes=6) -> None:
    with eng.begin() as c:
        c.execute(text("UPDATE jobs SET lease_expires_at = :e WHERE id = :j"),
                  {"e": now_utc() - timedelta(minutes=minutes), "j": jid})


def _claim_ours(eng, worker, jid, ttl=300):
    """Poll as a worker would until our job comes back or the queue is empty (a shared test
    database may hold other leftovers that are claimed first)."""
    for _ in range(15):
        with eng.begin() as c:
            got = JobLeaseService(get_settings()).claim_job(c, worker, ["code.task"], ttl)
        if got is None or got["id"] == jid:
            return got
    return None


def _job_row(eng, jid):
    with eng.begin() as c:
        return c.execute(text("SELECT status, attempt, lease_owner, lease_expires_at, "
                              "last_error FROM jobs WHERE id = :j"), {"j": jid}).mappings().one()


class _LiveBuild:
    """A build executing in THIS API process (run_liveness.run_once holding the run's claim),
    blocked inside one long step until released."""

    def __init__(self, eng, run_id):
        self.release = threading.Event()
        self.entered = threading.Event()

        def execute():
            self.entered.set()
            self.release.wait(60)
            return {"status": "succeeded"}

        self.thread = threading.Thread(
            target=lambda: run_liveness.run_once(eng, run_id, execute), daemon=True)
        self.thread.start()
        assert self.entered.wait(10), "the build never started executing"

    def finish(self):
        self.release.set()
        self.thread.join(15)


def _cleanup(eng, pid):
    with eng.begin() as c:
        c.execute(text("DELETE FROM deadletters WHERE project_id = :p"), {"p": pid})
        c.execute(text("DELETE FROM jobs WHERE project_id = :p"), {"p": pid})
    purge(eng, pid)


def test_a_step_longer_than_the_ttl_keeps_its_lease_while_its_worker_heartbeats(eng, project):  # noqa: F811
    """The step blocks (in its own thread) for longer than the TTL; the heartbeat, independent of
    it, renews the lease and no competing slot can take the job."""
    with eng.begin() as c:
        rid = _run(c, project)
        # Expired, nobody executing: a plain takeover (a reclaim is never held for host room).
        jid = _job(c, project, rid, attempt=1)
    service = JobLeaseService(get_settings())
    ttl = 3
    try:
        leased = _claim_ours(eng, "worker-a", jid, ttl=ttl)
        assert leased and leased["id"] == jid and leased["attempt"] == 2
        build = _LiveBuild(eng, rid)
        try:
            started = time.monotonic()
            while time.monotonic() - started < ttl * 2.5:     # the step outlives the TTL
                with eng.begin() as c:
                    service.heartbeat(c, "worker-a", jid, leased["lease_token"], ttl)
                assert _claim_ours(eng, "worker-b", jid, ttl=ttl) is None, \
                    "a heartbeating lease was taken by another slot"
                time.sleep(1)
        finally:
            build.finish()
        row = _job_row(eng, jid)
        assert row["lease_owner"] == "worker-a" and row["attempt"] == 2
    finally:
        _cleanup(eng, project)


def test_every_wake_from_a_sleep_rejoins_a_live_build_without_spending_an_attempt(eng, project):  # noqa: F811
    """Five lid closes, each longer than the lease: the build is still executing every time, so
    every reclaim joins it, the attempt stays put and nothing is deadlettered."""
    with eng.begin() as c:
        rid = _run(c, project)
        jid = _job(c, project, rid, attempt=3, max_attempts=3)
    build = _LiveBuild(eng, rid)
    try:
        for wake in range(5):
            _expire(eng, jid, minutes=67)
            got = _claim_ours(eng, f"community-worker-1-s{wake + 1}", jid)
            assert got is not None and got["id"] == jid, f"wake {wake}: the live build lost its job"
            assert got["attempt"] == 3, "a lease that lapsed while the host slept cost an attempt"
            row = _job_row(eng, jid)
            assert row["status"] == "leased"
        with eng.begin() as c:
            said = c.execute(text("SELECT data FROM events WHERE entity_id = :j AND "
                                  "event_type = 'job.lease_reclaimed' ORDER BY created_at DESC "
                                  "LIMIT 1"), {"j": jid}).scalar()
            run_status = c.execute(text("SELECT status FROM code_task_runs WHERE id = :r"),
                                   {"r": rid}).scalar()
        assert said["still_executing"] is True and said["attempt_not_counted"] is True
        assert run_status == "running"
    finally:
        build.finish()
        _cleanup(eng, project)


def test_a_dead_builds_lease_is_taken_over_counted_and_retired_when_spent(eng, project):  # noqa: F811
    """Nobody executes the run any more: the next slot takes the job over (the redelivery
    resumes the run from its checkpoint) and the attempt counts; spent, it ends in words."""
    with eng.begin() as c:
        rid = _run(c, project)
        jid = _job(c, project, rid, attempt=1, max_attempts=3)
    try:
        got = _claim_ours(eng, "community-worker-1-s2", jid)
        assert got is not None and got["attempt"] == 2
        assert _job_row(eng, jid)["lease_owner"] == "community-worker-1-s2"
        _expire(eng, jid)
        got = _claim_ours(eng, "community-worker-1-s3", jid)
        assert got is not None and got["attempt"] == 3
        _expire(eng, jid)
        assert _claim_ours(eng, "community-worker-1-s4", jid) is None
        row = _job_row(eng, jid)
        assert row["status"] == "deadlettered" and row["last_error"]["code"] == "lease_lost"
    finally:
        _cleanup(eng, project)


def test_the_reaper_requeues_a_live_build_whose_lease_lapsed_hours_ago(eng, project):  # noqa: F811
    """A sleep longer than the reap horizon: the build woke with the host. Re-queued without the
    attempt, never retired."""
    with eng.begin() as c:
        rid = _run(c, project)
        jid = _job(c, project, rid, attempt=3, max_attempts=3, expired_minutes=150)
    build = _LiveBuild(eng, rid)
    try:
        with eng.begin() as c:
            JobLeaseService(get_settings()).reap_lost_leases(c)
        row = _job_row(eng, jid)
        assert row["status"] == "queued" and row["attempt"] == 2
    finally:
        build.finish()
        _cleanup(eng, project)


def test_a_claim_frozen_by_a_sleep_is_not_born_expired(eng, project, monkeypatch):  # noqa: F811
    """The claim read its clock, the host slept, and the row was written an hour later: the
    lease still runs a full TTL from the write."""
    with eng.begin() as c:
        rid = _run(c, project)
        jid = _job(c, project, rid, attempt=1, max_attempts=3, expired_minutes=90)
        c.execute(text("UPDATE jobs SET run_after = now() - interval '2 hours' WHERE id = :j"),
                  {"j": jid})
    frozen = now_utc() - timedelta(minutes=67)
    monkeypatch.setattr(jobs_module, "now_utc", lambda: frozen)
    try:
        got = _claim_ours(eng, "community-worker-1-s1", jid, ttl=300)
        assert got is not None
        with eng.begin() as c:
            left = c.execute(text("SELECT EXTRACT(EPOCH FROM lease_expires_at - clock_timestamp()) "
                                  "FROM jobs WHERE id = :j"), {"j": jid}).scalar()
        assert float(left) > 250, "the lease was born expired: a second slot would reclaim it"
    finally:
        _cleanup(eng, project)
