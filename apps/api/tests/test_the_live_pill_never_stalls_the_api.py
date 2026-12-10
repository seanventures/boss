"""The console's polls never stall the API (API-wide stalls, second round, 2026-12-10).

After #517 the laptop still froze: `/v1/identity/me` p50 106 ms, p95 9.4 s, max 15.9 s over a
12-minute single-tab run, one stall ~30 s long. The GitHub warnings were down to one burst
every five minutes, nowhere near the stalls; Postgres logged no lock waits, no WAL burst and no
AGE error in the window. What the containers did show: in the 18 minutes since the restart the
DB had sent the API 9.7 GB (and read 52 GB from disk), against ~0.5 MB/s with no console open.

The console polls `command_center.read` from every page: the top bar's pill
(`/v1/agents/live`, every 4 s), Agents › Live (8 s), the Command Center (10 s) and the factory
floor (8 s). Each read fetched EVERY step of the last 60 runs with its whole `output` (build
logs, reviews, reports: tens to hundreds of KB a step) and every run's whole `spec`, and parsed
all of it on the API's one process, holding the interpreter while it did: megabytes of JSON per
poll, every poll, though the steps of a finished run never change and the readers use a dozen
small keys of each output. Everything else the API was asked in the meantime waited its turn.

These hold, on a real database through the real app, with 40 runs of 8 steps whose outputs
carry 200 KB of log each:

  * the console's polls, and the workflow advancer's tick beside them, running while identity/me
    is asked: identity/me answers in its own time;
  * a poll fetches a step's output only when the row changed (its row version), and a spec only
    for a version it has not read;
  * what the readers use is still there: the small keys of each output, and a changed step is
    read again.
"""
from __future__ import annotations

import json
import os
import statistics
import threading
import time
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests import console_burst
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import command_center

#: The laptop-size run (BOSS_POLL_RUNS=60 BOSS_POLL_LOG_BYTES=400000) shows the stall plainly;
#: the default keeps the gate quick.
RUNS = int(os.environ.get("BOSS_POLL_RUNS", "40"))
STEPS = 8
LOG_BYTES = int(os.environ.get("BOSS_POLL_LOG_BYTES", "200000"))
POLL_SECONDS = 8.0
POLLERS = (("/v1/agents/live", 4), ("/v1/agents/live", 4), ("/v1/agents/live-board", 3),
           ("/v1/command-center/view", 3), ("/v1/factory/floor", 3))


def _seed_runs(engine, project_id: str) -> list[str]:
    steps = [{"id": f"s{i}", "kind": "capability", "binding": {"capability": "cost_check"},
              "next": [f"s{i + 1}"] if i + 1 < STEPS else []} for i in range(STEPS)]
    spec = {"key": "heavy", "name": "Heavy", "steps": steps, "entry_step": "s0"}
    definition, version = f"wfd_{uuid.uuid4().hex[:10]}", f"wfv_{uuid.uuid4().hex[:10]}"
    runs: list[str] = []
    with engine.begin() as c:
        c.execute(text("INSERT INTO workflow_definitions (id, project_id, workflow_key, name, "
                       "created_by, namespace) VALUES (:i, :p, :k, 'Heavy', 'test', 'product')"),
                  {"i": definition, "p": project_id, "k": f"heavy_{uuid.uuid4().hex[:6]}"})
        c.execute(text("INSERT INTO workflow_versions (id, project_id, workflow_definition_id, "
                       "version, spec, content_hash, created_by) VALUES (:i, :p, :d, 1, "
                       "CAST(:s AS JSONB), :h, 'test')"),
                  {"i": version, "p": project_id, "d": definition, "s": json.dumps(spec),
                   "h": uuid.uuid4().hex})
        for r in range(RUNS):
            run = f"wfr_{uuid.uuid4().hex[:12]}"
            runs.append(run)
            c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                           "workflow_version_id, actor, status) VALUES (:i, :p, :d, :v, 'ceo', "
                           ":st)"),
                      {"i": run, "p": project_id, "d": definition, "v": version,
                       "st": "running" if r % 4 == 0 else "completed"})
            for i in range(STEPS):
                # A build's output as the laptop holds them: a few small keys the readers use,
                # and a log nobody on these pages reads. Random-ish text, so TOAST cannot
                # squeeze it to nothing.
                log = (uuid.uuid4().hex * (LOG_BYTES // 32 + 1))[:LOG_BYTES]
                c.execute(text(
                    "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, "
                    "step_kind, status, output, started_at, completed_at) VALUES (:i, :p, :r, "
                    ":s, 'capability', :st, CAST(:o AS JSONB), now(), now())"),
                    {"i": f"wsr_{uuid.uuid4().hex[:12]}", "p": project_id, "r": run, "s": f"s{i}",
                     "st": "succeeded" if r % 4 or i < STEPS - 1 else "running",
                     "o": json.dumps({"agent": "builder", "status": "ok",
                                      "ran_as": {"role": "builder"}, "log": log})})
    return runs


#: The workflow advancer's tick, as the API runs it beside the console: every run's row lock
#: and its awaited steps, once a second here (BOSS_POLL_TICK_SECONDS).
TICK_SECONDS = float(os.environ.get("BOSS_POLL_TICK_SECONDS", "1.0"))


def _advance_in_the_background(engine, project_id: str, stop: threading.Event,
                               ticks: list[float]) -> None:
    from boss_engine.services import workflow_capability_runner

    while not stop.is_set():
        started = time.perf_counter()
        try:
            with engine.begin() as c:
                workflow_capability_runner.tick(c, None, project_id=project_id)
        except Exception:  # noqa: BLE001 — the tick's own errors are not what is measured
            pass
        ticks.append(time.perf_counter() - started)
        stop.wait(TICK_SECONDS)


def _poll_while_asking_who_i_am(client: TestClient, project_id: str, engine=None,  # noqa: ANN001
                                ticks: list[float] | None = None,
                                ) -> tuple[list[float], dict[str, list[float]]]:
    stop = threading.Event()
    polls: dict[str, list[float]] = {}
    lock = threading.Lock()

    def poller(path: str, every: float) -> None:
        while not stop.is_set():
            started = time.perf_counter()
            r = client.get(path, params={"project_id": project_id})
            took = time.perf_counter() - started
            assert r.status_code in (200, 304), (path, r.status_code, r.text[:300])
            with lock:
                polls.setdefault(path, []).append(took)
            stop.wait(max(0.0, every - took))

    threads = [threading.Thread(target=poller, args=(p, e)) for p, e in POLLERS]
    if engine is not None:
        threads.append(threading.Thread(target=_advance_in_the_background,
                                        args=(engine, project_id, stop,
                                              ticks if ticks is not None else [])))
    for t in threads:
        t.start()
    me: list[float] = []
    deadline = time.monotonic() + POLL_SECONDS
    while time.monotonic() < deadline:
        started = time.perf_counter()
        assert client.get("/v1/identity/me").status_code == 200
        me.append(time.perf_counter() - started)
        time.sleep(0.25)
    stop.set()
    for t in threads:
        t.join(120)
    return me, polls


def test_identity_answers_in_its_own_time_while_the_console_polls(engine):
    world = IdentityWorld.create(engine)
    owner = world.person("poll-owner")
    world.bind(owner, "owner")
    ctx = world.ctx(owner)
    client = TestClient(main.app, raise_server_exceptions=False)
    getattr(command_center, "forget_read_cache", lambda: None)()
    with world.acting_as(ctx):
        slug = f"poll-{uuid.uuid4().hex[:6]}"
        made = client.post("/v1/projects", json={"name": "Poll", "slug": slug})
        assert made.status_code == 201, made.text
        _seed_runs(engine, slug)
        console_burst._act_as(ctx, "enforce")
        alone = []
        for _ in range(5):
            started = time.perf_counter()
            assert client.get("/v1/identity/me").status_code == 200
            alone.append(time.perf_counter() - started)
        first = time.perf_counter()
        assert client.get("/v1/agents/live", params={"project_id": slug}).status_code == 200
        first = time.perf_counter() - first
        ticks: list[float] = []
        me, polls = _poll_while_asking_who_i_am(client, slug, engine, ticks)
    me_sorted = sorted(me)
    p95 = me_sorted[int(0.95 * (len(me_sorted) - 1))]
    pill = polls["/v1/agents/live"]
    print(f"\nidentity/me alone p50={statistics.median(alone) * 1000:.0f} ms; while polling "
          f"n={len(me)} p50={statistics.median(me) * 1000:.0f} p95={p95 * 1000:.0f} "
          f"max={max(me) * 1000:.0f} ms; pill first={first * 1000:.0f} ms, then "
          f"p50={statistics.median(pill) * 1000:.0f} max={max(pill) * 1000:.0f} ms; "
          + "; ".join(f"{p.split('/v1/')[1]} n={len(t)} max={max(t) * 1000:.0f}"
                      for p, t in polls.items())
          + (f"; advancer ticks n={len(ticks)} max={max(ticks) * 1000:.0f} ms" if ticks else ""))
    assert p95 < 1.0, me_sorted[-5:]
    assert statistics.median(pill) < 1.0, sorted(pill)[-5:]


def test_a_poll_reads_only_the_steps_that_changed(engine):
    from boss_engine.config import get_settings

    world = IdentityWorld.create(engine)
    owner = world.person("poll-changed")
    world.bind(owner, "owner")
    client = TestClient(main.app, raise_server_exceptions=False)
    getattr(command_center, "forget_read_cache", lambda: None)()
    with world.acting_as(world.ctx(owner)):
        slug = f"poll-{uuid.uuid4().hex[:6]}"
        assert client.post("/v1/projects", json={"name": "Poll", "slug": slug}).status_code == 201
    runs = _seed_runs(engine, slug)
    settings = get_settings()
    with engine.connect() as c:
        command_center.read(c, settings, slug)
    with engine.connect() as c:
        again = command_center.read(c, settings, slug)
    assert command_center.READ_STATS["outputs_fetched_last"] == 0
    assert command_center.READ_STATS["specs_fetched_last"] == 0
    # The readers' keys are all there; the log no reader on these pages uses is not carried.
    out = again["steps"][0]["output"]
    assert out["agent"] == "builder" and out["ran_as"] == {"role": "builder"}
    assert "log" not in out and out.get("_clipped") is True
    # A step that changes is read again.
    with engine.begin() as c:
        c.execute(text("UPDATE workflow_step_runs SET output = CAST(:o AS JSONB) "
                       "WHERE workflow_run_id = :r AND step_id = 's0'"),
                  {"o": json.dumps({"agent": "reviewer", "waiting_on_person": True}),
                   "r": runs[-1]})
    with engine.connect() as c:
        third = command_center.read(c, settings, slug)
    assert command_center.READ_STATS["outputs_fetched_last"] == 1
    changed = [s for s in third["steps"]
               if s["workflow_run_id"] == runs[-1] and s["step_id"] == "s0"]
    assert changed and changed[0]["output"] == {"agent": "reviewer", "waiting_on_person": True}
