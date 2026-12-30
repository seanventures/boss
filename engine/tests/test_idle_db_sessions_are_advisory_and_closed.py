"""Long-idle database sessions are advisory, and the pools close their own idle connections.

The first live short soak (2026-12-30) read memory "elevated" in 44 of 44 samples on a near-idle
machine with 4.4 of 7.8 GB available; the only reason was "4 database session(s) idle for over
30 min hold memory in Postgres". Since #643 elevated holds a second build, so that alone halved
the soak's concurrency. The four were egress's two LISTEN feeds (idle by design), a connection
of egress's pool idle 48 min and one of kg-mcp's idle 139 min: `pool_recycle` acts only at
checkout, so a kept connection nobody checks out again stayed open for good.
"""
from __future__ import annotations

import time

from sqlalchemy import create_engine, text

from boss_engine import db
from boss_engine.services import memory_pressure as mp

GB = 1024 ** 3
#: The soak's machine: 4.4 GB of 7.8 GB available, swap 1 GB with half used, no stall.
SOAK_MACHINE = {"MemTotal": int(7.8 * GB), "MemAvailable": int(4.4 * GB),
                "SwapTotal": GB, "SwapFree": GB // 2}
NO_STALL = {"full_avg10": 0.0, "full_avg60": 0.0}


def test_idle_long_sessions_alone_read_ok_with_a_reason():
    out = mp.verdict(SOAK_MACHINE, NO_STALL, {}, idle_sessions=4)
    assert out["level"] == "ok" and out["oom"] is False
    assert any("4 database session(s) idle for over 30 min" in r for r in out["reasons"]), out


def test_real_memory_still_raises_the_level_beside_idle_sessions():
    low = {**SOAK_MACHINE, "MemAvailable": 900 * 2 ** 20}
    assert mp.verdict(low, NO_STALL, {}, idle_sessions=4)["level"] == "elevated"
    stalled = {"full_avg10": 6.0, "full_avg60": 6.0}
    assert mp.verdict(SOAK_MACHINE, stalled, {}, idle_sessions=4)["level"] == "elevated"
    capped = {"current": 96, "max": 100}
    assert mp.verdict(SOAK_MACHINE, NO_STALL, capped, idle_sessions=4)["level"] == "critical"


def test_a_listen_session_is_not_counted_as_long_idle():
    """Listeners (event stream, identity feed, egress's link and revocation feeds) wait by design."""
    import inspect

    assert "NOT ILIKE 'LISTEN %'" in inspect.getsource(mp.idle_sessions)


def test_every_shaped_pool_closes_connections_idle_below_the_advisory_limit(monkeypatch):
    monkeypatch.delenv("BOSS_DB_POOL_IDLE_SECONDS", raising=False)
    shape = db.pool_shape(5, 10)
    assert shape["poolclass"] is db.IdleClosingPool
    assert 0 < db.POOL_IDLE_SECONDS <= mp.IDLE_SESSION_SECONDS, \
        "a pool closes an idle connection before the reading would call it long-idle"


def test_an_idle_connection_is_closed_and_a_checked_out_one_never(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_DB_POOL_IDLE_SECONDS", "60")
    engine = create_engine(f"sqlite:///{tmp_path / 'p.db'}", **db.pool_shape(5, 5))
    pool = engine.pool
    held = engine.connect()                          # a lock holder or a LISTEN: checked out
    held.execute(text("SELECT 1"))
    idle = engine.connect()
    idle.execute(text("SELECT 1"))
    idle.close()
    assert pool.checkedin() == 1 and pool.checkedout() == 1
    assert pool.close_idle(time.monotonic() + 30) == 0, "not idle long enough yet"
    assert pool.close_idle(time.monotonic() + 120) == 1
    assert pool.checkedin() == 0 and pool.checkedout() == 1, "the checked-out one is untouched"
    held.execute(text("SELECT 1"))
    again = engine.connect()                         # the pool opens a fresh one
    again.execute(text("SELECT 1"))
    again.close()
    held.close()
    assert db.sweep_idle_pools(time.monotonic() + 120) >= 2, "the process-wide sweep finds it"
    engine.dispose()


def test_the_idle_limit_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_DB_POOL_IDLE_SECONDS", "0")
    engine = create_engine(f"sqlite:///{tmp_path / 'p.db'}", **db.pool_shape(2, 0))
    with engine.connect() as c:
        c.execute(text("SELECT 1"))
    assert engine.pool.close_idle(time.monotonic() + 10 ** 6) == 0
    engine.dispose()


def test_a_connection_held_across_a_slow_step_is_never_closed(tmp_path, monkeypatch):
    """A build step, the gwlint or review stage, a session lock or a LISTEN waiter holds its
    connection checked out for as long as it likes: sweeps far past the idle limit never close it,
    and it works when the step ends. Only what was handed back to the pool is closed."""
    monkeypatch.setenv("BOSS_DB_POOL_IDLE_SECONDS", "1")
    engine = create_engine(f"sqlite:///{tmp_path / 'p.db'}", **db.pool_shape(3, 2))
    step = engine.connect()                              # the slow step's own connection
    step.execute(text("SELECT 1"))
    raw = engine.raw_connection()                        # a LISTEN-style waiter (egress feeds)
    later = time.monotonic() + 10 ** 6                   # every sweep from now on is "late"
    for _ in range(5):
        db.sweep_idle_pools(later)
        assert engine.pool.close_idle(later) == 0
    assert engine.pool.checkedout() == 2
    assert step.execute(text("SELECT 2")).scalar() == 2, "the step's connection still works"
    cur = raw.cursor()
    cur.execute("SELECT 3")
    assert cur.fetchone()[0] == 3
    cur.close()
    raw.close()
    step.close()
    assert engine.pool.close_idle(later) == 2, "handed back and idle: now closed"
    engine.dispose()
