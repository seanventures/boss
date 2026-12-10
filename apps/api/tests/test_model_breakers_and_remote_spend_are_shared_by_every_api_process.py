"""A failing model source, and a run's remote-agent spend, are known to every API process
(BOSSAPP-1642, 2026-12-10).

The circuit breaker kept `_OPEN` and `_TRIALS` per process: with N API workers each rediscovered
an outage with its own failing calls, and each granted its own half-open trial, N trials every
TRIAL_GAP_S against a source that is down. The breaker is a `model_breakers` row now. Real
separate processes (api_process_child):

  * a source tripped by a sibling is out here too, and closed by a sibling it is back here;
  * of four processes asking for a half-open trial at once, exactly one gets it;
  * a run's remote-agent spend (remote_agents._SPENT was per process: the ceiling reset on
    another worker) is one sum, each remote run's cumulative cost counted once.

Real Postgres; no model, no network beyond loopback.
"""
from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask
from boss_engine.services.model_router import breaker


def trip_in_sibling(engine, source: str) -> bool:
    breaker.trip(source, "503 service unavailable", 60)
    return True


def close_in_sibling(engine, source: str) -> bool:
    breaker.close(source)
    return True


def trial_in_sibling(engine, source: str) -> bool:
    return breaker.claim_trial(source)


@pytest.fixture(autouse=True)
def _no_snapshot(monkeypatch):
    monkeypatch.setattr(breaker, "SNAPSHOT_S", 0.0)


def test_a_source_a_sibling_tripped_is_out_here_and_back_when_it_closes(engine):
    source = f"src-{uuid.uuid4().hex[:6]}"
    with api_workers(1) as (sibling,):
        assert ask(sibling, "call", f"{__name__}:trip_in_sibling", source)
        assert breaker.open_reason(source) == "503 service unavailable"
        assert 0 < breaker.seconds_until_trial(source) <= breaker.TRIAL_GAP_S
        assert ask(sibling, "call", f"{__name__}:close_in_sibling", source)
        assert breaker.open_reason(source) is None


def test_one_half_open_trial_across_processes(engine):
    source = f"src-{uuid.uuid4().hex[:6]}"
    breaker.trip(source, "timed out", 60)
    with engine.begin() as c:     # the failure was long enough ago that a trial is due
        from sqlalchemy import text

        c.execute(text("UPDATE model_breakers SET trial_at = now() - interval '1 hour' "
                       "WHERE source = :s"), {"s": source})
    with api_workers(3) as workers:
        for w in workers:
            ask(w, "id")
        with ThreadPoolExecutor(4) as pool:
            got = list(pool.map(lambda w: ask(w, "call", f"{__name__}:trial_in_sibling", source),
                                workers)) + [breaker.claim_trial(source)]
    assert sorted(got) == [False, False, False, True], got
    assert breaker.claim_trial(source) is False, "the next one waits TRIAL_GAP_S"


def test_no_breaker_is_kept_in_memory():
    import inspect

    src = inspect.getsource(breaker)
    assert "_OPEN" not in src and "_TRIALS" not in src


# ── the remote agents' spend ceiling (remote_agents._SPENT) ─────────────────────────────────────

def spend_in_sibling(engine, profile: str, run_key: str, remote_run: str, micros: int) -> int:
    from boss_engine.services import remote_agents

    return remote_agents._record_spent(profile, run_key, remote_run, micros)


def test_a_runs_remote_spend_is_one_sum_across_processes(engine):
    from boss_engine.services import remote_agents

    profile, run_key = f"prof-{uuid.uuid4().hex[:6]}", f"crun_{uuid.uuid4().hex[:6]}"
    spend = f"{__name__}:spend_in_sibling"
    with api_workers(2) as (a, b):
        assert ask(a, "call", spend, profile, run_key, "r1", 1_000_000) == 1_000_000
        assert ask(b, "call", spend, profile, run_key, "r2", 2_000_000) == 3_000_000
        # the same remote run reported again, cumulatively, by the other process: counted once
        assert ask(b, "call", spend, profile, run_key, "r1", 1_500_000) == 3_500_000
    assert remote_agents.spent(profile, run_key) == 3_500_000, "the ceiling sees every process"
    assert remote_agents.spent(profile, "another-run") == 0
