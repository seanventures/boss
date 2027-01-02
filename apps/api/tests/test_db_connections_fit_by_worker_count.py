"""Database connections are sized by the API's worker count (BOSSAPP-1644, 2026-12-10).

One API process holds ~48 Postgres connections at its busiest (its request pool, the workflow
advancer's own pool, the model call slots' pool, its LISTEN and leader connections). N worker
processes each holding as much would take N x 48 from a Postgres whose default max_connections
is 100. So the container's API has ONE budget (BOSS_API_DB_CONNECTIONS), serve.py divides it
among the processes it starts and starts no more than fit, compose raises max_connections, and the
API says at start when the install does not fit (engine/boss_engine/db_sizing.py).

Breaks if a pool the API opens is not counted, if N processes together pass the budget, or if
compose's max_connections is below what the install may ask for.
"""
from __future__ import annotations

import multiprocessing as mp
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from apps.api import serve
from boss_engine import db_sizing

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_API = {"BOSS_DB_POOL_SIZE": "10", "BOSS_DB_MAX_OVERFLOW": "10"}


def test_what_one_process_holds_is_what_the_code_opens():
    """The constants are the code's own numbers: a new pool, or a bigger one, fails here."""
    from boss_engine.services import workflow_advancer

    advancer = (ROOT / "engine/boss_engine/services/workflow_advancer.py").read_text()
    slots = (ROOT / "engine/boss_engine/services/model_call_slots.py").read_text()
    assert workflow_advancer.PASS_THREADS == db_sizing.ADVANCER_PASS_THREADS
    assert re.search(r'"BOSS_WORKFLOW_SLOW_STEPS", 4\) \+ 2\)', advancer)
    assert "pool_shape(size, 2)" in advancer        # peak size + 2 (db.pool_shape keeps fewer idle)
    assert "pool_shape(1, 3)" in slots
    assert db_sizing.process_peak(db_sizing.knobs(COMPOSE_API)) == 48


def test_one_process_is_sized_exactly_as_before():
    sized, line = db_sizing.split(COMPOSE_API, 1)
    assert sized == {} and "1 process, up to 48" in line


@pytest.mark.parametrize("workers", [2, 3, 4])
def test_several_processes_share_one_budget(workers):
    sized, line = db_sizing.split(COMPOSE_API, workers)
    per = db_sizing.process_peak({k: int(v) for k, v in sized.items()})
    assert workers * per <= db_sizing.budget(COMPOSE_API, workers), line
    assert all(int(sized[k]) >= db_sizing.FLOORS[k] for k in db_sizing.FLOORS)


def test_no_more_processes_start_than_the_budget_holds():
    assert db_sizing.workers_that_fit(COMPOSE_API, 12) == 4      # 96 // 23
    assert db_sizing.workers_that_fit({**COMPOSE_API, "BOSS_API_DB_CONNECTIONS": "200"}, 12) == 8
    assert db_sizing.workers_that_fit(COMPOSE_API, 1) == 1


def test_serve_holds_the_count_to_what_fits_and_hands_each_process_its_share(monkeypatch, capsys):
    monkeypatch.setattr(serve, "MULTI_WORKER_READY", True)
    monkeypatch.setattr(serve, "available_cores", lambda: 12)
    # memory is never the limit here (the memory cap: test_api_workers_and_shared_limits)
    monkeypatch.setattr(serve, "host_memory", lambda: (64 * 1024 ** 3, 64 * 1024 ** 3))
    monkeypatch.setattr(serve, "container_memory_limit", lambda: None)
    for k, v in COMPOSE_API.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("BOSS_API_DB_CONNECTIONS", raising=False)
    argv = serve.with_workers(["--port", "8000"], "auto")
    assert argv[-2:] == ["--workers", "4"]
    said = capsys.readouterr().out
    assert "the database connection budget" in said and "fits 4" in said, said
    assert "memory" not in said.split("serving with", 1)[-1], "memory was not a reason here"
    env = serve.connection_environment(dict(COMPOSE_API), 4)
    assert env["BOSS_API_SERVED_WORKERS"] == "4" and env["BOSS_DB_POOL_SIZE"] == "2"


def _child_pool(env: dict, out) -> None:
    import os

    os.environ.update(env)
    from boss_engine.db import get_engine

    pool = get_engine().pool
    out.put((pool.size(), pool._max_overflow))  # noqa: SLF001


def test_each_worker_process_opens_only_its_share():
    """Real separate processes, each started with its share, each opens a pool that size."""
    sized, _ = db_sizing.split(COMPOSE_API, 3)
    ctx = mp.get_context("spawn")
    outs, procs = [], []
    for _ in range(3):
        out = ctx.Queue()
        p = ctx.Process(target=_child_pool, args=(sized, out), daemon=True)
        p.start()
        outs.append(out)
        procs.append(p)
    got = [o.get(timeout=120) for o in outs]
    for p in procs:
        p.join(timeout=30)
    # The PEAK is the share; db.pool_shape keeps at most POOL_KEEP of it open while idle.
    peak = int(sized["BOSS_DB_POOL_SIZE"]) + int(sized["BOSS_DB_MAX_OVERFLOW"])
    assert [size + overflow for size, overflow in got] == [peak] * 3
    assert all(size <= 4 for size, _ in got)


def test_compose_gives_postgres_room_for_every_process():
    compose = (ROOT / "scripts/install/community-compose.yml").read_text()
    have = int(re.search(r"max_connections=\$\{BOSS_PG_MAX_CONNECTIONS:-(\d+)\}", compose).group(1))
    workers = db_sizing.workers_that_fit(COMPOSE_API, 64)
    assert db_sizing.demand(COMPOSE_API, workers) <= have
    assert "BOSS_API_DB_CONNECTIONS: ${BOSS_API_DB_CONNECTIONS:-}" in compose
    helm = ROOT / "deploy/helm/boss"
    assert "BOSS_API_DB_CONNECTIONS:" in (helm / "templates/configmap.yaml").read_text()
    assert "dbConnections:" in (helm / "values.yaml").read_text()


def test_the_api_says_at_start_when_the_install_does_not_fit(engine):
    with engine.connect() as c:
        have = int(c.execute(text("SHOW max_connections")).scalar())
        fits = db_sizing.check(c, {**COMPOSE_API, "BOSS_OTHER_DB_CONNECTIONS": "0"}, 1)
        tight = db_sizing.check(c, {**COMPOSE_API, "BOSS_OTHER_DB_CONNECTIONS": str(have)}, 1)
    assert fits is None or have < 48
    assert tight and f"allows {have} connections" in tight
