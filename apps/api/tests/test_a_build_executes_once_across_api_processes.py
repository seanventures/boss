"""A build executes once across every API process (BOSSAPP-1642, 2026-12-10).

`run_liveness._EXECUTING` was the answer to "is this run executing?" and it lived in one
process's memory. With N API workers a redelivered `code.task` job lands on any of them: a
sibling that did not know started a second pipeline for the same run, and the second
pipeline's cleanup ends every process the run owns, the first one's live agent included
(crun_1839849d, "claude code agent exited 143").

The claim is now a row: code_task_runs.executor_process, taken under the run's row lock. Real
separate processes (api_process_child: spawned, own pid, own api_processes heartbeat):

  * two processes delivered the same run at once: one executes, the other joins it and gets
    its answer;
  * the executing process dies mid-run: the waiting sibling takes the claim and executes it;
  * every check of "is it executing" (executing_now, the remedies' guard) sees a sibling's
    execution, and stops seeing it once that sibling is gone.

Real Postgres; no model, no network beyond loopback.
"""
from __future__ import annotations

import time
import uuid

from sqlalchemy import text

from apps.api.tests.test_background_jobs_run_once_across_api_processes import (
    PROJECT,
    api_workers,
    ask,
    kill,
)
from boss_engine.services import api_processes, run_liveness


def _run(engine) -> str:
    run_id = f"crun_mw{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, phase) "
                       "VALUES (:i, :p, 'multi-worker build', 'running', 'implement')"),
                  {"i": run_id, "p": PROJECT})
    return run_id


def _executor(engine, run_id: str):
    with engine.connect() as c:
        return c.execute(text("SELECT executor_process FROM code_task_runs WHERE id = :i"),
                         {"i": run_id}).scalar()


def _wait(predicate, seconds: float = 60.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def _send(worker, *cmd) -> None:
    worker[1].put(cmd)


def execute_in_sibling(engine, run_id: str, folder: str):
    """Runs IN THE SIBLING (api_process_child "call"): run_once for the run; the execution writes
    <folder>/ran-<pid>, waits for <folder>/release and answers {"by": its process id}."""
    import os
    from pathlib import Path

    run_liveness.JOIN_POLL_SECONDS = 0.2

    def execute() -> dict:
        (Path(folder) / f"ran-{os.getpid()}").write_text(api_processes.current_id())
        while not (Path(folder) / "release").exists():
            time.sleep(0.05)
        return {"by": api_processes.current_id()}

    return run_liveness.run_once(engine, run_id, execute)


EXECUTE = f"{__name__}:execute_in_sibling"


def _answer(worker, timeout: float = 120):
    got = worker[2].get(timeout=timeout)
    assert not (isinstance(got, str) and got.startswith("error:")), got
    return got


def test_two_processes_delivered_one_run_execute_it_once(engine, tmp_path):
    run_id = _run(engine)
    with api_workers(2) as (a, b):
        a_id, b_id = ask(a, "id"), ask(b, "id")
        _send(a, "call", EXECUTE, run_id, str(tmp_path))
        _wait(lambda: _executor(engine, run_id) == a_id)
        _send(b, "call", EXECUTE, run_id, str(tmp_path))      # the redelivery, on the sibling
        time.sleep(1.5)
        with engine.connect() as c:
            assert run_liveness.executing(c, run_id), "a sibling's execution is executing"
            assert run_liveness.executing_now(c, run_id)
        (tmp_path / "release").write_text("go")
        answers = [_answer(a), _answer(b)]
    ran = sorted(p.name for p in tmp_path.glob("ran-*"))
    assert len(ran) == 1, f"executed {len(ran)} times: {ran}"
    assert answers == [{"by": a_id}, {"by": a_id}], "the joiner returns the execution's answer"
    assert b_id != a_id
    assert _executor(engine, run_id) is None, "the claim is released when it ends"


def test_a_sibling_takes_over_a_run_whose_executor_died(engine, tmp_path):
    run_id = _run(engine)
    with api_workers(2) as (a, b):
        a_id, b_id = ask(a, "id"), ask(b, "id")
        _send(a, "call", EXECUTE, run_id, str(tmp_path))
        _wait(lambda: _executor(engine, run_id) == a_id)
        _send(b, "call", EXECUTE, run_id, str(tmp_path))
        time.sleep(1.0)
        assert len(list(tmp_path.glob("ran-*"))) == 1, "B waits while A lives"
        kill(a)                                            # A crashes mid-build
        with engine.connect() as c:
            assert run_liveness.executor_of(c, run_id) in (None, b_id), "a dead owner executes nothing"
        _wait(lambda: _executor(engine, run_id) == b_id)
        (tmp_path / "release").write_text("go")
        assert _answer(b) == {"by": b_id}
    assert len(list(tmp_path.glob("ran-*"))) == 2, "A's attempt, then B's takeover"


def test_a_claim_left_by_a_dead_process_is_not_executing(engine):
    run_id = _run(engine)
    with engine.begin() as c:
        c.execute(text("UPDATE code_task_runs SET executor_process = :p WHERE id = :i"),
                  {"p": "nohost:4242:deadbeef", "i": run_id})
    with engine.connect() as c:
        live = api_processes.live_ids(c)
        assert not api_processes.is_alive("nohost:4242:deadbeef", live) or not live.settled
    # The same node, a pid that does not exist: dead at once, whatever the window says.
    from boss_engine.services.resource_ledger import node_id

    gone = f"{node_id()}:999999:deadbeef"
    with engine.begin() as c:
        c.execute(text("UPDATE code_task_runs SET executor_process = :p WHERE id = :i"),
                  {"p": gone, "i": run_id})
    with engine.connect() as c:
        assert not run_liveness.executing(c, run_id)
    ran = []
    assert run_liveness.run_once(engine, run_id, lambda: ran.append(1) or {"ok": True}) == {"ok": True}
    assert ran == [1] and _executor(engine, run_id) is None


def test_the_claim_is_the_only_answer_to_is_it_executing():
    """Static: nothing outside this process's own waiters is kept in memory, and every reader
    asks the row."""
    import inspect

    src = inspect.getsource(run_liveness)
    assert "_EXECUTING" not in src
    assert "executor_process" in inspect.getsource(run_liveness._claim)
    assert "executing(connection, run_id)" in inspect.getsource(run_liveness.executing_now)



# ── review round 3: a release that failed, a claim that went stale ──────────────────────────────

def test_a_failed_release_is_retried_and_never_wedges_the_run(engine, monkeypatch):
    run_id = _run(engine)
    real = run_liveness._release_once
    calls = {"n": 0}

    def blip(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("database blip")
        return real(*args)

    monkeypatch.setattr(run_liveness, "_release_once", blip)
    monkeypatch.setattr(run_liveness, "RELEASE_RETRY_SECONDS", 0.05)
    assert run_liveness.run_once(engine, run_id, lambda: {"ok": True}) == {"ok": True}
    _wait(lambda: _executor(engine, run_id) is None, 15)
    assert calls["n"] >= 2
    with engine.connect() as c:
        assert not run_liveness.executing(c, run_id)
    ran = []
    assert run_liveness.run_once(engine, run_id, lambda: ran.append(1) or {"again": 1}) == {"again": 1}
    assert ran == [1], "a new delivery executes, nobody waits for ever"


def test_a_stale_heartbeat_never_frees_the_claim_of_a_live_process(engine):
    """Review round 4: a 10-minute outage left executor_since old while the build still ran; the
    claim went to a second executor. Only a dead owner frees a claim."""
    run_id = _run(engine)
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        with engine.begin() as c:            # its heartbeat stopped an hour ago (an outage)
            c.execute(text("UPDATE code_task_runs SET executor_process = :p, "
                           "executor_since = now() - interval '1 hour' WHERE id = :i"),
                      {"p": sid, "i": run_id})
        with engine.connect() as c:
            assert run_liveness.executor_of(c, run_id) == sid, "a live owner still executes it"
        assert run_liveness._claim(engine, run_id) == ("other", sid), "never claimed over it"
        kill(sibling)
    assert run_liveness._claim(engine, run_id)[0] == "mine", "its owner is dead: free"


def test_an_ended_run_is_released_with_its_status_never_run_again(engine, monkeypatch):
    """Review round 4: between status=completed and the release, a waiter claimed the run and
    executed it a second time. An ended run is released."""
    monkeypatch.setattr(run_liveness, "JOIN_POLL_SECONDS", 0.05)
    run_id = _run(engine)
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        with engine.begin() as c:            # completed; the release has not landed yet
            c.execute(text("UPDATE code_task_runs SET executor_process = :p, executor_since = now(), "
                           "status = 'completed' WHERE id = :i"), {"p": sid, "i": run_id})
        with engine.connect() as c:
            assert not run_liveness.executing(c, run_id), "an ended run executes nothing"
        ran: list[int] = []
        got = run_liveness.run_once(engine, run_id, lambda: ran.append(1) or {"again": True})
    assert ran == [], "never executed a second time"
    assert got == {"status": "completed", "done": True}


def test_a_lost_claim_is_said_loudly(engine, monkeypatch):
    import threading

    monkeypatch.setattr(run_liveness, "EXECUTOR_BEAT_SECONDS", 0.1)
    run_id = _run(engine)
    taken, release = threading.Event(), threading.Event()

    def execute():
        taken.set()
        release.wait(10)
        return {"ok": True}

    t = threading.Thread(target=lambda: run_liveness.run_once(engine, run_id, execute))
    t.start()
    assert taken.wait(10)
    with engine.begin() as c:                # someone else now holds it
        c.execute(text("UPDATE code_task_runs SET executor_process = 'elsewhere:1:x' WHERE id = :i"),
                  {"i": run_id})

    def said() -> bool:
        with engine.connect() as c:
            return bool(c.execute(text("SELECT count(*) FROM events WHERE entity_id = :i AND "
                                       "event_type = 'code_task.executor_claim_lost'"),
                                  {"i": run_id}).scalar())

    _wait(said, 10)
    release.set()
    t.join(10)
    assert _executor(engine, run_id) == "elsewhere:1:x", "our release never clears another's claim"


def test_the_database_claim_never_runs_under_the_process_lock():
    import inspect

    body = inspect.getsource(run_liveness.run_once)
    assert "_run_lock(run_id)" in body
    claim_at = body.index("_claim(engine, run_id)")
    # the only _LOCK blocks before the claim are closed before it is made
    assert body.rfind("with _run_lock(run_id):", 0, claim_at) != -1


# ── review round 5: a lost claim stops the execution (a takeover from another node) ─────────────

def test_another_node_takes_a_run_whose_executor_it_judged_dead(engine, monkeypatch):
    """The settled leader on node A sees node B's process silent past the window (its beat is
    stale): B is dead to it, and A claims the run."""
    run_id = _run(engine)
    b = "nodeB:4242:deadbeef"                             # another node: no pid to look at
    with engine.begin() as c:
        c.execute(text("INSERT INTO api_processes (process_id, node, pid, heartbeat_at) VALUES "
                       "(:p, 'nodeB', 4242, now() - interval '10 minutes') "
                       "ON CONFLICT (process_id) DO NOTHING"), {"p": b})
        c.execute(text("UPDATE code_task_runs SET executor_process = :p, executor_since = now() "
                       "WHERE id = :i"), {"p": b, "i": run_id})
    monkeypatch.setattr(api_processes, "settled", lambda: False)
    assert run_liveness._claim(engine, run_id)[0] == "other", "not settled: nobody is declared dead"
    monkeypatch.setattr(api_processes, "settled", lambda: True)
    assert run_liveness._claim(engine, run_id) == ("mine", None), "settled: B's stale beat is dead"


def test_a_lost_claim_stops_the_agent_and_writes_nothing_more(engine, monkeypatch, tmp_path):
    """The other half: B, the cut-off executor, finds its claim gone when its beat comes back.
    It ends its agent, refuses every write of the execution, and never touches A's claim or
    answer; only A's result lands."""
    import subprocess
    import sys
    import threading

    from boss_engine.services import owned_process

    monkeypatch.setattr(run_liveness, "EXECUTOR_BEAT_SECONDS", 30.0)   # the FENCE sees it first
    run_id = _run(engine)
    started, out = threading.Event(), {}

    def execute():
        agent = owned_process.popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    owner=owned_process.Owner(kind="code_run", id=run_id),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        out["agent"] = agent
        started.set()
        n = 0
        while True:                       # the pipeline keeps writing its progress
            n += 1
            with engine.begin() as c:
                c.execute(text("UPDATE code_task_runs SET phase = :p WHERE id = :i"),
                          {"p": f"b-step-{n}", "i": run_id})
            time.sleep(0.05)

    def deliver():
        try:
            out["answer"] = run_liveness.run_once(engine, run_id, execute)
        except BaseException as error:  # noqa: BLE001 — the test reads it
            out["error"] = error

    t = threading.Thread(target=deliver)
    t.start()
    assert started.wait(10)
    time.sleep(0.3)
    with engine.begin() as c:             # node A claimed it (it judged B dead), as _claim does
        c.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                  {"k": run_liveness._claim_lock_key(run_id)})
        c.execute(text("UPDATE code_task_runs SET executor_process = 'nodeA:1:a', "
                       "phase = 'a-owns-it' WHERE id = :i"), {"i": run_id})
    t.join(15)
    assert not t.is_alive(), "the execution stopped"
    assert isinstance(out.get("error"), run_liveness.ClaimLost), out
    assert out["agent"].poll() is not None, "its agent was stopped"
    with engine.connect() as c:
        row = c.execute(text("SELECT phase, executor_process FROM code_task_runs WHERE id = :i"),
                        {"i": run_id}).one()
    assert tuple(row) == ("a-owns-it", "nodeA:1:a"), "nothing of B's landed after the takeover"
    time.sleep(0.5)
    with engine.connect() as c:
        assert c.execute(text("SELECT phase FROM code_task_runs WHERE id = :i"),
                         {"i": run_id}).scalar() == "a-owns-it"
        assert c.execute(text("SELECT count(*) FROM events WHERE entity_id = :i AND "
                              "event_type = 'code_task.executor_claim_lost'"),
                         {"i": run_id}).scalar() == 1, "said once, on the run"
    assert not run_liveness.claim_lost(run_id), "nothing of it is kept once it unwound"


def test_run_code_task_answers_claim_lost_and_records_no_crash():
    import inspect

    from boss_engine.services import code_task_service

    body = inspect.getsource(code_task_service.run_code_task)
    assert "except run_liveness.ClaimLost" in body and '"claim_lost"' in body


# ── review round 7 ──────────────────────────────────────────────────────────────────────────────

def test_writes_are_told_apart_from_reads():
    w = run_liveness._is_write
    assert w("WITH moved AS (UPDATE code_task_runs SET phase = 'x' RETURNING id) SELECT * FROM moved", None)
    assert w("/* note */ -- why\n  UPDATE code_task_runs SET phase = 'x'", None)
    assert w("INSERT INTO events VALUES (1)", None) and w("DELETE FROM jobs", None)
    assert w("SELECT pg_notify('c', 'n')", None)
    assert not w("SELECT phase FROM code_task_runs WHERE note = 'update this'", None)
    assert not w("WITH last AS (SELECT 1) SELECT * FROM last", None)
    assert not w("SET LOCAL lock_timeout = '2s'", None)


def hold_a_transaction_in_sibling(engine, run_id: str, folder: str) -> dict:
    """Runs IN THE SIBLING: execute the run, holding one transaction of the execution open (its
    shared claim lock) until <folder>/release exists."""
    from pathlib import Path

    def execute():
        with engine.begin() as c:
            c.execute(text("UPDATE code_task_runs SET phase = 'long-turn' WHERE id = :i"),
                      {"i": run_id})
            (Path(folder) / "holding").write_text("1")
            while not (Path(folder) / "release").exists():
                time.sleep(0.05)
        return {"ok": True}

    return run_liveness.run_once(engine, run_id, execute)


def test_a_delivery_during_a_long_execution_transaction_neither_waits_nor_fails(engine, tmp_path):
    """Review round 7: _claim took the claim lock EXCLUSIVE on every delivery, so a redelivery
    queued behind the execution's open transaction (and held up its next ones) for up to the
    lock timeout, then failed. A live owner's run takes no lock now."""
    run_id = _run(engine)
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        _send(sibling, "call", f"{__name__}:hold_a_transaction_in_sibling", run_id, str(tmp_path))
        _wait(lambda: (tmp_path / "holding").exists())
        began = time.monotonic()
        assert run_liveness._claim(engine, run_id) == ("other", sid)
        assert time.monotonic() - began < 2.0, "the delivery waited on the execution's lock"
        (tmp_path / "release").write_text("go")
        assert _answer(sibling) == {"ok": True}


def test_the_guard_leaves_other_databases_alone(engine, monkeypatch):
    """Review round 7: a build opens an admin engine on `postgres` (self_fix_build); the fence's
    read of code_task_runs failed there. The guard acts on BOSS's own database only."""
    import os

    from sqlalchemy import create_engine

    base = os.environ.get("BOSS_TEST_PG_URL")
    if not base:
        import pytest

        pytest.skip("needs BOSS_TEST_PG_URL")
    run_id = _run(engine)
    admin = create_engine(f"{base}/postgres")
    with run_liveness._LOCK:
        run_liveness._LOST_HERE.add(run_id)
    token = run_liveness._RUN_IN_CONTEXT.set(run_id)
    try:
        run_liveness._install_write_guard()
        with admin.begin() as c:                       # another database: never fenced, never refused
            c.execute(text("CREATE TEMP TABLE boss_guard_probe (i int)"))
            c.execute(text("INSERT INTO boss_guard_probe VALUES (1)"))
        import pytest

        with pytest.raises(run_liveness.ClaimLost):    # BOSS's own: refused
            with engine.begin() as c:
                c.execute(text("UPDATE code_task_runs SET phase = 'x' WHERE id = :i"), {"i": run_id})
    finally:
        run_liveness._RUN_IN_CONTEXT.reset(token)
        with run_liveness._LOCK:
            run_liveness._LOST_HERE.discard(run_id)
        admin.dispose()


def test_an_autocommit_connection_checks_the_claim_before_every_write(engine):
    run_id = _run(engine)
    with engine.begin() as c:
        c.execute(text("UPDATE code_task_runs SET executor_process = :p WHERE id = :i"),
                  {"p": api_processes.current_id(), "i": run_id})
    run_liveness._install_write_guard()
    token = run_liveness._RUN_IN_CONTEXT.set(run_id)
    try:
        auto = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        auto.execute(text("UPDATE code_task_runs SET phase = 'mine-1' WHERE id = :i"), {"i": run_id})
        with engine.begin() as c2:                     # another node takes it
            run_liveness._RUN_IN_CONTEXT.set(None)
            c2.execute(text("UPDATE code_task_runs SET executor_process = 'nodeA:1:a' "
                            "WHERE id = :i"), {"i": run_id})
        run_liveness._RUN_IN_CONTEXT.set(run_id)
        import pytest

        with pytest.raises(run_liveness.ClaimLost):
            auto.execute(text("UPDATE code_task_runs SET phase = 'mine-2' WHERE id = :i"),
                         {"i": run_id})
        auto.close()
    finally:
        run_liveness._RUN_IN_CONTEXT.reset(token)
        time.sleep(0.3)                                # the stop thread it started finishes
        with run_liveness._LOCK:
            run_liveness._LOST_HERE.discard(run_id)
            run_liveness._STOPPING.discard(run_id)
    with engine.connect() as c:
        assert c.execute(text("SELECT phase FROM code_task_runs WHERE id = :i"),
                         {"i": run_id}).scalar() == "mine-1"


def execute_until_taken_in_sibling(engine, run_id: str, folder: str) -> dict:
    """Runs IN THE SIBLING: execute the run (an agent process, progress writes) until the claim
    is taken from it; answer what became of it."""
    import subprocess
    import sys
    from pathlib import Path

    from boss_engine.services import owned_process

    agent = {}

    def execute():
        agent["p"] = owned_process.popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                         owner=owned_process.Owner(kind="code_run", id=run_id),
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (Path(folder) / "running").write_text("1")
        n = 0
        while True:
            n += 1
            with engine.begin() as c:
                c.execute(text("UPDATE code_task_runs SET phase = :p WHERE id = :i"),
                          {"p": f"b-step-{n}", "i": run_id})
            time.sleep(0.05)

    try:
        run_liveness.run_once(engine, run_id, execute)
        return {"lost": False}
    except run_liveness.ClaimLost:
        return {"lost": True, "agent_ended": agent["p"].poll() is not None}


def test_a_sibling_that_lost_its_claim_stops_and_writes_nothing(engine, tmp_path):
    """The lost-claim path in a REAL sibling process: it executes; this process takes the claim
    as a takeover does (the claim lock, then the row); the sibling ends its agent, writes nothing
    more, and only this process's write stands."""
    run_id = _run(engine)
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        _send(sibling, "call", f"{__name__}:execute_until_taken_in_sibling", run_id, str(tmp_path))
        _wait(lambda: (tmp_path / "running").exists())
        time.sleep(0.3)
        with engine.begin() as c:
            c.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                      {"k": run_liveness._claim_lock_key(run_id)})
            c.execute(text("UPDATE code_task_runs SET executor_process = 'nodeA:1:a', "
                           "phase = 'a-owns-it' WHERE id = :i"), {"i": run_id})
        got = _answer(sibling, timeout=60)
    assert got == {"lost": True, "agent_ended": True}, got
    with engine.connect() as c:
        row = c.execute(text("SELECT phase, executor_process FROM code_task_runs WHERE id = :i"),
                        {"i": run_id}).one()
        said = c.execute(text("SELECT count(*) FROM events WHERE entity_id = :i AND "
                              "event_type = 'code_task.executor_claim_lost'"),
                         {"i": run_id}).scalar()
    assert tuple(row) == ("a-owns-it", "nodeA:1:a") and said == 1
    assert sid != "nodeA:1:a"


def test_every_thread_a_build_starts_carries_its_context():
    """The write guard keys on the execution's context: a thread the pipeline starts must copy it
    (contextvars.copy_context / db.spawn_thread / db.submit_in_context), or be a diagnostic that
    writes nothing. A new bare thread here fails this."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "engine/boss_engine/services"
    allowed = {"model-slot-watchdog"}                  # reads lane state, writes nothing
    bare = []
    for name in ("governed_code_task_service.py", "code_agent.py", "code_task_service.py",
                 "review_seats.py"):
        src = (root / name).read_text()
        for m in re.finditer(r"threading\.Thread\((.{0,240})", src, re.S):
            call = m.group(1)
            if "copy_context" in call or "ctx.run" in call:
                continue
            if any(a in call for a in allowed):
                continue
            bare.append(f"{name}: {' '.join(call.split())[:90]}")
    assert not bare, f"threads started without the build's context: {bare}"
