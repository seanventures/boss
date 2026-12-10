"""A circuit breaker per source — "never stranded" (docs/product/MODEL_ROUTER.md, Decision 14).

A call-time failure that says nothing about the work (a 5xx, a timeout, a refused connection,
a provider at capacity) marks its source failing for a short time. Selection skips a failing
source, and the step that failed retries at once on the next source in its tier: a failed call
has no session to preserve.

SHARED BY EVERY PROCESS (BOSSAPP-1642): a breaker is a `model_breakers` row (source, open_until,
reason, trial_at). With N API workers kept per process, each rediscovered an outage with its own
failing calls and each granted its own half-open trial (N trials every TRIAL_GAP_S). Reads go
through a snapshot of the open rows kept for SNAPSHOT_S (selection asks for every source on every
call); a trip, a close or a claim writes the row in one statement, and a trial is claimed with a
conditional UPDATE so exactly one process gets it. A database that cannot answer fails open: no
breaker, as when none tripped.

HALF-OPEN (Decision 21): an open breaker is a guess that the source is still down. When nothing
else can take the work, selection asks `claim_trial` for ONE trial call on it — at most one per
source every TRIAL_GAP_S — instead of refusing. A trial that succeeds closes the breaker
(`close`); one that fails re-trips it, and the caller waits (failover.wait_for_route).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Optional

from sqlalchemy import text

_log = logging.getLogger("boss.model_router.breaker")

#: How long a source stays out after a transient failure, unless the provider said how long.
DEFAULT_TTL_S = 90.0

#: At most one half-open trial call per source in this many seconds.
TRIAL_GAP_S = 20.0

#: How long this process reuses its read of the open breakers (selection reads every source).
SNAPSHOT_S = 1.0

_LOCK = threading.Lock()
#: cache: the last read of model_breakers ({"at": monotonic, "rows": {source: (reason or None,
#: seconds until it closes, seconds since its last trial)}}); a write here drops it.
_SNAPSHOT: dict[str, Any] = {}


def _db():
    from ...shared_state import _connection

    return _connection(None)


def _invalidate() -> None:
    with _LOCK:
        _SNAPSHOT.clear()


def _rows() -> dict[str, tuple[Optional[str], float, float]]:
    """{source: (reason, seconds until it closes, seconds since its last trial)}, as of now."""
    now = time.monotonic()
    with _LOCK:
        if _SNAPSHOT and now - _SNAPSHOT["at"] < SNAPSHOT_S:
            age = now - _SNAPSHOT["at"]
            return {k: (r, left - age, since + age) for k, (r, left, since) in _SNAPSHOT["rows"].items()}
    try:
        with _db() as c:
            got = c.execute(text(
                "SELECT source, reason, EXTRACT(EPOCH FROM (open_until - now())), "
                "COALESCE(EXTRACT(EPOCH FROM (now() - trial_at)), 1e9) FROM model_breakers "
                "WHERE open_until > now() OR trial_at > now() - make_interval(secs => :g)"),
                {"g": TRIAL_GAP_S}).all()
    except Exception:  # noqa: BLE001 — no answer is no breaker (fail open)
        _log.debug("breakers not read", exc_info=True)
        return {}
    rows = {str(r[0]): (r[1], float(r[2]), float(r[3])) for r in got}
    with _LOCK:
        _SNAPSHOT.clear()
        _SNAPSHOT.update({"at": time.monotonic(), "rows": rows})
    return rows


_TRANSIENT = re.compile(
    r"\b(5\d\d)\b|overloaded|timed? ?out|timeout|connection (?:refused|reset|error|aborted)|"
    r"temporarily unavailable|service unavailable|bad gateway|gateway time|upstream|"
    r"econnrefused|econnreset|name resolution|network is unreachable|remote end closed|"
    r"server disconnected|read error",
    re.IGNORECASE)


def kind_of(error: Optional[str]) -> Optional[str]:
    """'limit' | 'transient' | None for a call's error. A limit is the provider saying capacity
    will return (model_router.headroom parses when); transient is the call path failing."""
    if not error:
        return None
    from .headroom import windows_from_limit_message

    if windows_from_limit_message(error):
        return "limit"
    if _TRANSIENT.search(str(error)):
        return "transient"
    return None


def trip(engine: str, reason: str, seconds: Optional[float] = None) -> None:
    """`engine` is failing for `seconds` (DEFAULT_TTL_S), for every process. A failure IS an
    attempt: the next half-open trial waits TRIAL_GAP_S from it."""
    try:
        with _db() as c:
            c.execute(text(
                "INSERT INTO model_breakers (source, open_until, reason, trial_at) VALUES "
                "(:s, now() + make_interval(secs => :t), :r, now()) ON CONFLICT (source) DO UPDATE "
                "SET open_until = EXCLUDED.open_until, reason = EXCLUDED.reason, trial_at = now()"),
                {"s": engine, "t": float(seconds or DEFAULT_TTL_S), "r": str(reason)[:200]})
    except Exception:  # noqa: BLE001 — the call that failed already fails over
        _log.warning("breaker not tripped source=%s", engine, exc_info=True)
    _invalidate()


def open_reason(engine: str) -> Optional[str]:
    """Why `engine` is out right now, or None."""
    hit = _rows().get(engine)
    if not hit or hit[1] <= 0:
        return None
    return hit[0] or "failing"


def claim_trial(engine: str) -> bool:
    """One half-open trial call on an open breaker: True (and the trial is taken, for every
    process) when none was granted for `engine` in the last TRIAL_GAP_S."""
    try:
        with _db() as c:
            got = c.execute(text(
                "INSERT INTO model_breakers (source, open_until, trial_at) VALUES (:s, now(), now()) "
                "ON CONFLICT (source) DO UPDATE SET trial_at = now() "
                "WHERE model_breakers.trial_at IS NULL "
                "OR model_breakers.trial_at <= now() - make_interval(secs => :g) RETURNING 1"),
                {"s": engine, "g": TRIAL_GAP_S}).first()
    except Exception:  # noqa: BLE001 — fail open: the trial goes ahead
        _log.debug("trial not claimed source=%s", engine, exc_info=True)
        return True
    _invalidate()
    return got is not None


def seconds_until_trial(engine: str) -> float:
    """How long until `engine` may be tried again: its next half-open trial or its breaker
    closing, whichever comes first (0 when it is not open)."""
    hit = _rows().get(engine)
    if not hit or hit[1] <= 0:
        return 0.0
    return max(0.0, min(hit[1], TRIAL_GAP_S - hit[2]))


def close(engine: str) -> None:
    """A call on `engine` succeeded: it is not failing (a half-open trial that worked). Writes
    only when a row is known (every successful call asks)."""
    if engine not in _rows():
        return
    reset(engine)


def reset(engine: Optional[str] = None) -> None:
    try:
        with _db() as c:
            if engine is None:
                c.execute(text("DELETE FROM model_breakers"))
            else:
                c.execute(text("DELETE FROM model_breakers WHERE source = :s"), {"s": engine})
    except Exception:  # noqa: BLE001
        _log.debug("breakers not reset", exc_info=True)
    _invalidate()


def _age_trial_for_tests(engine: str, seconds: float) -> None:
    """Move `engine`'s last trial `seconds` into the past (tests only)."""
    with _db() as c:
        c.execute(text("UPDATE model_breakers SET trial_at = trial_at - make_interval(secs => :s) "
                       "WHERE source = :e"), {"s": float(seconds), "e": engine})
    _invalidate()
