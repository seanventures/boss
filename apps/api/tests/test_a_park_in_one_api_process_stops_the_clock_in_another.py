"""A build parked on a person in one API process stops its stage clock in another (BOSSAPP-1642).

`stage_clock._PARKS` kept the MCP gateway's parks in the memory of the process whose gateway held
the call. With N API workers the session that meters the stage (its deadline, its idle killer)
may run in another process: it saw no park, and killed a build that was waiting on a person.

Parks are rows now (run_parks). Real separate processes (api_process_child):

  * a call parked in a sibling makes the run parked here, and its time moves the deadline out;
  * a park the sibling closed is counted once, merged with an overlapping park of this process;
  * a park left open by a sibling that died is no park (its call died with it);
  * `forget` takes the run's parks away for every process.

Real Postgres; no model, no network beyond loopback.
"""
from __future__ import annotations

import time
import uuid

import pytest

from apps.api.tests.test_background_jobs_run_once_across_api_processes import (
    api_workers,
    kill,
)
from boss_engine.services import stage_clock


def park_in_sibling(engine, run_id: str, folder: str) -> bool:
    """Runs IN THE SIBLING (api_process_child "call"): hold a park of the run until
    <folder>/release exists."""
    from pathlib import Path

    with stage_clock.parked(run_id):
        while not (Path(folder) / "release").exists():
            time.sleep(0.05)
    return True


PARK = f"{__name__}:park_in_sibling"


def _wait(predicate, seconds: float = 60.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_a_siblings_park_stops_this_processes_clock(engine, tmp_path):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    since = time.time()
    deadline = since + 600
    with api_workers(1) as (sibling,):
        sibling[1].put(("call", PARK, run, str(tmp_path)))
        _wait(lambda: stage_clock.is_parked(run))
        time.sleep(1.0)
        with stage_clock.parked(run):                     # a parallel ask here: one pause
            time.sleep(0.5)
        assert stage_clock.is_parked(run), "the sibling's call still waits"
        (tmp_path / "release").write_text("go")
        assert sibling[2].get(timeout=60) is True
    assert not stage_clock.is_parked(run)
    paused = stage_clock.paused_between(run, since)
    assert 1.0 <= paused < time.time() - since, "the overlapping parks counted once"
    assert stage_clock.extended(run, deadline, since=since) == pytest.approx(deadline + paused, abs=0.5)
    stage_clock.forget(run)
    assert stage_clock.paused_between(run, since) == 0.0, "forgotten for every process"


def test_a_park_left_open_by_a_dead_process_is_no_park(engine, tmp_path):
    run = f"crun_park{uuid.uuid4().hex[:8]}"
    with api_workers(1) as (sibling,):
        sibling[1].put(("call", PARK, run, str(tmp_path)))
        _wait(lambda: stage_clock.is_parked(run))
        kill(sibling)
    assert not stage_clock.is_parked(run), "its call died with its process"
    assert stage_clock.paused_between(run, time.time() - 3600) == 0.0
    stage_clock.forget(run)


def test_no_park_is_kept_in_memory():
    import inspect

    src = inspect.getsource(stage_clock)
    assert "_PARKS" not in src
    assert "run_parks" in inspect.getsource(stage_clock._open_park)
    assert "run_parks" in inspect.getsource(stage_clock._parks)
