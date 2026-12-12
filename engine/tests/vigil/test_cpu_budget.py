"""The install-wide collect budget (#542 review): every running Vigil run's region collects share
one set of slots, sized from configuration (parallelism.cap less parallelism.cpu_reserve, so
every process agrees), held as transaction advisory locks. A collect that finds every slot taken
never blocks holding a database connection: it raises the runner's wait, its transaction ends,
and it tries again after a jittered pause."""
from __future__ import annotations

import threading
import time

import pytest

from boss_engine.services.workflow_capability_runner import CapabilityWaitError
from boss_engine.vigil.capabilities import cpu_budget, take_cpu_slot
from boss_engine.vigil.settings import VigilSettings


def _s(cap, reserve=1):
    return VigilSettings().merged({"parallelism": {"cap": cap, "cpu_reserve": reserve}})


def test_the_budget_is_configuration_not_this_host():
    assert cpu_budget(_s(12)) == 11
    assert cpu_budget(_s(3)) == 2
    assert cpu_budget(_s(1)) == 1
    assert cpu_budget(_s(20, 0)) == 20
    assert cpu_budget(_s(12, 3)) == 9


def test_a_full_budget_waits_without_blocking(pg_engine_or_skip):
    eng = pg_engine_or_skip
    s = _s(3)                                  # 2 slots
    with eng.connect() as a, eng.connect() as b, eng.connect() as c:
        ta, tb, tc = a.begin(), b.begin(), c.begin()
        got = {take_cpu_slot(a, s, index=0), take_cpu_slot(b, s, index=0)}
        assert got == {0, 1}
        t0 = time.monotonic()
        with pytest.raises(CapabilityWaitError) as caught:
            take_cpu_slot(c, s, index=0)
        assert time.monotonic() - t0 < 1.0 and caught.value.kind == "vigil_cpu_slot"
        assert caught.value.wait_seconds >= 5
        ta.rollback()                          # the lease ends with the transaction
        assert take_cpu_slot(c, s, index=1) in (0, 1)
        tb.rollback()
        tc.rollback()


def test_many_runs_never_hold_more_connections_than_slots_plus_one(pg_engine_or_skip):
    """N runs x their concurrency: at most `slots` collects hold a slot, and a collect that
    waits holds no connection (only the one trying at that instant)."""
    eng = pg_engine_or_skip
    s = _s(3)                                  # 2 slots
    lock = threading.Lock()
    state = {"open": 0, "max_open": 0, "held": 0, "max_held": 0, "done": 0}

    def bump(key, d):
        with lock:
            state[key] += d
            state["max_" + key] = max(state["max_" + key], state[key])

    tick = threading.Lock()   # the runner claims steps one at a time per tick

    def collect(index):
        while True:
            with tick:
                conn = eng.connect()
                bump("open", 1)
                tx = conn.begin()
                try:
                    take_cpu_slot(conn, s, index=index)
                    waited = False
                except CapabilityWaitError:
                    tx.rollback()
                    conn.close()               # the wait gives the connection back
                    bump("open", -1)
                    waited = True
            if waited:
                time.sleep(0.02)
                continue
            bump("held", 1)
            time.sleep(0.05)                   # the region's work
            bump("held", -1)
            tx.commit()
            conn.close()
            bump("open", -1)
            with lock:
                state["done"] += 1
            return

    threads = [threading.Thread(target=collect, args=(i,)) for i in range(4 * 3)]  # 4 runs x 3
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert state["done"] == 12
    assert state["max_held"] <= 2
    # The slot holders plus the one collect being tried: a waiting collect holds nothing.
    assert state["max_open"] <= 2 + 1, state
