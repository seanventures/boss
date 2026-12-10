"""A Metatron turn is run, cancelled and resumed by rows, not one process's memory (BOSSAPP-1642).

`metatron_turns._LIVE_TURNS` held each turn's runner flag and cancel event in the process that
ran it. With N API workers, a cancel landing on another process saw no runner there and marked
the turn cancelled while it kept running; a tool result landing there resumed a second runner
beside the live one.

Now the runner is metatron_turns.runner_process, a cancel is cancel_requested_at, and a wake is a
NOTIFY every process hears. Real separate processes (api_process_child):

  * a cancel posted on this process stops the runner in a sibling, woken by the NOTIFY (its wait
    is 30 s, so only the wake ends it in time), and the turn ends `cancelled` once;
  * a tool result posted here never starts a second runner while the sibling's is alive;
  * a cancel for a turn whose runner's process died ends the turn at once.

Real Postgres; no model, no network beyond loopback.
"""
from __future__ import annotations

import json
import time
import uuid

from sqlalchemy import text

from apps.api.tests.test_background_jobs_run_once_across_api_processes import (
    PROJECT,
    api_workers,
    ask,
    kill,
)
from boss_engine.config import get_settings
from boss_engine.services import metatron_turns


def _turn(engine, status: str = "running") -> str:
    thread, turn = f"thr_mw{uuid.uuid4().hex[:8]}", f"mturn_mw{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO agent_threads (id, project_id, actor) VALUES (:i, :p, 'ceo')"),
                  {"i": thread, "p": PROJECT})
        c.execute(text("INSERT INTO metatron_turns (id, project_id, thread_id, principal_id, actor, "
                       "status) VALUES (:i, :p, :t, 'ceo', 'ceo', :s)"),
                  {"i": turn, "p": PROJECT, "t": thread, "s": status})
    return turn


def run_turn_in_sibling(engine, turn_id: str):
    """Runs IN THE SIBLING (api_process_child "call"): this process runs the turn's runner: it
    claims it, then waits 30 s at a time (so only a wake ends a wait early) until the turn is
    cancelled, and answers when it stopped."""
    from boss_engine.services import event_stream

    metatron_turns._ensure_wakes(engine)
    event_stream._LISTENER.ready.wait(15)
    waiter = metatron_turns._claim_runner(engine, turn_id)
    try:
        while True:
            if metatron_turns._cancel_requested(engine, turn_id, waiter):
                metatron_turns._finish_cancelled(engine, turn_id)
                return {"cancelled_at": time.time()}
            with waiter.cond:
                waiter.cond.wait(timeout=30)
    finally:
        metatron_turns._release_runner(engine, turn_id, waiter)


RUNNER = f"{__name__}:run_turn_in_sibling"


def _row(engine, turn: str) -> dict:
    with engine.connect() as c:
        return dict(c.execute(text("SELECT status, runner_process FROM metatron_turns WHERE id = :i"),
                              {"i": turn}).mappings().one())


def _wait(predicate, seconds: float = 60.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def _completions(engine, turn: str) -> int:
    with engine.connect() as c:
        return int(c.execute(text("SELECT count(*) FROM metatron_turn_events WHERE turn_id = :t "
                                  "AND event_type = 'turn.completed'"), {"t": turn}).scalar())


def test_a_cancel_on_this_process_stops_the_runner_in_a_sibling(engine):
    turn = _turn(engine)
    with api_workers(1) as (runner,):
        rid = ask(runner, "id")
        runner[1].put(("call", RUNNER, turn))
        _wait(lambda: _row(engine, turn)["runner_process"] == rid)
        time.sleep(1.0)                                   # the runner is in its 30 s wait
        with engine.connect() as c:
            assert metatron_turns.runner_alive(c, turn), "the sibling runs it"
        sent = time.time()
        got = metatron_turns.cancel_turn(engine, turn_id=turn, ctx=None, enforced=False)
        assert got["status"] == "cancelling", "a live runner elsewhere stops it, not this request"
        answer = runner[2].get(timeout=60)
        assert isinstance(answer, dict), answer
        assert answer["cancelled_at"] - sent < 10, "woken by the NOTIFY, not by its own 30 s wait"
    row = _row(engine, turn)
    assert row["status"] == "cancelled" and row["runner_process"] is None
    assert _completions(engine, turn) == 1


def test_a_tool_result_here_never_starts_a_second_runner(engine, monkeypatch):
    turn = _turn(engine, status="awaiting_tool_result")
    with engine.begin() as c:
        c.execute(text("UPDATE metatron_turns SET pending_tool_calls = CAST(:p AS jsonb) WHERE id = :t"),
                  {"t": turn, "p": json.dumps([{"call_id": "call_mw_1", "name": "ssh_run"}])})
    resumed: list[str] = []
    monkeypatch.setattr(metatron_turns, "_resume_after_restart",
                        lambda _e, _s, t, _c: resumed.append(t))
    with api_workers(1) as (runner,):
        rid = ask(runner, "id")
        runner[1].put(("call", RUNNER, turn))
        _wait(lambda: _row(engine, turn)["runner_process"] == rid)
        metatron_turns.submit_tool_result(engine, get_settings(), turn_id=turn, call_id="call_mw_1",
                                          status="ok", output={"ok": True}, decision={},
                                          ctx=None, enforced=False)
        assert resumed == [], "the sibling's live runner takes the result"
        kill(runner)
    # Its process is gone: the next result for the turn resumes it here.
    with engine.begin() as c:
        c.execute(text("DELETE FROM metatron_turn_tool_results WHERE turn_id = :t"), {"t": turn})
    metatron_turns.submit_tool_result(engine, get_settings(), turn_id=turn, call_id="call_mw_1",
                                      status="ok", output={"ok": True}, decision={},
                                      ctx=None, enforced=False)
    assert resumed == [turn]


def test_a_cancel_for_a_turn_whose_runner_died_ends_it_at_once(engine):
    turn = _turn(engine)
    with api_workers(1) as (runner,):
        rid = ask(runner, "id")
        runner[1].put(("call", RUNNER, turn))
        _wait(lambda: _row(engine, turn)["runner_process"] == rid)
        kill(runner)
    with engine.connect() as c:
        assert not metatron_turns.runner_alive(c, turn)
    got = metatron_turns.cancel_turn(engine, turn_id=turn, ctx=None, enforced=False)
    assert got["status"] == "cancelled"
    assert _row(engine, turn)["status"] == "cancelled"
    assert _completions(engine, turn) == 1


def test_no_runner_flag_is_kept_in_memory():
    """Static: the waiter carries no runner/cancel truth; every decision asks the row."""
    import inspect

    src = inspect.getsource(metatron_turns)
    assert "runner_active" not in src
    assert "runner_alive(c, turn_id)" in inspect.getsource(metatron_turns.cancel_turn)
    assert "runner_alive(c, turn_id)" in inspect.getsource(metatron_turns.submit_tool_result)
    assert "_cancel_requested(" in inspect.getsource(metatron_turns._run_turn_loop)


def _frames(chunks) -> list[str]:
    return [c.decode() for c in chunks]


def test_a_stream_ends_with_runner_lost_when_the_runners_process_dies(engine, monkeypatch):
    """Review of #525: a turn whose runner was killed mid-step never left `running`, and a
    stream on another process pinged forever. The stream now ends it (runner_lost)."""
    monkeypatch.setattr(metatron_turns, "RUNNER_CHECK_SECONDS", 0.5)
    turn = _turn(engine)
    with api_workers(1) as (runner,):
        rid = ask(runner, "id")
        runner[1].put(("call", RUNNER, turn))
        _wait(lambda: _row(engine, turn)["runner_process"] == rid)
        kill(runner)                                        # OOM-killed mid-step
    began = time.monotonic()
    frames = _frames(metatron_turns.stream_turn_events(engine, turn, heartbeat_s=0.2))
    assert time.monotonic() - began < 15, "the stream ends within a bound, it never pings forever"
    assert "event: turn.failed" in frames[-1] and "runner_lost" in frames[-1], frames[-1]
    assert _row(engine, turn)["status"] == "failed"
    # Ending it again (the sweep, a second stream) emits nothing more.
    metatron_turns.sweep_orphaned_turns(engine)
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM metatron_turn_events WHERE turn_id = :t "
                              "AND event_type = 'turn.failed'"), {"t": turn}).scalar() == 1


def test_an_expired_tool_wait_with_no_runner_is_closed_by_the_sweep(engine):
    turn = _turn(engine, status="awaiting_tool_result")
    with engine.begin() as c:
        c.execute(text("UPDATE metatron_turns SET tool_deadline_at = now() - interval '1 minute', "
                       "pending_tool_calls = CAST(:p AS jsonb) WHERE id = :t"),
                  {"t": turn, "p": json.dumps([{"call_id": "call_x", "name": "ssh_run"}])})
    live = _turn(engine, status="awaiting_tool_result")     # not overdue: left alone
    with engine.begin() as c:
        c.execute(text("UPDATE metatron_turns SET tool_deadline_at = now() + interval '1 hour' "
                       "WHERE id = :t"), {"t": live})
    assert metatron_turns.sweep_orphaned_turns(engine) >= 1
    with engine.connect() as c:
        got = c.execute(text("SELECT status, error_code FROM metatron_turns WHERE id = :t"),
                        {"t": turn}).one()
    assert tuple(got) == ("failed", "tool_result_timeout")
    assert _row(engine, live)["status"] == "awaiting_tool_result"
    with engine.connect() as c:
        failed = c.execute(text("SELECT count(*) FROM metatron_turn_events WHERE turn_id = :t "
                                "AND event_type = 'turn.failed'"), {"t": turn}).scalar()
    assert failed == 1


def test_a_cancel_racing_an_end_emits_one_closing_event(engine):
    turn = _turn(engine)
    metatron_turns._finish_cancelled(engine, turn)
    metatron_turns._finish_cancelled(engine, turn)          # a racing second close
    assert _completions(engine, turn) == 1


def test_a_resume_racing_the_sweep_ends_the_turn_once(engine, monkeypatch):
    """#525 re-review: the resume committed `running` while runner_process still named the dead
    runner; a sweep in that gap marked it runner_lost beside the new runner. The resuming process
    now owns the turn in the same UPDATE."""
    from apps.api.tests.test_background_jobs_run_once_across_api_processes import kill

    turn = _turn(engine, status="awaiting_tool_result")
    with api_workers(1) as (runner,):
        rid = ask(runner, "id")
        runner[1].put(("call", RUNNER, turn))
        _wait(lambda: _row(engine, turn)["runner_process"] == rid)
        kill(runner)
    with engine.begin() as c:
        c.execute(text("UPDATE metatron_turns SET status = 'awaiting_tool_result', "
                       "pending_tool_calls = CAST(:p AS jsonb) WHERE id = :t"),
                  {"t": turn, "p": json.dumps([{"call_id": "call_r", "name": "ssh_run"}])})
        c.execute(text("INSERT INTO metatron_turn_tool_results (turn_id, call_id, status, output, "
                       "decision) VALUES (:t, 'call_r', 'ok', '{}'::jsonb, '{}'::jsonb)"), {"t": turn})
    launched: list[str] = []
    monkeypatch.setattr(metatron_turns, "launch_turn_runner",
                        lambda _e, _s, st: launched.append(st["turn_id"]))   # the gap, held open
    metatron_turns._resume_after_restart(engine, get_settings(), turn, None)
    assert launched == [turn]
    row = _row(engine, turn)
    assert row["status"] == "running" and row["runner_process"] != rid, "owned by the resumer"
    metatron_turns.sweep_orphaned_turns(engine)              # the sweep lands in the gap
    with engine.connect() as c:
        assert metatron_turns.close_if_orphaned(c, turn) is None
    assert _row(engine, turn)["status"] == "running"
    metatron_turns._finish_cancelled(engine, turn)           # the new runner ends it
    with engine.connect() as c:
        ends = c.execute(text("SELECT count(*) FROM metatron_turn_events WHERE turn_id = :t "
                              "AND event_type IN ('turn.completed', 'turn.failed')"),
                         {"t": turn}).scalar()
    assert ends == 1
