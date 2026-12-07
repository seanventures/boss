"""A rate limit of N per W seconds holds for every span of W seconds (identity/ratelimit.py).

The fixed-window limiter forgot every attempt at each W-aligned boundary: 20 sign-ins at 12:00:59
and 20 more at 12:01:00 all passed, and a burst that straddled the boundary was never limited (the
A1 stuffing guard failed so on a slow gate, 2026-12-06). These pin the sliding count without a
database: the same slices the table holds, the same decision `hit` returns.
"""
from __future__ import annotations

import pytest

from boss_engine.identity import ratelimit


class Limiter:
    """The table in memory: one row per (slice start), exactly what `hit` writes and reads."""

    def __init__(self, *, limit: int, window: int):
        self.limit, self.window, self.rows = limit, window, {}

    def hit(self, now: float) -> ratelimit.RateDecision:
        start = ratelimit.slice_start(now, self.window)
        self.rows[start] = self.rows.get(start, 0) + 1
        since = ratelimit.span_start(now, self.window)
        slices = [(s, c) for s, c in self.rows.items() if s >= since]
        return ratelimit.decide(slices, limit=self.limit, window_seconds=self.window, now=now)


BOUNDARY = 1_800_000_000 - 1_800_000_000 % 3600     # a minute and an hour boundary


@pytest.mark.parametrize("before", [0, 1, 5, 10, 19, 20])
def test_a_burst_straddling_the_boundary_is_limited_after_the_limit(before):
    lim = Limiter(limit=20, window=60)
    times = [BOUNDARY - 0.5 + 0.01 * i for i in range(before)] + \
            [BOUNDARY + 0.2 + 0.01 * i for i in range(25 - before)]
    allowed = [lim.hit(t).allowed for t in times]
    assert allowed == [True] * 20 + [False] * 5


def test_the_limit_holds_for_every_span_of_the_window_not_twice_at_the_edge():
    """The old double burst: 20 at :59 and 20 at :00. The second 20 are refused."""
    lim = Limiter(limit=20, window=60)
    first = [lim.hit(BOUNDARY - 1 + 0.01 * i).allowed for i in range(20)]
    second = [lim.hit(BOUNDARY + 0.01 * i).allowed for i in range(20)]
    assert all(first) and not any(second)


def test_an_attacker_pacing_at_the_limit_never_gets_more_than_n_in_any_window():
    """Hammering once a second for ten minutes: no 60 s span ever holds more than 20 allowed."""
    lim = Limiter(limit=20, window=60)
    ok = [t for t in (BOUNDARY + 0.37 + i for i in range(600)) if lim.hit(t).allowed]
    for t in ok:
        assert sum(1 for u in ok if t - 60 < u <= t) <= 20


def test_a_quiet_window_later_lets_a_person_back_in_and_retry_after_says_when():
    lim = Limiter(limit=20, window=60)
    for i in range(21):
        last = lim.hit(BOUNDARY + 10 + 0.01 * i)
    assert not last.allowed
    wait = last.retry_after_seconds
    assert 1 <= wait <= 60 + ratelimit.slice_seconds(60)
    t = BOUNDARY + 10 + 0.2 + wait
    assert lim.hit(t).allowed                                   # Retry-After is honest
    lim2 = Limiter(limit=20, window=60)
    for i in range(21):
        lim2.hit(BOUNDARY + 10 + 0.01 * i)
    assert not lim2.hit(BOUNDARY + 10 + wait - 2).allowed       # and not early


def test_the_span_always_covers_the_whole_window():
    for window in (60, 900, 3600):
        g = ratelimit.slice_seconds(window)
        for now in (BOUNDARY, BOUNDARY + 0.5, BOUNDARY + g - 0.001, BOUNDARY + 1234.567):
            start = ratelimit.span_start(now, window)
            assert now - window - g < start <= now - window


def test_an_hour_window_counts_in_minute_slices():
    assert [ratelimit.slice_seconds(w) for w in (60, 900, 3600)] == [1, 15, 60]


# ---- a window that is not a whole number of slices ------------------------------------------------

@pytest.mark.parametrize("window", [61, 125, 150, 901, 3601, 7201])
def test_the_span_starts_on_a_slice_boundary_for_any_window(window):
    """W = 125 s counts in 2 s slices. `slice_start(now) - W` fell inside a slice, and the `>=`
    read dropped that slice although some of its events were inside the last W seconds."""
    g = ratelimit.slice_seconds(window)
    for now in (BOUNDARY, BOUNDARY + 0.5, BOUNDARY + g - 0.001, BOUNDARY + 1234.567, 1000.5):
        start = ratelimit.span_start(now, window)
        assert start % g == 0
        assert now - window - g < start <= now - window


@pytest.mark.parametrize("window", [125, 901])
def test_pacing_never_gets_more_than_n_in_any_span_of_an_odd_window(window):
    lim = Limiter(limit=5, window=window)
    step = window / 23
    ok = [t for t in (BOUNDARY + 0.7 + i * step for i in range(400)) if lim.hit(t).allowed]
    assert ok
    for t in ok:
        assert sum(1 for u in ok if t - window <= u <= t) <= 5


# ---- the real hit/peek, through a stand-in for the table --------------------------------------------

class FakeTable:
    """Answers exactly the three statements `hit` sends (lock, upsert, read) and `peek`'s read,
    from the bound parameters, so the SQL's `>=` bound and the lock order are what is tested."""

    def __init__(self):
        self.rows, self.log = {}, []

    def execute(self, clause, params):
        sql = str(clause)
        if "pg_advisory_xact_lock" in sql:
            self.log.append(("lock", params["ns"], params["lk"]))
            return []
        if sql.startswith("INSERT INTO identity_rate_limits"):
            self.log.append(("upsert",))
            key = (params["b"], params["k"], params["w"])
            self.rows[key] = self.rows.get(key, 0) + 1
            return []
        if sql.startswith("SELECT window_start, count FROM identity_rate_limits"):
            return sorted((w, c) for (b, k, w), c in self.rows.items()
                          if b == params["b"] and k == params["k"] and w >= params["w"])
        if sql.startswith("DELETE FROM identity_rate_limits WHERE ctid IN"):
            self.log.append(("sweep",))
            old = sorted(key for key in self.rows if key[2] < params["cut"])[: params["n"]]
            for key in old:
                del self.rows[key]
            return []
        raise AssertionError(f"unexpected statement: {sql}")


@pytest.fixture()
def table(monkeypatch):
    import types

    clock = {"now": float(BOUNDARY - 0.5)}
    monkeypatch.setattr(ratelimit, "time", types.SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(ratelimit, "_key", lambda bucket, ident: f"h({bucket}|{ident.lower()})")
    # The 1-in-100 sweep is pinned off so each test says whether it sweeps; left to chance, 25
    # hits swept in about one run in five (the gate saw it as a red security guard).
    monkeypatch.setattr(ratelimit, "should_sweep", lambda: False)
    t = FakeTable()
    t.clock = clock
    return t


def test_every_hit_takes_its_keys_lock_before_it_counts(table):
    ratelimit.hit("signin.ip", "m:1.2.3.4", limit=20, window_seconds=60, db=table)
    assert table.log[0][0] == "lock" and table.log[1] == ("upsert",)
    assert table.log[0][1] == ratelimit.LOCK_NAMESPACE
    assert "h(signin.ip|m:1.2.3.4)" in table.log[0][2]
    ratelimit.hit("signin.ip", "m:5.6.7.8", limit=20, window_seconds=60, db=table)
    assert table.log[0][2] != table.log[2][2]               # one lock per key, not one for all


def test_the_real_hit_refuses_a_burst_across_the_boundary_and_peek_agrees(table):
    got = []
    for i in range(25):
        if i == 10:
            table.clock["now"] = BOUNDARY + 0.2
        got.append(ratelimit.hit("signin.ip", "m:1.2.3.4", limit=20, window_seconds=60, db=table))
        table.clock["now"] += 0.01
    assert [d.allowed for d in got] == [True] * 20 + [False] * 5
    assert all(1 <= d.retry_after_seconds <= 61 for d in got[20:])
    assert ratelimit.peek("signin.ip", "m:1.2.3.4", window_seconds=60, db=table) == 25
    assert ratelimit.peek("signin.ip", "m:9.9.9.9", window_seconds=60, db=table) == 0


def test_a_sweep_on_every_hit_changes_no_decision(table, monkeypatch):
    """A sweep removes only rows past RETAIN_SECONDS, so a burst decides the same with it."""
    monkeypatch.setattr(ratelimit, "should_sweep", lambda: True)
    got = []
    for i in range(25):
        if i == 10:
            table.clock["now"] = BOUNDARY + 0.2
        got.append(ratelimit.hit("signin.ip", "m:1.2.3.4", limit=20, window_seconds=60, db=table))
        table.clock["now"] += 0.01
    assert [d.allowed for d in got] == [True] * 20 + [False] * 5
    assert table.log.count(("sweep",)) == 25
    assert ratelimit.peek("signin.ip", "m:1.2.3.4", window_seconds=60, db=table) == 25


def test_the_real_hit_counts_an_odd_windows_oldest_slice(table):
    """W = 125: an event early in the span sits in a slice that starts before `now - W`."""
    table.clock["now"] = 875.7
    assert ratelimit.hit("signin.ip", "x", limit=1, window_seconds=125, db=table).allowed
    table.clock["now"] = 1000.5                              # 124.8 s later: still in the window
    assert not ratelimit.hit("signin.ip", "x", limit=1, window_seconds=125, db=table).allowed


# ---- the sweep rides on every hit, bounded --------------------------------------------------------

class RecordingDb:
    """Records each statement `hit` sends; reads come back empty (no database)."""

    def __init__(self):
        self.calls = []

    def execute(self, statement, params=None):
        self.calls.append((str(statement), dict(params or {})))
        return []


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(ratelimit, "_key", lambda bucket, ident: f"k:{bucket}:{ident}")


def _sweeps(db):
    return [(sql, p) for sql, p in db.calls if sql.startswith("DELETE")]


@pytest.mark.parametrize("bucket", sorted(ratelimit.BUCKETS))
def test_every_bucket_sweeps_on_its_own_hits_not_only_sign_in(bucket, keyed, monkeypatch):
    """A run-hook or token-exchange install with no sign-ins still sweeps."""
    monkeypatch.setattr(ratelimit, "should_sweep", lambda: True)
    db = RecordingDb()
    assert ratelimit.hit(bucket, "x", limit=5, window_seconds=60, db=db).allowed
    (sql, params), = _sweeps(db)
    assert "LIMIT :n" in sql and "SKIP LOCKED" in sql and "window_start < :cut" in sql
    assert params["n"] == ratelimit.PURGE_BATCH


def test_most_hits_do_not_sweep(keyed, monkeypatch):
    monkeypatch.setattr(ratelimit, "should_sweep", lambda: False)
    db = RecordingDb()
    ratelimit.hit("run_hook.ip", "x", limit=5, window_seconds=60, db=db)
    assert _sweeps(db) == []


def test_a_sweep_is_occasional():
    assert 0 < ratelimit.PURGE_PROBABILITY <= 0.05
    assert 0 < ratelimit.PURGE_BATCH <= 1000
    runs = sum(ratelimit.should_sweep() for _ in range(20_000))
    assert 0 < runs < 20_000 * 0.05


def test_a_sweep_never_deletes_a_row_any_caller_still_counts():
    """The cutoff is past the longest window plus its slice, and no caller may use a longer one."""
    now = BOUNDARY + 1234.5
    cut = ratelimit.sweep_cutoff(now).timestamp()
    longest = ratelimit.MAX_WINDOW_SECONDS
    assert cut < ratelimit.span_start(now, longest)
    assert ratelimit.RETAIN_SECONDS >= longest + ratelimit.slice_seconds(longest)
    with pytest.raises(ValueError):
        ratelimit.hit("signin.ip", "x", limit=5, window_seconds=longest + 1, db=RecordingDb())


def test_every_window_in_use_fits_under_the_sweep():
    """Every literal window the product passes to hit/peek is within MAX_WINDOW_SECONDS."""
    import re
    from pathlib import Path

    from boss_engine.identity import claim, email_signin, signin, tokens  # noqa: F401
    from boss_engine.oidc_provider import clients, customers, protocol

    root = Path(ratelimit.__file__).resolve().parents[1]          # all of boss_engine
    literal = [int(m) for p in root.rglob("*.py")
               for m in re.findall(r"window_seconds=(\d+)", p.read_text(encoding="utf-8"))]
    named = [signin.ACCOUNT_WINDOW_SECONDS, clients.SECRET_FAILURE_WINDOW_S,
             *(pair[1] for pair in (customers.ACCOUNT_FAILURES, customers.IP_FAILURES,
                                    customers.MFA_FAILURES, customers.SIGNUPS_PER_IP,
                                    customers.CODES_PER_ACCOUNT, protocol.AUTHORIZE_PER_IP,
                                    protocol.TOKEN_PER_IP, protocol.TOKEN_PER_CLIENT))]
    assert literal and all(w <= ratelimit.MAX_WINDOW_SECONDS for w in literal + named)


def test_purge_never_cuts_inside_the_retention(monkeypatch):
    monkeypatch.setattr(ratelimit, "time", type("T", (), {"time": staticmethod(lambda: BOUNDARY)}))
    db = RecordingDb()
    ratelimit.purge(db, older_than_seconds=10)
    (_, params), = _sweeps(db)
    assert params["cut"].timestamp() == BOUNDARY - ratelimit.RETAIN_SECONDS
