"""Throttles, cooldowns, dedupes and small statuses are the install's, not one process's
(BOSSAPP-1641, 2026-12-10).

The operator: "save intermediate states in database rather keeping in memory, I'd expect the
APIs are stateless." Each of these was a module-level dict, so with N API worker processes each
kept its own: a one-press dedupe let a double press through when its two requests landed on two
workers; a throttle asked GitHub N times; a cooldown cooled one process; a draft opened through
one worker was unknown to the next. They live in `system_state` now (boss_engine/shared_state.py).

Every test spreads the calls across REAL separate processes (apps/api/tests/shared_state_child.py:
spawned, own memory, released together) and checks the install-wide answer. Real Postgres.
"""
from __future__ import annotations

import multiprocessing as mp
import uuid

from apps.api.tests import shared_state_child
from boss_engine import shared_state


def across(calls: list[tuple[str, tuple]]) -> list:
    """Run each (name, args) in its own process, all released at once; their answers in order."""
    ctx = mp.get_context("spawn")
    start = ctx.Event()
    outs, procs = [], []
    for name, args in calls:
        out = ctx.Queue()
        p = ctx.Process(target=shared_state_child.run, args=(name, args, start, out), daemon=True)
        p.start()
        outs.append(out)
        procs.append(p)
    start.set()
    answers = []
    for out in outs:
        kind, value = out.get(timeout=180)
        assert kind == "ok", value
        answers.append(value)
    for p in procs:
        p.join(timeout=30)
    return answers


def _k(name: str) -> str:
    return f"test.{name}.{uuid.uuid4().hex[:8]}"


# ── the primitives ───────────────────────────────────────────────────────────────────────────

def test_one_turn_for_everyone_who_asks_at_once():
    key = _k("turn")
    got = across([("turn", (key, 60))] * 4)
    assert got.count(True) == 1, got
    assert shared_state.turn(key, 60) is False, "this process is told too"


def test_a_counter_never_passes_its_limit_however_many_processes_count():
    key = _k("slot")
    got = across([("take_slot", (key, 5, 4))] * 3)        # 12 tries, limit 5
    assert sum(sum(x) for x in got) == 5, got


def test_a_cooldown_started_in_one_process_cools_them_all():
    name = _k("cool")
    assert across([("cool", (name, 60))]) == [True]
    assert across([("cooling", (name, 60))] * 2) == [True, True]
    shared_state.Cooldown(name, 60).reset()
    assert across([("cooling", (name, 60))]) == [False]


def test_a_value_expires_and_a_taken_value_is_taken_once():
    key = _k("value")
    shared_state.put(key, {"a": 1}, ttl=60)
    assert shared_state.get(key) == {"a": 1}
    assert shared_state.take(key) == {"a": 1} and shared_state.take(key) is None
    shared_state.put(key, "gone", ttl=-1)
    assert shared_state.get(key, "default") == "default"


def test_turn_at_uses_the_callers_clock():
    key = _k("at")
    assert shared_state.turn_at(key, 100, 1_000.0)
    assert not shared_state.turn_at(key, 100, 1_050.0)
    assert shared_state.taken_within(key, 100, 1_050.0)
    assert shared_state.turn_at(key, 100, 1_101.0)


# ── the moved state, process against process ─────────────────────────────────────────────────

def test_a_double_press_on_two_workers_is_one_press():
    project, key = f"proj-{uuid.uuid4().hex[:6]}", f"press-{uuid.uuid4().hex[:6]}"
    got = across([("first_press", (project, key))] * 3)
    assert got.count(True) == 1, got


def test_github_is_asked_about_one_pull_request_once_whichever_worker_reads():
    key = (f"proj-{uuid.uuid4().hex[:6]}", f"crun_{uuid.uuid4().hex[:8]}")
    got = across([("claim_ask", key)] * 3)
    assert got.count(True) == 1, got


def test_the_collectors_limit_is_counted_once_for_the_install():
    from boss_engine.services import improve_collector

    key = f"ip-{uuid.uuid4().hex}"
    got = across([("collector_ip", (key, 20))] * 2)           # 40 tries, 30 an hour
    assert sum(sum(x) for x in got) == improve_collector.IP_PER_HOUR, got


def test_an_identity_maintenance_step_runs_once_per_window_for_the_install():
    from boss_engine.identity import hygiene

    hygiene.forget_schedule()
    got = across([("hygiene_due", ("key_hygiene",))] * 3)
    assert got.count(True) == 1, got
    hygiene.forget_schedule()


def test_a_session_resumed_on_another_worker_sends_the_block_it_started_with():
    session = f"sess-{uuid.uuid4().hex[:8]}"
    block = "=== TASK CONTEXT\nHelpDesk\n=== END TASK CONTEXT ===\n\n"
    across([("remember_shared", (session, block))])
    assert across([("shared_for", ("Fix the failing test.", session))]) == [block]


def test_a_simulated_checklist_stored_on_one_worker_is_read_on_another():
    branch = f"b-{uuid.uuid4().hex[:6]}"
    [stored] = across([("simulate", ("acme", "app", branch))])
    assert across([("simulated", ("acme", "app", branch))]) == [stored]


def test_a_draft_opened_on_one_worker_is_chatted_in_on_another():
    project, app = f"proj-{uuid.uuid4().hex[:6]}", f"app-{uuid.uuid4().hex[:6]}"
    [opened] = across([("draft_open", (project, app, "https://app.example/live", ["cafebabe"],
                                       "evening"))])
    assert opened["messages"] == []
    said = across([("draft_chat", (project, app, "evening", "Move the price")),
                   ("draft_chat", (project, app, "evening", "Keep the hero"))])
    assert {tuple(m.values()) for s in said for m in s["messages"]} >= {
        ("operator", "Move the price"), ("operator", "Keep the hero")}
    [again] = across([("draft_open", (project, app, "https://elsewhere.example", ["deadbeef"],
                                      "evening"))])
    assert len(again["messages"]) == 2, "neither line was lost"
    assert again["published_url"] == "https://app.example/live", "the first registration wins"


def test_a_missing_key_changed_by_several_processes_at_once_loses_nothing():
    """mutate creates the row and locks it in one transaction: the first changes of a key that
    does not exist yet are serialised too."""
    key = _k("mutate")
    got = across([("mutate_append", (key, i)) for i in range(5)])
    assert len(got) == 5
    assert sorted(shared_state.get(key)) == [0, 1, 2, 3, 4]


def test_a_save_and_test_probe_reaches_the_register_on_another_worker():
    project, url = f"proj-{uuid.uuid4().hex[:6]}", "https://mcp.example/sse"
    across([("probe_keep", (project, url, {"tools": ["search"]}))])
    got = across([("probe_take", (project, url, None)), ("probe_take", (project, url, None))])
    assert sorted(got, key=str) == [None, {"tools": ["search"]}], "taken once"


def test_a_turn_never_waits_long_behind_another_transaction(engine):
    """A row held by a long transaction elsewhere: the turn gives up after LOCK_TIMEOUT (its
    callers treat that as "no answer") instead of blocking the request behind it."""
    import time

    import pytest
    from sqlalchemy import text

    key = _k("locked")
    assert shared_state.turn(key, 0.0)
    with engine.connect() as holder:
        holder.execute(text("SELECT 1 FROM system_state WHERE key = :k FOR UPDATE"),
                       {"k": "shared:" + key})
        started = time.monotonic()
        with pytest.raises(Exception):
            shared_state.turn(key, 0.0)
        assert time.monotonic() - started < 5.0
        holder.rollback()
    assert shared_state.turn(key, 0.0), "free again once the other transaction ends"
