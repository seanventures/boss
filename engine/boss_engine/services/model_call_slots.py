"""MODEL CALLS ARE COUNTED ACROSS PROCESSES, NOT PER PROCESS (BOSSAPP-1512).

The model lane's limiter (model_rate_limiter) is process-local: the API and the worker each let
three calls through and neither knew about the other's, while the worker's agent runs (a
workflow's parallel agent steps, on the kernel) and the meeting seats went through no limiter
at all. More agents at once would then simply mean more simultaneous calls on one account, and
the first sign of it would be the provider's 429.

This is the install-wide half: a semaphore in Postgres, one per provider lane.

    model_call_slots   one row per call in flight: provider, holder, expires_at
    model_call_lanes   the lane's learned cap and backoff, SHARED: a 429 anywhere halves the
                       cap for every process and starts one backoff (Retry-After honoured, up
                       to MAX_BACKOFF_SECONDS); sustained success adds one back (AIMD)

A slot is taken in one short transaction under an advisory lock on the lane (count the live
rows; below the cap and not backing off → insert), and given back by deleting the row. A row
lives LEASE_SECONDS and is renewed every RENEW_SECONDS by one small thread per process while
the process holds any — so a process that dies frees its slots within a minute, and no call
is ever capped by a row nobody holds.

The cap is BOSS_MODEL_SHARED_CONCURRENCY (default 16: a 16-way fan-out of light agents all
speak at once on a provider with the room) per provider lane; 0 turns the shared count off.
Waiting is measured (SlotHandle.waited_seconds), like the local lane's, so "the lane is full"
is never mistaken for "the model is slow". A database that cannot be reached never blocks a
call: the shared count is skipped and said once in the log (the local lane still applies).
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

#: How long a slot row lives without being renewed (a dead holder's slots free within this).
LEASE_SECONDS = 60
#: How often the holding process renews its rows.
RENEW_SECONDS = 20
#: The longest a shared backoff lasts, whatever Retry-After says (a quota reset is hours away:
#: that is the router's failover to answer, not a sleep here).
MAX_BACKOFF_SECONDS = 300.0
#: Successes before a halved cap is raised by one again.
RECOVER_AFTER = 5
#: Polling while the lane is full: from FIRST_WAIT up to MAX_WAIT seconds, with jitter.
FIRST_WAIT, MAX_WAIT = 0.05, 0.5

def shared_limit(settings: Any) -> int:
    """BOSS_MODEL_SHARED_CONCURRENCY: calls in flight per provider lane, install-wide (0 = off)."""
    try:
        return max(0, int(getattr(settings, "model_shared_concurrency", 16)))
    except (TypeError, ValueError):
        return 16


class SharedModelSlots:
    """A per-provider counting semaphore in Postgres, with a shared AIMD cap and backoff."""

    def __init__(self, engine: Any, *, limit: int, acquire_timeout_s: float = 600.0,
                 lease_seconds: int = LEASE_SECONDS, holder: Optional[str] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.engine = engine
        self.limit = max(1, int(limit))
        self.acquire_timeout_s = max(1.0, float(acquire_timeout_s))
        self.lease_seconds = max(5, int(lease_seconds))
        self.holder = holder or f"{socket.gethostname()}:{os.getpid()}"
        self._sleep, self._clock = sleep, clock
        self._held: set[str] = set()
        self._lock = threading.Lock()
        self._renewer: Optional[threading.Thread] = None
        self._broken = False

    # ── the lane ──────────────────────────────────────────────────────────────────────────
    def _try(self, provider: str) -> tuple[Optional[str], float]:
        """One attempt: (the slot id, 0) when taken, else (None, seconds the backoff has left)."""
        with self.engine.begin() as c:
            c.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                      {"k": f"boss.model_slots:{provider}"})
            c.execute(text("DELETE FROM model_call_slots WHERE provider = :p "
                           "AND expires_at <= now()"), {"p": provider})
            lane = c.execute(text(
                "SELECT cap, GREATEST(0, EXTRACT(EPOCH FROM (backoff_until - now()))) AS backoff "
                "FROM model_call_lanes WHERE provider = :p"), {"p": provider}).mappings().first()
            cap = min(self.limit, int(lane["cap"])) if lane else self.limit
            backoff = float(lane["backoff"] or 0.0) if lane else 0.0
            if backoff > 0:
                return None, backoff
            live = int(c.execute(text("SELECT count(*) FROM model_call_slots WHERE provider = :p"),
                                 {"p": provider}).scalar() or 0)
            if live >= max(1, cap):
                return None, 0.0
            slot_id = f"mslot_{uuid.uuid4().hex[:16]}"
            c.execute(text(
                "INSERT INTO model_call_slots (id, provider, holder, expires_at) VALUES "
                "(:i, :p, :h, now() + make_interval(secs => :ttl))"),
                {"i": slot_id, "p": provider, "h": self.holder, "ttl": self.lease_seconds})
        return slot_id, 0.0

    def acquire(self, provider: str) -> str:
        deadline = self._clock() + self.acquire_timeout_s
        wait = FIRST_WAIT
        while True:
            slot_id, backoff = self._try(provider)
            if slot_id:
                with self._lock:
                    self._held.add(slot_id)
                self._ensure_renewer()
                return slot_id
            now = self._clock()
            if now >= deadline:
                raise RateLimitAcquireTimeout(
                    f"could not acquire a {provider} model-call slot shared across BOSS's "
                    f"processes within {int(self.acquire_timeout_s)}s (cap {self.limit}, "
                    f"backoff_remaining={int(backoff)}s) — failing fast instead of holding the "
                    "job open.")
            pause = min(backoff, MAX_WAIT * 4) if backoff > 0 else wait
            self._sleep(max(0.01, min(pause, deadline - now)) * (0.75 + random.random() / 2))
            wait = min(MAX_WAIT, wait * 2)

    def release(self, slot_id: str) -> None:
        with self._lock:
            self._held.discard(slot_id)
        with self.engine.begin() as c:
            c.execute(text("DELETE FROM model_call_slots WHERE id = :i"), {"i": slot_id})

    @contextmanager
    def slot(self, provider: str) -> Iterator[SlotHandle]:
        """Hold one shared slot on `provider`'s lane for the body; a database that cannot be
        reached skips the shared count (once said in the log) and never blocks the call."""
        started = self._clock()
        slot_id = None
        if not self._broken:
            try:
                slot_id = self.acquire(provider)
            except RateLimitAcquireTimeout:
                raise
            except Exception:  # noqa: BLE001 — no table yet, or no database: never block a call
                self._broken = True
                log.warning("model-call slots: the shared count is unavailable; calls are "
                            "limited per process only", exc_info=True)
        handle = SlotHandle(waited_seconds=max(0.0, self._clock() - started))
        try:
            yield handle
        finally:
            if slot_id:
                try:
                    self.release(slot_id)
                except Exception:  # noqa: BLE001 — the row expires within LEASE_SECONDS
                    log.debug("model-call slot release failed", exc_info=True)

    # ── the shared AIMD ───────────────────────────────────────────────────────────────────
    def report_rate_limited(self, provider: str, retry_after_s: Optional[float] = None) -> None:
        """A call on this lane hit a rate limit: halve the install-wide cap and back off."""
        wait = min(MAX_BACKOFF_SECONDS, max(0.0, float(30.0 if retry_after_s is None
                                                       else retry_after_s)))
        try:
            with self.engine.begin() as c:
                c.execute(text(
                    "INSERT INTO model_call_lanes (provider, cap, backoff_until, successes) "
                    "VALUES (:p, GREATEST(1, :limit / 2), now() + make_interval(secs => :w), 0) "
                    "ON CONFLICT (provider) DO UPDATE SET "
                    "cap = GREATEST(1, LEAST(model_call_lanes.cap, :limit) / 2), "
                    "backoff_until = GREATEST(COALESCE(model_call_lanes.backoff_until, now()), "
                    "now() + make_interval(secs => :w)), successes = 0, updated_at = now()"),
                    {"p": provider, "limit": self.limit, "w": wait})
        except Exception:  # noqa: BLE001 — the local lane still backs off
            log.debug("model-call lane report failed", exc_info=True)

    def report_ok(self, provider: str) -> None:
        """A call succeeded: a halved cap creeps back one slot per RECOVER_AFTER successes."""
        try:
            with self.engine.begin() as c:
                c.execute(text(
                    "UPDATE model_call_lanes SET "
                    "cap = CASE WHEN successes + 1 >= :n THEN LEAST(:limit, cap + 1) ELSE cap END, "
                    "successes = CASE WHEN successes + 1 >= :n THEN 0 ELSE successes + 1 END, "
                    "updated_at = now() WHERE provider = :p AND cap < :limit"),
                    {"p": provider, "limit": self.limit, "n": RECOVER_AFTER})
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
        """Renew this process's rows while it holds any; ends when it holds none (the next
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
        """Every lane with a call in flight or a learned cap: {provider, in_flight, cap, limit,
        backoff_remaining_seconds}."""
        try:
            with self.engine.begin() as c:
                rows = c.execute(text(
                    "SELECT p AS provider, "
                    "(SELECT count(*) FROM model_call_slots s WHERE s.provider = p "
                    " AND s.expires_at > now()) AS in_flight, "
                    "(SELECT cap FROM model_call_lanes l WHERE l.provider = p) AS cap, "
                    "(SELECT GREATEST(0, EXTRACT(EPOCH FROM (backoff_until - now()))) "
                    " FROM model_call_lanes l WHERE l.provider = p) AS backoff "
                    "FROM (SELECT provider AS p FROM model_call_slots UNION "
                    "SELECT provider FROM model_call_lanes) lanes ORDER BY 1")).mappings().all()
        except Exception:  # noqa: BLE001
            return []
        return [{"provider": r["provider"], "in_flight": int(r["in_flight"] or 0),
                 "cap": min(self.limit, int(r["cap"])) if r["cap"] is not None else self.limit,
                 "limit": self.limit,
                 "backoff_remaining_seconds": round(float(r["backoff"] or 0.0), 1)}
                for r in rows]


_SHARED_LOCK = threading.Lock()
_SHARED: dict[tuple, SharedModelSlots] = {}


def shared_for(settings: Any, engine: Any = None) -> Optional[SharedModelSlots]:
    """This process's shared lanes (one per database and cap), or None when the count is off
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
    key = (str(engine.url), limit)
    with _SHARED_LOCK:
        lanes = _SHARED.get(key)
        if lanes is None:
            lanes = _SHARED[key] = SharedModelSlots(engine, limit=limit)
        return lanes


def reset_for_tests() -> None:
    with _SHARED_LOCK:
        _SHARED.clear()


class SharedSlotEngine:
    """A kernel Engine whose every round-trip holds a shared slot on its provider's lane, and
    reports a rate limit (or a success) to the shared cap. Everything else is the engine's."""

    def __init__(self, inner: Any, lanes: SharedModelSlots, provider: str):
        self._inner, self._lanes, self._provider = inner, lanes, provider

    def complete(self, req: Any, **kwargs: Any) -> Any:
        with self._lanes.slot(self._provider):
            try:
                turn = self._inner.complete(req, **kwargs)
            except Exception as exc:
                if is_rate_limit_error(exc):
                    self._lanes.report_rate_limited(self._provider,
                                                    getattr(exc, "retry_after", None))
                raise
        self._lanes.report_ok(self._provider)
        return turn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def shared_engine(inner: Any, settings: Any, *, name: Optional[str] = None,
                  engine: Any = None) -> Any:
    """`inner` with its round-trips counted on the shared lane of its provider, or `inner` as it
    is when the shared count is off."""
    if inner is None or isinstance(inner, SharedSlotEngine):
        return inner
    lanes = shared_for(settings, engine)
    if lanes is None:
        return inner
    provider = provider_of(name or str(getattr(inner, "name", "") or ""))
    return SharedSlotEngine(inner, lanes, provider)
