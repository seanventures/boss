"""Model-call pacing, concurrency and backoff hold across API processes (BOSSAPP-1642).

model_rate_limiter kept each provider's lane (its AIMD cap, the pacing between call starts, the
backoff after a 429) in one process's memory: with N API workers each paced and backed off on its
own, and a provider saw N times the calls. The `:sessions` lanes in Postgres (model_call_slots,
model_call_lanes) decide now, for every process; the process-local lane is only a conservative
floor when the database cannot be reached. Real separate processes (api_process_child).

Real Postgres; no model.
"""
from __future__ import annotations

import threading
import time
import uuid

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask
from boss_engine.services import model_rate_limiter as mrl
from boss_engine.services.model_call_slots import SharedModelSlots


def _limiter(engine, *, sessions: int = 6, pace: float = 0.0) -> mrl.ModelRateLimiter:
    limiter = mrl.ModelRateLimiter(max_concurrency=3)
    limiter.shared = SharedModelSlots(engine, limit=16, session_limit=sessions, pace_seconds=pace,
                                      acquire_timeout_s=60)
    return limiter


def call_in_sibling(engine, provider: str, hold: float, sessions: int, pace: float) -> dict:
    """Runs IN THE SIBLING: one model call on `provider` through the limiter."""
    limiter = _limiter(engine, sessions=sessions, pace=pace)
    with limiter.slot(provider) as handle:
        started = time.time()
        time.sleep(hold)
    return {"started": started, "counted": handle.counted}


def rate_limited_in_sibling(engine, provider: str, retry_after: float) -> bool:
    _limiter(engine).report_rate_limited(provider, retry_after_s=retry_after)
    return True


CALL = f"{__name__}:call_in_sibling"


def test_two_processes_pace_their_calls_as_one(engine):
    provider = f"prov{uuid.uuid4().hex[:6]}"
    with api_workers(2) as (a, b):
        ask(a, "id"), ask(b, "id")
        a[1].put(("call", CALL, provider, 0.1, 6, 1.0))
        b[1].put(("call", CALL, provider, 0.1, 6, 1.0))
        got = sorted([a[2].get(timeout=60)["started"], b[2].get(timeout=60)["started"]])
    assert got[1] - got[0] >= 0.9, f"started {got[1] - got[0]:.2f}s apart; the pace is 1 s"


def test_a_sessions_cap_of_one_holds_across_processes(engine):
    provider = f"prov{uuid.uuid4().hex[:6]}"
    with api_workers(1) as (sibling,):
        ask(sibling, "id")
        sibling[1].put(("call", CALL, provider, 2.0, 1, 0.0))
        time.sleep(1.0)                                    # the sibling holds the one slot
        began = time.monotonic()
        with _limiter(engine, sessions=1).slot(provider) as handle:
            waited = time.monotonic() - began
        assert handle.counted
        assert sibling[2].get(timeout=60)["counted"]
    assert waited >= 0.5, f"took the slot after {waited:.2f}s while the sibling held it"


def test_a_rate_limit_heard_in_a_sibling_backs_this_process_off(engine):
    provider = f"prov{uuid.uuid4().hex[:6]}"
    with api_workers(1) as (sibling,):
        assert ask(sibling, "call", f"{__name__}:rate_limited_in_sibling", provider, 2.0)
    began = time.monotonic()
    with _limiter(engine).slot(provider):
        waited = time.monotonic() - began
    assert waited >= 1.0, f"started {waited:.2f}s after a 2 s backoff heard elsewhere"


def test_a_database_that_cannot_count_falls_back_to_a_conservative_floor(engine, monkeypatch):
    """Fail safe: a database error must never remove the pacing. Uncounted calls run one at a
    time per provider, FAILSAFE_INTERVAL_S apart."""
    monkeypatch.setattr(mrl, "FAILSAFE_INTERVAL_S", 0.5)
    provider = f"prov{uuid.uuid4().hex[:6]}"
    limiter = _limiter(engine)

    def broken(_lane):
        raise OSError("database unreachable")

    monkeypatch.setattr(limiter.shared, "acquire", broken)
    windows: list[tuple[float, float]] = []
    lock = threading.Lock()

    def call():
        with limiter.slot(provider) as handle:
            assert handle.counted is False
            start = time.monotonic()
            time.sleep(0.2)
            with lock:
                windows.append((start, time.monotonic()))

    threads = [threading.Thread(target=call) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    windows.sort()
    assert len(windows) == 3
    for (s1, e1), (s2, _e2) in zip(windows, windows[1:]):
        assert s2 >= e1 - 0.01, "two uncounted calls ran at once"
        assert s2 - s1 >= 0.45, "uncounted calls were not paced"
