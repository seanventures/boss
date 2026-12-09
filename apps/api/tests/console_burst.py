"""The console's request burst, fired at the API in-process (API capacity, 2026-12-09).

A project switch in the console fires ~60 GETs at once (~/Downloads/boss-ui-perf
PERF-AFTER-2026-12-09.md §2): the summary, Command Center, the work items, the project's own
overview / work / runs, and every hidden area's reads. One API process served them one CPU at a
time: reads that take 10-170 ms alone took 2-10 s in the burst.

`fire(app, paths, workers=N)` replays that burst against N copies of the app, each its own
process (spawned after the seed, so every copy sees the same rows and the same signed-in person),
the requests dealt round-robin as uvicorn's workers would take them off one socket. It returns
every request's latency, so a test can compare one worker with several on the same data.

Used by test_the_api_serves_a_console_burst_on_every_cpu.py; no network, no server, no model.
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
import statistics
import time
from typing import Any

#: The burst, per the report: what a project switch and a cold Command Center read at once.
#: `{p}` is the project.
BURST_PATHS = (
    "/v1/projects/summary",
    "/v1/command-center/view?project_id={p}",
    "/v1/ambient/work-items?project_id={p}",
    "/v1/agents/live?project_id={p}",
    "/v1/agents/identities?project_id={p}",
    "/v1/infra/storage/incidents/current?project_id={p}",
    "/v1/projects/{p}/overview",
    "/v1/projects/{p}/work",
    "/v1/projects/{p}/runs?limit=100",
    "/v1/projects/{p}/onboarding",
    "/v1/projects/{p}/local-repo",
    "/v1/projects/{p}/archive",
    "/v1/projects/{p}/environment-blockers",
    "/v1/projects/{p}/agents",
    "/v1/setup?project_id={p}",
    "/v1/focused-agents?project_id={p}",
    "/v1/agents/live-board?project_id={p}",
    "/v1/factory/floor?project_id={p}",
    "/v1/delivery-workflows/runs?project_id={p}",
    "/v1/infra/fleet?project_id={p}",
    "/v1/observability/apps?project_id={p}",
    "/v1/observability/apps/all?project_id={p}",
    "/v1/self-fixes/exists?project_id={p}",
    "/v1/knowledge/status?project_id={p}",
)


def burst(project_id: str, size: int = 60) -> list[str]:
    """`size` GETs: the list above, repeated, as the console fires it (the summary twice)."""
    paths = [p.format(p=project_id) for p in BURST_PATHS]
    out: list[str] = []
    while len(out) < size:
        out.extend(paths)
    return out[:size]


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    k = max(0, min(len(ordered) - 1, int(round(q * (len(ordered) - 1)))))
    return ordered[k]


def summarize(latencies: list[float], wall: float) -> dict[str, float]:
    return {"n": len(latencies), "p50_ms": round(pct(latencies, 0.50) * 1000),
            "p95_ms": round(pct(latencies, 0.95) * 1000), "max_ms": round(max(latencies) * 1000),
            "mean_ms": round(statistics.mean(latencies) * 1000), "wall_ms": round(wall * 1000)}


async def _fire_async(app: Any, paths: list[str], threadpool: int | None) -> list[tuple[str, int, float]]:
    import httpx

    if threadpool:
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = threadpool
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://burst.test",
                                 timeout=300) as client:
        async def one(path: str) -> tuple[str, int, float]:
            started = time.perf_counter()
            response = await client.get(path)
            await response.aread()
            return path, response.status_code, time.perf_counter() - started
        return list(await asyncio.gather(*(one(p) for p in paths)))


def _cpu_seconds() -> float:
    import resource

    used = resource.getrusage(resource.RUSAGE_SELF)
    return used.ru_utime + used.ru_stime


DB = {"statements": 0, "seconds": 0.0}


def _count_db() -> None:
    """Statements and the time spent inside them (cursor execute → result), every engine."""
    import threading

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    if getattr(_count_db, "on", False):
        return
    _count_db.on = True  # type: ignore[attr-defined]
    lock = threading.Lock()

    @event.listens_for(Engine, "before_cursor_execute")
    def _before(conn, *_a):  # noqa: ANN001
        conn.info["burst_t0"] = time.perf_counter()

    @event.listens_for(Engine, "after_cursor_execute")
    def _after(conn, *_a):  # noqa: ANN001
        took = time.perf_counter() - conn.info.pop("burst_t0", time.perf_counter())
        with lock:
            DB["statements"] += 1
            DB["seconds"] += took


def _timed(app: Any, paths: list[str], threadpool: int | None) -> tuple[list, float, dict]:
    """(results, CPU seconds this process spent serving them: every thread, user + system,
    the statements they ran and the seconds spent waiting on them)."""
    _count_db()
    DB.update(statements=0, seconds=0.0)
    before = _cpu_seconds()
    results = asyncio.run(_fire_async(app, paths, threadpool))
    return results, _cpu_seconds() - before, dict(DB)


def _act_as(ctx: Any, mode: str) -> None:
    """Every request authenticates as `ctx` and the guard runs in `mode`, as
    IdentityWorld.acting_as does, AND the request keeps what real session authentication keeps
    for the rest of it (identity/authn.py _from_session: the principal's status and the org's
    epoch in request_memo), so the guard's per-request cost is a signed-in console's, not more."""
    from sqlalchemy import text

    from apps.api.app import identity_guard
    from apps.api.app.main import engine
    from boss_engine.config import get_settings
    from boss_engine.identity import request_memo

    def fake(creds, conn=None):  # noqa: ANN001
        if conn is not None and ctx is not None:
            conn.state.identity = ctx
            org, who = ctx.principal.org_id, ctx.principal.id
            with engine.connect() as db:  # the one statement real authentication runs
                epoch = db.execute(text("SELECT epoch FROM identity_settings WHERE org_id = :o"),
                                   {"o": org}).scalar()
            request_memo.put(("status", org, who), ctx.principal.status.value)
            request_memo.put(("epoch", org), int(epoch if epoch is not None else -1))
        return ctx
    identity_guard._authenticate = fake
    if os.environ.get("BOSS_BURST_NO_READ_MEMO") == "1":
        # "Before": the per-GET read memo (boss_engine/read_memo.py) off, every read live.
        from boss_engine import read_memo

        read_memo.active = lambda: False
    settings = get_settings()
    settings.authz_mode, settings.authz_router_modes = mode, ""


def _worker(ctx: Any, mode: str, paths: list[str], threadpool: int | None, start: Any,
            out: Any) -> None:
    """One API process: a fresh interpreter (spawned, never forked from the test's threads),
    the app imported, the person signed in, then its share of the burst on the start signal."""
    try:
        from apps.api.app import main

        _act_as(ctx, mode)
        # Warm: the first request imports what the route needs, as a running worker already has.
        asyncio.run(_fire_async(main.app, list(dict.fromkeys(paths)), threadpool))
        start.wait()
        out.put(("ok", _timed(main.app, paths, threadpool)))
    except BaseException as error:  # noqa: BLE001 - reported to the parent, which fails
        out.put(("error", f"{type(error).__name__}: {error}"))


def fire(app: Any, paths: list[str], *, workers: int = 1, threadpool: int | None = None,
         ctx: Any = None, mode: str = "enforce") -> tuple[list[tuple[str, int, float]], float, float, dict]:
    """Every path at once against `workers` copies of the app; (results, wall seconds, CPU
    seconds the API processes spent, summed).

    workers=1 runs in this process against `app`. More start that many fresh processes (each
    imports the app and acts as `ctx`), dealt the paths round-robin as uvicorn's workers share
    one socket."""
    if workers <= 1:
        started = time.perf_counter()
        results, cpu, db = _timed(app, paths, threadpool)
        return results, time.perf_counter() - started, cpu, db
    spawn = mp.get_context("spawn")
    start = spawn.Barrier(workers + 1)
    out = spawn.Queue()
    shares = [paths[i::workers] for i in range(workers)]
    procs = [spawn.Process(target=_worker, args=(ctx, mode, share, threadpool, start, out),
                           daemon=True) for share in shares]
    for proc in procs:
        proc.start()
    start.wait(timeout=300)
    started = time.perf_counter()
    results: list[tuple[str, int, float]] = []
    errors: list[str] = []
    cpu = 0.0
    db = {"statements": 0, "seconds": 0.0}
    for _ in procs:
        kind, payload = out.get(timeout=300)
        if kind == "ok":
            results.extend(payload[0])
            cpu += payload[1]
            db = {k: db[k] + payload[2][k] for k in db}
        else:
            errors.append(payload)
    wall = time.perf_counter() - started
    for proc in procs:
        proc.join(timeout=30)
        if proc.is_alive():
            proc.kill()
    if errors:
        raise RuntimeError("; ".join(errors))
    return results, wall, cpu, db


def cpu_count() -> int:
    return os.cpu_count() or 1
