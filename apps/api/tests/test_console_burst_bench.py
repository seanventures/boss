"""The console burst, measured (opt-in: BOSS_BURST_BENCH=1).

Prints p50 / p95 / max of ~60 concurrent console GETs against one API process and against N,
on the HelpDesk seed: real Postgres, the real app and middleware, no network. Not a gate (timing
depends on the machine); the gate is test_the_api_serves_a_console_burst_on_every_cpu.py.

    BOSS_BURST_BENCH=1 BOSS_BURST_WORKERS=1,2,4 pytest -s apps/api/tests/test_console_burst_bench.py
"""
from __future__ import annotations

import json
import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests import console_burst
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.project_experience_seed import seed

pytestmark = pytest.mark.skipif(os.environ.get("BOSS_BURST_BENCH") != "1",
                                reason="a benchmark: BOSS_BURST_BENCH=1 runs it")


def _seed_projects(world, client, engine, count: int = 16, full: int = 8) -> list[str]:
    ids = []
    for i in range(count):
        slug = f"burst-{uuid.uuid4().hex[:6]}"
        made = client.post("/v1/projects", json={"name": f"Burst {i}", "slug": slug})
        assert made.status_code == 201, made.text
        if i < full:
            with engine.begin() as db:
                seed(db, slug)
                db.execute(text(
                    "INSERT INTO decisions (id, project_id, question, recommendation, status, "
                    "risk_tier, created_at) VALUES (:i, :p, 'Merge PR #9?', CAST(:r AS JSONB), "
                    "'pending', 2, now())"),
                    {"i": f"dec_{uuid.uuid4().hex[:10]}", "p": slug, "r": json.dumps(
                        {"action": "review_pull_request",
                         "pull_request_url": f"https://github.com/acme/{slug}/pull/9"})})
        ids.append(slug)
    return ids


def test_console_burst_bench(engine):
    world = IdentityWorld.create(engine)
    owner = world.person("burst-owner")
    world.bind(owner, "owner")
    client = TestClient(main.app, raise_server_exceptions=False)
    workers = [int(w) for w in os.environ.get("BOSS_BURST_WORKERS", "1,2,4").split(",") if w]
    size = int(os.environ.get("BOSS_BURST_SIZE", "60"))
    threadpool = int(os.environ["BOSS_BURST_THREADPOOL"]) if os.environ.get(
        "BOSS_BURST_THREADPOOL") else None
    ctx = world.ctx(owner)
    with world.acting_as(ctx):
        projects = _seed_projects(world, client, engine,
                                  count=int(os.environ.get("BOSS_BURST_PROJECTS", "16")),
                                  full=int(os.environ.get("BOSS_BURST_FULL", "8")))
        target = projects[0]
        # From here every request signs in as a session does (the guard's memo filled).
        console_burst._act_as(ctx, "enforce")
        paths = console_burst.burst(target, size)
        # Warm every read once (imports, per-process caches), then time each ALONE: the floor.
        alone: dict[str, float] = {}
        statuses: dict[str, int] = {}
        statements: dict[str, int] = {}
        console_burst._count_db()
        for path in dict.fromkeys(paths):
            client.get(path)
            console_burst.DB.update(statements=0, seconds=0.0)
            started = time.perf_counter()
            r = client.get(path)
            alone[path] = time.perf_counter() - started
            statuses[path] = r.status_code
            statements[path] = console_burst.DB["statements"]
        print("\nALONE (ms, statements):")
        for path, took in sorted(alone.items(), key=lambda kv: -kv[1]):
            print(f"  {took * 1000:8.0f} {statements[path]:6d}  {statuses[path]}  {path}")
        print(f"statements in the burst, alone: {sum(statements[p] for p in paths)}")
        serial = sum(alone[p] for p in paths)
        print(f"sum of the burst's reads alone: {serial * 1000:.0f} ms over {len(paths)} reads; "
              f"cpus={console_burst.cpu_count()}")
        for n in workers:
            for attempt in range(2):
                results, wall, cpu, db = console_burst.fire(main.app, paths, workers=n,
                                                   threadpool=threadpool, ctx=ctx)
                bad = [(p, s) for p, s, _ in results if s >= 500]
                summary = console_burst.summarize([t for _, _, t in results], wall)
                print(f"workers={n} run={attempt + 1} {summary} api_cpu_ms={cpu * 1000:.0f} "
                      f"cpu/wall={cpu / wall:.2f} statements={db['statements']} "
                      f"db_wait_ms={db['seconds'] * 1000:.0f} 5xx={len(bad)}")
                slowest = sorted(results, key=lambda r: -r[2])[:5]
                print("   slowest: " + ", ".join(f"{p.split('?')[0]} {t * 1000:.0f}"
                                                  for p, _, t in slowest))
