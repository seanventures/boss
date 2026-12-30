"""The three restart drills. Each starts one scripted build, waits until it is genuinely mid-build
(past provisioning, in a pipeline stage), disrupts the install, and asserts the build then
FINISHES (completed) without being sent back to the start: no lost work.

  api-restart    `docker restart` of the api container (SIGTERM, BOSS's drain, start again).
  lease-expiry   a laptop sleep: every BOSS container frozen (`docker pause`) for longer than the
                 job lease (--pause, default 360 s: the worker's 300 s lease + a minute), then
                 thawed. The lease has run out under a live build; BOSS must keep the build, not
                 spend an attempt or start it over.
  runner-kill    SIGKILL of what runs the build: the API's worker processes (default, the
                 supervisor respawns them), or the worker container (--target worker: `docker
                 kill`, then `docker start`).

A drill's row: {"kind": "drill", "drill", "passed", "detail", "run_id", ...}.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from . import docker
from .driver import TERMINAL, Driver, classify, phase_rank
from .sampler import now

MID_BUILD = "write_tests"          # a stage that is past provisioning and the plan


def _mid_build(run: dict[str, Any]) -> bool:
    return phase_rank(run.get("phase")) >= phase_rank(MID_BUILD)


def _disrupt_api_restart(prefix: str, **_: Any) -> str:
    out = docker.run(["docker", "restart", "-t", "60", f"{prefix}-api-1"], timeout=180)
    return "restarted" if out is not None else "docker restart failed"


def _disrupt_lease_expiry(prefix: str, pause: float = 360.0, **_: Any) -> str:
    names = [n for n, i in docker.inspect(docker.containers(prefix)).items()
             if i.get("status") == "running"]
    docker.run(["docker", "pause"] + names, timeout=60)
    try:
        time.sleep(pause)
    finally:
        docker.run(["docker", "unpause"] + names, timeout=60)
    return f"paused {len(names)} containers for {pause:.0f}s"


def _disrupt_runner_kill(prefix: str, target: str = "api-worker", **_: Any) -> str:
    if target == "worker":
        c = f"{prefix}-worker-1"
        docker.run(["docker", "kill", "-s", "KILL", c], timeout=60)
        time.sleep(5)
        docker.run(["docker", "start", c], timeout=120)
        return f"killed and started {c}"
    api = f"{prefix}-api-1"
    procs = docker.processes(api) or []
    workers = docker.process_census(procs)["api_workers"]
    if not workers:
        return "no API worker process found"
    docker.exec_(api, "kill -9 " + " ".join(map(str, workers)), user="0", timeout=15)
    return f"SIGKILLed API worker pids {workers}"


DRILLS: dict[str, Callable[..., str]] = {
    "api-restart": _disrupt_api_restart,
    "lease-expiry": _disrupt_lease_expiry,
    "runner-kill": _disrupt_runner_kill,
}


def run_drill(name: str, driver: Driver, record: Callable[[dict[str, Any]], None], *,
              prefix: str, mid_timeout: float = 20 * 60, finish_timeout: float = 60 * 60,
              **opts: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"kind": "drill", "drill": name, "at": now(), "passed": False}
    run_id = driver.start_build(tag=f"drill-{name}")
    if not run_id:
        row["detail"] = "the build did not start"
        record(row)
        return row
    row["run_id"] = run_id
    before = driver.wait(run_id, timeout=mid_timeout, until=_mid_build)
    if before is None or str(before.get("status")) in TERMINAL:
        row["detail"] = (f"never reached mid-build: {(before or {}).get('status')} / "
                         f"{(before or {}).get('phase')}")
        driver.inflight.pop(run_id, None)
        record(row)
        return row
    row["phase_before"] = before.get("phase")
    t0 = time.monotonic()
    row["disruption"] = DRILLS[name](prefix, **opts)
    try:
        row["api_back_s"] = driver.api.wait_healthy(timeout=600)
    except TimeoutError as exc:
        row["detail"] = f"{row['disruption']}; the API never came back: {exc}"
        record(row)
        return row
    row["disrupted_s"] = round(time.monotonic() - t0, 1)

    # Watch to the end, noting the earliest stage seen after the disruption.
    lowest, after = 10 ** 6, None
    end = time.monotonic() + finish_timeout
    while time.monotonic() < end:
        try:
            status, run = driver.fetch(run_id)
        except Exception:  # noqa: BLE001 — ApiDown while it settles
            time.sleep(5)
            continue
        if run is None:
            if status == 404:
                break
            time.sleep(5)
            continue
        after = run
        lowest = min(lowest, phase_rank(run.get("phase")) if run.get("phase") else lowest)
        if str(run.get("status")) in TERMINAL:
            break
        time.sleep(10)
    driver.inflight.pop(run_id, None)
    rank_before = phase_rank(row["phase_before"])
    regressed = lowest <= phase_rank("provisioning") < rank_before
    timed_out = after is not None and str(after.get("status")) not in TERMINAL
    cls = classify(after, timed_out=timed_out, regressed=regressed)
    fctx = (after or {}).get("finalize_ctx") or {}
    row.update({"status": (after or {}).get("status"), "phase": (after or {}).get("phase"),
                "failure_class": fctx.get("failure_class"), "class": cls,
                "regressed": regressed, "passed": cls == "ok"})
    row["detail"] = (f"{row['disruption']} at {row['phase_before']}; API back in "
                     f"{row['api_back_s']}s; build ended {row['status']}/{row['phase']} "
                     f"({cls}{', sent back to the start' if regressed else ''})")
    record(row)
    return row
