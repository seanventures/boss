"""THE STAGE CLOCK STOPS WHILE A BUILD AGENT WAITS FOR A PERSON (BOSSAPP-814).

WHY. A build stage has a wall-time budget (governed `build_implement_budget_minutes`, carried as
the llm context's `stage_deadline`), a CLI session has a timeout cut to it (code_agent
`_cap_to_deadline`) and an idle killer (a session silent for `_IDLE_TIMEOUT` is ended as
stalled). With the MCP gateway (mcp_gateway.py) an agent's tool call can PARK while a person
answers a decision. That wait is the person's time, not the agent's: counted against the stage,
twenty minutes in the Approvals queue failed a build that was working, and the silent session
looked exactly like a stall and was killed.

So the gateway marks a run PARKED for as long as one of its calls waits (`parked`), and every
place that meters the stage reads the paused time back:

  * `extended(run_id, deadline, since=...)` — a deadline moved out by the time the run spent
    parked since the deadline was set (code_agent._stage_deadline, the governed implement
    budget's one seam);
  * `paused_between(run_id, t0)` — parked seconds since `t0` (a session's own timeout);
  * `is_parked(run_id)` — a session that is silent because it is parked is not stalled.

A PARK IS A ROW (run_parks, BOSSAPP-1642). The gateway that parks a call may run in another API
worker process than the one whose session meters the stage, so a park kept in one process's
memory was invisible to the deadline check in the other, and a parked run was killed as stalled.
Each `parked` block is one row (run_id, the process that holds it, started_at, ended_at); every
reader asks the table. A park left open by a process that died is no park (its call died with
it). Several parked calls of one run (two parallel asks) are one pause, not two: the intervals
are merged before they are summed.

THE CLOCK ALSO STOPS WHILE A CALL WAITS FOR A MODEL SLOT (BOSSAPP-1450). On a small host the
provider's lane holds one call at a time, and a session can wait minutes for it
(code_agent.PacedCodeAgent). That is queue time, not the stage's: the implement budget starts
when the model call starts. `waiting_for_a_slot(run_id)` records the wait; `extended()` moves the
deadline out by it (merged with the parks, so overlapping waits count once). A review seat has a
deadline of its own (review_seats.run_seats): a `WaitMeter` the seat runs under (`metering`)
counts the seat's own waits, so one seat waiting for a slot is never charged for another seat's
work. A wait is not a park: `is_parked` (a silent session is not stalled) reads parks only.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import random
import threading
import time
from typing import Any, Iterator, Optional

from sqlalchemy import text

_log = logging.getLogger("boss.stage_clock")
#: Parks of runs never forgotten (their process died) are swept this long after they began, by
#: one park in SWEEP_PROBABILITY.
KEEP_DAYS = 7
SWEEP_PROBABILITY = 0.01
_LOCK = threading.Lock()
#: (run_id, deadline) -> when this deadline was first read: the start of its stage's window when
#: the caller cannot say (`extended(since=None)`).
_FIRST_SEEN: dict[tuple[str, float], float] = {}
#: run_id -> [[start, end_or_None], ...]: the run's calls waiting for a model slot.
_QUEUED: dict[str, list[list[Optional[float]]]] = {}
_MAX_INTERVALS = 2_000
_MAX_ANCHORS = 4_096


@contextlib.contextmanager
def _recorded(book: dict, run_id: Optional[str]) -> Iterator[None]:
    if not run_id:
        yield
        return
    interval: list[Optional[float]] = [time.time(), None]
    with _LOCK:
        spans = book.setdefault(str(run_id), [])
        spans.append(interval)
        if len(spans) > _MAX_INTERVALS:
            del spans[: len(spans) - _MAX_INTERVALS]
    try:
        yield
    finally:
        with _LOCK:
            interval[1] = time.time()


class ParksUnknown(RuntimeError):
    """The run's parks could not be read: whether it is parked is not known. Every check that
    could end a session treats it as parked (never kills on a failed read) for
    UNKNOWN_GRACE_SECONDS; past that it judges on the last pause it could read (`known_or_last`),
    so a database that stays unreadable never lifts the deadline for good."""


#: How long failed park reads may keep every killer away (then the last read pause is used).
UNKNOWN_GRACE_SECONDS = 600.0
#: When the park reads started failing (monotonic), or None while they work.
_FAILING_SINCE: Optional[float] = None
#: cache: the last stopped time read for (run, since, parks, queued); used only once the reads
#: have failed for UNKNOWN_GRACE_SECONDS. Bounded; dropped by forget().
_LAST_READ: dict[tuple, float] = {}
_MAX_LAST_READ = 4_096


def failing_for() -> float:
    """Seconds the park reads have been failing (0 while they work)."""
    since = _FAILING_SINCE
    return 0.0 if since is None else max(0.0, time.monotonic() - since)


def _read_ok() -> None:
    global _FAILING_SINCE
    _FAILING_SINCE = None


def _read_failed() -> None:
    global _FAILING_SINCE
    if _FAILING_SINCE is None:
        _FAILING_SINCE = time.monotonic()
    if failing_for() >= UNKNOWN_GRACE_SECONDS:
        _log.error("stage clock: run_parks unreadable for %.0fs; deadlines now use the last pause "
                   "read", failing_for())


def known_or_last(compute, key: tuple) -> Optional[float]:
    """`compute()` (a stopped time read now), remembered under `key`; when the parks cannot be
    read: None within UNKNOWN_GRACE_SECONDS (judge nothing this time), then the last value read
    for `key` (0 when none): an unreadable database bounds a run again."""
    try:
        value = float(compute())
    except ParksUnknown:
        if failing_for() < UNKNOWN_GRACE_SECONDS:
            return None
        with _LOCK:
            return _LAST_READ.get(key, 0.0)
    with _LOCK:
        if key not in _LAST_READ and len(_LAST_READ) >= _MAX_LAST_READ:
            _LAST_READ.clear()
        _LAST_READ[key] = value
    return value


@contextlib.contextmanager
def _db() -> Iterator[Any]:
    """A short transaction on shared_state's own small pool (never the requests' pool)."""
    from ..shared_state import _connection

    with _connection(None) as c:
        yield c


def _open_park(run_id: str) -> Optional[int]:
    from .api_processes import current_id

    try:
        with _db() as c:
            if random.random() < SWEEP_PROBABILITY:
                c.execute(text("DELETE FROM run_parks WHERE started_at < now() - make_interval("
                               "days => :d)"), {"d": KEEP_DAYS})
            return int(c.execute(text(
                "INSERT INTO run_parks (run_id, owner_process, started_at) "
                "VALUES (:r, :p, to_timestamp(:t)) RETURNING id"),
                {"r": run_id, "p": current_id(), "t": time.time()}).scalar())
    except Exception:  # noqa: BLE001 — a park not recorded never stops the call that waits
        _log.warning("park not recorded run_id=%s", run_id, exc_info=True)
        return None


def max_park_seconds() -> float:
    """The most any one park counts: MAX_PARK_FACTOR x the gateway's ask timeout (a call waits no
    longer than that), at least MIN_MAX_PARK_SECONDS. A park whose close never landed stops
    counting there, so it can never lift a run's deadline for good."""
    from .mcp_gateway import ask_timeout_seconds

    try:
        ask = float(ask_timeout_seconds())
    except Exception:  # noqa: BLE001
        ask = 1800.0
    return max(MIN_MAX_PARK_SECONDS, MAX_PARK_FACTOR * ask)


MAX_PARK_FACTOR = 4.0
MIN_MAX_PARK_SECONDS = 2 * 3600.0
#: A close that failed is tried again this often, for at most CLOSE_RETRY_FOR seconds (past that
#: the park's bound, max_park_seconds, ends it anyway).
CLOSE_RETRY_SECONDS = 2.0
CLOSE_RETRY_FOR = 3600.0


def _close_park_once(park_id: int, ended: float) -> None:
    with _db() as c:
        c.execute(text("UPDATE run_parks SET ended_at = to_timestamp(:t) WHERE id = :i "
                       "AND ended_at IS NULL"), {"t": ended, "i": park_id})


def _close_park(park_id: Optional[int]) -> None:
    """End the park now. NEVER FIRE-AND-FORGET: a close that fails is retried in the background
    with the time the call really ended, so one database blip when a person answers never leaves
    the run parked (and its clock stopped) for the life of the process."""
    if park_id is None:
        return
    ended = time.time()
    try:
        _close_park_once(park_id, ended)
        return
    except Exception:  # noqa: BLE001
        _log.warning("park not closed id=%s; retrying", park_id, exc_info=True)

    def _retry() -> None:
        until = time.monotonic() + CLOSE_RETRY_FOR
        while time.monotonic() < until:
            time.sleep(CLOSE_RETRY_SECONDS)
            try:
                _close_park_once(park_id, ended)
                return
            except Exception:  # noqa: BLE001
                continue
        _log.error("park id=%s never closed; its bound (%.0fs) ends it", park_id,
                   max_park_seconds())

    threading.Thread(target=_retry, name="boss-park-close-retry", daemon=True).start()


#: While a park could not be recorded, it is tried again this often until it is.
PARK_RETRY_SECONDS = 2.0


@contextlib.contextmanager
def parked(run_id: Optional[str]) -> Iterator[None]:
    """The run is waiting on a person for the duration of the block (a run_parks row). A park the
    database could not take at once is recorded as soon as it can be, while the call waits."""
    if not run_id:
        yield
        return
    held: dict[str, Optional[int]] = {"id": _open_park(str(run_id))}
    stop = threading.Event()
    guard = threading.Lock()
    retry = None
    if held["id"] is None:
        def _retry() -> None:
            while not stop.wait(PARK_RETRY_SECONDS):
                got = _open_park(str(run_id))
                if got is None:
                    continue
                with guard:
                    if not stop.is_set():
                        held["id"] = got
                        return
                _close_park(got)          # recorded after the call ended: closed at once
                return

        retry = threading.Thread(target=_retry, name="boss-park-retry", daemon=True)
        retry.start()
    try:
        yield
    finally:
        with guard:
            stop.set()
            park_id = held["id"]
        _close_park(park_id)


def _parks(run_id: str) -> list[tuple[float, Optional[float]]]:
    """The run's parks as (start, end or None while open), wall-clock seconds; an open park
    whose process is gone is dropped (its call died with it)."""
    from .api_processes import is_alive, live_ids

    try:
        with _db() as c:
            rows = c.execute(text(
                "SELECT EXTRACT(EPOCH FROM started_at), EXTRACT(EPOCH FROM ended_at), owner_process "
                "FROM run_parks WHERE run_id = :r"), {"r": run_id}).all()
            live = live_ids(c) if any(r[1] is None for r in rows) else None
    except Exception as error:  # noqa: BLE001 — not known is never "not parked"
        _log.warning("parks not read run_id=%s", run_id, exc_info=True)
        _read_failed()
        raise ParksUnknown(str(run_id)) from error
    _read_ok()
    bound = max_park_seconds()
    now = time.time()
    out = []
    for start, end, owner in rows:
        if end is None and not is_alive(owner, live):
            continue
        start = float(start)
        # NO PARK COUNTS PAST ITS BOUND: an open one older than that has stopped (its close was
        # lost), and a closed one is clipped to it.
        end = float(end) if end is not None else (None if now - start < bound else start + bound)
        out.append((start, min(end, start + bound) if end is not None else None))
    return out


class WaitMeter:
    """The model-slot waits of ONE clock (a review seat), on that clock's own time source.
    Waits do not overlap within a seat (a seat makes one call at a time), so they are summed."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._total = 0.0
        self._open: list[float] = []

    def begin(self) -> float:
        started = self._clock()
        with self._lock:
            self._open.append(started)
        return started

    def end(self, started: float) -> None:
        with self._lock:
            if started in self._open:
                self._open.remove(started)
                self._total += max(0.0, self._clock() - started)

    def waited(self, now: Optional[float] = None) -> float:
        """Seconds waited so far, a wait still going counted up to `now`."""
        at = self._clock() if now is None else float(now)
        with self._lock:
            return self._total + sum(max(0.0, at - s) for s in self._open)


#: The meters the current call runs under (a review seat sets one; run_seats copies the context).
_METERS: contextvars.ContextVar[tuple] = contextvars.ContextVar("stage_clock_meters", default=())


@contextlib.contextmanager
def metering(meter: WaitMeter) -> Iterator[WaitMeter]:
    """Calls made inside the block count their model-slot waits on `meter`."""
    token = _METERS.set(_METERS.get() + (meter,))
    try:
        yield meter
    finally:
        _METERS.reset(token)


@contextlib.contextmanager
def waiting_for_a_slot(run_id: Optional[str]) -> Iterator[None]:
    """A call of `run_id` is waiting for a model slot for the duration of the block: queue time,
    which no stage budget or seat deadline counts (BOSSAPP-1450)."""
    meters = _METERS.get()
    opened = [(m, m.begin()) for m in meters]
    try:
        with _recorded(_QUEUED, run_id):
            yield
    finally:
        for meter, started in opened:
            meter.end(started)


def is_parked(run_id: Optional[str]) -> bool:
    """Is a call of the run waiting on a person? A park read that failed answers True: silence
    is never called a stall on a guess."""
    if not run_id:
        return False
    try:
        return any(end is None for _start, end in _parks(str(run_id)))
    except ParksUnknown:
        return failing_for() < UNKNOWN_GRACE_SECONDS


def paused_between(run_id: Optional[str], t0: float, t1: Optional[float] = None) -> float:
    """Seconds the run was parked inside [t0, t1] (t1: now), overlapping parks counted once.
    Raises ParksUnknown when the parks cannot be read (the caller must not end anything)."""
    return _merged(run_id, True, False, t0, t1)


def queued_between(run_id: Optional[str], t0: float, t1: Optional[float] = None) -> float:
    """Seconds a call of the run waited for a model slot inside [t0, t1], merged."""
    return _merged(run_id, False, True, t0, t1)


def stopped_between(run_id: Optional[str], t0: float, t1: Optional[float] = None) -> float:
    """Seconds the run's stage clock was stopped inside [t0, t1]: parked on a person or waiting
    for a model slot, an instant in both counted once."""
    return _merged(run_id, True, True, t0, t1)


def _merged(run_id: Optional[str], parks: bool, queued: bool, t0: float,
            t1: Optional[float]) -> float:
    if not run_id:
        return 0.0
    now = time.time()
    end_at = now if t1 is None else float(t1)
    found: list = list(_parks(str(run_id))) if parks else []
    if queued:
        with _LOCK:
            found += [tuple(span) for span in _QUEUED.get(str(run_id), ())]
    spans = [(float(s), float(e if e is not None else now)) for s, e in found]
    clipped = sorted((max(s, t0), min(e, end_at)) for s, e in spans
                     if min(e, end_at) > max(s, t0))
    total, cur_s, cur_e = 0.0, None, None
    for s, e in clipped:
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def paused_or_last(run_id: Optional[str], t0: float) -> Optional[float]:
    """paused_between(run_id, t0) through known_or_last: None means "judge nothing now"."""
    return known_or_last(lambda: paused_between(run_id, t0), (str(run_id), float(t0), "paused"))


def extended_or_last(run_id: Optional[str], deadline: Optional[float], *,
                     since: float) -> Optional[float]:
    """extended() through known_or_last: None means "judge nothing now" (or no deadline)."""
    if deadline is None or not run_id:
        return deadline
    stopped = known_or_last(lambda: stopped_between(run_id, float(since)),
                            (str(run_id), float(since), "stopped"))
    return None if stopped is None else float(deadline) + stopped


def extended(run_id: Optional[str], deadline: Optional[float], *,
             since: Optional[float] = None) -> Optional[float]:
    """`deadline` moved out by the time `run_id` spent parked, or waiting for a model slot, after
    `since` (the moment the deadline was set). Without `since`, the first time this deadline was read for the run is
    used: a stage reads its deadline when its first session starts, before anything could park.
    None stays None; a run that never parked gets its deadline back unchanged. Raises
    ParksUnknown when the parks cannot be read (the caller must not end anything on it)."""
    if deadline is None or not run_id:
        return deadline
    key = (str(run_id), float(deadline))
    if since is None:
        with _LOCK:
            if key not in _FIRST_SEEN and len(_FIRST_SEEN) >= _MAX_ANCHORS:
                _FIRST_SEEN.clear()
            since = _FIRST_SEEN.setdefault(key, time.time())
    return float(deadline) + stopped_between(run_id, float(since))


def forget(run_id: Optional[str]) -> None:
    """The run is over: drop what was kept for it."""
    if not run_id:
        return
    with _LOCK:
        _QUEUED.pop(str(run_id), None)
        for key in [k for k in _FIRST_SEEN if k[0] == str(run_id)]:
            del _FIRST_SEEN[key]
        for key in [k for k in _LAST_READ if k[0] == str(run_id)]:
            del _LAST_READ[key]
    try:
        with _db() as c:
            # Only ENDED parks: another grant's call of the same run may still be waiting.
            c.execute(text("DELETE FROM run_parks WHERE run_id = :r AND ended_at IS NOT NULL"),
                      {"r": str(run_id)})
    except Exception:  # noqa: BLE001 — the KEEP_DAYS sweep takes them later
        _log.debug("parks not forgotten run_id=%s", run_id, exc_info=True)


__all__ = ["ParksUnknown", "WaitMeter", "extended", "extended_or_last", "paused_or_last", "forget", "is_parked", "metering", "parked",
           "paused_between", "queued_between", "stopped_between", "waiting_for_a_slot"]
