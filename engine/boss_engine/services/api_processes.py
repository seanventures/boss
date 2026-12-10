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
from typing import Any, Iterable, Optional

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


def beat(engine: Any) -> None:
    """Say this process is alive (and forget processes silent for a day)."""
    pid = os.getpid()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO api_processes (process_id, node, pid) VALUES (:id, :n, :p) "
            "ON CONFLICT (process_id) DO UPDATE SET heartbeat_at = now()"),
            {"id": current_id(), "n": node_id(), "p": pid})
        c.execute(text("DELETE FROM api_processes WHERE heartbeat_at < now() - make_interval("
                       "secs => :s)"), {"s": FORGET_AFTER_SECONDS})


def forget(engine: Any) -> None:
    """This process is ending: it is not alive any more (its siblings need not wait the window)."""
    try:
        with engine.begin() as c:
            c.execute(text("DELETE FROM api_processes WHERE process_id = :id"),
                      {"id": current_id()})
    except Exception:  # noqa: BLE001 — the window ends it anyway
        _log.debug("could not forget this process", exc_info=True)


def live_ids(connection: Any, *, stale_after: float = STALE_SECONDS) -> set[str]:
    """Every process whose beat is fresh (its pid NOT checked: see is_alive)."""
    rows = connection.execute(text(
        "SELECT process_id FROM api_processes WHERE heartbeat_at > now() - make_interval("
        "secs => :s)"), {"s": stale_after}).scalars().all()
    return {str(r) for r in rows}


def is_alive(process_id: Optional[str], live: Iterable[str]) -> bool:
    """Is the process that owns something still running? This one always is. Another is when its
    beat is fresh and, on this node, its pid still exists (a crash is seen at once)."""
    if not process_id:
        return False
    if process_id == current_id():
        return True
    if process_id not in set(live):
        return False
    node, pid = parse(process_id)
    if node == node_id() and pid is not None:
        return _pid_exists(pid)
    return True


def live_pids_here(connection: Any) -> list[int]:
    """The pids of every live API process on this node (this one included)."""
    here = node_id()
    out = {os.getpid()}
    for pid_id in live_ids(connection):
        node, pid = parse(pid_id)
        if node == here and pid is not None and _pid_exists(pid):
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


def start(engine: Any, *, interval: float = HEARTBEAT_SECONDS) -> threading.Thread:
    """Beat now (before any job asks who is alive) and every `interval` after."""
    global _THREAD, _STARTED_PID
    if _THREAD is not None and _THREAD.is_alive() and _STARTED_PID == os.getpid():
        return _THREAD
    try:
        beat(engine)
    except Exception:  # noqa: BLE001 — the loop tries again
        _log.warning("first heartbeat failed", exc_info=True)

    def _loop() -> None:
        while True:
            time.sleep(interval)
            try:
                beat(engine)
            except Exception:  # noqa: BLE001
                _log.debug("heartbeat failed", exc_info=True)

    _THREAD = threading.Thread(target=_loop, name="boss-api-heartbeat", daemon=True)
    _THREAD.start()
    _STARTED_PID = os.getpid()
    atexit.register(forget, engine)
    return _THREAD
