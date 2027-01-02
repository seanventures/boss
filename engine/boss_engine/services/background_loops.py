"""WHERE THE BACKGROUND LOOPS RUN: the API's worker processes serve requests, the API's scheduler
process runs the install-wide loops (perf/loops-off-api, console performance audit 2027-01-01).

The audit measured the API's background loops at ~46% of a core INSIDE the one process that also
served every console read. Reads there are CPU-bound, so under the GIL each read queued behind
the loops as well as behind the other reads; and with N worker processes every worker ran every
loop's timer (each asking its lease, each holding the workflow advancer's own pool).

Two kinds of loop, and the one rule for each:

* PROCESS CARE: what a process keeps for ITSELF. Its liveness row (the heartbeat other processes
  judge its work by), the Stop watch over the builds it runs, its own exited children and stdio
  MCP servers, its own clock (the stall watch, a host that slept), its own freed memory, its drain
  on SIGTERM. Every process that serves or runs work keeps these; they are cheap and cannot run
  anywhere else. `CARE` names them, and the guard (apps/api/tests/test_the_api_workers_run_no_
  background_loops.py) fails when an API worker starts any other thread.
* SHARED LOOPS: install-wide jobs (the reaper's shared passes, the system doctor, retention,
  backups, the workflow advancer, identity maintenance, ticket and extension schedulers, the
  intake and outbox consumers, the login refreshers, the local supervisor...). They run in the
  SCHEDULER process that apps/api/serve.py starts beside the workers (apps/api/scheduler.py), in
  the same container: the same process table, volumes and Docker socket the loops act on. Every
  one of them still takes its DB lease (api_processes.holds, advisory locks, SKIP LOCKED), so with
  several pods, or a scheduler restarted while the old one drains, each job still runs once.

BOSS_PROCESS_ROLE says which a process is. serve.py sets `api-worker` for its uvicorn workers
and `scheduler` for the scheduler. Unset (the API started some other way: `uvicorn` by hand, a
test) is `all`: the process runs both, as the API did before.
"""
from __future__ import annotations

import os
from typing import Mapping, Optional

ROLE_ENV = "BOSS_PROCESS_ROLE"
API_WORKER = "api-worker"
SCHEDULER = "scheduler"
ALL = "all"

#: The process-care loops every serving process keeps, by their thread names (threading.Thread
#: name=...), each with why it cannot run in another process.
CARE: dict[str, str] = {
    "boss-api-heartbeat": "this process's liveness row: what it owns is judged by it",
    "boss-stop-watch": "Stop ends the build trees THIS process runs",
    "boss-reaper-local": "this process's own exited children and stdio MCP servers",
    "host-suspend-watch": "this process's frozen clock, said on the builds it executes",
    "boss-memory-trim": "this process's freed memory back to the machine",
    "stall-watch-api": "this process's own event-loop and thread stalls",
    "boss-db-idle-sweeper": "this process's own connection pools hand idle sessions back",
    # only while a drain runs (SIGTERM): ends this process's own work before it exits
    "boss-drain": "a deploy drains this process's own builds",
}


def role(environ: Optional[Mapping[str, str]] = None) -> str:
    raw = str((environ if environ is not None else os.environ).get(ROLE_ENV, "") or "").strip()
    return raw.lower() if raw.lower() in (API_WORKER, SCHEDULER) else ALL


def runs_shared_loops(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Does this process run the install-wide loops? Not an API worker: its scheduler does."""
    return role(environ) != API_WORKER
