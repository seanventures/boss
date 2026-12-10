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


def test_a_stale_or_ended_claim_of_a_live_process_is_free(engine):
    run_id = _run(engine)
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        with engine.begin() as c:            # its heartbeat stopped an hour ago
            c.execute(text("UPDATE code_task_runs SET executor_process = :p, "
                           "executor_since = now() - interval '1 hour' WHERE id = :i"),
                      {"p": sid, "i": run_id})
        with engine.connect() as c:
            assert not run_liveness.executing(c, run_id), "a claim past its horizon is free"
        with engine.begin() as c:            # fresh claim, but the run has ended
            c.execute(text("UPDATE code_task_runs SET executor_since = now(), status = 'completed' "
                           "WHERE id = :i"), {"i": run_id})
        with engine.connect() as c:
            assert not run_liveness.executing(c, run_id), "an ended run executes nothing"
        with engine.begin() as c:            # fresh claim, run in flight: the sibling executes it
            c.execute(text("UPDATE code_task_runs SET status = 'running' WHERE id = :i"),
                      {"i": run_id})
        with engine.connect() as c:
            assert run_liveness.executor_of(c, run_id) == sid


def test_the_database_claim_never_runs_under_the_process_lock():
    import inspect

    body = inspect.getsource(run_liveness.run_once)
    assert "_run_lock(run_id)" in body
    claim_at = body.index("_claim(engine, run_id)")
    # the only _LOCK blocks before the claim are closed before it is made
    assert body.rfind("with _run_lock(run_id):", 0, claim_at) != -1
