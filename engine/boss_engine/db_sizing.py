"""How many Postgres connections each API worker process may hold (BOSSAPP-1644).

One API process holds, at its busiest:

  * its request pool: BOSS_DB_POOL_SIZE + BOSS_DB_MAX_OVERFLOW (compose: 10 + 10);
  * the workflow advancer's own pool (services/workflow_advancer.start_for_api): its pass threads
    + the fast and slow step lanes (BOSS_WORKFLOW_FAST_STEPS, BOSS_WORKFLOW_SLOW_STEPS) + 2,
    with 2 overflow;
  * the model call slots' pool (services/model_call_slots._own_pool): 1 + 3;
  * its LISTEN connections (the event stream, the identity change feed) and the session locks a
    leader holds (telemetry retention, environment blockers).

That is ~48 with the defaults. N worker processes each holding as much would take N x 48 from a
Postgres whose default `max_connections` is 100, next to the worker and the rest of the stack.

So the container's API has ONE budget, BOSS_API_DB_CONNECTIONS (unset: what one process holds
today when one runs, MULTI_PROCESS_BUDGET when several do), and apps/api/serve.py divides the
request pool and the advancer's lanes among the worker processes it starts (`split`): the budget
stays the budget, whatever the worker count. Floors keep every process working (a pool of 2 + 2,
one slow lane), and serve.py starts no more processes than the floors fit (`workers_that_fit`). `demand` is what the whole install may ask of Postgres; the API checks it
against `max_connections` at start and says when it does not fit (`check`).
"""
from __future__ import annotations

import math
import os
from typing import Any, Mapping, Optional

#: services/workflow_advancer: PASS_THREADS, the "+ 2" of its pool and its max_overflow.
ADVANCER_PASS_THREADS = 4
ADVANCER_EXTRA = 2 + 2
#: services/model_call_slots._own_pool: pool_size=1, max_overflow=3.
SLOTS_POOL = 1 + 3
#: Held outside the pools' accounting: the event stream's and the identity change feed's LISTEN
#: connections, the heartbeat's own connection (services/api_processes), and the session lock a
#: job's leader holds (telemetry retention or environment blockers; one leader per job).
DEDICATED = 4

DEFAULTS = {"BOSS_DB_POOL_SIZE": 5, "BOSS_DB_MAX_OVERFLOW": 10,
            "BOSS_WORKFLOW_FAST_STEPS": 8, "BOSS_WORKFLOW_SLOW_STEPS": 4}
FLOORS = {"BOSS_DB_POOL_SIZE": 2, "BOSS_DB_MAX_OVERFLOW": 2,
          "BOSS_WORKFLOW_FAST_STEPS": 2, "BOSS_WORKFLOW_SLOW_STEPS": 1}
#: What the rest of the install takes besides the API (the worker's pool, the backup role,
#: an operator's psql, Postgres's own reserved slots), when BOSS_OTHER_DB_CONNECTIONS is unset.
OTHER_CONNECTIONS = 25


def _int(env: Mapping[str, str], name: str) -> int:
    try:
        return int(str(env.get(name, "")).strip())
    except ValueError:
        return DEFAULTS[name]


def knobs(env: Mapping[str, str]) -> dict[str, int]:
    return {name: _int(env, name) if str(env.get(name, "")).strip() else default
            for name, default in DEFAULTS.items()}


def process_peak(values: Mapping[str, int]) -> int:
    """The most one API process holds with these knob values."""
    return (values["BOSS_DB_POOL_SIZE"] + values["BOSS_DB_MAX_OVERFLOW"]
            + ADVANCER_PASS_THREADS + values["BOSS_WORKFLOW_FAST_STEPS"]
            + values["BOSS_WORKFLOW_SLOW_STEPS"] + ADVANCER_EXTRA + SLOTS_POOL + DEDICATED)


#: The API container's budget when several processes run and BOSS_API_DB_CONNECTIONS is unset:
#: twice what one process holds with the compose defaults. Room for 4 processes at the floors.
MULTI_PROCESS_BUDGET = 96


def floor_peak() -> int:
    """The least one working API process holds (every knob at its floor)."""
    return process_peak(FLOORS)


def budget(env: Mapping[str, str], workers: int = 1) -> int:
    """The API container's connection budget: BOSS_API_DB_CONNECTIONS; else, for one process,
    what it holds with the knobs as set (one worker behaves exactly as before), and for several,
    MULTI_PROCESS_BUDGET."""
    raw = str(env.get("BOSS_API_DB_CONNECTIONS", "")).strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    one = process_peak(knobs(env))
    return one if workers <= 1 else max(one, MULTI_PROCESS_BUDGET)


def workers_that_fit(env: Mapping[str, str], requested: int) -> int:
    """At most `requested`, and no more processes than the budget holds at the floors."""
    if requested <= 1:
        return max(1, requested)
    return max(1, min(requested, budget(env, requested) // floor_peak()))


def split(env: Mapping[str, str], workers: int) -> tuple[dict[str, str], str]:
    """(environment for each of `workers` processes, one line saying what it holds). One worker:
    nothing changes. More: the request pool and the advancer's lanes are divided so that every
    process together stays within `budget` (never below FLOORS; workers_that_fit keeps the
    count where the floors fit)."""
    values = knobs(env)
    total = budget(env, workers)
    if workers <= 1:
        return {}, (f"db connections: 1 process, up to {process_peak(values)} "
                    f"(budget {total})")
    fixed = ADVANCER_PASS_THREADS + ADVANCER_EXTRA + SLOTS_POOL + DEDICATED
    scalable = sum(values.values())
    room = max(0, total // workers - fixed)
    share = room / scalable if scalable else 0.0
    out: dict[str, str] = {}
    for name, value in values.items():
        out[name] = str(max(FLOORS[name], math.floor(value * min(1.0, share))))
    per = process_peak({k: int(v) for k, v in out.items()})
    line = (f"db connections: {workers} processes x up to {per} = {workers * per} "
            f"(budget {total})")
    if workers * per > total:
        line += "; over budget at the floors: raise BOSS_API_DB_CONNECTIONS or run fewer workers"
    return out, line


def demand(env: Mapping[str, str], workers: int) -> int:
    """What the install may ask of Postgres at once: the API's processes and everything else."""
    per_env, _ = split(env, workers)
    per = process_peak({**knobs(env), **{k: int(v) for k, v in per_env.items()}})
    other = str(env.get("BOSS_OTHER_DB_CONNECTIONS", "")).strip()
    return workers * per + (int(other) if other.isdigit() else OTHER_CONNECTIONS)


def check(connection: Any, env: Optional[Mapping[str, str]] = None,
          workers: Optional[int] = None) -> Optional[str]:
    """A sentence when the install's demand does not fit Postgres's max_connections; None when
    it fits. Read at the API's start; never refuses to start."""
    from sqlalchemy import text

    env = os.environ if env is None else env
    if workers is None:
        try:
            workers = max(1, int(str(env.get("BOSS_API_SERVED_WORKERS", "1"))))
        except ValueError:
            workers = 1
    have = int(connection.execute(text("SHOW max_connections")).scalar() or 0)
    want = demand(env, workers)
    if have and want > have:
        return (f"Postgres allows {have} connections, and this install may ask for {want} "
                f"({workers} API worker process(es) and the rest). Raise max_connections "
                f"(compose: BOSS_PG_MAX_CONNECTIONS) or lower BOSS_API_DB_CONNECTIONS.")
    return None
