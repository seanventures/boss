"""THE WORKFLOW ENGINE'S THROUGHPUT BUDGET (BOSSAPP-1511, "latency and throughput"): how much work
the platform itself can move per hour when no model is thinking, so its own ceiling shows.

Three measurements, each bounded in time (the laptop is shared), all with no model calls:

  workflows  The synthetic workflow (10 sequential no-op steps, a 16-way fan-out and join, an
             Approval gate decided programmatically, a 1 s timer) started at increasing rates
             (BOSS_THROUGHPUT_RATES runs/min, BOSS_THROUGHPUT_LEVEL_SECONDS each). A level is
             SUSTAINED when every run it started finished within the drain window after it and
             the backlog did not grow; the ramp stops at the first level that is not. Reported:
             the sustained rate (workflows/hour), p50/p95 run time at it, and the steps/hour the
             engine moved over the whole ramp, and what those steps amount to in whole runs
             (implied workflows/hour, over the 32 executed steps a run has). The SAME ramp in
             every mode: under the legacy 20 s tick no run finishes inside a level, so its
             sustained rate is 0 and its implied rate is the comparable number.
  agents     Light agent steps: a workflow of 10 `agent_work` steps (a named agent holding a
             skill), the agent's turn answered at once by a scripted agent (agent_steps.run), so
             everything around the turn — choosing the agent, scoping, judging the outcome,
             recording — runs as it does for a real one. Steps/hour under a standing backlog.
  builds     Builds on the scripted engine: the full governed pipeline (clone from a local
             GitHub, write tests, implement, the review panel, acceptance, push, pull request,
             merge card) with services/scripted_engine.py in every model seat, run back to back
             as the worker runs them (the pipeline harness of test_the_pipeline_runs_end_to_end).

While each runs it samples this process's CPU and resident memory and the test Postgres' CPU and
memory (docker stats) and its connection count, and stops a level early if free memory falls
under BOSS_THROUGHPUT_MIN_FREE_MB (memory admission would start refusing work before that).

    BOSS_THROUGHPUT_REPORT=out.json BOSS_THROUGHPUT_PARTS=workflows,agents,builds \\
      ~/boss-ops/heavy.sh scripts/latency-budget.sh --throughput
"""
from __future__ import annotations

import json
import os
import resource
import subprocess
import threading
import time
import uuid
from typing import Any, Optional

import pytest
from sqlalchemy import text

from boss_engine.services import workflow_capability_runner as runner

from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    Ctx,
    RecordingRegistry,
    _editor,
    _publish,
    _start,
    eng,
    project,
)
from .test_workflow_latency_budget import (
    MODE,
    EventDriver,
    NoOpCosts,
    TickDriver,
    _approve_waiting_gates,
    _noop,
    _pct,
)

PARTS = set((os.environ.get("BOSS_THROUGHPUT_PARTS") or "workflows,agents,builds").split(","))
#: THE SAME RAMP IN EVERY MODE, so before and after are measured alike.
RATES = [float(r) for r in (os.environ.get("BOSS_THROUGHPUT_RATES")
                            or "30,60,120,240,480").split(",")]
LEVEL_SECONDS = float(os.environ.get("BOSS_THROUGHPUT_LEVEL_SECONDS") or 30)
DRAIN_SECONDS = float(os.environ.get("BOSS_THROUGHPUT_DRAIN_SECONDS") or 30)
AGENT_SECONDS = float(os.environ.get("BOSS_THROUGHPUT_AGENT_SECONDS") or 45)
BUILDS = int(os.environ.get("BOSS_THROUGHPUT_BUILDS") or 3)
#: A level whose run time p50 grew past this many times the first level's is a growing queue.
BACKLOG_FACTOR = float(os.environ.get("BOSS_THROUGHPUT_BACKLOG_FACTOR") or 3)
MIN_FREE_MB = int(os.environ.get("BOSS_THROUGHPUT_MIN_FREE_MB") or 1500)
#: Claimable (executed) steps in one synthetic workflow: 10 + 16 + 2 + 2 (pre/post of the gate).
STEPS_PER_RUN = 32
REPORT: dict[str, Any] = {"mode": MODE}


# ── sampling ────────────────────────────────────────────────────────────────────────────────
def _free_mb() -> Optional[int]:
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
        page = int(subprocess.run(["pagesize"], capture_output=True, text=True,
                                  timeout=5).stdout.strip())
        pages = sum(int(line.split()[-1].rstrip(".")) for line in out.splitlines()
                    if line.startswith(("Pages free", "Pages inactive", "Pages speculative")))
        return pages * page // (1024 * 1024)
    except Exception:  # noqa: BLE001 — not macOS: read /proc
        try:
            with open("/proc/meminfo") as handle:
                for line in handle:
                    if line.startswith("MemAvailable"):
                        return int(line.split()[1]) // 1024
        except OSError:
            return None
    return None


def _db_stats() -> dict[str, Any]:
    try:
        out = subprocess.run(["docker", "stats", "--no-stream", "--format",
                              "{{.CPUPerc}}|{{.MemUsage}}", "boss-community-db-test-1"],
                             capture_output=True, text=True, timeout=15).stdout.strip()
        cpu, mem = out.split("|", 1)
        return {"db_cpu_pct": float(cpu.rstrip("%")), "db_mem": mem.split("/")[0].strip()}
    except Exception:  # noqa: BLE001 — no docker here: Postgres is not sampled
        return {}


class Sampler:
    """CPU seconds and peak RSS of this process; Postgres CPU/memory/connections, every 5 s."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.samples: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self._cpu0 = sum(os.times()[:2])
        self.low_memory = False

    def __enter__(self) -> "Sampler":
        threading.Thread(target=self._loop, daemon=True, name="throughput-sampler").start()
        return self

    def _loop(self) -> None:
        while not self._stop.wait(5.0):
            row = {**_db_stats(), "free_mb": _free_mb()}
            try:
                with self.engine.connect() as c:
                    row["db_connections"] = int(c.execute(text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    )).scalar())
            except Exception:  # noqa: BLE001
                pass
            if row.get("free_mb") is not None and row["free_mb"] < MIN_FREE_MB:
                self.low_memory = True
            self.samples.append(row)

    def __exit__(self, *exc) -> None:
        self._stop.set()

    def summary(self) -> dict[str, Any]:
        wall = max(1e-6, time.monotonic() - self._t0)
        cpus = [s["db_cpu_pct"] for s in self.samples if "db_cpu_pct" in s]
        conns = [s["db_connections"] for s in self.samples if "db_connections" in s]
        free = [s["free_mb"] for s in self.samples if s.get("free_mb") is not None]
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return {"proc_cpu_pct": round(100 * (sum(os.times()[:2]) - self._cpu0) / wall, 1),
                # ru_maxrss is bytes on macOS, KiB on Linux
                "proc_peak_rss_mb": round(rss / (1024 * 1024 if os.uname().sysname == "Darwin"
                                                 else 1024), 1),
                "db_cpu_pct_avg": round(sum(cpus) / len(cpus), 1) if cpus else None,
                "db_cpu_pct_max": max(cpus) if cpus else None,
                "db_mem_last": next((s["db_mem"] for s in reversed(self.samples)
                                     if "db_mem" in s), None),
                "db_connections_max": max(conns) if conns else None,
                "free_mb_min": min(free) if free else None}


# ── the workload ────────────────────────────────────────────────────────────────────────────
def _synthetic(c, project_id: str) -> str:
    branches = [f"b{i}" for i in range(1, 17)]
    seq = [f"s{i}" for i in range(1, 11)]
    steps = [_noop(sid, [seq[i + 1]] if i + 1 < 10 else ["fan"]) for i, sid in enumerate(seq)]
    steps += [{"id": "fan", "kind": "parallel", "branches": branches, "join": "j"},
              *[_noop(b, ["j"]) for b in branches],
              {"id": "j", "kind": "join", "wait_for": branches, "next": ["g0"]},
              _noop("g0", ["gate"]),
              {"id": "gate", "kind": "decision", "question": "Go on?", "next": ["g1"]},
              _noop("g1", ["t"]),
              {"id": "t", "kind": "timer", "wait_seconds": 1, "next": ["end"]},
              _noop("end", [])]
    _, version = _publish(c, project_id, f"tp_{uuid.uuid4().hex[:6]}", steps, "s1")
    return version["id"]


def _runs_state(engine, run_ids: list[str]) -> dict[str, Any]:
    if not run_ids:
        return {}
    with engine.connect() as c:
        return {str(r["id"]): dict(r) for r in c.execute(text(
            "SELECT r.id, r.status, r.created_at, "
            "(SELECT max(completed_at) FROM workflow_step_runs s WHERE s.workflow_run_id = r.id)"
            " AS ended_at FROM workflow_runs r WHERE r.id = ANY(:ids)"),
            {"ids": run_ids}).mappings()}


def _steps_done(engine, project_id: str, since) -> int:
    with engine.connect() as c:
        return int(c.execute(text(
            "SELECT count(*) FROM workflow_step_runs WHERE project_id = :p "
            "AND step_kind = 'capability' AND status = 'succeeded' AND completed_at >= :t"),
            {"p": project_id, "t": since}).scalar())


def _db_now(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT clock_timestamp()")).scalar()


class Approver:
    """A person answering every gate as soon as it waits."""

    def __init__(self, engine, run_ids: list[str]) -> None:
        self.engine, self.run_ids = engine, run_ids
        self._stop = threading.Event()

    def __enter__(self) -> "Approver":
        threading.Thread(target=self._loop, daemon=True, name="throughput-approver").start()
        return self

    def _loop(self) -> None:
        while not self._stop.wait(0.05):
            try:
                with self.engine.begin() as c:
                    _approve_waiting_gates(c, list(self.run_ids), {})
            except Exception:  # noqa: BLE001
                pass

    def __exit__(self, *exc) -> None:
        self._stop.set()


def _driver(engine, project_id: str):
    return (EventDriver if MODE == "event" else TickDriver)(engine, project_id)


def _measure_workflows(engine, project_id: str) -> dict[str, Any]:
    with engine.begin() as c:
        version_id = _synthetic(c, project_id)
    run_ids: list[str] = []
    levels: list[dict[str, Any]] = []
    driver = _driver(engine, project_id)
    started_at = _db_now(engine)
    t_start = time.monotonic()
    driver.start()
    try:
        with Approver(engine, run_ids), Sampler(engine) as sampler:
            for rate in RATES:
                mine: list[str] = []
                gap = 60.0 / rate
                level_end = time.monotonic() + LEVEL_SECONDS
                next_at = time.monotonic()
                while time.monotonic() < level_end and not sampler.low_memory:
                    if time.monotonic() >= next_at:
                        with engine.begin() as c:
                            rid = _start(c, project_id, version_id, {})["id"]
                        mine.append(rid)
                        run_ids.append(rid)
                        next_at += gap
                    time.sleep(min(0.01, max(0.0, next_at - time.monotonic())))
                drain_end = time.monotonic() + DRAIN_SECONDS
                while time.monotonic() < drain_end:
                    state = _runs_state(engine, mine)
                    if all(s["status"] == "completed" for s in state.values()):
                        break
                    time.sleep(0.25)
                state = _runs_state(engine, mine)
                done = [s for s in state.values() if s["status"] == "completed"]
                times = [(s["ended_at"] - s["created_at"]).total_seconds() for s in done
                         if s["ended_at"] is not None]
                level = {"rate_per_min": rate, "started": len(mine), "completed": len(done),
                         "run_p50_s": _pct(times, 0.5), "run_p95_s": _pct(times, 0.95),
                         "low_memory": sampler.low_memory}
                # SUSTAINED: every run finished, and run time has not grown past BACKLOG_FACTOR
                # times the first level's (a queue that drains only after the level is a backlog).
                first = levels[0]["run_p50_s"] if levels else level["run_p50_s"]
                level["sustained"] = (bool(mine) and len(done) == len(mine)
                                      and not sampler.low_memory
                                      and (first is None or level["run_p50_s"] is None
                                           or level["run_p50_s"] <= BACKLOG_FACTOR * first))
                levels.append(level)
                if not level["sustained"]:
                    break
            resources = sampler.summary()
    finally:
        driver.stop()
    steps = _steps_done(engine, project_id, started_at)
    hours = (time.monotonic() - t_start) / 3600
    sustained = [lv for lv in levels if lv["sustained"]]
    best = sustained[-1] if sustained else None
    steps_per_hour = steps / hours if hours else 0
    return {"levels": levels,
            "sustained_workflows_per_hour": best["rate_per_min"] * 60 if best else 0,
            # What the steps moved would amount to, in whole runs: the ceiling a slower engine
            # shows when not one run finishes inside the window.
            "implied_workflows_per_hour": round(steps_per_hour / STEPS_PER_RUN, 1),
            "run_p50_s": best["run_p50_s"] if best else None,
            "run_p95_s": best["run_p95_s"] if best else None,
            "steps_per_hour": round(steps_per_hour), "resources": resources}


def _measure_agent_steps(engine, project_id: str, monkeypatch) -> dict[str, Any]:
    from boss_engine.services import agent_steps

    answered = {"n": 0}
    lock = threading.Lock()

    def scripted_agent(*_a, **_k):
        with lock:
            answered["n"] += 1
        # What agent_steps.run hands back when the loop ended and the agent declared its outcome.
        return {"status": "completed", "agent": "video_editor",
                "agent_run_id": f"arun_{uuid.uuid4().hex[:8]}",
                "summary": "Done as asked.\n" + json.dumps({"outcome": "completed",
                                                             "reason": "scripted"})}

    monkeypatch.setattr(agent_steps, "run", scripted_agent)
    with engine.begin() as c:
        _editor(c, project_id)
        ids = [f"a{i}" for i in range(1, 11)]
        _, version = _publish(c, project_id, f"tp_agents_{uuid.uuid4().hex[:6]}", [
            {"id": sid, "kind": "capability", "captain": "video_editor",
             "binding": {"agent_work": True, "inputs": {"instructions": f"do part {i}"}},
             "next": [ids[i + 1]] if i + 1 < 10 else []} for i, sid in enumerate(ids)], "a1")
    run_ids: list[str] = []
    driver = _driver(engine, project_id)
    since = _db_now(engine)
    t0 = time.monotonic()
    driver.start()
    try:
        with Sampler(engine) as sampler:
            # A standing backlog: 8 runs in flight, topped up as they finish.
            while time.monotonic() - t0 < AGENT_SECONDS and not sampler.low_memory:
                state = _runs_state(engine, run_ids)
                live = [r for r, s in state.items() if s["status"] in ("running", "waiting",
                                                                         "queued")]
                for _ in range(max(0, 8 - len(live))):
                    with engine.begin() as c:
                        run_ids.append(_start(c, project_id, version["id"], {})["id"])
                time.sleep(0.2)
            resources = sampler.summary()
    finally:
        driver.stop()
    with engine.connect() as c:
        done = int(c.execute(text(
            "SELECT count(*) FROM workflow_step_runs WHERE project_id = :p AND status = "
            "'succeeded' AND step_id LIKE 'a%' AND completed_at >= :t"),
            {"p": project_id, "t": since}).scalar())
    hours = (time.monotonic() - t0) / 3600
    return {"agent_steps_per_hour": round(done / hours) if hours else 0,
            "agent_turns_answered": answered["n"], "resources": resources}


def _measure_builds(engine) -> dict[str, Any]:
    from .test_the_pipeline_runs_end_to_end import Pipeline

    import tempfile
    from pathlib import Path

    from boss_engine.config import get_settings
    from boss_engine.services import playwright_cache

    keep = {k: os.environ.get(k) for k in ("DATABASE_URL", "BOSS_AUTHZ_MODE",
                                           "BOSS_SANDBOX_CI_TIMEOUT_SECONDS",
                                           "BOSS_SANDBOX_CI_POLL_INTERVAL_SECONDS",
                                           "BOSS_SCRIPTED_ENGINE", "BOSS_SCRIPTED_FAULTS",
                                           "BOSS_SCRIPTED_CAPS", "BOSS_SCRIPTED_FIXTURE",
                                           "BOSS_SCRIPTED_APP_DIR")}
    os.environ["DATABASE_URL"] = os.environ["BOSS_TEST_DATABASE_URL"]
    os.environ["BOSS_AUTHZ_MODE"] = "shadow"
    os.environ["BOSS_SANDBOX_CI_TIMEOUT_SECONDS"] = "1"
    os.environ["BOSS_SANDBOX_CI_POLL_INTERVAL_SECONDS"] = "1"
    get_settings.cache_clear()
    mp = pytest.MonkeyPatch()
    mp.setattr(playwright_cache, "ensure", lambda *_a, **_k: {
        "ok": True, "cached": True, "seconds": 0.0, "path": None, "detail": "warm"})
    seconds: list[float] = []
    completed = 0
    pipe = Pipeline(Path(tempfile.mkdtemp(prefix="throughput-")))
    try:
        with Sampler(engine) as sampler:
            for i in range(BUILDS):
                if sampler.low_memory:
                    break
                run_id, repo = pipe.build(tag=f"tp{i}")
                t0 = time.monotonic()
                pipe.run(run_id, repo)
                seconds.append(time.monotonic() - t0)
                completed += pipe.result(run_id)["run"]["status"] == "completed"
            resources = sampler.summary()
    finally:
        mp.undo()
        pipe.close()
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()
    mean = sum(seconds) / len(seconds) if seconds else None
    return {"builds": len(seconds), "completed": completed,
            "build_p50_s": _pct(seconds, 0.5), "build_max_s": max(seconds) if seconds else None,
            "builds_per_hour_one_slot": round(3600 / mean, 1) if mean else None,
            "resources": resources}


def test_the_platform_moves_work_at_its_measured_rate(eng, project, monkeypatch):  # noqa: F811
    tool = NoOpCosts()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    if "workflows" in PARTS:
        REPORT["workflows"] = _measure_workflows(eng, project)
    if "agents" in PARTS:
        REPORT["agents"] = _measure_agent_steps(eng, project, monkeypatch)
    if "builds" in PARTS:
        REPORT["builds"] = _measure_builds(eng)
    print("\nworkflow throughput budget\n" + json.dumps(REPORT, indent=2, default=str))
    out = os.environ.get("BOSS_THROUGHPUT_REPORT")
    if out:
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(REPORT, handle, indent=2, default=str)
    floor = os.environ.get("BOSS_THROUGHPUT_MIN_WORKFLOWS_PER_HOUR")
    if floor and "workflows" in REPORT:
        got = REPORT["workflows"]["sustained_workflows_per_hour"]
        assert got >= float(floor), f"workflows/hour {got} < {floor}"
