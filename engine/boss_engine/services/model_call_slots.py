"""MODEL CALLS ARE COUNTED ACROSS PROCESSES, NOT PER PROCESS (BOSSAPP-1512).

The model lane's limiter (model_rate_limiter) is process-local: the API and the worker each let
three calls through and neither knew about the other's, while the worker's agent runs (a
workflow's parallel agent steps, on the kernel) and the meeting seats went through no limiter
at all. More agents at once would then simply mean more simultaneous calls on one account, and
the first sign of it would be the provider's 429.

This is the install-wide half: a semaphore in Postgres, one per LANE.

    model_call_slots   one row per call in flight (`held`) or waiting its turn (`waiting`):
                       lane, holder, waiting_since, expires_at
    model_call_lanes   the lane's learned cap and backoff, SHARED: a 429 anywhere halves the
                       cap ONCE per backoff window and starts one backoff for every process
                       (Retry-After honoured, up to MAX_BACKOFF_SECONDS); sustained success adds
                       one back (AIMD)

LANES (lane_of). A lane is a provider and how it is paid for — `anthropic:subscription` (a CLI
login) is not `anthropic:api` (a key): a subscription's usage limit must never back off the
callers on a key. A LONG SESSION (a coding CLI's whole stage, through model_rate_limiter) holds
its slot on the lane's `:sessions` lane, with its own cap (BOSS_MODEL_SHARED_SESSIONS), so a
build that holds one for half an hour never takes a slot a short turn (a kernel agent's round
trip, a meeting seat) is waiting for.

TAKING A SLOT IS FIFO. A waiter writes a `waiting` row; each attempt, in one short transaction
under a transaction-scoped advisory lock on the lane (never a session lock: a pooler would break
it), grants the oldest waiter only: below the cap, not backing off, nobody waiting ahead. The
head of the queue asks again within 50 ms, the rest more slowly the further back they are, so a
full lane is not polled sixteen times a tick and no waiter loses every round to its deadline.

A held row lives LEASE_SECONDS and is renewed every RENEW_SECONDS by one small thread per process
while the process holds any; a waiting row lives WAIT_SECONDS and is renewed by its waiter's own
attempts — so a dead process frees its slots and its place within a minute. The slots use their
own small connection pool, so sixteen agents holding the worker's connections never starve them.

BOSS_MODEL_SHARED_CONCURRENCY is the cap of a short-turn lane (default 16: a 16-way fan-out of
light agents speaks at once on a provider with the room); 0 turns the shared count off. Waiting
is measured (SlotHandle.waited_seconds) like the local lane's. A database that cannot be
reached never blocks a call: the shared count is skipped for UNAVAILABLE_COOLDOWN_SECONDS and
tried again (the local lane still applies).

PACING IS SHARED TOO (BOSSAPP-1642). A lane may carry a minimum interval between call STARTS
(`pace_seconds`, BOSS_MODEL_MIN_INTERVAL_MS for the long-session lanes): model_call_lanes.
next_start_at, checked and moved in the same locked transaction that grants the slot, so N worker
processes start calls no faster than one did. A slot that could not be counted (the database was
unreachable) says so (SlotHandle.counted = False): the caller (model_rate_limiter) then applies its
CONSERVATIVE local floor, so a database error never removes the pacing and floods a provider.
"""
from __future__ import annotations

import logging
import os
import random
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from sqlalchemy import text

from .model_rate_limiter import (RateLimitAcquireTimeout, SlotHandle, is_rate_limit_error,
                                 provider_of)

log = logging.getLogger("boss.model_call_slots")

#: How long a held row lives without being renewed (a dead holder's slots free within this).
LEASE_SECONDS = 60
#: How long a waiting row lives without its waiter asking again.
WAIT_SECONDS = 15
#: How often the holding process renews its rows.
RENEW_SECONDS = 20
#: The longest a shared backoff lasts, whatever Retry-After says (a quota reset is hours away:
#: that is the router's failover to answer, not a sleep here).
MAX_BACKOFF_SECONDS = 300.0
#: Successes before a halved cap is raised by one again.
RECOVER_AFTER = 5
#: The head of the queue asks again after FIRST_WAIT; each waiter ahead adds FIRST_WAIT, up to
#: MAX_WAIT.
FIRST_WAIT, MAX_WAIT = 0.05, 1.0
#: After the database could not be reached, calls go uncounted this long, then it is tried again.
UNAVAILABLE_COOLDOWN_SECONDS = 60.0
#: Long sessions' lanes: BOSS_MODEL_SHARED_SESSIONS (default) per provider.
DEFAULT_SESSIONS = 6
SESSIONS = ":sessions"


def shared_limit(settings: Any) -> int:
    """BOSS_MODEL_SHARED_CONCURRENCY: short calls in flight per lane, install-wide (0 = off)."""
    try:
        return max(0, int(getattr(settings, "model_shared_concurrency", 16)))
    except (TypeError, ValueError):
        return 16


def sessions_limit(settings: Any) -> int:
    try:
        return max(1, int(getattr(settings, "model_shared_sessions", DEFAULT_SESSIONS)))
    except (TypeError, ValueError):
        return DEFAULT_SESSIONS


#: Engine names that are a subscription login (a CLI), not an API key.
_SUBSCRIPTION_MARKS = ("cli", "claude_code", "codex", "subscription", "guest:")


def lane_of(engine: Optional[str]) -> str:
    """The lane of one engine: its provider and how it is paid for (`anthropic:subscription`,
    `anthropic:api`, `openai:subscription`, ...)."""
    e = str(engine or "").lower()
    paid = "subscription" if any(mark in e for mark in _SUBSCRIPTION_MARKS) else "api"
    provider = "openai" if "codex" in e else provider_of(e)
    return f"{provider}:{paid}"


def _own_pool(engine: Any) -> Any:
    """A small pool of the same database for the slots alone (never starved by the callers')."""
    from sqlalchemy import create_engine

    try:
        return create_engine(engine.url, future=True, pool_size=1, max_overflow=3,
                             pool_pre_ping=True)
    except Exception:  # noqa: BLE001 — an engine without a URL (a test double): share it
        return engine


class SharedModelSlots:
    """Per-lane FIFO counting semaphores in Postgres, with a shared AIMD cap and backoff."""

    def __init__(self, engine: Any, *, limit: int, session_limit: int = DEFAULT_SESSIONS,
                 pace_seconds: float = 0.0,
                 acquire_timeout_s: float = 600.0, lease_seconds: int = LEASE_SECONDS,
                 holder: Optional[str] = None, own_pool: bool = True,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.engine = _own_pool(engine) if own_pool else engine
        self.limit = max(1, int(limit))
        self.session_limit = max(1, int(session_limit))
        #: The minimum interval between call starts on a long-session lane, install-wide.
        self.pace_seconds = max(0.0, float(pace_seconds))
        self.acquire_timeout_s = max(1.0, float(acquire_timeout_s))
        self.lease_seconds = max(5, int(lease_seconds))
        self.holder = holder or f"{socket.gethostname()}:{os.getpid()}"
        self._sleep, self._clock = sleep, clock
        self._held: set[str] = set()
        self._lock = threading.Lock()
        self._renewer: Optional[threading.Thread] = None
        self._unavailable_until = 0.0

    def cap_of(self, lane: str) -> int:
        return self.session_limit if lane.endswith(SESSIONS) else self.limit

    def pace_of(self, lane: str) -> float:
        return self.pace_seconds if lane.endswith(SESSIONS) else 0.0

    # ── the lane ──────────────────────────────────────────────────────────────────────────
    def _try(self, lane: str, slot_id: str, first: bool) -> tuple[bool, float, int]:
        """One attempt for `slot_id`: (granted, seconds the backoff has left, waiters ahead)."""
        limit = self.cap_of(lane)
        with self.engine.begin() as c:
            c.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                      {"k": f"boss.model_slots:{lane}"})
            c.execute(text("DELETE FROM model_call_slots WHERE provider = :p "
                           "AND expires_at <= now()"), {"p": lane})
            if first:
                c.execute(text(
                    "INSERT INTO model_call_slots (id, provider, holder, state, waiting_since, "
                    "expires_at) VALUES (:i, :p, :h, 'waiting', clock_timestamp(), "
                    "now() + make_interval(secs => :ttl))"),
                    {"i": slot_id, "p": lane, "h": self.holder, "ttl": WAIT_SECONDS})
            else:
                c.execute(text("UPDATE model_call_slots SET expires_at = now() + "
                               "make_interval(secs => :ttl) WHERE id = :i"),
                          {"i": slot_id, "ttl": WAIT_SECONDS})
            lane_row = c.execute(text(
                "SELECT cap, GREATEST(0, EXTRACT(EPOCH FROM (backoff_until - now()))) AS backoff, "
                "GREATEST(0, EXTRACT(EPOCH FROM (next_start_at - now()))) AS pace "
                "FROM model_call_lanes WHERE provider = :p"), {"p": lane}).mappings().first()
            cap = min(limit, int(lane_row["cap"])) if lane_row else limit
            backoff = float(lane_row["backoff"] or 0.0) if lane_row else 0.0
            # The pacing wait counts as a (short) backoff for this attempt: nobody starts before
            # next_start_at, in any process.
            backoff = max(backoff, float(lane_row["pace"] or 0.0) if lane_row else 0.0)
            counts = c.execute(text(
                "SELECT count(*) FILTER (WHERE state = 'held') AS held, "
                "count(*) FILTER (WHERE state = 'waiting' AND (waiting_since, id) < "
                "(SELECT waiting_since, id FROM model_call_slots WHERE id = :i)) AS ahead "
                "FROM model_call_slots WHERE provider = :p"),
                {"p": lane, "i": slot_id}).mappings().first()
            held, ahead = int(counts["held"] or 0), int(counts["ahead"] or 0)
            if backoff > 0 or ahead > 0 or held >= max(1, cap):
                return False, backoff, ahead
            c.execute(text(
                "UPDATE model_call_slots SET state = 'held', "
                "expires_at = now() + make_interval(secs => :ttl) WHERE id = :i"),
                {"i": slot_id, "ttl": self.lease_seconds})
            pace = self.pace_of(lane)
            if pace > 0:
                c.execute(text(
                    "INSERT INTO model_call_lanes (provider, cap, next_start_at) VALUES "
                    "(:p, :limit, now() + make_interval(secs => :s)) ON CONFLICT (provider) DO "
                    "UPDATE SET next_start_at = now() + make_interval(secs => :s), updated_at = now()"),
                    {"p": lane, "limit": limit, "s": pace})
        return True, 0.0, 0

    def acquire(self, lane: str) -> str:
        deadline = self._clock() + self.acquire_timeout_s
        slot_id = f"mslot_{uuid.uuid4().hex[:16]}"
        first = True
        try:
            while True:
                granted, backoff, ahead = self._try(lane, slot_id, first)
                first = False
                if granted:
                    with self._lock:
                        self._held.add(slot_id)
                    self._ensure_renewer()
                    return slot_id
                now = self._clock()
                if now >= deadline:
                    raise RateLimitAcquireTimeout(
                        f"could not acquire a {lane} model-call slot shared across BOSS's "
                        f"processes within {int(self.acquire_timeout_s)}s (cap "
                        f"{self.cap_of(lane)}, {ahead} waiting ahead, "
                        f"backoff_remaining={int(backoff)}s) — failing fast instead of holding "
                        "the job open.")
                pause = (min(backoff, MAX_WAIT * 4) if backoff > 0
                         else min(MAX_WAIT, FIRST_WAIT * (1 + ahead)))
                self._sleep(max(0.01, min(pause, deadline - now)) * (0.85 + random.random() * 0.3))
        except BaseException:
            self._forget(slot_id)
            raise

    def _forget(self, slot_id: str) -> None:
        try:
            with self.engine.begin() as c:
                c.execute(text("DELETE FROM model_call_slots WHERE id = :i"), {"i": slot_id})
        except Exception:  # noqa: BLE001 — the row expires on its own
            log.debug("model-call slot cleanup failed", exc_info=True)

    def release(self, slot_id: str) -> None:
        with self._lock:
            self._held.discard(slot_id)
        with self.engine.begin() as c:
            c.execute(text("DELETE FROM model_call_slots WHERE id = :i"), {"i": slot_id})

    @contextmanager
    def slot(self, lane: str, *, session: bool = False) -> Iterator[SlotHandle]:
        """Hold one shared slot on `lane` (its `:sessions` lane for a long session) for the
        body. A database that cannot be reached skips the shared count for a cooldown (said in
        the log) and never blocks the call."""
        lane = lane + SESSIONS if session and not lane.endswith(SESSIONS) else lane
        started = self._clock()
        slot_id = None
        if self._clock() >= self._unavailable_until:
            try:
                slot_id = self.acquire(lane)
            except RateLimitAcquireTimeout:
                raise
            except Exception:  # noqa: BLE001 — no table yet, or no database: never block a call
                self._unavailable_until = self._clock() + UNAVAILABLE_COOLDOWN_SECONDS
                log.warning("model-call slots: the shared count is unavailable; calls are "
                            "limited per process only for %ss", int(UNAVAILABLE_COOLDOWN_SECONDS),
                            exc_info=True)
        handle = SlotHandle(waited_seconds=max(0.0, self._clock() - started),
                            counted=slot_id is not None)
        try:
            yield handle
        finally:
            if slot_id:
                try:
                    self.release(slot_id)
                except Exception:  # noqa: BLE001 — the row expires within LEASE_SECONDS
                    log.debug("model-call slot release failed", exc_info=True)

    # ── the shared AIMD ───────────────────────────────────────────────────────────────────
    def report_rate_limited(self, lane: str, retry_after_s: Optional[float] = None) -> None:
        """A call on `lane` hit a rate limit: halve the install-wide cap — ONCE per backoff
        window, so sixteen agents meeting the same 429 halve it once, not to one — and back
        every process off."""
        limit = self.cap_of(lane)
        wait = min(MAX_BACKOFF_SECONDS, max(0.0, float(30.0 if retry_after_s is None
                                                       else retry_after_s)))
        try:
            with self.engine.begin() as c:
                c.execute(text(
                    "INSERT INTO model_call_lanes (provider, cap, backoff_until, successes) "
                    "VALUES (:p, GREATEST(1, :limit / 2), now() + make_interval(secs => :w), 0) "
                    "ON CONFLICT (provider) DO UPDATE SET "
                    "cap = CASE WHEN model_call_lanes.backoff_until IS NULL "
                    "  OR model_call_lanes.backoff_until <= now() "
                    "  THEN GREATEST(1, LEAST(model_call_lanes.cap, :limit) / 2) "
                    "  ELSE model_call_lanes.cap END, "
                    "backoff_until = GREATEST(COALESCE(model_call_lanes.backoff_until, now()), "
                    "now() + make_interval(secs => :w)), successes = 0, updated_at = now()"),
                    {"p": lane, "limit": limit, "w": wait})
        except Exception:  # noqa: BLE001 — the local lane still backs off
            log.debug("model-call lane report failed", exc_info=True)

    def report_ok(self, lane: str) -> None:
        """A call succeeded: a halved cap creeps back one slot per RECOVER_AFTER successes."""
        try:
            with self.engine.begin() as c:
                c.execute(text(
                    "UPDATE model_call_lanes SET "
                    "cap = CASE WHEN successes + 1 >= :n THEN LEAST(:limit, cap + 1) ELSE cap END, "
                    "successes = CASE WHEN successes + 1 >= :n THEN 0 ELSE successes + 1 END, "
                    "updated_at = now() WHERE provider = :p AND cap < :limit"),
                    {"p": lane, "limit": self.cap_of(lane), "n": RECOVER_AFTER})
        except Exception:  # noqa: BLE001
            log.debug("model-call lane report failed", exc_info=True)

    # ── keeping held rows alive ───────────────────────────────────────────────────────────
    def _ensure_renewer(self) -> None:
        with self._lock:
            if self._renewer is not None and self._renewer.is_alive():
                return
            self._renewer = threading.Thread(target=self._renew_loop, name="model-slot-renew",
                                             daemon=True)
            self._renewer.start()

    def _renew_loop(self) -> None:
        """Renew this process's held rows while it holds any; ends when it holds none (the next
        acquire starts it again), so an idle process keeps no thread for this."""
        while True:
            time.sleep(RENEW_SECONDS)
            with self._lock:
                held = sorted(self._held)
                if not held:
                    self._renewer = None
                    return
            try:
                with self.engine.begin() as c:
                    c.execute(text(
                        "UPDATE model_call_slots SET expires_at = now() + "
                        "make_interval(secs => :ttl) WHERE id = ANY(:ids)"),
                        {"ttl": self.lease_seconds, "ids": held})
            except Exception:  # noqa: BLE001 — tried again next round
                log.debug("model-call slot renewal failed", exc_info=True)

    def snapshot(self) -> list[dict[str, Any]]:
        """Every lane with a call in flight, a waiter or a learned cap: {lane, in_flight,
        waiting, cap, limit, backoff_remaining_seconds}."""
        try:
            with self.engine.begin() as c:
                rows = c.execute(text(
                    "SELECT p AS lane, "
                    "(SELECT count(*) FROM model_call_slots s WHERE s.provider = p "
                    " AND s.state = 'held' AND s.expires_at > now()) AS in_flight, "
                    "(SELECT count(*) FROM model_call_slots s WHERE s.provider = p "
                    " AND s.state = 'waiting' AND s.expires_at > now()) AS waiting, "
                    "(SELECT cap FROM model_call_lanes l WHERE l.provider = p) AS cap, "
                    "(SELECT GREATEST(0, EXTRACT(EPOCH FROM (backoff_until - now()))) "
                    " FROM model_call_lanes l WHERE l.provider = p) AS backoff "
                    "FROM (SELECT provider AS p FROM model_call_slots UNION "
                    "SELECT provider FROM model_call_lanes) lanes ORDER BY 1")).mappings().all()
        except Exception:  # noqa: BLE001
            return []
        out = []
        for r in rows:
            limit = self.cap_of(str(r["lane"]))
            out.append({"lane": r["lane"], "provider": r["lane"],
                        "in_flight": int(r["in_flight"] or 0), "waiting": int(r["waiting"] or 0),
                        "cap": min(limit, int(r["cap"])) if r["cap"] is not None else limit,
                        "limit": limit,
                        "backoff_remaining_seconds": round(float(r["backoff"] or 0.0), 1)})
        return out


_SHARED_LOCK = threading.Lock()
_SHARED: dict[tuple, SharedModelSlots] = {}


def shared_for(settings: Any, engine: Any = None) -> Optional[SharedModelSlots]:
    """This process's shared lanes (one per database and caps), or None when the count is off
    (BOSS_MODEL_SHARED_CONCURRENCY=0, burst mode) or there is no Postgres to count in."""
    limit = shared_limit(settings)
    if limit <= 0 or bool(getattr(settings, "model_burst_mode", False)):
        return None
    try:
        if engine is None:
            from ..db import get_engine

            engine = get_engine(settings)
        if not str(engine.dialect.name).startswith("postgres"):
            return None
    except Exception:  # noqa: BLE001
        return None
    sessions = sessions_limit(settings)
    pace_ms = max(0, int(getattr(settings, "model_min_interval_ms", 0) or 0))
    key = (engine.url.render_as_string(hide_password=True), limit, sessions, pace_ms)
    with _SHARED_LOCK:
        lanes = _SHARED.get(key)
        if lanes is None:
            lanes = _SHARED[key] = SharedModelSlots(
                engine, limit=limit, session_limit=sessions,
                pace_seconds=max(0, int(getattr(settings, "model_min_interval_ms", 0) or 0)) / 1000.0)
        return lanes


def reset_for_tests() -> None:
    with _SHARED_LOCK:
        _SHARED.clear()


class SharedSlotEngine:
    """A kernel Engine whose every round-trip holds a shared slot on its lane, and reports a
    rate limit (or a success) to the lane's shared cap. Everything else is the engine's."""

    def __init__(self, inner: Any, lanes: SharedModelSlots, lane: str):
        self._inner, self._lanes, self._lane = inner, lanes, lane

    def complete(self, req: Any, **kwargs: Any) -> Any:
        with self._lanes.slot(self._lane):
            try:
                turn = self._inner.complete(req, **kwargs)
            except Exception as exc:
                if is_rate_limit_error(exc):
                    self._lanes.report_rate_limited(self._lane,
                                                    getattr(exc, "retry_after", None))
                raise
        self._lanes.report_ok(self._lane)
        return turn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def shared_engine(inner: Any, settings: Any, *, name: Optional[str] = None,
                  engine: Any = None) -> Any:
    """`inner` with its round-trips counted on the shared lane of its engine, or `inner` as it
    is when the shared count is off."""
    if inner is None or isinstance(inner, SharedSlotEngine):
        return inner
    lanes = shared_for(settings, engine)
    if lanes is None:
        return inner
    return SharedSlotEngine(inner, lanes, lane_of(name or str(getattr(inner, "name", "") or "")))
