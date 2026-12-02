"""A HOST THAT SLEPT IS NOT A STALLED BUILD (video 2 practice run 2, 2026-12-02).

The bad-file build crun_4cfa53ed sat for 17 minutes between its review and its pull request:
no model call, no log line from the API or the worker, no Postgres checkpoint. The laptop's lid
was closed (pmset: "Entering Sleep state due to 'Clamshell Sleep'" 12:52 UTC, wake 13:11:35),
and Docker's VM froze with it. On wake the job's lease had lapsed, a second worker slot leased it
("job_redelivered … in-flight work was lost") and the API joined the still-live execution
("code_task_redelivery_joined"). Nothing was lost — but every surface read it as a stall and the
worker said work had been thrown away.

BOSS cannot keep a sleeping laptop awake. What it can do is know: this watch ticks every few
seconds and, when the wall clock moved far more than its sleep, records that THIS PROCESS WAS
FROZEN (the host slept, or the VM was paused) for that long. Every build executing here at the
time gets `code_task.host_suspended` on its timeline, and a redelivery that joins a live
execution says the lease lapsed while the host slept instead of "already executing".
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

_log = logging.getLogger("boss.host_suspend")

#: How often the watch looks at the clock.
TICK_SECONDS = 5.0
#: A gap this much longer than the tick is a freeze, not scheduling noise.
SUSPENDED_AFTER_SECONDS = 60.0
#: How many freezes are kept in memory (the newest last).
KEEP = 20

_LOCK = threading.Lock()
_SUSPENSIONS: list[dict[str, Any]] = []
_STATE: dict[str, Any] = {"last": None, "thread": None}


def observe(now: float, *, last: Optional[float] = None,
            tick: float = TICK_SECONDS) -> Optional[dict[str, Any]]:
    """Feed one clock reading (epoch seconds). Returns the freeze it reveals, if any:
    {start, end, seconds} — start/end as epoch seconds."""
    with _LOCK:
        prev = _STATE["last"] if last is None else last
        _STATE["last"] = now
        if prev is None:
            return None
        gap = now - prev - tick
        if gap < SUSPENDED_AFTER_SECONDS:
            return None
        found = {"start": prev + tick, "end": now, "seconds": int(gap)}
        _SUSPENSIONS.append(found)
        del _SUSPENSIONS[:-KEEP]
        return found


def suspended_between(start: float, end: float) -> int:
    """Seconds this process was frozen within [start, end] (epoch seconds)."""
    with _LOCK:
        return int(sum(max(0.0, min(end, s["end"]) - max(start, s["start"]))
                       for s in _SUSPENSIONS))


def last_suspension(within_seconds: float, *, now: Optional[float] = None
                    ) -> Optional[dict[str, Any]]:
    """The newest freeze that ended within `within_seconds` of `now`, or None."""
    now = time.time() if now is None else now
    with _LOCK:
        for s in reversed(_SUSPENSIONS):
            if now - s["end"] <= within_seconds:
                return dict(s)
    return None


def _hhmm(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%H:%M")


def words(s: dict[str, Any]) -> str:
    """'the host was asleep for 15 min (12:56–13:11 UTC)'."""
    minutes = max(1, round(int(s["seconds"]) / 60))
    return (f"the host was asleep for {minutes} min ({_hhmm(s['start'])}–{_hhmm(s['end'])} UTC)")


def record_on_executing_runs(engine: Any, found: dict[str, Any],
                             executing: Optional[Callable[[], list]] = None) -> int:
    """Put the freeze on the timeline of every build this process was executing. Returns how
    many runs got it. Never raises."""
    try:
        from sqlalchemy import text

        from . import run_liveness
        from .core import emit_event

        ids = list(executing() if executing else run_liveness.executing_ids())
        if not ids:
            return 0
        n = 0
        with engine.begin() as c:
            for run_id in ids:
                pid = c.execute(text("SELECT project_id FROM code_task_runs WHERE id = :r"),
                                {"r": run_id}).scalar()
                if not pid:
                    continue
                emit_event(c, pid, "code_task.host_suspended", "boss", "code_task_run", run_id,
                           {"seconds": int(found["seconds"]), "said": words(found).capitalize()
                            + "; the build carried on when it woke.",
                            "from": datetime.fromtimestamp(found["start"], tz=timezone.utc)
                            .isoformat(),
                            "to": datetime.fromtimestamp(found["end"], tz=timezone.utc)
                            .isoformat()})
                n += 1
        return n
    except Exception:  # noqa: BLE001 — telemetry never stops the watch
        _log.info("host suspension not recorded on runs", exc_info=True)
        return 0


def start(engine: Any) -> None:
    """Start the watch (once per process)."""
    if _STATE["thread"] is not None:
        return

    def loop() -> None:
        while True:
            found = observe(time.time())
            if found is not None:
                _log.warning("host_resumed_after_suspension seconds=%s — %s", found["seconds"],
                             words(found))
                record_on_executing_runs(engine, found)
            time.sleep(TICK_SECONDS)

    t = threading.Thread(target=loop, name="host-suspend-watch", daemon=True)
    _STATE["thread"] = t
    t.start()


def _reset_for_tests() -> None:
    with _LOCK:
        _SUSPENSIONS.clear()
        _STATE["last"] = None
