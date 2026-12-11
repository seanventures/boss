"""One API worker process boots at a time (BOSSAPP-1642).

The API's start-up (main.lifespan) applies the schema, seeds, backfills, syncs catalogues and runs
one-time repairs. With several worker processes, every process ran them at the same moment. Each
step is idempotent alone, but two processes running them concurrently race (duplicate seeds, lock
waits, double repairs). So each process takes the install's boot lock (a session advisory lock on a
connection of its own) before the first step and gives it up only when its boot is done, right
before it serves:

  * no two processes run the boot steps at once;
  * no process serves before a full boot has finished (the first after the seed ran, the others
    after re-checking it; their steps then find everything in place and are quick);
  * the wait is bounded (BOOT_LOCK_WAIT_S): a process that waited that long boots anyway, and says
    so loudly; a lock whose holder died is released with its connection.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from sqlalchemy import text

_log = logging.getLogger("boss.boot_lock")

#: The install-wide key (a fixed number, distinct from db.SCHEMA_APPLY_LOCK_KEY).
BOOT_LOCK_KEY = 0x0B055B007
#: How long a process waits for another's boot before it boots anyway.
BOOT_LOCK_WAIT_S = 900.0
POLL_S = 1.0


class BootLock:
    """Held for one process's boot; release() before it serves (idempotent)."""

    def __init__(self, connection: Optional[Any], waited: float) -> None:
        self.connection, self.waited = connection, waited

    @property
    def held(self) -> bool:
        return self.connection is not None

    def release(self) -> None:
        """Unlock and hand the connection back. When the unlock fails the connection is
        INVALIDATED, never returned to the pool: a pooled connection would keep the session lock
        and every later boot would wait the whole BOOT_LOCK_WAIT_S for it."""
        connection, self.connection = self.connection, None
        if connection is None:
            return
        try:
            connection.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": BOOT_LOCK_KEY})
            connection.commit()
        except Exception:  # noqa: BLE001 — dropping the session releases the lock
            _log.warning("boot lock not unlocked: dropping its connection", exc_info=True)
            try:
                connection.invalidate()
            except Exception:  # noqa: BLE001
                _log.debug("boot lock connection not invalidated", exc_info=True)
            return
        try:
            connection.close()
        except Exception:  # noqa: BLE001
            pass


def take_boot_lock(engine: Any, *, wait_s: float = BOOT_LOCK_WAIT_S,
                   poll_s: float = POLL_S) -> BootLock:
    """Take the boot lock, waiting while another process boots (at most `wait_s`)."""
    started = time.monotonic()
    said = False
    try:
        connection = engine.connect()
    except Exception as exc:  # noqa: BLE001 — no database: the boot steps say so themselves
        print(f"[lifespan] boot lock not taken (no database): {type(exc).__name__}", flush=True)
        return BootLock(None, 0.0)
    while True:
        try:
            got = connection.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                     {"k": BOOT_LOCK_KEY}).scalar()
            connection.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"[lifespan] boot lock not taken: {type(exc).__name__}; booting without it",
                  flush=True)
            connection.close()
            return BootLock(None, time.monotonic() - started)
        waited = time.monotonic() - started
        if got:
            if said:
                print(f"[lifespan] boot lock taken after {waited:.0f}s: another API worker "
                      "booted first", flush=True)
            return BootLock(connection, waited)
        if not said:
            print("[lifespan] another API worker process is booting: waiting for it before this "
                  f"one's boot (at most {wait_s:.0f}s)", flush=True)
            said = True
        if waited >= wait_s:
            words = (f"BOOT LOCK NOT TAKEN after {waited:.0f}s: another API worker is still "
                     "booting; this one boots anyway")
            print(f"[lifespan] {words}", flush=True)
            _log.error(words)
            connection.close()
            return BootLock(None, waited)
        time.sleep(poll_s)
