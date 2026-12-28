"""Background jobs are safe with several API worker processes (BOSSAPP-1643, 2026-12-10).

With one process the API's background jobs assumed they were alone. With N worker processes:
the reaper ended every process tree on its node not live IN ITS OWN MEMORY (its siblings' builds,
every minute); the boot sweep failed every deployment in flight whenever any worker started; the
doctor and the local supervisor ran N times; N applies of the schema raced; and only one process
could bind the preview port while the others were told to serve it.

Each test here runs real separate processes (apps/api/tests/api_process_child.py: spawned, own
pid, own api_processes heartbeat) against the run's database:

  * one holder per job lease at a time, and another takes over when it stops;
  * the reaper leaves a live sibling's tree and directory alone, and ends them once that sibling
    is gone (a crash is seen at once on the same node: its pid is gone);
  * the orphaned-deployment sweep fails only deployments whose executing process is gone;
  * two concurrent schema applies never overlap;
  * exactly one process serves the preview origin, and another takes over when it stops.

Real Postgres; no model, no network beyond loopback.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import signal
import socket
import threading
import time
import uuid
from contextlib import contextmanager

from sqlalchemy import text

from apps.api.tests import api_process_child
from boss_engine.services import api_processes, owned_process, resource_reaper

PROJECT = "boss-dogfood"


@contextmanager
def api_workers(n: int):
    """`n` stand-in API worker processes; yields [(process, commands, answers)]."""
    ctx = mp.get_context("spawn")
    workers = []
    for _ in range(n):
        commands, answers = ctx.Queue(), ctx.Queue()
        proc = ctx.Process(target=api_process_child.worker, args=(commands, answers), daemon=True)
        proc.start()
        workers.append((proc, commands, answers))
    try:
        yield workers
    finally:
        for proc, commands, _ in workers:
            if proc.is_alive():
                proc.kill()
            proc.join(timeout=10)


def ask(worker, *cmd, timeout: float = 120):
    _, commands, answers = worker
    commands.put(cmd)
    got = answers.get(timeout=timeout)
    assert not (isinstance(got, str) and got.startswith("error:")), got
    return got


def kill(worker) -> None:
    proc = worker[0]
    os.kill(proc.pid, signal.SIGKILL)
    proc.join(timeout=10)
    assert not proc.is_alive()


# ── one holder per job ───────────────────────────────────────────────────────────────────────

def test_one_process_holds_a_job_at_a_time_and_another_takes_over(engine):
    family = f"test.job.{uuid.uuid4().hex[:8]}"
    with api_workers(3) as workers:
        for _ in range(3):
            held = [ask(w, "holds", family, 4) for w in workers]
            assert held.count(True) == 1, held
        holder = workers[held.index(True)]
        kill(holder)            # dies holding it: nobody renews
        rest = [w for w in workers if w is not holder]
        assert [ask(w, "holds", family, 4) for w in rest].count(True) == 0, \
            "the lease is the dead holder's until its ttl ends"
        time.sleep(4.5)
        took = [ask(w, "holds", family, 4) for w in rest]
        assert took.count(True) == 1, took
        again = [ask(w, "holds", family, 4) for w in rest]
        assert again == took, "the new holder keeps it while it renews"


def test_the_shared_jobs_each_name_their_lease():
    from apps.api.app import local_supervisor
    from boss_engine.services import system_doctor

    families = {resource_reaper.LEADER_FAMILY, system_doctor.LEADER_FAMILY,
                local_supervisor.LEADER_FAMILY}
    assert len(families) == 3 and all(f.startswith("api.") for f in families)


# ── the reaper never ends a live sibling's work ──────────────────────────────────────────────

def _backdate(engine, row_id: str) -> None:
    with engine.begin() as c:
        c.execute(text("UPDATE owned_resources SET created_at = now() - interval '5 minutes' "
                       "WHERE id = :i"), {"i": row_id})


def _open(engine, row_id: str) -> bool:
    with engine.connect() as c:
        return c.execute(text("SELECT released_at IS NULL FROM owned_resources WHERE id = :i"),
                         {"i": row_id}).scalar()


def test_the_reaper_leaves_a_live_siblings_tree_and_ends_it_once_the_sibling_is_gone(
        engine, monkeypatch):
    ended: list[str] = []
    monkeypatch.setattr(owned_process, "terminate_tree",
                        lambda pgid, token=None, **_: ended.append(token))
    token = f"tok{uuid.uuid4().hex[:12]}"
    with api_workers(1) as (sibling,):
        row = ask(sibling, "own_tree", f"token:{token}")
        assert row
        _backdate(engine, row)
        report = resource_reaper.reap_processes(engine, ledger=True)
        assert token not in ended and _open(engine, row), "a live sibling's build is left alone"
        assert report["siblings_kept"] >= 1
        kill(sibling)           # a crash: no goodbye, its heartbeat still fresh
        resource_reaper.reap_processes(engine, ledger=True)
    assert token in ended, "its tree is ended: the pid is gone on this node"
    assert not _open(engine, row)


def test_only_the_reapers_holder_runs_the_shared_passes(engine, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(resource_reaper, "reap_dirs", lambda **_: calls.append("dirs") or {})
    monkeypatch.setattr(resource_reaper, "reap_jobs", lambda *a, **k: calls.append("jobs") or {})
    follower = resource_reaper.tick(engine, None, lead=False)
    assert follower["leader"] is False and "processes" in follower and calls == []
    resource_reaper.tick(engine, None, lead=True)
    assert {"dirs", "jobs"} <= set(calls)


def test_a_live_siblings_directory_is_claimed(engine, tmp_path):
    from boss_engine.services.resource_ledger import claimed_dirs

    old = tmp_path / "boss-agent-code-sibling"
    old.mkdir()
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    with api_workers(1) as (sibling,):
        assert ask(sibling, "own_dir", str(old))
        assert str(old) in claimed_dirs(engine)
        assert str(old) not in claimed_dirs(), "it is not THIS process's claim"
        kept = resource_reaper.reap_dirs(tmp=tmp_path, engine=engine)
        assert old.exists() and kept["removed"] == 0
        kill(sibling)
        assert str(old) not in claimed_dirs(engine)
        gone = resource_reaper.reap_dirs(tmp=tmp_path, engine=engine)
    assert not old.exists() and gone["removed"] == 1


# ── deployments: only an executor that is gone ───────────────────────────────────────────────

def _deployment(engine, *, status: str = "running", minutes_old: int = 0,
                executor: str | None = None) -> str:
    dep, tgt = f"deprun_mw{uuid.uuid4().hex[:8]}", f"deptgt_mw{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, "
            "target_kind, target_ref, status, created_by) VALUES (:i, :p, :a, 'example/app', "
            "'staging', 'ssh', 'root@203.0.113.25', 'active', 'ceo')"),
            {"i": tgt, "p": PROJECT, "a": tgt})
        c.execute(text(
            "INSERT INTO deployment_runs (id, project_id, deployment_target_id, app_name, "
            "environment, repo, target_kind, target_ref, status, created_by, executor_process, "
            "created_at, updated_at) VALUES (:i, :p, :t, 'mw', 'staging', 'example/app', 'ssh', "
            "'root@203.0.113.25', :s, 'ceo', :e, now() - make_interval(mins => :m), "
            "now() - make_interval(mins => :m))"),
            {"i": dep, "p": PROJECT, "t": tgt, "s": status, "e": executor, "m": minutes_old})
    return dep


def _status(engine, dep: str) -> str:
    with engine.connect() as c:
        return c.execute(text("SELECT status FROM deployment_runs WHERE id = :i"),
                         {"i": dep}).scalar()


def test_a_worker_starting_never_fails_a_siblings_deploy_in_flight(engine, monkeypatch):
    from boss_engine.services.delivery_pipeline import fail_orphaned_deployments

    monkeypatch.setattr(api_processes, "settled", lambda: True)   # this process beat long enough

    with api_workers(1) as (sibling,):
        live = _deployment(engine, minutes_old=10)
        assert ask(sibling, "stamp_deploy", live)
        gone = _deployment(engine, minutes_old=10, executor="otherhost:boot:4242:deadbeef")
        unowned_old = _deployment(engine, status="created", minutes_old=10)
        unowned_new = _deployment(engine, status="created", minutes_old=0)
        fail_orphaned_deployments(engine)                    # this process boots
        assert _status(engine, live) == "running", "the sibling is executing it"
        assert _status(engine, gone) == "failed", "its executor never beat: gone"
        assert _status(engine, unowned_old) == "failed", "never started, abandoned"
        assert _status(engine, unowned_new) == "created", "inserted a moment ago: may start yet"
        kill(sibling)
        fail_orphaned_deployments(engine, at_boot=False)     # the reaper's minute
        assert _status(engine, live) == "failed", "its executor crashed: abandoned"
        assert _status(engine, unowned_new) == "created", "the minute sweep never guesses"


def test_execute_deployment_records_its_executor_only_in_an_api_process(monkeypatch):
    """Static: the stamp is in execute_deployment and only for a registered (beating) process."""
    import inspect

    from boss_engine.services import delivery_pipeline

    source = inspect.getsource(delivery_pipeline.execute_deployment)
    assert "executor_process" in source and "registered()" in source
    assert not api_processes.registered(), "a test process does not beat"


# ── one schema apply at a time ───────────────────────────────────────────────────────────────

def test_two_schema_applies_never_overlap(engine, monkeypatch):
    """The second apply waits on the first's session lock (db.SCHEMA_APPLY_LOCK_KEY)."""
    from boss_engine import db

    with engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": db.SCHEMA_APPLY_LOCK_KEY})
        holder.commit()
        done = threading.Event()
        started = time.monotonic()

        def apply() -> None:
            db.ensure_schema(engine)
            done.set()
        t = threading.Thread(target=apply, daemon=True)
        t.start()
        assert not done.wait(3), "an apply ran while another held the lock"
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": db.SCHEMA_APPLY_LOCK_KEY})
        holder.commit()
        assert done.wait(300), "it runs once the first apply is done"
    assert time.monotonic() - started >= 3
    with engine.connect() as c:
        held = c.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                              "AND ((classid::bigint << 32) | objid::bigint) = :k"),
                         {"k": db.SCHEMA_APPLY_LOCK_KEY}).scalar()
    assert held == 0, "the apply let its lock go"


# ── exactly one process serves the preview origin ───────────────────────────────────────────

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _preview_child(port: int, started) -> None:
    import asyncio

    from apps.api.app.preview_origin import serve_preview_origin

    async def main() -> None:
        await serve_preview_origin("127.0.0.1", port, retry_seconds=0.5)
        started.set()
        await asyncio.sleep(3600)
    asyncio.run(main())


def _listeners(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def test_one_api_process_serves_the_preview_origin_and_another_takes_over():
    from apps.api.app.preview_origin import port_free

    port = _free_port()
    ctx = mp.get_context("spawn")
    procs = []
    try:
        for _ in range(3):
            started = ctx.Event()
            p = ctx.Process(target=_preview_child, args=(port, started), daemon=True)
            p.start()
            assert started.wait(120)
            procs.append(p)
        deadline = time.monotonic() + 30
        while not _listeners(port) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert _listeners(port), "one of them serves"
        assert not port_free("127.0.0.1", port)
        # Which one? The one holding the port: kill each in turn until it is free, then check
        # that a survivor takes it.
        for p in list(procs):
            os.kill(p.pid, signal.SIGKILL)
            p.join(timeout=10)
            procs.remove(p)
            if procs:
                deadline = time.monotonic() + 15
                while not _listeners(port) and time.monotonic() < deadline:
                    time.sleep(0.2)
                assert _listeners(port), "a surviving process took the preview port over"
    finally:
        for p in procs:
            p.kill()
            p.join(timeout=10)
    assert port_free("127.0.0.1", port)


def test_the_heartbeat_says_who_is_alive(engine):
    with api_workers(2) as workers:
        ids = [ask(w, "id") for w in workers]
        with engine.connect() as c:
            live = api_processes.live_ids(c)
        assert set(ids) <= live.fresh and all(api_processes.is_alive(i, live) for i in ids)
        assert ask(workers[0], "stop")
        workers[0][0].join(timeout=10)
        kill(workers[1])
        with engine.connect() as c:
            live = api_processes.live_ids(c)
        assert ids[0] not in live, "a process that stops says so"
        assert not api_processes.is_alive(ids[1], live), "a crashed one is dead: its pid is gone"
    assert api_processes.parse(ids[1])[1] is not None


# ── a stale beat is not a death (#520 review) ───────────────────────────────────────────────

def _stale(engine, process_id: str) -> None:
    """What a database outage (or a starved pool) leaves: the process's beat ten minutes old."""
    with engine.begin() as c:
        c.execute(text("UPDATE api_processes SET heartbeat_at = now() - interval '10 minutes' "
                       "WHERE process_id = :i"), {"i": process_id})


def test_a_live_process_on_this_node_is_alive_whatever_its_beat_says(engine):
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        _stale(engine, sid)
        with engine.connect() as c:
            live = api_processes.live_ids(c)
        assert sid not in live.fresh, "its beat is stale"
        assert api_processes.is_alive(sid, live), "but its pid runs on this node: alive"


def test_a_reused_pid_is_another_process(engine):
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        with engine.begin() as c:
            c.execute(text("UPDATE api_processes SET pid_start = 'another start' "
                           "WHERE process_id = :i"), {"i": sid})
        with engine.connect() as c:
            live = api_processes.live_ids(c)
        assert not api_processes.is_alive(sid, live), "same pid, another start: not that process"


def test_after_a_database_outage_no_siblings_build_is_killed_and_no_deploy_failed(
        engine, monkeypatch):
    """Through an outage longer than STALE_SECONDS every beat failed. On recovery this process
    (the leader) runs its first tick before the siblings' next beat: a sibling on this node is
    alive by its pid, and one on another node by the rule that a leader just back calls nobody
    dead on a stale beat until its own beat has been fresh for STALE_SECONDS."""
    from boss_engine.services.delivery_pipeline import fail_orphaned_deployments

    ended: list[str] = []
    monkeypatch.setattr(owned_process, "terminate_tree",
                        lambda pgid, token=None, **_: ended.append(token))
    elsewhere = f"othernode:{uuid.uuid4().hex[:8]}:4242:{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO api_processes (process_id, node, pid, pid_start) "
                       "VALUES (:i, 'othernode', 4242, 'x')"), {"i": elsewhere})
    token = f"tok{uuid.uuid4().hex[:12]}"
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        row = ask(sibling, "own_tree", f"token:{token}")
        _backdate(engine, row)
        here_deploy = _deployment(engine, minutes_old=10)
        ask(sibling, "stamp_deploy", here_deploy)
        there_deploy = _deployment(engine, minutes_old=10, executor=elsewhere)
        _stale(engine, sid)
        _stale(engine, elsewhere)
        # The outage: this process's own beats failed too; it has just beaten again.
        api_processes._beat_failed()  # noqa: SLF001
        api_processes._beat_succeeded()  # noqa: SLF001
        assert not api_processes.settled()
        resource_reaper.reap_processes(engine, ledger=True)
        fail_orphaned_deployments(engine, at_boot=False)
        assert token not in ended and _open(engine, row), "the sibling's build runs on"
        assert _status(engine, here_deploy) == "running"
        assert _status(engine, there_deploy) == "running", "no verdict on a stale beat yet"
        # STALE_SECONDS of fresh beats later: the other node's process never beat again.
        monkeypatch.setattr(api_processes, "settled", lambda: True)
        fail_orphaned_deployments(engine, at_boot=False)
        assert _status(engine, there_deploy) == "failed"
        assert _status(engine, here_deploy) == "running", "the live sibling's never is"
    api_processes._beat_failed()  # noqa: SLF001


def test_the_heartbeat_has_a_connection_of_its_own():
    import inspect

    source = inspect.getsource(api_processes.start)
    assert "_own_engine(engine)" in source and "beat(own)" in source
    assert "pool_shape(1, 0)" in inspect.getsource(api_processes._own_engine)  # noqa: SLF001


# ── the skill-source sync runs on one process per cycle (BOSSAPP-1642 #536 review) ──────────────

def skill_tick_in_sibling(engine, marker_dir: str) -> bool:
    """Runs IN THE SIBLING: one sync cycle; the sync itself only records that it ran."""
    import os
    from pathlib import Path

    from boss_engine.services import skill_sources

    skill_sources.sync_due = lambda *_a, **_k: Path(marker_dir, f"synced-{os.getpid()}").write_text("1")
    return skill_sources.tick(engine, None, minutes=360, lease_s=30)


def test_one_process_syncs_the_skill_sources_per_cycle(engine, tmp_path):
    from boss_engine.services import skill_sources

    with engine.begin() as c:                       # nobody holds the sync's lease yet
        c.execute(text("DELETE FROM ha_scheduler_leases WHERE family = :f"),
                  {"f": skill_sources.SYNC_LEASE})
    with api_workers(3) as workers:
        ran = [ask(w, "call", f"{__name__}:skill_tick_in_sibling", str(tmp_path)) for w in workers]
        again = [ask(w, "call", f"{__name__}:skill_tick_in_sibling", str(tmp_path)) for w in workers]
    assert sum(ran) == 1 and sum(again) == 1, (ran, again)
    assert len(list(tmp_path.glob("synced-*"))) == 1, "the same holder syncs each cycle"
