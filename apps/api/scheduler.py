"""THE API'S SCHEDULER PROCESS: every install-wide background loop, beside the API's workers
(perf/loops-off-api; engine/boss_engine/services/background_loops.py says which loop runs where).

    python -m apps.api.scheduler [--wait-url http://127.0.0.1:8000/health]

apps/api/serve.py starts it next to the uvicorn workers, in the same container (the loops act on
that container's processes, volumes and Docker socket), and starts it again if it exits. The
console performance audit (2027-01-01) measured these loops at ~46% of a core inside the one
process that served every console read; here they never hold a request's GIL.

It waits until the API answers (`--wait-url`, bounded by BOSS_SCHEDULER_WAIT_SECONDS): a worker
has then finished its boot (schema, vault, seeds), which the loops read. Each loop takes its DB
lease as before (api_processes.holds, advisory locks, SKIP LOCKED), so two schedulers (two pods,
or a new one while the old one drains) still run each job once. It ends when its parent does.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
import urllib.request
from typing import Any, Callable, Optional

WAIT_SECONDS = 600.0
#: How often an unclaimed install checks that a live claim link exists (main.py's value).
CLAIM_LINK_REANNOUNCE_SECONDS = 60
#: How long a SIGTERM's drain (drain.py: this process's builds handed back, its trees ended) may
#: take before the process exits; inside compose's 60 s stop_grace_period.
DRAIN_SECONDS = 45.0


def wait_for_api(url: Optional[str], *, timeout: float = WAIT_SECONDS,
                 opener: Callable[..., Any] = urllib.request.urlopen,
                 sleep: Callable[[float], None] = time.sleep) -> bool:
    """True once `url` answers (a worker has booted); False when `timeout` passes first (the loops
    start anyway: they are written to retry a database that is not ready)."""
    if not url:
        return True
    deadline = time.monotonic() + timeout
    while True:
        try:
            with opener(url, timeout=5) as response:
                response.read()
            return True
        except Exception:  # noqa: BLE001 — not up yet
            if time.monotonic() >= deadline:
                return False
            sleep(2.0)


def _claim_link_keeper(engine: Any) -> None:
    """While the install has no Owner: a live one-hour claim link, announced (printed) again when
    the last expires. Ends once claimed (the keeper the API's lifespan ran before)."""
    from boss_engine.db import begin
    from boss_engine.identity import claim

    while True:
        try:
            with begin(engine) as connection:
                if claim.is_claimed(connection):
                    return
                claim.announce_setup_link(connection)
        except Exception as exc:  # noqa: BLE001
            print(f"[identity] claim link not announced: {type(exc).__name__}", flush=True)
        time.sleep(CLAIM_LINK_REANNOUNCE_SECONDS)


def start_loops(engine: Any, settings: Any) -> dict[str, bool]:
    """Start every install-wide loop once in this process (each starter is idempotent). What was
    started, by name, as system_threads.start_all reports it."""
    from boss_engine.db import begin
    from boss_engine.services import system_threads

    started = dict(system_threads.start_all(engine, settings, shared=True))
    try:
        from boss_engine.identity import maintenance

        maintenance.start(engine)
        started["identity_maintenance"] = True
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] identity maintenance not started: {type(exc).__name__}", flush=True)
        started["identity_maintenance"] = False
    try:
        from boss_engine.services import workflow_advancer

        started["workflow_advancer"] = (
            workflow_advancer.start_for_api(engine, begin_with=begin) is not None)
    except Exception as exc:  # noqa: BLE001 — the worker's tick still moves every run
        print(f"[scheduler] workflow advancer not started: {type(exc).__name__}", flush=True)
        started["workflow_advancer"] = False
    try:
        from .app import local_supervisor

        local_supervisor.start()
        started["local_supervisor"] = local_supervisor.enabled()
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] local supervisor not started: {type(exc).__name__}", flush=True)
        started["local_supervisor"] = False
    threading.Thread(target=_claim_link_keeper, args=(engine,), name="boss-claim-link",
                     daemon=True).start()
    started["claim_link"] = True
    return started


def _parent_gone(parent: int) -> bool:
    return os.getppid() != parent


def main(argv: Optional[list[str]] = None) -> int:
    from boss_engine.services.background_loops import ROLE_ENV, SCHEDULER

    parser = argparse.ArgumentParser(prog="python -m apps.api.scheduler")
    parser.add_argument("--wait-url", default=os.environ.get("BOSS_SCHEDULER_WAIT_URL", ""))
    args = parser.parse_args(argv)
    os.environ[ROLE_ENV] = SCHEDULER
    parent = os.getppid()
    try:
        timeout = float(os.environ.get("BOSS_SCHEDULER_WAIT_SECONDS", "") or WAIT_SECONDS)
    except ValueError:
        timeout = WAIT_SECONDS
    if not wait_for_api(args.wait_url, timeout=timeout):
        print(f"[scheduler] the API did not answer within {int(timeout)}s; starting the loops "
              "anyway", flush=True)
    from boss_engine.config import get_settings
    from boss_engine.db import get_engine

    settings = get_settings()
    engine = get_engine(
        settings, idle_in_transaction_seconds=settings.api_db_idle_in_transaction_seconds)
    stop = threading.Event()
    # Before the loops: start_all's drain (system_threads) chains to this handler on SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_a: stop.set())
    started = start_loops(engine, settings)
    running = sorted(k for k, v in started.items() if v)
    print(f"[scheduler] pid {os.getpid()}: {len(running)} loop(s) started: {', '.join(running)}",
          flush=True)
    while not stop.wait(5.0):
        if _parent_gone(parent):
            print("[scheduler] the API supervisor is gone; stopping", flush=True)
            break
    # SIGTERM: the drain (start_all's handler) started first; let it finish.
    deadline = time.monotonic() + DRAIN_SECONDS
    for thread in threading.enumerate():
        if thread.name == "boss-drain":
            thread.join(max(0.0, deadline - time.monotonic()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
