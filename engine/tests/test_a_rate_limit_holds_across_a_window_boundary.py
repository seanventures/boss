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
