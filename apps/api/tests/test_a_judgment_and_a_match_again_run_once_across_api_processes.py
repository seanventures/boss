"""A start-door judgment and a Match-again pass run once across API processes (BOSSAPP-1642).

step_staffing._STARTING made a start's model judgment single-flight inside one process, and
agent_templates._PASSES held a project's Match-again pass (single flight, cooldown, the status a
later request polls) in one process. With N API workers a second process started a second model
call for the same start, and a person polling the pass's status on another worker saw `idle`.

Both are shared claims now. Real separate processes (api_process_child):

  * a start judged in a sibling: the same start here waits for it and asks no model, and
    `judging` says so here;
  * a pass started in a sibling: its status here is the sibling's; Match again here is
    "running", not a second pass; once it finished, here it is `done` and cooling down.

Real Postgres; the model is a stub in the sibling.
"""
from __future__ import annotations

import time
import uuid

from apps.api.tests.test_background_jobs_run_once_across_api_processes import (
    PROJECT,
    api_workers,
    ask,
)
from boss_engine.services import agent_templates, step_staffing


def claim_in_sibling(engine, key: list) -> object:
    """Runs IN THE SIBLING: it takes the judgment for `key` (as its start would)."""
    return step_staffing._claim(tuple(key))


def unclaim_in_sibling(engine, key: list) -> bool:
    step_staffing._unclaim(tuple(key))
    return True


def pass_in_sibling(engine, project_id: str, seconds: float) -> dict:
    """Runs IN THE SIBLING: a Match-again pass whose model takes `seconds`."""
    from types import SimpleNamespace

    def slow_pass(*_a, **_k):
        time.sleep(seconds)
        return {"decided": 0}

    agent_templates.decide_project = slow_pass
    return agent_templates.start_model_pass(engine, SimpleNamespace(), project_id, actor="ceo")


def test_a_start_judged_in_a_sibling_is_never_judged_again_here(engine):
    key = (PROJECT, f"wf-{uuid.uuid4().hex[:6]}", "", "hash")
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        assert ask(sibling, "call", f"{__name__}:claim_in_sibling", list(key)) is None, "it took it"
        assert step_staffing._claim(key) == sid, "here: judged elsewhere, no second model call"
        assert step_staffing._judged_elsewhere(key) == sid
        ask(sibling, "call", f"{__name__}:unclaim_in_sibling", list(key))
        assert step_staffing._judged_elsewhere(key) is None
        assert step_staffing._claim(key) is None, "free again: this process may judge it"
    step_staffing._unclaim(key)


def test_a_claim_of_a_dead_process_is_taken_over(engine):
    from apps.api.tests.test_background_jobs_run_once_across_api_processes import kill

    key = (PROJECT, f"wf-{uuid.uuid4().hex[:6]}", "", "hash")
    with api_workers(1) as (sibling,):
        ask(sibling, "call", f"{__name__}:claim_in_sibling", list(key))
        kill(sibling)
    assert step_staffing._claim(key) is None
    step_staffing._unclaim(key)


def test_a_match_again_pass_in_a_sibling_is_one_pass_seen_everywhere(engine):
    from boss_engine import shared_state

    project = PROJECT
    shared_state.forget(agent_templates._pass_key(project))
    with api_workers(1) as (sibling,):
        got = ask(sibling, "call", f"{__name__}:pass_in_sibling", project, 3.0)
        assert got["state"] == "started"
        assert agent_templates.model_pass_status(project)["state"] == "running"
        from types import SimpleNamespace

        again = agent_templates.start_model_pass(engine, SimpleNamespace(), project, actor="ceo")
        assert again["state"] == "running", "single flight across processes"
        end = time.monotonic() + 30
        while agent_templates.model_pass_status(project)["state"] == "running":
            assert time.monotonic() < end
            time.sleep(0.2)
    assert agent_templates.model_pass_status(project)["state"] == "done"
    from types import SimpleNamespace

    cooling = agent_templates.start_model_pass(engine, SimpleNamespace(), project, actor="ceo")
    assert cooling["state"] == "cooldown"
    shared_state.forget(agent_templates._pass_key(project))


# ── review round 3: releases are never fire-and-forget ──────────────────────────────────────────

def test_a_failed_unclaim_is_retried(engine, monkeypatch):
    from boss_engine import shared_state

    key = (PROJECT, f"wf-{uuid.uuid4().hex[:6]}", "", "hash")
    assert step_staffing._claim(key) is None
    real = shared_state.forget
    calls = {"n": 0}

    def blip(k, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("database blip")
        return real(k, **kw)

    monkeypatch.setattr(shared_state, "forget", blip)
    monkeypatch.setattr(step_staffing, "UNCLAIM_RETRY_SECONDS", 0.05)
    step_staffing._unclaim(key)
    end = time.monotonic() + 10
    while shared_state.get(step_staffing._claim_key(key)) is not None:
        assert time.monotonic() < end, "the claim was never released"
        time.sleep(0.05)


def test_a_pass_running_past_its_bound_is_not_running(engine, monkeypatch):
    from boss_engine import shared_state
    from boss_engine.services.api_processes import current_id

    project = PROJECT
    shared_state.put(agent_templates._pass_key(project),
                     {"state": "running", "started_at": time.time() - 2 * agent_templates.PASS_MAX_SECONDS,
                      "finished_at": None, "result": None, "by": current_id()}, ttl=600)
    assert agent_templates.model_pass_status(project)["state"] == "failed"
    from types import SimpleNamespace

    monkeypatch.setattr(agent_templates, "decide_project", lambda *_a, **_k: {"decided": 0})
    again = agent_templates.start_model_pass(engine, SimpleNamespace(), project, actor="ceo",
                                             force=True)
    assert again["state"] == "started", "a pass whose end was lost never blocks Match again"
    end = time.monotonic() + 15
    while agent_templates.model_pass_status(project)["state"] == "running":
        assert time.monotonic() < end
        time.sleep(0.1)
    shared_state.forget(agent_templates._pass_key(project))


# ── review round 4: a read never keeps a claim alive ────────────────────────────────────────────

def _until(engine, key: str):
    from sqlalchemy import text

    with engine.connect() as c:
        return c.execute(text("SELECT value->>'until' FROM system_state WHERE key = :k"),
                         {"k": "shared:" + key}).scalar()


def test_watchers_never_restamp_a_claims_ttl(engine):
    key = (PROJECT, f"wf-{uuid.uuid4().hex[:6]}", "", "hash")
    with api_workers(1) as (sibling,):
        sid = ask(sibling, "id")
        assert ask(sibling, "call", f"{__name__}:claim_in_sibling", list(key)) is None
        before = _until(engine, step_staffing._claim_key(key))
        time.sleep(1.1)
        for _ in range(3):                   # watchers here: claims, judging(), the elsewhere read
            assert step_staffing._claim(key) == sid
            assert step_staffing._judged_elsewhere(key) == sid
        assert _until(engine, step_staffing._claim_key(key)) == before, "no read re-stamped it"
    step_staffing._unclaim(key)


def test_swap_gives_one_winner_and_a_read_never_writes(engine):
    from boss_engine import shared_state

    key = f"swaptest:{uuid.uuid4().hex[:6]}"
    assert shared_state.swap(key, None, {"by": "a"}, ttl=60) is True
    assert shared_state.swap(key, None, {"by": "b"}, ttl=60) is False, "already kept"
    assert shared_state.swap(key, {"by": "x"}, {"by": "b"}, ttl=60) is False, "not what was read"
    assert shared_state.swap(key, {"by": "a"}, {"by": "b"}, ttl=60) is True
    assert shared_state.get(key) == {"by": "b"}
    shared_state.forget(key)
