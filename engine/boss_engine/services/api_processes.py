"""Every API process, by a database heartbeat, and one leader per background job (BOSSAPP-1643).

The API ran as ONE process, and its background jobs were written for that: the reaper ended
every process tree on its node that was not live IN ITS OWN MEMORY, a boot sweep failed every
deployment in flight, the system doctor and the local supervisor each assumed they were alone.
With N worker processes each of those turns on its siblings (the reaper kills their builds every
minute). Two things fix the class, here:

* WHO IS ALIVE is a row, not a memory. Each API process registers in `api_processes` and beats
  every HEARTBEAT_SECONDS. Its id is `<node>:<pid>:<nonce>` (node: the container that can see its
  pids, resource_ledger.node_id). Another process is alive while its beat is fresh AND, on the same
  node, its pid still exists — so a crashed sibling is known dead at once, not after the window.
  What a process owns carries its id (owned_resources.owner_process,
  deployment_runs.executor_process), and only an owner that is gone has its work ended.
* ONE HOLDER PER JOB. `holds(engine, family)` takes or renews the job's lease in
  ha_scheduler_leases (ha_control_plane.PostgresLeaseBackend: an advisory lock serialises the
  handoff, a fencing token counts it). A holder that dies stops renewing and another process takes
  the job within the lease's ttl. Each tick asks again; nothing is remembered in memory.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
import time
import uuid
from datetime import timedelta
from typing import Any, Optional

from sqlalchemy import text

from .resource_ledger import node_id

_log = logging.getLogger("boss.api_processes")

#: How often each process beats, and how long a silent one still counts as alive.
HEARTBEAT_SECONDS = 15.0
STALE_SECONDS = 90.0
#: Rows of processes silent this long are deleted by any beat.
FORGET_AFTER_SECONDS = 24 * 3600

#: The table and the two owner columns live in db/schema.sql (beside owned_resources).

_ID: Optional[str] = None
_ID_PID: Optional[int] = None
_ID_LOCK = threading.Lock()


def current_id() -> str:
    """This process's id. A new one after a fork (another pid is another process)."""
    global _ID, _ID_PID
    pid = os.getpid()
    with _ID_LOCK:
        if _ID is None or _ID_PID != pid:
            _ID = f"{node_id()}:{pid}:{uuid.uuid4().hex[:8]}"
            _ID_PID = pid
        return _ID


def parse(process_id: Optional[str]) -> tuple[str, Optional[int]]:
    """(node, pid) of an id made by current_id; ("", None) for anything else."""
    parts = str(process_id or "").rsplit(":", 2)
    if len(parts) != 3:
        return "", None
    try:
        return parts[0], int(parts[1])
    except ValueError:
        return parts[0], None


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def process_start(pid: int) -> Optional[str]:
    """When process `pid` started, as the OS says (Linux: /proc/<pid>/stat starttime, in clock
    ticks since boot; elsewhere: `ps -o lstart=`). Another process given the same pid later has
    another start. None when it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read().decode("utf-8", "replace")
        rest = raw[raw.rfind(")") + 2:].split()
        return rest[19]
    except (OSError, IndexError):
        pass
    try:
        import subprocess

        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


# ── this process's own beat ─────────────────────────────────────────────────────────────────
#
# A LEADER THAT WAS ITSELF CUT OFF DECLARES NOBODY DEAD (#520 review). Through a database outage
# (an update's Postgres restart, a failover) every process's beat fails; on recovery the leader's
# first tick would find every sibling "stale" before their next beat and end their builds. So a
# process may call a beat-only sibling dead only once its OWN beat has been fresh, without a
# failure, for STALE_SECONDS: by then every live sibling has beaten too.

_FRESH_SINCE: Optional[float] = None


def _beat_succeeded() -> None:
    global _FRESH_SINCE
    if _FRESH_SINCE is None:
        _FRESH_SINCE = time.monotonic()


def _beat_failed() -> None:
    global _FRESH_SINCE
    _FRESH_SINCE = None


def settled() -> bool:
    """Has this process's own beat been fresh, without a failure, for STALE_SECONDS?"""
    return _FRESH_SINCE is not None and time.monotonic() - _FRESH_SINCE >= STALE_SECONDS


def beat(engine: Any) -> None:
    """Say this process is alive (and forget processes silent for a day)."""
    pid = os.getpid()
    try:
        with engine.begin() as c:
            c.execute(text(
                "INSERT INTO api_processes (process_id, node, pid, pid_start) "
                "VALUES (:id, :n, :p, :s) ON CONFLICT (process_id) DO UPDATE SET heartbeat_at = now()"),
                {"id": current_id(), "n": node_id(), "p": pid, "s": process_start(pid)})
            c.execute(text("DELETE FROM api_processes WHERE heartbeat_at < now() - make_interval("
                           "secs => :s)"), {"s": FORGET_AFTER_SECONDS})
    except Exception:
        _beat_failed()
        raise
    _beat_succeeded()


def forget(engine: Any) -> None:
    """This process is ending: it is not alive any more (its siblings need not wait the window)."""
    try:
        with engine.begin() as c:
            c.execute(text("DELETE FROM api_processes WHERE process_id = :id"),
                      {"id": current_id()})
    except Exception:  # noqa: BLE001 — the window ends it anyway
        _log.debug("could not forget this process", exc_info=True)


class Liveness:
    """What the database says about every API process, read once for a pass:
    `fresh` (beat within the window), `starts` (each recorded process's start), and whether THIS
    process may call a beat-only sibling dead now (`settled`)."""

    def __init__(self, fresh: set[str], starts: dict[str, Optional[str]], settled_: bool) -> None:
        self.fresh, self.starts, self.settled = fresh, starts, settled_

    def __contains__(self, process_id: object) -> bool:
        return process_id in self.fresh

    def __iter__(self):
        return iter(self.fresh)


def live_ids(connection: Any, *, stale_after: float = STALE_SECONDS) -> Liveness:
    """Every recorded process: which beat within the window, and when each started."""
    rows = connection.execute(text(
        "SELECT process_id, pid_start, heartbeat_at > now() - make_interval(secs => :s) "
        "FROM api_processes"), {"s": stale_after}).all()
    return Liveness({str(r[0]) for r in rows if r[2]}, {str(r[0]): r[1] for r in rows},
                    settled())


def is_alive(process_id: Optional[str], live: Any) -> bool:
    """Is the process that owns something still running?

      * this process: yes;
      * on THIS node: its pid decides, whatever its beat says (a process whose beat went stale
        through a database outage or a starved pool is alive). Dead when the pid is gone, or
        when the pid now belongs to a process that started at another time than the one
        recorded (reused). With no record to compare (its first beat never landed) a live pid
        is alive: never kill on a guess;
      * on another node: alive while its beat is fresh, AND whenever this process has not been
        settled for STALE_SECONDS itself (after an outage nobody is called dead on a stale beat).
    """
    if not process_id:
        return False
    if process_id == current_id():
        return True
    starts = getattr(live, "starts", None)
    fresh = getattr(live, "fresh", None)
    fresh = set(live) if fresh is None else fresh
    node, pid = parse(process_id)
    if node == node_id() and pid is not None:
        if not _pid_exists(pid):
            return False
        recorded = (starts or {}).get(process_id)
        now = process_start(pid) if recorded else None
        if recorded and now and recorded != now:
            return False              # the pid was reused by another process
        return True
    if process_id in fresh:
        return True
    return not getattr(live, "settled", True)


def live_pids_here(connection: Any) -> list[int]:
    """The pids of every live API process on this node (this one included)."""
    here = node_id()
    out = {os.getpid()}
    live = live_ids(connection)
    for pid_id in live.starts:
        node, pid = parse(pid_id)
        if node == here and pid is not None and is_alive(pid_id, live):
            out.add(pid)
    return sorted(out)


# ── leadership ──────────────────────────────────────────────────────────────────────────────

def holds(engine: Any, family: str, *, ttl_seconds: float) -> bool:
    """Does this process hold `family`'s job now? Takes the lease when it is free or expired,
    renews it when it is ours. Asked every tick; a database that cannot answer means no."""
    from .ha_control_plane import PostgresLeaseBackend
    from datetime import datetime, timezone

    try:
        with engine.begin() as c:
            lease = PostgresLeaseBackend(c).acquire(
                family, current_id(), datetime.now(timezone.utc),
                timedelta(seconds=max(1.0, float(ttl_seconds))))
        return lease is not None
    except Exception:  # noqa: BLE001 — not knowing is not leading
        _log.debug("lease %s not checked", family, exc_info=True)
        return False


def release(engine: Any, family: str) -> None:
    """Give `family`'s job up now (a process stopping), so another takes it at once."""
    try:
        with engine.begin() as c:
            c.execute(text(
                "UPDATE ha_scheduler_leases SET expires_at = now() - interval '1 second' "
                "WHERE family = :f AND holder_id = :h"), {"f": family, "h": current_id()})
    except Exception:  # noqa: BLE001
        _log.debug("lease %s not released", family, exc_info=True)


# ── the heartbeat thread ────────────────────────────────────────────────────────────────────

_THREAD: Optional[threading.Thread] = None
_STARTED_PID: Optional[int] = None


def registered() -> bool:
    """Is this process a beating API process? (The worker, a CLI or a test is not: what they own
    is not stamped with an id nobody beats for.)"""
    return _STARTED_PID == os.getpid() and _THREAD is not None and _THREAD.is_alive()


def _own_engine(engine: Any) -> Any:
    """The heartbeat's own one connection (never the requests' pool: a saturated pool must not
    starve the beat), with a short checkout limit."""
    try:
        from sqlalchemy import create_engine

        from ..db import pool_shape

        return create_engine(engine.url, future=True, pool_pre_ping=True, pool_timeout=5,
                             **pool_shape(1, 0))
    except Exception:  # noqa: BLE001 — an engine without a URL (a test double): share it
        return engine


def start(engine: Any, *, interval: float = HEARTBEAT_SECONDS) -> threading.Thread:
    """Beat now (before any job asks who is alive) and every `interval` after, on a connection
    of its own."""
    global _THREAD, _STARTED_PID
    if _THREAD is not None and _THREAD.is_alive() and _STARTED_PID == os.getpid():
        return _THREAD
    own = _own_engine(engine)
    try:
        beat(own)
    except Exception:  # noqa: BLE001 — the loop tries again
        _log.warning("first heartbeat failed", exc_info=True)

    def _loop() -> None:
        while True:
            time.sleep(interval)
            try:
                beat(own)
            except Exception:  # noqa: BLE001
                _log.debug("heartbeat failed", exc_info=True)

    _THREAD = threading.Thread(target=_loop, name="boss-api-heartbeat", daemon=True)
    _THREAD.start()
    _STARTED_PID = os.getpid()
    atexit.register(forget, own)
    return _THREAD
