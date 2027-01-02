"""BACKGROUND DISK WORK YIELDS TO THE PERSON (perf/background-io, console audit 2027-01-01 #10).

On the laptop install (8 GB Docker VM) the console's reads queued behind two background jobs
that had the disk to themselves:

* the metric floor's retention (monitoring.prune), which ran on EVERY monitor tick as one
  `DELETE ... NOT EXISTS` over metric_points: a sequential scan of 3.4 GB (6.29M rows) each
  time, to delete nothing (every row belonged to the spared Vigil demo fleet);
* the scheduled self-backup (backup_scheduler), an hourly `pg_dump -Fc` of the whole database
  (675 MB compressed, KG tables included): 1.5-2 minutes of reads and compression, once 23
  minutes while a build ran beside it.

THIS MODULE IS THE ONE RULE every heavy background disk job asks before it starts and between
its batches (`JOBS` lists them; engine/tests/test_background_io_yields_to_interactive_work.py
fails when one of them stops asking):

* ON A SMALL HOST (host_sizing's 8 GB profile, from /proc/meminfo: the Docker VM's memory) a
  job does NOT start, and stops between batches, while interactive work is live: a build
  (code_task_runs starting/running) or a preview (app_previews starting/running). Bigger hosts
  have the disk and cores for both, so the rule does not hold them back.
* A DEFERRED JOB IS NEVER STARVED: the caller says when it is overdue (a backup whose last run
  is older than its interval plus `MAX_DEFER`), and an overdue job runs anyway, throttled.
* THROTTLED ALWAYS: batches are small, with a pause between them (`pause`), and a child process
  (pg_dump, pg_restore) runs at the lowest CPU priority and the idle I/O class (`nice_argv`).

Everything it decides comes from the database and the host, never from process memory, so any
number of API or worker processes decide the same way (the stateless-API rule).

Settings (environment, read here):
  BOSS_BACKGROUND_IO_GATE   auto (default: small hosts only) | always | off
  BOSS_BACKGROUND_IO_PAUSE_MS   pause between batches (default 200)
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Mapping, Optional, Sequence

_log = logging.getLogger("boss.background_io")

#: Every heavy background disk job, and where it asks. The guard test reads this.
JOBS: dict[str, str] = {
    "metric_retention": "boss_engine.services.monitoring:prune_points",
    "backup": "boss_engine.services.backup_scheduler:tick",
    "telemetry_retention": "boss_engine.services.telemetry_retention:run_once",
}

#: How long a due job may wait for interactive work to end before it runs anyway (throttled).
MAX_DEFER = timedelta(hours=3)
#: Rows a background delete takes per statement (short statements, short row locks).
BATCH_ROWS = 5000
DEFAULT_PAUSE_MS = 200
SMALL_PROFILE = "8"


@dataclass(frozen=True)
class Verdict:
    run: bool
    reason: str
    small_host: bool = False
    busy: Mapping[str, int] = field(default_factory=dict)


def _mode(environ: Optional[Mapping[str, str]] = None) -> str:
    raw = str((environ if environ is not None else os.environ).get(
        "BOSS_BACKGROUND_IO_GATE", "auto") or "auto").strip().lower()
    return raw if raw in ("auto", "always", "off") else "auto"


def host_memory_mb() -> Optional[float]:
    """MemTotal of this machine (in a container: the Docker VM's), None when unreadable."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def small_host(*, environ: Optional[Mapping[str, str]] = None,
               memory_mb: Optional[float] = None) -> bool:
    """Does the rule hold here? `always`: yes; `off`: no; `auto`: on host_sizing's 8 GB profile.
    Unreadable memory under `auto` counts as small (the careful answer)."""
    mode = _mode(environ)
    if mode != "auto":
        return mode == "always"
    from .host_sizing import profile_for

    mb = host_memory_mb() if memory_mb is None else memory_mb
    return mb is None or profile_for(mb) == SMALL_PROFILE


def interactive_work(connection: Any) -> dict[str, int]:
    """Builds and previews live on this install right now. A table that cannot be read counts
    as none (a fresh install before its schema, a test database)."""
    from sqlalchemy import text

    out: dict[str, int] = {}
    for name, query in (
            ("builds", "SELECT count(*) FROM code_task_runs WHERE status IN ('starting', 'running')"),
            ("previews", "SELECT count(*) FROM app_previews WHERE status IN ('starting', 'running')")):
        try:
            with connection.begin_nested():
                out[name] = int(connection.execute(text(query)).scalar() or 0)
        except Exception:  # noqa: BLE001 — unknown means none
            out[name] = 0
    return out


def _busy_words(busy: Mapping[str, int]) -> str:
    return ", ".join(f"{n} {k}" for k, n in busy.items() if n) or "nothing"


def gate(bind: Any, job: str, *, overdue: bool = False,
         environ: Optional[Mapping[str, str]] = None,
         memory_mb: Optional[float] = None) -> Verdict:
    """May `job` do heavy disk work now? `bind`: an Engine or a Connection."""
    if job not in JOBS:
        raise KeyError(f"{job} is not a registered background I/O job (background_io.JOBS)")
    small = small_host(environ=environ, memory_mb=memory_mb)
    if not small:
        return Verdict(True, "the host has room for background work", small_host=False)
    if hasattr(bind, "connect") and not hasattr(bind, "execute"):
        with bind.connect() as c:
            busy = interactive_work(c)
    else:
        busy = interactive_work(bind)
    if not any(busy.values()):
        return Verdict(True, "no build or preview is running", small_host=True, busy=busy)
    if overdue:
        return Verdict(True, f"overdue, so it runs throttled beside {_busy_words(busy)}",
                       small_host=True, busy=busy)
    return Verdict(False, f"deferred: {_busy_words(busy)} running on a small host",
                   small_host=True, busy=busy)


def may_continue(bind: Any, job: str, *, overdue: bool = False) -> bool:
    """Between two batches: pause, then ask the gate again. False: stop here, the rest next pass."""
    pause()
    verdict = gate(bind, job, overdue=overdue)
    if not verdict.run:
        _log.info("%s paused: %s", job, verdict.reason)
    return verdict.run


def pause(environ: Optional[Mapping[str, str]] = None) -> None:
    raw = (environ if environ is not None else os.environ).get("BOSS_BACKGROUND_IO_PAUSE_MS", "")
    try:
        ms = int(str(raw).strip()) if str(raw).strip() else DEFAULT_PAUSE_MS
    except ValueError:
        ms = DEFAULT_PAUSE_MS
    if ms > 0:
        time.sleep(min(ms, 10_000) / 1000)


def nice_argv(argv: Sequence[str], *, which=shutil.which) -> list[str]:
    """`argv` run at the lowest CPU priority and, where ionice exists, the idle I/O class."""
    out = list(argv)
    if which("ionice"):
        out = ["ionice", "-c", "3", *out]
    if which("nice"):
        out = ["nice", "-n", "19", *out]
    return out
