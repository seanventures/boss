"""Memory pressure, read in one cheap pass (GET /v1/system/resources; WS1 memory, 2026-12-28).

The laptop install failed again and again on an 8 GB Docker VM whose swap was exhausted: the
test database OOM-killed, API workers missing their supervisor's pings during memory stalls,
egress at its limit. Nothing said "this machine is out of memory" in one place. This does, from
what the kernel already counts, without touching another process:

* the machine (the Docker VM): MemTotal / MemAvailable / swap used, from /proc/meminfo;
* stall time: /proc/pressure/memory (PSI), the share of time tasks waited on memory;
* this container: cgroup memory.current / memory.max / memory.events (oom_kill);
* the API's worker processes: RSS and swap per process;
* leaks of the kinds measured on the laptop: sandbox processes whose launcher is gone
  (sandbox_identity.orphaned_processes) and Postgres sessions idle for long (db.pool_shape).

`verdict` turns those into ok / elevated / critical, each with the reasons in plain words.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

#: Swap in use, as a share of swap, from which the machine is under pressure / critical.
SWAP_ELEVATED = 0.5
SWAP_CRITICAL = 0.9
#: MemAvailable as a share of MemTotal below which the machine is under pressure / critical.
AVAILABLE_ELEVATED = 0.15
AVAILABLE_CRITICAL = 0.05
#: PSI "full" avg60 (% of time every task stalled on memory) from which it is elevated / critical.
PSI_FULL_ELEVATED = 2.0
PSI_FULL_CRITICAL = 10.0
#: A Postgres session idle longer than this counts as long-idle (pool_shape renews them at 15 min).
IDLE_SESSION_SECONDS = 1800
#: Disk used (share of the filesystem) from which it is elevated / critical, and free space (GB)
#: below which it is, whichever says so first (Phase 0b-B). The reaper prunes BOSS's own Docker
#: artefacts from 75%; builds fail with ENOSPC well before 100%.
DISK_USED_ELEVATED = 0.85
DISK_USED_CRITICAL = 0.95
DISK_FREE_ELEVATED_GB = 10.0
DISK_FREE_CRITICAL_GB = 3.0
#: The filesystems BOSS writes to: the container's own (images, /tmp: the Docker VM's disk on
#: Docker Desktop) and its volumes (repos, sandboxes, backups).
DISK_PATHS = ("/", "/tmp", "/var/lib/boss", "/var/lib/boss/sandboxes", "/var/lib/boss/repos")


def _read(root: Path, rel: str) -> Optional[str]:
    try:
        return (root / rel).read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def meminfo(root: Path = Path("/")) -> dict[str, int]:
    """/proc/meminfo in bytes (MemTotal, MemAvailable, SwapTotal, SwapFree), {} when unreadable."""
    raw = _read(root, "proc/meminfo") or ""
    out: dict[str, int] = {}
    for line in raw.splitlines():
        name, _, rest = line.partition(":")
        if name in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            try:
                out[name] = int(rest.split()[0]) * 1024
            except (IndexError, ValueError):
                continue
    return out


def psi(root: Path = Path("/")) -> dict[str, float]:
    """/proc/pressure/memory: {"some_avg10", "some_avg60", "full_avg10", "full_avg60"} (%)."""
    raw = _read(root, "proc/pressure/memory") or ""
    out: dict[str, float] = {}
    for line in raw.splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        for item in parts[1:]:
            key, _, value = item.partition("=")
            if key in ("avg10", "avg60"):
                try:
                    out[f"{parts[0]}_{key}"] = float(value)
                except ValueError:
                    continue
    return out


def cgroup(root: Path = Path("/")) -> dict[str, Any]:
    """This container's cgroup v2 memory: current, max (None: no limit), oom_kill count."""
    out: dict[str, Any] = {}
    current = _read(root, "sys/fs/cgroup/memory.current")
    if current and current.strip().isdigit():
        out["current"] = int(current.strip())
    limit = (_read(root, "sys/fs/cgroup/memory.max") or "").strip()
    out["max"] = int(limit) if limit.isdigit() else None
    for line in (_read(root, "sys/fs/cgroup/memory.events") or "").splitlines():
        key, _, value = line.partition(" ")
        if key in ("max", "oom_kill") and value.strip().isdigit():
            out[f"events_{key}"] = int(value.strip())
    return out


def process_memory(pid: int, root: Path = Path("/")) -> dict[str, int]:
    """{"rss", "swap"} in bytes of one process (VmRSS, VmSwap), {} when gone or unreadable."""
    out: dict[str, int] = {}
    for line in (_read(root, f"proc/{pid}/status") or "").splitlines():
        name, _, rest = line.partition(":")
        if name in ("VmRSS", "VmSwap"):
            try:
                out["rss" if name == "VmRSS" else "swap"] = int(rest.split()[0]) * 1024
            except (IndexError, ValueError):
                continue
    return out


def api_workers(root: Path = Path("/")) -> list[dict[str, int]]:
    """This process and its sibling API worker processes (same parent: uvicorn's supervisor)."""
    me, parent = os.getpid(), os.getppid()
    pids = {me}
    proc = root / "proc"
    try:
        names = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        names = []
    for name in names:
        stat = _read(root, f"proc/{name}/stat") or ""
        rpar = stat.rfind(")")
        fields = stat[rpar + 2:].split() if rpar > 0 else []
        if len(fields) > 1 and fields[1] == str(parent) and parent > 1:
            cmd = (_read(root, f"proc/{name}/cmdline") or "")
            if "spawn_main" in cmd or "uvicorn" in cmd or "apps.api" in cmd:
                pids.add(int(name))
    out = []
    for pid in sorted(pids):
        mem = process_memory(pid, root)
        if mem:
            out.append({"pid": pid, **mem})
    return out


def verdict(machine: Mapping[str, int], stall: Mapping[str, float],
            container: Mapping[str, Any], *, sandbox_orphans: int = 0,
            idle_sessions: int = 0) -> dict[str, Any]:
    """Pure: {"level": ok|elevated|critical, "reasons": [...]} from the readings."""
    level, reasons = 0, []

    def note(lvl: int, why: str) -> None:
        nonlocal level
        level = max(level, lvl)
        reasons.append(why)

    total, avail = machine.get("MemTotal"), machine.get("MemAvailable")
    if total and avail is not None:
        share = avail / total
        if share < AVAILABLE_CRITICAL:
            note(2, f"only {avail // 2 ** 20} MB of {total // 2 ** 20} MB is available")
        elif share < AVAILABLE_ELEVATED:
            note(1, f"{avail // 2 ** 20} MB of {total // 2 ** 20} MB is available")
    swap_total, swap_free = machine.get("SwapTotal"), machine.get("SwapFree")
    if swap_total and swap_free is not None:
        used = (swap_total - swap_free) / swap_total
        if used >= SWAP_CRITICAL:
            note(2, f"swap is {used:.0%} used: the machine is out of memory and stalls")
        elif used >= SWAP_ELEVATED:
            note(1, f"swap is {used:.0%} used")
    full = stall.get("full_avg60")
    if full is not None:
        if full >= PSI_FULL_CRITICAL:
            note(2, f"every task waited on memory {full:.1f}% of the last minute")
        elif full >= PSI_FULL_ELEVATED:
            note(1, f"tasks stalled on memory {full:.1f}% of the last minute")
    if container.get("max") and container.get("current"):
        share = container["current"] / container["max"]
        if share >= 0.95:
            note(2, f"this container is at {share:.0%} of its memory limit")
        elif share >= 0.8:
            note(1, f"this container is at {share:.0%} of its memory limit")
    if sandbox_orphans:
        note(1, f"{sandbox_orphans} build process(es) outlived their command (being reaped)")
    if idle_sessions:
        note(1, f"{idle_sessions} database session(s) idle for over "
                f"{IDLE_SESSION_SECONDS // 60} min hold memory in Postgres")
    return {"level": ("ok", "elevated", "critical")[level], "reasons": reasons}


def disk(paths: Sequence[str] = DISK_PATHS) -> list[dict[str, Any]]:
    """Each distinct filesystem under `paths` (one entry per device): total, free, used share."""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for path in paths:
        try:
            dev = os.stat(path).st_dev
            st = os.statvfs(path)
        except OSError:
            continue
        if dev in seen or not st.f_blocks:
            continue
        seen.add(dev)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        out.append({"path": path, "total_gb": round(total / 1e9, 1),
                    "free_gb": round(free / 1e9, 1),
                    "used_fraction": round((total - free) / total, 3)})
    return out


def disk_verdict(filesystems: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pure: {"level": ok|elevated|critical, "reasons": [...]} for the disks BOSS writes to."""
    level, reasons = 0, []
    for fs in filesystems:
        used, free = float(fs.get("used_fraction") or 0), float(fs.get("free_gb") or 0)
        where = fs.get("path") or "?"
        if used >= DISK_USED_CRITICAL or free < DISK_FREE_CRITICAL_GB:
            level = max(level, 2)
            reasons.append(f"the disk under {where} is {used:.0%} full ({free:.1f} GB free): "
                           "builds and backups fail when it fills")
        elif used >= DISK_USED_ELEVATED or free < DISK_FREE_ELEVATED_GB:
            level = max(level, 1)
            reasons.append(f"the disk under {where} is {used:.0%} full ({free:.1f} GB free)")
    return {"level": ("ok", "elevated", "critical")[level], "reasons": reasons}


def idle_sessions(connection: Any) -> dict[str, int]:
    """Postgres sessions of this database: total, idle, idle for over IDLE_SESSION_SECONDS."""
    from sqlalchemy import text

    row = connection.execute(text(
        "SELECT count(*) AS total, count(*) FILTER (WHERE state = 'idle') AS idle, "
        "count(*) FILTER (WHERE state = 'idle' AND state_change < now() - make_interval("
        "secs => :s)) AS idle_long FROM pg_stat_activity WHERE datname = current_database() "
        "AND backend_type = 'client backend'"), {"s": IDLE_SESSION_SECONDS}).mappings().first()
    return {k: int(v or 0) for k, v in dict(row or {}).items()}


def report(connection: Any = None, *, root: Path = Path("/")) -> dict[str, Any]:
    """The whole reading. `connection` (optional) adds the database sessions."""
    from . import sandbox_identity

    machine, stall, container = meminfo(root), psi(root), cgroup(root)
    try:
        orphans = sum(len(p) for p in sandbox_identity.orphaned_processes().values())
    except Exception:  # noqa: BLE001 — a census that cannot run is not a finding
        orphans = 0
    sessions: dict[str, int] = {}
    if connection is not None:
        try:
            with connection.begin_nested():
                sessions = idle_sessions(connection)
        except Exception:  # noqa: BLE001
            sessions = {}
    mb = 2 ** 20
    filesystems = disk()
    disk_state = disk_verdict(filesystems)
    memory_state = verdict(machine, stall, container, sandbox_orphans=orphans,
                           idle_sessions=sessions.get("idle_long", 0))
    order = ("ok", "elevated", "critical")
    from . import leftover_cleaner

    cleanup = leftover_cleaner.last_report()
    return {
        "machine": {k: v // mb for k, v in machine.items()},
        "pressure": stall,
        "container": {k: (v // mb if isinstance(v, int) and k in ("current", "max") else v)
                      for k, v in container.items()},
        "api_workers": [{"pid": w["pid"], "rss_mb": w.get("rss", 0) // mb,
                         "swap_mb": w.get("swap", 0) // mb} for w in api_workers(root)],
        "sandbox_orphans": orphans,
        "db_sessions": sessions,
        "units": "MB",
        # Disk pressure beside memory pressure (Phase 0b-B): its own level and reasons, and the
        # overall `level` is the worse of the two.
        "memory_level": memory_state["level"],
        "disk": {"filesystems": filesystems, **disk_state},
        "cleanup": ({"at": cleanup.get("at"), "dry_run": cleanup.get("dry_run"),
                     **(cleanup.get("totals") or {})} if cleanup else None),
        "level": max(memory_state["level"], disk_state["level"], key=order.index),
        "reasons": [*memory_state["reasons"], *disk_state["reasons"]],
    }
