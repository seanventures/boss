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

# ------------------------------------------------------------------------------------------ #
# THE THRESHOLDS (recalibrated 2026-12-29). The first cut read "critical" from swap >= 90% used
# alone, or a 10% memory stall. On the laptop's 8 GB Docker VM swap sits at 100% used for good
# (pages swapped out once are never read back: SwapFree 204 kB of 1 GB) while 2.6 GB of 7.7 GB was
# available and PSI full was 0.00: critical, all day, on an idle machine, so admission held every
# build and the merge gate's onboarding_chain tier never started one (23 of 30 checks failed).
#
# Now "critical" means starting more work really risks an OOM:
#   * OUT OF MEMORY: MemAvailable below the critical floor AND swap nearly full (or no swap);
#   * or SUSTAINED STALL: PSI `full` (never `some`) at or above the critical threshold over both
#     the last 10 s and the last 60 s;
#   * or this container at 95% of its own limit.
# "elevated": MemAvailable below the elevated floor, or PSI full avg60 at or above the elevated
# threshold. Full swap alone is said (a reason), never a level: it is history, not pressure.
#
# The floors follow host_sizing's profiles (#644: 8 GB below 15 GB of Docker memory, 16 GB below
# 28 GB, 32 GB above), each also capped at a share of what is measured, so a capped container
# (a 1.2 GB API) is judged against its own size. Every value is configurable:
#   BOSS_PRESSURE_CRITICAL_FLOOR_MB  BOSS_PRESSURE_ELEVATED_FLOOR_MB  BOSS_PRESSURE_SWAP_FULL_PCT
#   BOSS_PRESSURE_PSI_FULL_CRITICAL  BOSS_PRESSURE_PSI_FULL_ELEVATED
# ------------------------------------------------------------------------------------------ #

#: Docker memory (MB) from which each profile applies (host_sizing.PROFILE_FROM_MB, #644).
PROFILE_FROM_MB = {"8": 0, "16": 15 * 1024, "32": 28 * 1024}
#: (critical floor, elevated floor) of MemAvailable, in MB, per profile.
PROFILE_FLOORS_MB = {"8": (400, 1200), "16": (768, 2048), "32": (1536, 4096)}
#: ...and at most this share of the memory measured (critical, elevated).
FLOOR_SHARES = (0.05, 0.15)
#: Swap used, % of swap, from which swap counts as nearly full.
SWAP_FULL_PCT = 90.0
#: PSI "full" (% of time every task stalled on memory): sustained critical (avg10 AND avg60), and
#: elevated (avg60).
PSI_FULL_CRITICAL = 20.0
PSI_FULL_ELEVATED = 5.0


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def profile_for(total_mb: float) -> str:
    """The host_sizing profile ("8" / "16" / "32") of this much memory."""
    name = "8"
    for candidate, start in sorted(PROFILE_FROM_MB.items(), key=lambda kv: kv[1]):
        if total_mb >= start:
            name = candidate
    return name


def thresholds(total_mb: float) -> dict[str, Any]:
    """The thresholds that judge a machine (or container) of `total_mb`, with any overrides."""
    profile = profile_for(total_mb)
    crit, elev = PROFILE_FLOORS_MB[profile]
    if total_mb > 0:
        crit, elev = min(crit, FLOOR_SHARES[0] * total_mb), min(elev, FLOOR_SHARES[1] * total_mb)
    return {"profile": profile,
            "critical_floor_mb": _env_float("BOSS_PRESSURE_CRITICAL_FLOOR_MB", crit),
            "elevated_floor_mb": _env_float("BOSS_PRESSURE_ELEVATED_FLOOR_MB", elev),
            "swap_full_pct": _env_float("BOSS_PRESSURE_SWAP_FULL_PCT", SWAP_FULL_PCT),
            "psi_full_critical": _env_float("BOSS_PRESSURE_PSI_FULL_CRITICAL", PSI_FULL_CRITICAL),
            "psi_full_elevated": _env_float("BOSS_PRESSURE_PSI_FULL_ELEVATED", PSI_FULL_ELEVATED)}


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
    """Pure: {"level": ok|elevated|critical, "reasons": [...], "oom": bool} from the readings
    (see THE THRESHOLDS). `oom` is the out-of-memory case: memory below the critical floor with
    swap nearly full, the one case that holds even a lone build."""
    level, reasons = 0, []
    mib = 2 ** 20

    def note(lvl: int, why: str) -> None:
        nonlocal level
        level = max(level, lvl)
        reasons.append(why)

    total, avail = machine.get("MemTotal"), machine.get("MemAvailable")
    limits = thresholds((total or 0) / mib)
    swap_total, swap_free = machine.get("SwapTotal"), machine.get("SwapFree")
    swap_used_pct = (100.0 * (swap_total - swap_free) / swap_total
                     if swap_total and swap_free is not None else None)
    swap_full = swap_used_pct is None or swap_used_pct >= limits["swap_full_pct"]
    oom = False
    if total and avail is not None:
        avail_mb, total_mb = avail / mib, total / mib
        if avail_mb < limits["critical_floor_mb"] and swap_full:
            oom = True
            note(2, f"only {avail_mb:.0f} MB of {total_mb:.0f} MB is available"
                    + (f" and swap is {swap_used_pct:.0f}% used" if swap_used_pct is not None
                       else " and there is no swap") + ": the machine is out of memory")
        elif avail_mb < limits["elevated_floor_mb"]:
            note(1, f"{avail_mb:.0f} MB of {total_mb:.0f} MB is available")
    if swap_used_pct is not None and swap_used_pct >= limits["swap_full_pct"] and not oom:
        # Said, never a level on its own: swapped-out pages stay out long after the pressure.
        reasons.append(f"swap is {swap_used_pct:.0f}% used")
    full10, full60 = stall.get("full_avg10"), stall.get("full_avg60")
    if full60 is not None:
        crit = limits["psi_full_critical"]
        if full60 >= crit and (full10 is None or full10 >= crit):
            note(2, f"every task waited on memory {full60:.1f}% of the last minute "
                    f"({(full10 if full10 is not None else full60):.1f}% of the last 10 s)")
        elif full60 >= limits["psi_full_elevated"]:
            note(1, f"tasks stalled on memory {full60:.1f}% of the last minute")
    if container.get("max") and container.get("current"):
        share = container["current"] / container["max"]
        if share >= 0.95:
            note(2, f"this container is at {share:.0%} of its memory limit")
        elif share >= 0.8:
            note(1, f"this container is at {share:.0%} of its memory limit")
    if sandbox_orphans:
        note(1, f"{sandbox_orphans} build process(es) outlived their command (being reaped)")
    if idle_sessions:
        # ADVISORY, never a level (soak 2026-12-30): 4 long-idle sessions read "elevated" in 44 of
        # 44 samples on a machine with 4.4 of 7.8 GB available, and elevated holds a second build.
        # The level comes from real memory, stall time, swap and the container cap only; the pools
        # close their own idle connections (db.IdleClosingPool), so this is a finding to look at.
        reasons.append(f"{idle_sessions} database session(s) idle for over "
                       f"{IDLE_SESSION_SECONDS // 60} min hold memory in Postgres (advisory)")
    return {"level": ("ok", "elevated", "critical")[level], "reasons": reasons, "oom": oom}


# ------------------------------------------------------------------------------------------ #
# ADMISSION CONTROL (BACK-PRESSURE), Phase 0b-C. The level is not only shown: admission reads it.
#   ok        builds start as the machine's slots allow;
#   elevated  BOSS starts one build at a time and says so on the build's card;
#   critical  new builds and previews wait ("memory critical: N builds/previews running; free
#             memory or raise Docker memory"), and the queue starts by itself when it eases;
#             but ONE BUILD MAY ALWAYS RUN when nothing else runs, unless the machine is out of
#             memory (`oom`): a small, loaded host still makes progress.
# Admission reads the MEMORY part of the verdict only (the machine, its stall time, this
# container), from the same Capacity sample it already takes on every lease poll: idle database
# sessions or a lingering build process are findings, not a reason to hold a build.
# ------------------------------------------------------------------------------------------ #

LEVELS = ("ok", "elevated", "critical")

#: What BOSS does at each level, and what a person can do, as the console says it.
DOES = {
    "ok": "Admission control: builds and previews start as the machine's slots allow.",
    "elevated": ("Admission control (back-pressure): one build at a time while memory is "
                 "elevated."),
    "critical": ("Admission control (back-pressure): holding new builds and previews while memory "
                 "is critical (one may start when nothing else runs); they start by themselves "
                 "when it eases."),
    "oom": ("Admission control (back-pressure): holding every new build and preview: the "
            "machine is out of memory; they start by themselves when memory is back."),
}
TODO = {
    "ok": "",
    "elevated": "Stop a preview you are not using, or raise Docker's memory.",
    "critical": ("Free memory: stop previews or builds you do not need, or raise Docker's memory "
                 "(Docker Desktop › Settings › Resources)."),
}


def from_capacity(cap: Any) -> dict[str, Any]:
    """{"level", "reasons", "oom"} from an admission Capacity sample (MB), by the same
    thresholds as `verdict`. A capped container's limit is already folded into the sample's
    total. Swap unread (0 total) is not "no swap": an unreadable reading never means OOM."""
    mb = 2 ** 20
    total = float(getattr(cap, "total_mb", 0.0) or 0.0)
    machine: dict[str, int] = {}
    if total > 0:
        machine["MemTotal"] = int(total * mb)
        machine["MemAvailable"] = int(max(0.0, float(cap.available_mb or 0.0)) * mb)
    swap_total = float(getattr(cap, "swap_total_mb", 0.0) or 0.0)
    if swap_total > 0:
        machine["SwapTotal"] = int(swap_total * mb)
        machine["SwapFree"] = int(max(0.0, swap_total - float(cap.swap_used_mb or 0.0)) * mb)
    unknown = set(getattr(cap, "unknown", ()) or ())
    stall = {} if "memory stall" in unknown else {
        "full_avg10": float(getattr(cap, "psi_full_avg10", 0.0) or 0.0),
        "full_avg60": float(getattr(cap, "psi_full_avg60", 0.0) or 0.0)}
    return verdict(machine, stall, {})


def running_work(connection: Any) -> dict[str, int]:
    """Builds (engine sessions, thinking or working) and previews (running or starting) live now."""
    from sqlalchemy import text

    from .admission import engine_sessions

    out = {"builds": 0, "previews": 0}
    try:
        with connection.begin_nested():
            out["builds"] = int(engine_sessions(connection))
    except Exception:  # noqa: BLE001 — an older schema reads as nothing running
        pass
    try:
        with connection.begin_nested():
            out["previews"] = int(connection.execute(text(
                "SELECT count(*) FROM app_previews WHERE status IN ('running', 'starting')"
            )).scalar() or 0)
    except Exception:  # noqa: BLE001
        pass
    return out


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def critical_words(builds: int, previews: int) -> str:
    """The refusal a build or preview gets at critical, as the card and the API say it."""
    return (f"memory critical: {builds + previews} builds/previews running "
            f"({_n(builds, 'build')}, {_n(previews, 'preview')}); free memory or raise "
            "Docker memory")


def elevated_words(builds: int) -> str:
    """Why a second build waits at elevated."""
    return (f"memory elevated: {_n(builds, 'build')} running; BOSS starts one build at a time "
            "until memory eases (stop a preview you are not using, or raise Docker memory)")


CRITICAL_ALONE_WARNING = ("Admission control (back-pressure): memory critical, so this build "
                          "started alone (nothing else was running); new builds wait until "
                          "memory eases")
ELEVATED_WARNING = ("Admission control (back-pressure): memory elevated, so this build started "
                    "alone; BOSS runs one build at a time until memory eases")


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
    """Postgres sessions of this database: total, idle, idle for over IDLE_SESSION_SECONDS. A
    LISTEN session (the event stream, the identity feed, egress's link and revocation feeds) waits
    by design and is not counted as long-idle."""
    from sqlalchemy import text

    row = connection.execute(text(
        "SELECT count(*) AS total, count(*) FILTER (WHERE state = 'idle') AS idle, "
        "count(*) FILTER (WHERE state = 'idle' AND state_change < now() - make_interval("
        "secs => :s) AND query NOT ILIKE 'LISTEN %') AS idle_long FROM pg_stat_activity "
        "WHERE datname = current_database() AND backend_type = 'client backend'"),
        {"s": IDLE_SESSION_SECONDS}).mappings().first()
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
    judged = verdict(machine, stall, container, sandbox_orphans=orphans,
                     idle_sessions=sessions.get("idle_long", 0))
    work = running_work(connection) if connection is not None else {"builds": 0, "previews": 0}
    # WHAT ADMISSION DOES NOW: the memory part of the verdict (machine, stall, this container).
    memory = verdict(machine, stall, container)
    held = memory["level"]
    filesystems = disk()
    disk_state = disk_verdict(filesystems)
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
        "work": work,
        "admission": {"level": held, "oom": memory["oom"],
                      "does": DOES["oom" if memory["oom"] else held],
                      "thresholds": thresholds(machine.get("MemTotal", 0) / mb),
                      **({"refusal": critical_words(work["builds"], work["previews"])}
                         if held == "critical" else {})},
        "todo": TODO[judged["level"]] or TODO[held],
        **judged,
        # Disk pressure beside memory pressure (Phase 0b-B): its own level and reasons, and the
        # overall `level` is the worse of the two.
        "memory_level": judged["level"],
        "disk": {"filesystems": filesystems, **disk_state},
        "cleanup": ({"at": cleanup.get("at"), "dry_run": cleanup.get("dry_run"),
                     **(cleanup.get("totals") or {})} if cleanup else None),
        "level": max(judged["level"], disk_state["level"], key=LEVELS.index),
        "reasons": [*judged["reasons"], *disk_state["reasons"]],
    }
