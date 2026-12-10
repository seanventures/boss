"""ASK THE PROCESS THAT OWNS IT (BOSSAPP-1642).

Some things can only live in one process: a build's runtime services are that build's own child
processes, a stand-in gateway is a socket bound by one process. With N API worker processes, the
request that wants to see or change one (status, stop, an agent's `runtime_service` call) may land
on any process. Keeping "who has it" in the owner's memory made every other process answer
"there is none".

So who owns it is a ROW (runtime_supervisors, standin_gateways: owner_process, an api_processes
id), and anything only the owner can do is ASKED of it through `owner_requests`, the way the stop
watch already has the owner act on a stop row:

  ask(owner, kind, args)   the caller writes a request row for the owner and waits for its answer;
                           in the owner itself the handler runs at once; an owner that is not
                           alive (api_processes.is_alive) answers OwnerGone, never a hang;
  serving()                the owner's thread that takes its own requests (SKIP LOCKED) and runs
                           the handler registered for their kind (`handles`).

Handlers are registered at import by the modules that own things; the table holds every request
and its answer, so nothing a caller waits on is in another process's memory.
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from typing import Any, Callable, Optional

from sqlalchemy import text

_log = logging.getLogger("boss.owner_requests")

POLL_SECONDS = 0.25
DEFAULT_TIMEOUT_SECONDS = 60.0
#: Answered rows are swept a day after, by one request in SWEEP_PROBABILITY.
SWEEP_PROBABILITY = 0.02

_HANDLERS: dict[str, Callable[[dict], Any]] = {}
_THREAD: Optional[threading.Thread] = None
_THREAD_PID: Optional[int] = None
_THREAD_LOCK = threading.Lock()


class OwnerGone(RuntimeError):
    """The process that owned it is not alive any more."""


class OwnerRequestFailed(RuntimeError):
    """The owner ran the request and it raised; the message is its error."""


#: A release of an owner row that failed is tried again this often, for at most this long.
RELEASE_RETRY_SECONDS = 2.0
RELEASE_RETRY_FOR = 900.0


def release_until_done(release: Callable[[], None], what: str) -> None:
    """Run `release()` (a write that gives an owner row up) now; NEVER FIRE-AND-FORGET: when it
    fails it is retried in the background, so one database blip never leaves this process named
    as the owner of something it no longer holds."""
    try:
        release()
        return
    except Exception:  # noqa: BLE001
        _log.warning("%s not released; retrying", what, exc_info=True)

    def _retry() -> None:
        until = time.monotonic() + RELEASE_RETRY_FOR
        while time.monotonic() < until:
            time.sleep(RELEASE_RETRY_SECONDS)
            try:
                release()
                return
            except Exception:  # noqa: BLE001
                continue
        _log.error("%s never released", what)

    threading.Thread(target=_retry, name="boss-owner-release", daemon=True).start()


def handles(kind: str) -> Callable[[Callable[[dict], Any]], Callable[[dict], Any]]:
    """Register the handler the owner runs for requests of `kind` (at import)."""
    def register(fn: Callable[[dict], Any]) -> Callable[[dict], Any]:
        _HANDLERS[kind] = fn
        return fn
    return register


def _db():
    from ..shared_state import _connection

    return _connection(None)


def alive(owner: Optional[str]) -> bool:
    from .api_processes import is_alive, live_ids

    if not owner:
        return False
    with _db() as c:
        return is_alive(owner, live_ids(c))


def ask(owner: str, kind: str, args: dict, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Any:
    """`kind` with `args`, run by the process `owner`; its answer, or OwnerGone /
    OwnerRequestFailed / TimeoutError."""
    from .api_processes import current_id, is_alive, live_ids

    if owner == current_id():
        return _HANDLERS[kind](dict(args))
    if random.random() < SWEEP_PROBABILITY:
        # Its own transaction: an OwnerGone below must not roll the sweep back.
        with _db() as c:
            # Answered rows a day on, and rows NEVER answered (an owner that died, or whose thread
            # stopped, before taking them) a day after they were asked.
            c.execute(text("DELETE FROM owner_requests WHERE done_at < now() - interval '1 day' "
                           "OR created_at < now() - interval '1 day'"))
    with _db() as c:
        if not is_alive(owner, live_ids(c)):
            raise OwnerGone(owner)
        req = int(c.execute(text(
            "INSERT INTO owner_requests (target_process, kind, args) "
            "VALUES (:o, :k, CAST(:a AS jsonb)) RETURNING id"),
            {"o": owner, "k": kind, "a": json.dumps(args, default=str)}).scalar())
    end = time.monotonic() + timeout
    while True:
        time.sleep(POLL_SECONDS)
        with _db() as c:
            row = c.execute(text("SELECT done_at IS NOT NULL, ok, result FROM owner_requests "
                                 "WHERE id = :i"), {"i": req}).first()
            if row is not None and row[0]:
                if row[1]:
                    return (row[2] or {}).get("value")
                raise OwnerRequestFailed(str((row[2] or {}).get("error") or "failed"))
            gone = not is_alive(owner, live_ids(c))
            if gone or time.monotonic() >= end:
                c.execute(text("UPDATE owner_requests SET done_at = now(), ok = false, "
                               "result = CAST(:r AS jsonb) WHERE id = :i AND done_at IS NULL"),
                          {"i": req, "r": json.dumps({"error": "owner gone" if gone else "timed out"})})
                if gone:
                    raise OwnerGone(owner)
                raise TimeoutError(f"{kind}: {owner} did not answer in {timeout:.0f}s")


def serve_once() -> int:
    """Take this process's waiting requests and answer them. Returns how many."""
    from .api_processes import current_id

    with _db() as c:
        rows = c.execute(text(
            "UPDATE owner_requests SET taken_at = now() WHERE id IN (SELECT id FROM owner_requests "
            "WHERE target_process = :me AND taken_at IS NULL AND done_at IS NULL "
            "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 20) RETURNING id, kind, args"),
            {"me": current_id()}).all()
    for req, kind, args in rows:
        try:
            handler = _HANDLERS.get(str(kind))
            if handler is None:
                raise OwnerRequestFailed(f"no handler for {kind}")
            answer, ok = {"value": handler(dict(args or {}))}, True
        except Exception as error:  # noqa: BLE001 — the asker reads it
            answer, ok = {"error": f"{error}"[:2000]}, False
        with _db() as c:
            c.execute(text("UPDATE owner_requests SET done_at = now(), ok = :ok, "
                           "result = CAST(:r AS jsonb) WHERE id = :i"),
                      {"i": req, "ok": ok, "r": json.dumps(answer, default=str)})
    return len(rows)


def serving() -> threading.Thread:
    """This process answers its requests from now on (started by whatever it comes to own)."""
    import os

    global _THREAD, _THREAD_PID
    with _THREAD_LOCK:
        if _THREAD is not None and _THREAD.is_alive() and _THREAD_PID == os.getpid():
            return _THREAD

        def _loop() -> None:
            while True:
                try:
                    if serve_once():
                        continue
                except Exception:  # noqa: BLE001
                    _log.debug("owner requests not served", exc_info=True)
                time.sleep(POLL_SECONDS)

        _THREAD = threading.Thread(target=_loop, name="boss-owner-requests", daemon=True)
        _THREAD.start()
        _THREAD_PID = os.getpid()
        return _THREAD
