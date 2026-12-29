"""CAPACITY-AWARE ADMISSION: queue rather than thrash (stability spec §4b.2-§4b.3).

Before this, what started a build was a static number (`BOSS_CODE_AGENT_MAX_CONCURRENCY`, and a
governance fallback of 3 that disagreed with it) and the budget. Nothing asked the machine. On
an 8 GB Docker VM three builds plus their previews drove it into swap (pswpout 932 MB, memory
PSI full 76 s) and then pushed the Mac under it to 91% swap. A queued job costs nothing; a
thrashing host slows every job, and the control plane with them.

At lease time (`jobs.claim_job`, in the API — where the builds run) a heavy job is admitted only
when ALL hold:

    MemAvailable − reserve ≥ the job's request      reserve = max(1 GB, 15% of RAM)
    memory PSI full avg60 < 5
    free disk ≥ BOSS_BUILD_DISK_FLOOR_GB (8 GiB; a hard hold, see DEFAULT_BUILD_DISK_FLOOR_GB)
    load per core < 1.5
    heavy jobs leased or running < "Builds at once"
    the degradation level is below L2

Otherwise the job stays queued, `deferred_reason=host_capacity`, with the shortfall in the
operator's words ("needs 1.2 GB, 0.6 GB free"). `concurrency_governance.admit_or_reject` — the
deterministic overflow hook that had no production caller — makes the final call.

"Builds at once" is derived: (RAM − reserve − running previews) / a build's request, clamped to
[1, cores/2]. 16 GB/8 cores → 4; an 8 GB Docker VM → 2-3 (after its baseline); a 4 GB box → 1.
The operator can pin it (`system_state.builds_at_once`); higher than derived is capped with a
warning.

AGENTS THAT ONLY THINK ARE ADMITTED TOO, NOT JUST BUILDS (BOSSAPP-1512). A workflow's parallel
agent steps run as `agent.run` jobs (workload_profiles.LIGHT_AGENT_JOB_KINDS). They take no heavy
slot, so they used to be capped only by the worker's four job slots — sixteen branches ran four
at a time — and nothing asked the machine. Now "Agents at once" is derived like "Builds at
once": the memory left after the heavy builds' share, at a thinking agent's request (~300 MB),
and two per core, at most MAX_JOB_SLOTS. Job slots follow it (heavy builds + agents at once). At
lease a light agent is admitted only while memory beyond the reserve fits its request, the
kernel is not stalling on memory and the system doctor is below L2; otherwise it stays queued
with the shortfall in the operator's words (`deferred_reason=host_capacity`), never failed.

BUILDS RUNNING AT ONCE, THINKING OR NOT (G18, 2026-12-27). "Builds at once" counts builds that
HOLD the heavy slot; a build that gave its slot back to think (design, plan) did not count, so on
the laptop's 8 GB Docker VM three design sessions and then BOSS's own auto-retries (four builds)
ran together, the VM's swap ran out and the API's workers were killed under the stall. Every
build is an engine session (a CLI, its tools, its clone) whatever stage it is in, so a second
cap counts EVERY live build across all projects: `max_concurrent_builds` — set by
BOSS_MAX_CONCURRENT_BUILDS or pinned in system_state, otherwise from the memory BOSS can use: 1
under 12 GB, 2 under 24 GB, above that "Builds at once" alone. A build past it stays queued
"waiting for capacity: 2 builds running, limit 2" and starts by itself when one ends. It is
asked at lease, so it covers every way a build starts: a first start, a person's retry, BOSS's
own automatic retry and repair, and a workflow step (all of them queue a code.task job). Swap
is read too: with swap nearly gone a new build waits (nothing running still lets one run).

ADMISSION CONTROL (BACK-PRESSURE): MEMORY PRESSURE IS ACTED ON, NOT ONLY SHOWN (Phase 0b-C). GET /v1/system/resources says ok /
elevated / critical (memory_pressure.verdict); admission reads the same verdict from the sample
it takes at lease (memory_pressure.from_capacity). At "elevated" BOSS starts one build at a time:
a build admitted alone carries a warning to its card, the next one waits "memory elevated: 1
build running …". At "critical" a new build or preview waits while anything else runs,
"memory critical: N builds/previews running; free memory or raise Docker memory"; one may still
start alone (a small, loaded host makes progress) unless the machine is out of memory (memory
below the floor with swap nearly full: memory_pressure.verdict's `oom`), which holds even that. Waiting
builds stay queued (`deferred_reason=host_capacity`) and start by themselves on the first poll
after pressure drops.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from sqlalchemy import text

from .concurrency_governance import admit_or_reject
from .workload_profiles import (HEAVY_JOB_KINDS, LIGHT_AGENT_JOB_KINDS, Profile,
                                light_profile_for_job, load as load_profile, profile_for_job)

#: DISK FLOOR (storage hygiene layer 1, BOSSAPP-1150). A build on a nearly full disk does not
#: slow down like one short of memory: it fills the disk, and a full disk takes Postgres down
#: with it. So the floor is a hard hold — never waived by "nothing is running, so one may run"
#: — configurable as BOSS_BUILD_DISK_FLOOR_GB (default 8 GiB), and the hold is said on the run
#: and recorded as a `host.disk_low` event; the next poll with room above the floor admits.
DEFAULT_BUILD_DISK_FLOOR_GB = 8.0
#: Where builds write: the container root (Docker's own disk) and the BOSS data volumes; the
#: least free of the paths that exist is the figure. BOSS_BUILD_DISK_PATHS overrides (comma-separated).
DEFAULT_DISK_PATHS = ("/", "/var/lib/boss")
MAX_PSI_FULL_AVG60 = 5.0
MAX_LOAD_PER_CORE = 1.5
MAX_SLOTS = 8
#: The most jobs the worker leases at once (heavy builds + agents that think), whatever the
#: machine measures: a 16-way fan-out runs at once on a host with the room for it, never more.
MAX_JOB_SLOTS = 16
#: Agents that think, per CPU core: they mostly wait on the model, not on the CPU.
LIGHT_AGENTS_PER_CORE = 2
#: How long a light agent deferred for room waits before it is asked again (a build waits 20 s).
LIGHT_DEFER_SECONDS = 5

#: MAX CONCURRENT BUILDS by host size (G18): the memory BOSS can use, in GB, below which at most
#: this many builds (engine sessions, thinking or working) run at once. Above the last band the
#: cap is "Builds at once" alone.
BUILD_CAP_BANDS_GB: tuple[tuple[float, int], ...] = ((12.0, 1), (24.0, 2))
#: The job kinds that run an engine session (a build): what max_concurrent_builds counts.
ENGINE_SESSION_KINDS = ("code.task", "governed.code_task", "discovery.run", "self_fix.build")
#: Swap nearly gone holds a new build: free swap below this many MB, or below this share of it.
SWAP_FREE_FLOOR_MB = 256.0
SWAP_FREE_FLOOR_FRACTION = 0.10

#: Degradation ladder (spec §4b.3).
L0, L1, L2, L3 = 0, 1, 2, 3
LEVEL_WORDS = {L0: "normal", L1: "pressure warning", L2: "critical", L3: "sustained critical"}


@dataclass
class Capacity:
    total_mb: float
    available_mb: float
    cores: int = 1
    psi_full_avg10: float = 0.0
    psi_full_avg60: float = 0.0
    disk_free_gb: float = 100.0
    disk_used_pct: float = 0.0
    load_per_core: float = 0.0
    swap_used_mb: float = 0.0
    #: 0 when the host has no swap or it could not be read (then swap never holds a build).
    swap_total_mb: float = 0.0
    scope: str = "machine"            # machine | docker_vm | container
    limit_mb: Optional[float] = None  # the container's own cap, when it has one
    notes: list[str] = field(default_factory=list)
    #: Readings `sample()` could not take ("CPU load", "disk", "memory stall"): their fields hold
    #: the old permissive defaults so admission behaves as before, and anything that would ADD
    #: capacity on them (capacity_steward) refuses instead.
    unknown: tuple[str, ...] = ()

    @property
    def reserve_mb(self) -> float:
        return max(1024.0, 0.15 * self.total_mb)

    @property
    def spare_mb(self) -> float:
        return max(0.0, self.available_mb - self.reserve_mb)

    @property
    def swap_free_mb(self) -> Optional[float]:
        """Free swap in MB, or None when the host has none (or it was not read)."""
        if self.swap_total_mb <= 0:
            return None
        return max(0.0, self.swap_total_mb - self.swap_used_mb)


def build_disk_floor_gb() -> float:
    """BOSS_BUILD_DISK_FLOOR_GB, or the default; a value that is not a number is the default."""
    import os

    raw = (os.environ.get("BOSS_BUILD_DISK_FLOOR_GB") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_BUILD_DISK_FLOOR_GB
    except ValueError:
        return DEFAULT_BUILD_DISK_FLOOR_GB
    return max(0.0, value)


def disk_snapshot(paths: Optional[list[str]] = None) -> dict[str, float]:
    """{free_gb, used_pct} of the fullest of `paths` that exist (statvfs only: this runs on
    every lease poll). Empty when none can be read."""
    import os
    import shutil

    if paths is None:
        raw = (os.environ.get("BOSS_BUILD_DISK_PATHS") or "").strip()
        paths = [p.strip() for p in raw.split(",") if p.strip()] or list(DEFAULT_DISK_PATHS)
    out: dict[str, float] = {}
    for path in paths:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        free_gb = round(usage.free / 1e9, 1)
        if not out or free_gb < out["free_gb"]:
            out = {"free_gb": free_gb,
                   "used_pct": round(100 * usage.used / usage.total, 1) if usage.total else 0.0}
    return out


def sample() -> Capacity:
    """What this API container can see right now (Linux /proc and cgroup v2)."""
    from .self_observability import cpu_snapshot, memory_snapshot

    mem, cpu = memory_snapshot(), cpu_snapshot()
    disk = disk_snapshot()
    total = float(mem.get("host_total_mb") or 0.0)
    available = float(mem.get("host_available_mb") or 0.0)
    limit = mem.get("limit_mb")
    scope = "machine" if mem.get("host_is_the_machine", True) else "docker_vm"
    if limit:
        # A capped container cannot use the host's free memory beyond its own cap.
        held = float(mem.get("unreclaimable_mb") or mem.get("used_mb") or 0.0)
        cap_spare = float(limit) - held
        if not total or float(limit) < total:
            total = float(limit)
            available = min(available or cap_spare, cap_spare)
            scope = "container"
    cores = int(cpu.get("cpu_limit_cores") or cpu.get("cores") or 1)
    unknown = tuple(name for name, missing in (
        ("memory", not total), ("CPU load", cpu.get("load_per_core") is None),
        ("disk", not disk), ("memory stall", mem.get("psi_full_avg60") is None)) if missing)
    return Capacity(
        total_mb=total or 0.0, available_mb=available or 0.0, cores=max(1, cores),
        psi_full_avg10=float(mem.get("psi_full_avg10") or 0.0),
        psi_full_avg60=float(mem.get("psi_full_avg60") or 0.0),
        disk_free_gb=float(disk.get("free_gb") or 0.0) if disk else 100.0,
        disk_used_pct=float(disk.get("used_pct") or 0.0) if disk else 0.0,
        load_per_core=float(cpu.get("load_per_core") or 0.0),
        swap_used_mb=float(mem.get("host_swap_used_mb") or 0.0),
        swap_total_mb=float(mem.get("host_swap_total_mb") or 0.0),
        scope=scope, limit_mb=float(limit) if limit else None, unknown=unknown,
    )


def level_of(cap: Capacity) -> int:
    """The instantaneous rung (the doctor makes it sticky and decides L3)."""
    if cap.total_mb <= 0:
        return L0
    free_frac = cap.available_mb / cap.total_mb
    if cap.psi_full_avg10 >= 10 or cap.psi_full_avg60 >= 5 or free_frac < 0.10:
        return L2
    if cap.psi_full_avg60 >= 2 or free_frac < 0.20:
        return L1
    return L0


def derived_slots(cap: Capacity, request_mb: float, *, previews_mb: float = 0.0) -> int:
    return int(derived_slots_why(cap, request_mb, previews_mb=previews_mb)["value"])


def derived_slots_why(cap: Capacity, request_mb: float, *,
                      previews_mb: float = 0.0) -> dict[str, Any]:
    """{value, why}: the heavy builds this machine runs at once, and why that number, from what
    was measured (Setup says it: "4 cores → 2 at once (one per 2 cores); memory fits 5")."""
    if cap.total_mb <= 0 or request_mb <= 0:
        return {"value": 1, "why": "This machine's memory could not be read, so 1 at a time."}
    room = cap.total_mb - cap.reserve_mb - previews_mb
    by_memory = math.floor(room / request_mb)
    by_cpu = max(1, cap.cores // 2)
    value = int(max(1, min(by_memory, by_cpu, MAX_SLOTS)))
    memory = (f"{_gb(cap.total_mb)} memory, {_gb(cap.reserve_mb)} kept free"
              + (f" and {_gb(previews_mb)} for running previews" if previews_mb else "")
              + f": room for {max(0, by_memory)} at {_gb(request_mb)} each")
    cpu = f"{cap.cores} CPU core{'s' if cap.cores != 1 else ''}: {by_cpu} (one per 2 cores)"
    if value == MAX_SLOTS and min(by_memory, by_cpu) > MAX_SLOTS:
        limit = f"the most BOSS runs is {MAX_SLOTS}"
    elif by_memory < 1:
        limit = "memory is short, so 1 at a time (nothing else running means one may run)"
    else:
        limit = "the smaller of the two"
    return {"value": value, "why": f"{memory}; {cpu}; {limit} → {value}."}


def default_max_builds(cap: Capacity) -> Optional[int]:
    """The builds (thinking or working) a host of this size runs at once, or None above the
    last band (then "Builds at once" alone limits). Unreadable memory: 1."""
    if cap.total_mb <= 0:
        return 1
    gb = cap.total_mb / 1024.0
    for below_gb, limit in BUILD_CAP_BANDS_GB:
        if gb < below_gb:
            return limit
    return None


def _env_max_builds() -> Optional[int]:
    import os

    raw = (os.environ.get("BOSS_MAX_CONCURRENT_BUILDS") or "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        return None
    return value if value >= 1 else None


def max_concurrent_builds(connection: Any, cap: Capacity) -> dict[str, Any]:
    """{value, source, why}: the most builds that run at once across every project. `value`
    None means no cap beyond "Builds at once". The setting (BOSS_MAX_CONCURRENT_BUILDS) wins,
    then a pin (system_state.max_concurrent_builds {"value": n}), then the host's size."""
    from_env = _env_max_builds()
    if from_env is not None:
        return {"value": from_env, "source": "setting",
                "why": f"BOSS_MAX_CONCURRENT_BUILDS={from_env}."}
    pinned = _state(connection, "max_concurrent_builds").get("value") if connection is not None \
        else None
    if isinstance(pinned, int) and pinned >= 1:
        return {"value": pinned, "source": "pinned", "why": f"Pinned at {pinned}."}
    value = default_max_builds(cap)
    size = _gb(cap.total_mb) if cap.total_mb > 0 else "unreadable memory"
    if value is None:
        return {"value": None, "source": "auto",
                "why": f"{size}: no cap beyond Builds at once."}
    return {"value": value, "source": "auto",
            "why": f"{size}: {value} at a time (1 under 12 GB, 2 under 24 GB)."}


def capacity_wait_words(running: int, limit: int) -> str:
    """The reason a build waits for the build cap, as the console shows it."""
    return (f"waiting for capacity: {running} build{'s' if running != 1 else ''} running, "
            f"limit {limit}")


def swap_shortfall(cap: Capacity) -> Optional[str]:
    """Swap nearly gone, in the operator's words, or None."""
    free = cap.swap_free_mb
    if free is None:
        return None
    floor = max(SWAP_FREE_FLOOR_MB, SWAP_FREE_FLOOR_FRACTION * cap.swap_total_mb)
    if free >= floor:
        return None
    return f"swap nearly full ({free:.0f} MB of {cap.swap_total_mb:.0f} MB free)"


@dataclass
class Decision:
    admitted: bool
    reason: str
    code: str = "ok"
    slots: int = 1
    in_flight: int = 0
    level: int = L0
    shortfall: Optional[str] = None
    capacity: Optional[dict[str, Any]] = None
    #: True when free disk is below the floor: the hold no one-at-a-time rule waives.
    disk_low: bool = False
    #: Memory pressure at the decision (memory_pressure: ok | elevated | critical).
    pressure: str = "ok"
    #: Admitted, but said on the build's card: a build started alone under elevated pressure.
    warning: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _gb(mb: float) -> str:
    return f"{mb / 1024:.1f} GB"


def disk_shortfall(cap: Capacity, floor_gb: Optional[float] = None) -> Optional[str]:
    """The disk hold in the operator's words, or None when free disk is at or above the floor."""
    floor = build_disk_floor_gb() if floor_gb is None else float(floor_gb)
    if cap.disk_free_gb >= floor:
        return None
    return (f"{cap.disk_free_gb:.1f} GB of disk free where builds run; builds wait until at "
            f"least {floor:g} GB is free (BOSS_BUILD_DISK_FLOOR_GB)")


def decide(cap: Capacity, profile: Profile, *, in_flight: int, slots: int,
           level: int = L0, force_one: bool = False,
           disk_floor_gb: Optional[float] = None,
           running_total: Optional[int] = None,
           max_builds: Optional[int] = None,
           builds_running: Optional[int] = None,
           pressure: Optional[str] = None,
           previews_running: int = 0,
           oom: Optional[bool] = None) -> Decision:
    """Pure: admit or defer one heavy job. Every refusal says what is short, in GB.

    `in_flight` is what counts against the slots (builds holding the heavy slot, and running
    builds waiting to take it back — heavy_slot); `running_total`, when given, is every heavy
    job leased at all, which is what "nothing running" means (a build thinking with its slot
    given back is still running on this machine).

    `max_builds` (max_concurrent_builds) caps `builds_running` — every live build, thinking or
    working, across all projects (defaults to `running_total`): at the cap the build waits,
    whatever the slots and the memory say (G18).

    `pressure` (memory_pressure level; None reads it, and `oom`, from `cap`): "critical"
    holds a new build while anything else runs, and even a lone one when the machine is out of
    memory (`oom`); "elevated" admits one only while nothing else runs (see ADMISSION CONTROL
    in the module docstring)."""
    from . import memory_pressure

    running_builds = (builds_running if builds_running is not None else
                      running_total if running_total is not None else in_flight)
    if pressure is None or oom is None:
        judged = memory_pressure.from_capacity(cap)
        pressure = judged["level"] if pressure is None else pressure
        oom = bool(judged["oom"]) if oom is None else oom
    _cap_dict = {k: v for k, v in asdict(cap).items() if k != "notes"}
    alone = (running_total if running_total is not None else in_flight) == 0 \
        and running_builds == 0 and previews_running == 0
    if pressure == "critical" and (oom or not alone):
        # CRITICAL HOLDS NEW WORK BESIDE RUNNING WORK: one more engine session on a machine
        # already stalling is what killed the API's workers. A LONE BUILD STILL RUNS (a small,
        # loaded host makes progress) unless the machine is out of memory.
        words = memory_pressure.critical_words(running_builds, previews_running)
        return Decision(admitted=False, reason=words, code="memory_critical", slots=slots,
                        in_flight=in_flight, level=level, shortfall=words,
                        disk_low=bool(disk_shortfall(cap, disk_floor_gb)),
                        pressure=pressure, capacity=_cap_dict)
    if pressure == "elevated" and not alone:
        words = memory_pressure.elevated_words(max(running_builds, 1))
        return Decision(admitted=False, reason=words, code="memory_elevated", slots=slots,
                        in_flight=in_flight, level=level, shortfall=words,
                        disk_low=bool(disk_shortfall(cap, disk_floor_gb)),
                        pressure=pressure, capacity=_cap_dict)
    problems: list[str] = []
    if cap.total_mb > 0 and cap.spare_mb < profile.request_mb:
        problems.append(f"needs {_gb(profile.request_mb)}, {_gb(cap.spare_mb)} free")
    if cap.psi_full_avg60 >= MAX_PSI_FULL_AVG60:
        problems.append(f"the machine waited on memory {cap.psi_full_avg60:.0f}% of the last "
                        "minute")
    disk_low = disk_shortfall(cap, disk_floor_gb)
    if disk_low:
        problems.append(disk_low)
    if cap.load_per_core >= MAX_LOAD_PER_CORE:
        problems.append(f"CPU load {cap.load_per_core:.1f} per core")
    swap_low = swap_shortfall(cap)
    if swap_low:
        problems.append(swap_low)
    if level >= L2:
        problems.append("the system doctor has paused new builds until pressure eases")
    # NOTHING RUNNING MEANS ONE MAY RUN. A small or busy machine runs one build at a time
    # rather than none forever. Critical pressure (L2) still holds it — unless the operator
    # chose "one at a time" / "build anyway" on the card (force_one); sustained critical (L3)
    # holds even that. A DISK BELOW THE FLOOR ALWAYS HOLDS: memory pressure slows a build, a
    # full disk breaks the database every build stands on (BOSSAPP-1150).
    # (Review of PR #300: holding the idle probe on CPU load or memory pressure alone left
    # queued builds waiting for a person on any busy host. Sustained pressure is the system
    # doctor's L2, which still holds it, as on main.)
    if max_builds is not None and max_builds >= 1 and running_builds >= max_builds:
        # AT THE BUILD CAP: the build waits, whatever the slots say; anything else short is
        # said after it.
        words = "; ".join([capacity_wait_words(running_builds, max_builds), *problems])
        return Decision(admitted=False, reason=words, code="max_concurrent_builds",
                        slots=slots, in_flight=in_flight, level=level, shortfall=words,
                        disk_low=bool(disk_low), pressure=pressure, capacity=_cap_dict)
    nothing_running = (in_flight if running_total is None else running_total) == 0
    if problems and not disk_low and nothing_running and (
            level < L2 or (force_one and level < L3)):
        problems = []
    backpressure = {"admit_new_work": not problems, "reason": "; ".join(problems)}
    verdict = admit_or_reject(in_flight=in_flight, max_in_flight=max(1, slots),
                              backpressure=backpressure)
    shortfall = None
    if not verdict["admitted"]:
        shortfall = (backpressure["reason"] if problems else
                     f"{in_flight} of {slots} builds at once already running")
    admitted = bool(verdict["admitted"])
    return Decision(admitted=admitted, reason=str(verdict["reason"]),
                    code=str(verdict["code"]), slots=slots, in_flight=in_flight, level=level,
                    shortfall=shortfall, disk_low=bool(disk_low) and not verdict["admitted"],
                    pressure=pressure,
                    warning=(memory_pressure.ELEVATED_WARNING
                             if admitted and pressure == "elevated" else
                             memory_pressure.CRITICAL_ALONE_WARNING
                             if admitted and pressure == "critical" else None),
                    capacity=_cap_dict)


# ------------------------------------------------------------------------------------------ #
# reading the database
# ------------------------------------------------------------------------------------------ #

def _state(connection: Any, key: str) -> dict[str, Any]:
    try:
        raw = connection.execute(text("SELECT value FROM system_state WHERE key = :k"),
                                 {"k": key}).scalar()
    except Exception:  # noqa: BLE001 — an older schema has no system_state
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def set_state(connection: Any, key: str, value: dict[str, Any]) -> None:
    connection.execute(text(
        "INSERT INTO system_state (key, value, updated_at) VALUES (:k, CAST(:v AS JSONB), now()) "
        "ON CONFLICT (key) DO UPDATE SET value = CAST(:v AS JSONB), updated_at = now()"),
        {"k": key, "v": json.dumps(value)})


_LIVE_HEAVY_SQL = ("j.kind = ANY(:k) AND j.status IN ('leased', 'running') "
                   "AND (j.lease_expires_at IS NULL OR j.lease_expires_at > now())")


def heavy_counts(connection: Any) -> dict[str, int]:
    """{holding, waiting, light, total} over live heavy jobs (heavy_slot): `holding` occupy a
    slot; `waiting` are running builds that gave theirs back and want it again; `light` gave it
    back and are thinking. An older schema without heavy_slot_releases: every live job holds."""
    from .heavy_slot import RELEASED_SQL, WAITING_SQL

    kinds = sorted(HEAVY_JOB_KINDS)
    try:
        with connection.begin_nested():
            row = connection.execute(text(
                f"SELECT count(*) AS total, count(*) FILTER (WHERE NOT {RELEASED_SQL}) AS holding, "
                f"count(*) FILTER (WHERE {WAITING_SQL}) AS waiting FROM jobs j "
                f"WHERE {_LIVE_HEAVY_SQL}"), {"k": kinds}).mappings().first()
    except Exception:  # noqa: BLE001 — no releases table yet: the old count
        total = int(connection.execute(text(
            f"SELECT count(*) FROM jobs j WHERE {_LIVE_HEAVY_SQL}"), {"k": kinds}).scalar() or 0)
        return {"holding": total, "waiting": 0, "light": 0, "total": total}
    total, holding, waiting = (int(row["total"] or 0), int(row["holding"] or 0),
                               int(row["waiting"] or 0))
    return {"holding": holding, "waiting": waiting, "light": max(0, total - holding - waiting),
            "total": total}


def engine_sessions(connection: Any) -> int:
    """Live builds across every project (ENGINE_SESSION_KINDS leased or running, the lease
    unexpired), whether they hold the heavy slot or gave it back to think."""
    return int(connection.execute(text(
        f"SELECT count(*) FROM jobs j WHERE {_LIVE_HEAVY_SQL}"),
        {"k": list(ENGINE_SESSION_KINDS)}).scalar() or 0)


def heavy_in_flight(connection: Any) -> int:
    """Heavy jobs holding a slot now (a build that gave its slot back while it thinks does not)."""
    return heavy_counts(connection)["holding"]


def reacquire_verdict(connection: Any, job_id: str) -> dict[str, Any]:
    """May this RUNNING build (it gave its slot back) take it again? Only the slot count gates
    it, oldest waiter first: {admitted, slots, holders, ahead}. Called under the admission lock.

    Not the host checks: an in-flight build was never stopped for memory or load, and giving its
    slot back while it thought must not make it hostage to them. New leases still pass them."""
    from .heavy_slot import RELEASED_SQL

    cap = sample()
    profile = load_profile(connection, "code.task")
    slots = max(1, int(builds_at_once(connection, cap, profile.request_mb)["value"] or 1))
    kinds = sorted(HEAVY_JOB_KINDS)
    holders = connection.execute(text(
        f"SELECT j.id, j.payload->>'run_id' AS run_id FROM jobs j WHERE {_LIVE_HEAVY_SQL} "
        f"AND NOT {RELEASED_SQL} ORDER BY j.created_at LIMIT 20"), {"k": kinds}).mappings().all()
    mine = connection.execute(text(
        "SELECT waiting_since FROM heavy_slot_releases WHERE job_id = :j"),
        {"j": job_id}).scalar()
    ahead = int(connection.execute(text(
        "SELECT count(*) FROM heavy_slot_releases h JOIN jobs j ON j.id = h.job_id "
        "AND j.fence_epoch = h.fence_epoch "
        f"WHERE h.state = 'waiting' AND h.job_id <> :me AND {_LIVE_HEAVY_SQL} "
        "AND (CAST(:since AS timestamptz) IS NULL OR h.waiting_since < CAST(:since AS timestamptz))"),
        {"k": kinds, "me": job_id, "since": mine}).scalar() or 0)
    return {"admitted": len(holders) + ahead < slots, "slots": slots, "ahead": ahead,
            "holders": [str(h["run_id"] or h["id"]) for h in holders]}


def previews_live(connection: Any) -> int:
    """Previews running or starting (what a critical refusal counts)."""
    try:
        with connection.begin_nested():
            return int(connection.execute(text(
                "SELECT count(*) FROM app_previews WHERE status IN ('running', 'starting')"
            )).scalar() or 0)
    except Exception:  # noqa: BLE001 — an older schema has no previews
        return 0


def running_previews_mb(connection: Any) -> float:
    try:
        n = int(connection.execute(text(
            "SELECT count(*) FROM app_previews WHERE status = 'running'")).scalar() or 0)
    except Exception:  # noqa: BLE001
        return 0.0
    from .workload_profiles import DEFAULTS
    return n * DEFAULTS["preview_node"].request_mb


def builds_at_once(connection: Any, cap: Capacity, request_mb: float, *,
                   boosted: bool = True) -> dict[str, Any]:
    """{value, auto, derived, pinned, warning, why, boost} — what the console shows as "Builds
    at once". `boosted`: with the system doctor's boost on top (capacity_steward: work waited
    while the host had room), never above the measured ceiling."""
    base = _builds_at_once_base(connection, cap, request_mb)
    if not boosted:
        return base
    from . import capacity_steward

    boost = capacity_steward.boost_of(connection)
    if boost <= 0 or not base["auto"]:
        # A PERSON'S PIN IS A CEILING (ENT-CONC-04): the doctor never runs above it.
        return {**base, "boost": 0}
    top = capacity_steward.ceiling(cap, request_mb, derived=int(base["derived"]))
    value = max(int(base["value"]), min(int(base["value"]) + boost, top))
    if value == base["value"]:
        return {**base, "boost": 0}
    why = (f"{base['value']} measured, +{value - base['value']} added by the system doctor: work "
           f"waited while this machine had room (at most {top} here). {base['why']}")
    return {**base, "value": value, "boost": value - int(base["value"]), "why": why}


def _builds_at_once_base(connection: Any, cap: Capacity, request_mb: float) -> dict[str, Any]:
    measured = derived_slots_why(cap, request_mb, previews_mb=running_previews_mb(connection))
    derived = int(measured["value"])
    pinned = _state(connection, "builds_at_once").get("value")
    if isinstance(pinned, int) and pinned >= 1:
        value = min(pinned, derived, MAX_SLOTS)
        warning = (f"Pinned at {pinned}; this machine measures room for {derived}."
                   if pinned > derived else None)
        return {"value": value, "auto": False, "derived": derived, "pinned": pinned,
                "warning": warning,
                "why": f"Pinned at {pinned}. Auto would be {derived}: {measured['why']}"}
    return {"value": derived, "auto": True, "derived": derived, "pinned": None,
            "warning": None, "why": measured["why"]}


#: A running build that only thinks (its slot given back) costs about one agent CLI.
THINKING_BUILD_MB = 400


def light_agents_at_once(cap: Capacity, builds: int, request_mb: float,
                         light_mb: Optional[float] = None) -> dict[str, Any]:
    """{value, why}: agents that only think this machine runs at once ("Agents at once"), derived
    like Builds at once — the memory left after the heavy builds' share, at a light agent's
    request, and LIGHT_AGENTS_PER_CORE per core; at least 1, at most MAX_JOB_SLOTS."""
    from .workload_profiles import DEFAULTS

    light = float(light_mb or DEFAULTS["light_agent"].request_mb)
    builds = max(1, int(builds or 1))
    if cap.total_mb <= 0:
        return {"value": min(MAX_JOB_SLOTS, 4),
                "why": "This machine's memory could not be read, so 4 agents at once."}
    room = cap.total_mb - cap.reserve_mb - builds * request_mb
    by_memory = max(0, math.floor(room / light))
    by_cpu = max(1, cap.cores * LIGHT_AGENTS_PER_CORE)
    value = int(max(1, min(by_memory, by_cpu, MAX_JOB_SLOTS)))
    return {"value": value,
            "why": (f"{_gb(max(0.0, room))} left after {_gb(cap.reserve_mb)} kept free and "
                    f"{builds} heavy build{'s' if builds != 1 else ''} at {_gb(request_mb)}: room "
                    f"for {by_memory} agents at {_gb(light)}; {cap.cores} CPU core"
                    f"{'s' if cap.cores != 1 else ''}: {by_cpu} ({LIGHT_AGENTS_PER_CORE} per core); "
                    f"at most {MAX_JOB_SLOTS} → {value}.")}


def derived_worker_slots(cap: Capacity, builds: int, request_mb: float,
                         light_mb: Optional[float] = None) -> dict[str, Any]:
    """{value, why}: job slots when the operator has not chosen — the heavy builds plus the agents
    that only think (light_agents_at_once). A build holds its heavy slot only while it works the
    machine (heavy_slot), and a workflow's agent steps never take one, so more jobs than heavy
    slots run: the heavy ones at their request, the rest as thinking agents, within the host's
    room; never fewer than the heavy slots, never more than MAX_JOB_SLOTS."""
    builds = max(1, int(builds or 1))
    agents = light_agents_at_once(cap, builds, request_mb, light_mb)
    if cap.total_mb <= 0:
        return {"value": min(MAX_JOB_SLOTS, max(builds, int(agents["value"]))),
                "why": "One job slot per heavy build and 4 for thinking agents: this machine's "
                       "memory could not be read."}
    value = max(1, min(MAX_JOB_SLOTS, builds + int(agents["value"])))
    return {"value": value,
            "why": (f"{builds} heavy at {_gb(request_mb)} each, plus {agents['value']} agents "
                    f"thinking at once ({agents['why']}); at most {MAX_JOB_SLOTS} → {value}.")}


_LIVE_LIGHT_SQL = ("j.kind = ANY(:k) AND j.status IN ('leased', 'running') "
                   "AND (j.lease_expires_at IS NULL OR j.lease_expires_at > now()) "
                   "AND (j.target IS NULL OR j.target = 'local')")

#: What the worker process holds at rest (measured in the worker image: ~95-100 MB, see
#: scripts/agent_memory.py) — never counted as room for agents.
WORKER_BASE_MB = 128.0


def worker_base_id(worker_id: Optional[str]) -> str:
    """The worker a lease slot belongs to: slot 0 leases as the worker id, slot N as `<id>-sN`
    (apps/worker/boss_worker/main.py)."""
    import re

    return re.sub(r"-s\d+$", "", str(worker_id or ""))


@dataclass
class WorkerRoom:
    """The memory of the worker container that RUNS a light agent (it reports it on each poll):
    the API's own reading is another container's (BOSSAPP-1512 review)."""
    worker: str
    limit_mb: float
    used_mb: float

    @property
    def reserve_mb(self) -> float:
        return max(64.0, 0.10 * self.limit_mb)

    @property
    def spare_mb(self) -> float:
        return max(0.0, self.limit_mb - self.used_mb - self.reserve_mb)

    def agents(self, request_mb: float) -> int:
        """Agents this worker's cap holds at `request_mb` each, beside its own base."""
        return max(1, math.floor((self.limit_mb - self.reserve_mb - WORKER_BASE_MB)
                                 / max(1.0, request_mb)))


def worker_room(report: Optional[dict[str, Any]], worker_id: Optional[str] = None
                ) -> Optional[WorkerRoom]:
    """The poll's `memory` report as a WorkerRoom, or None (an older worker, or no cap: the
    worker then shares the machine, which the host reading already covers)."""
    if not isinstance(report, dict):
        return None
    try:
        limit = float(report.get("limit_mb") or 0.0)
        used = float(report.get("unreclaimable_mb") or report.get("used_mb") or 0.0)
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    return WorkerRoom(worker=worker_base_id(report.get("worker") or worker_id),
                      limit_mb=limit, used_mb=used)


def light_in_flight(connection: Any, worker: Optional[str] = None) -> int:
    """Light agents leased or running on this machine's workers now (a lapsed lease is not);
    with `worker`, on that worker's lease slots only."""
    kinds = sorted(LIGHT_AGENT_JOB_KINDS)
    mine = (" AND (j.lease_owner = :w OR j.lease_owner LIKE :ws)" if worker else "")
    params = {"k": kinds, "w": worker, "ws": f"{worker}-s%"} if worker else {"k": kinds}
    try:
        with connection.begin_nested():
            return int(connection.execute(text(
                f"SELECT count(*) FROM jobs j WHERE {_LIVE_LIGHT_SQL}{mine}"), params).scalar() or 0)
    except Exception:  # noqa: BLE001 — an older schema without jobs.target
        return int(connection.execute(text(
            "SELECT count(*) FROM jobs j WHERE j.kind = ANY(:k) AND j.status IN "
            "('leased', 'running') AND (j.lease_expires_at IS NULL OR j.lease_expires_at > now())"
            + mine), params).scalar() or 0)


def decide_light(cap: Capacity, profile: Profile, *, in_flight: int, slots: int,
                 level: int = L0, worker: Optional[WorkerRoom] = None,
                 worker_in_flight: int = 0) -> Decision:
    """Pure: admit or defer one light agent (a workflow's agent step). Never the disk floor or
    CPU load (an agent that thinks neither writes the disk nor burns the CPU), never the heavy
    slot. The machine's memory beyond its reserve, memory stalls, the doctor's L2, agents at
    once — and, when the worker that will run it reported its cap, THAT container's room and
    the agents its cap holds. Nothing of its kind running means one may run below L2."""
    problems: list[str] = []
    if cap.total_mb > 0 and cap.spare_mb < profile.request_mb:
        problems.append(f"an agent needs {_gb(profile.request_mb)}, {_gb(cap.spare_mb)} free")
    if worker is not None:
        if worker.spare_mb < profile.request_mb:
            problems.append(f"an agent needs {_gb(profile.request_mb)}, the worker has "
                            f"{_gb(worker.spare_mb)} free of its {_gb(worker.limit_mb)} cap "
                            "(BOSS_WORKER_MEM_LIMIT)")
        held = worker.agents(profile.request_mb)
        if worker_in_flight >= held:
            problems.append(f"{worker_in_flight} of {held} agents at once already running on "
                            f"the worker (its {_gb(worker.limit_mb)} cap, BOSS_WORKER_MEM_LIMIT)")
    if cap.psi_full_avg60 >= MAX_PSI_FULL_AVG60:
        problems.append(f"the machine waited on memory {cap.psi_full_avg60:.0f}% of the last "
                        "minute")
    if level >= L2:
        problems.append("the system doctor has paused new agents until pressure eases")
    if problems and in_flight == 0 and worker_in_flight == 0 and level < L2:
        problems = []
    backpressure = {"admit_new_work": not problems, "reason": "; ".join(problems)}
    verdict = admit_or_reject(in_flight=in_flight, max_in_flight=max(1, slots),
                              backpressure=backpressure)
    shortfall = None
    if not verdict["admitted"]:
        shortfall = (backpressure["reason"] if problems else
                     f"{in_flight} of {slots} agents at once already running")
    return Decision(admitted=bool(verdict["admitted"]), reason=str(verdict["reason"]),
                    code=str(verdict["code"]), slots=slots, in_flight=in_flight, level=level,
                    shortfall=shortfall,
                    capacity={k: v for k, v in asdict(cap).items() if k != "notes"})


def agents_at_once(connection: Any, cap: Capacity) -> dict[str, Any]:
    """{value, why}: "Agents at once" on this machine now (light_agents_at_once over the current
    Builds at once and a build's request). A SAVED job-slot count bounds it too: agents never
    take the slots a person kept for builds (saved slots − builds, at least 1)."""
    build = load_profile(connection, "code.task")
    light = load_profile(connection, "light_agent")
    builds = int(builds_at_once(connection, cap, build.request_mb)["value"] or 1)
    out = light_agents_at_once(cap, builds, build.request_mb, light.request_mb)
    saved = _state(connection, "agent_capacity").get("worker_slots")
    if type(saved) is int and saved - builds < int(out["value"]):
        value = max(1, saved - builds)
        out = {"value": value,
               "why": f"{saved} job slots saved in Setup, {builds} kept for heavy builds → "
                      f"{value}. Measured: {out['why']}"}
    return out


#: The last worker memory report written to system_state, per API process (at most once a
#: minute: the poll is far more frequent than Setup needs it).
_REPORTED: dict[str, float] = {}


def note_worker_room(connection: Any, room: Optional[WorkerRoom]) -> None:
    import time as _time
    from datetime import datetime, timezone

    if room is None or _time.monotonic() - _REPORTED.get(room.worker, -1e9) < 60:
        return
    _REPORTED[room.worker] = _time.monotonic()
    try:
        with connection.begin_nested():
            set_state(connection, "worker_memory", {
                "worker": room.worker, "limit_mb": room.limit_mb, "used_mb": room.used_mb,
                # When: the system doctor ignores a report from a worker that is gone.
                "at": datetime.now(timezone.utc).isoformat()})
    except Exception:  # noqa: BLE001 — a note for Setup, never a reason to fail a claim
        pass


def admit_light_job(connection: Any, kind: str, *, cap: Optional[Capacity] = None,
                    worker: Optional[WorkerRoom] = None) -> Decision:
    """The gate `jobs.claim_job` calls for a light agent about to be leased (BOSSAPP-1512).
    `worker`: the room of the worker container that asked (its poll's report)."""
    profile_kind = light_profile_for_job(kind)
    if profile_kind is None:
        return Decision(admitted=True, reason="light work is never held back")
    cap = cap or sample()
    # The same lock as heavy admission: two lease slots never admit against the same memory.
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('boss.admission'))"))
    profile = load_profile(connection, profile_kind)
    slots = int(agents_at_once(connection, cap)["value"] or 1)
    note_worker_room(connection, worker)
    return decide_light(cap, profile, in_flight=light_in_flight(connection), slots=slots,
                        level=current_level(connection, cap), worker=worker,
                        worker_in_flight=(light_in_flight(connection, worker.worker)
                                          if worker is not None else 0))


def current_level(connection: Any, cap: Optional[Capacity] = None) -> int:
    stored = _state(connection, "degradation").get("level")
    if isinstance(stored, int):
        return stored
    return level_of(cap) if cap is not None else L0


def admit_job(connection: Any, kind: str, *, cap: Optional[Capacity] = None) -> Decision:
    """The gate `jobs.claim_job` calls for a heavy job about to be leased."""
    profile_kind = profile_for_job(kind)
    if profile_kind is None:
        return Decision(admitted=True, reason="light work is never held back")
    # THE INSTALL-WIDE WORK HOLD (Infra Agent, BOSSAPP-1157): a heavy job waits while storage is
    # cleaned, with its own code so the console says "paused by Infra Agent", not "no room".
    from . import work_hold

    if work_hold.active(connection, kind):
        incident = work_hold.state(connection).get("incident_id")
        return Decision(admitted=False, code="infra_hold",
                        reason=f"paused by the Infra Agent while storage is cleaned ({incident})",
                        shortfall="storage is being cleaned")
    cap = cap or sample()
    # One heavy admission at a time across lease slots: the in-flight count and free memory
    # are read, then the lease commits; without this two slots admit against the same memory.
    # Held until the claim's transaction ends.
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('boss.admission'))"))
    profile = load_profile(connection, profile_kind)
    slots = builds_at_once(connection, cap, profile.request_mb)["value"]
    force_one = bool(_state(connection, "builds_at_once").get("force_one"))
    # A running build waiting to take its slot back goes first (heavy_slot): it counts as in
    # flight, so a new lease never takes the slot it is waiting for.
    counts = heavy_counts(connection)
    # EVERY BUILD COUNTS AGAINST THE BUILD CAP (G18), thinking or not; a preview start is not
    # a build and is held only by the room and the slots.
    max_builds = builds_running = None
    if kind in ENGINE_SESSION_KINDS:
        max_builds = max_concurrent_builds(connection, cap)["value"]
        builds_running = engine_sessions(connection) if max_builds is not None else None
    from . import memory_pressure

    judged = memory_pressure.from_capacity(cap)
    pressure = judged["level"]
    if pressure != "ok" and builds_running is None:
        # The pressure words count every live build, whatever the cap says.
        builds_running = engine_sessions(connection)
    return decide(cap, profile, in_flight=counts["holding"] + counts["waiting"], slots=slots,
                  level=current_level(connection, cap), force_one=force_one,
                  running_total=counts["total"], max_builds=max_builds,
                  builds_running=builds_running, pressure=pressure, oom=bool(judged["oom"]),
                  previews_running=previews_live(connection) if pressure == "critical" else 0)


def admit_preview(connection: Any, *, cap: Optional[Capacity] = None) -> Decision:
    """A preview start, asked before its row is made (start_preview_async), by the builds' rule:
    refused at critical memory pressure while anything else runs, and even alone when the
    machine is out of memory, with the words the person needs ("memory critical: …"). Below
    critical a preview is held by nothing here (it is not a build; the reaper makes room)."""
    from . import memory_pressure

    cap = cap or sample()
    judged = memory_pressure.from_capacity(cap)
    pressure = judged["level"]
    if pressure != "critical":
        return Decision(admitted=True, reason="room for a preview", pressure=pressure)
    builds, previews = engine_sessions(connection), previews_live(connection)
    if not judged["oom"] and builds == 0 and previews == 0:
        return Decision(admitted=True, reason="nothing else runs: one may start",
                        pressure=pressure, warning=memory_pressure.CRITICAL_ALONE_WARNING)
    words = memory_pressure.critical_words(builds, previews)
    return Decision(admitted=False, reason=words, code="memory_critical", shortfall=words,
                    pressure=pressure,
                    capacity={k: v for k, v in asdict(cap).items() if k != "notes"})


def _agents_for_setup(connection: Any, cap: Capacity, builds: int, request_mb: float,
                      light_mb: float) -> dict[str, Any]:
    """Agents at once as Setup shows it: the machine's number, bounded by the worker's own cap
    when a worker has reported one (note_worker_room)."""
    out = light_agents_at_once(cap, builds, request_mb, light_mb)
    room = worker_room(_state(connection, "worker_memory"))
    if room is not None and room.agents(light_mb) < int(out["value"]):
        held = room.agents(light_mb)
        out = {"value": held,
               "why": (f"The worker's {_gb(room.limit_mb)} cap (BOSS_WORKER_MEM_LIMIT) holds "
                       f"{held} at {_gb(light_mb)} each beside its own "
                       f"{_gb(WORKER_BASE_MB)}; raise it to run more"
                       + ("; 512 MB is compose's default, so .env has no BOSS_WORKER_MEM_LIMIT: "
                          "`boss update` (or `remote.sh update`) writes it"
                          if abs(room.limit_mb - 512.0) <= 8 else "")
                       + f". Machine: {out['why']}")}
    return out


def snapshot(connection: Any, *, cap: Optional[Capacity] = None) -> dict[str, Any]:
    """The admission state the System health view and the card read."""
    cap = cap or sample()
    profile = load_profile(connection, "code.task")
    bao = builds_at_once(connection, cap, profile.request_mb)
    counts = heavy_counts(connection)
    in_flight = counts["holding"]
    queued = int(connection.execute(text(
        "SELECT count(*) FROM jobs WHERE kind = ANY(:k) AND status = 'queued' "
        "AND last_error->>'code' = 'host_capacity'"),
        {"k": sorted(HEAVY_JOB_KINDS)}).scalar() or 0)
    build_cap = max_concurrent_builds(connection, cap)
    from . import memory_pressure

    pressure = memory_pressure.from_capacity(cap)
    probe = decide(cap, profile, in_flight=in_flight + counts["waiting"], slots=bao["value"],
                   level=current_level(connection, cap), running_total=counts["total"],
                   max_builds=build_cap["value"],
                   builds_running=(engine_sessions(connection)
                                   if build_cap["value"] or pressure["level"] != "ok" else None),
                   pressure=pressure["level"], oom=bool(pressure["oom"]),
                   previews_running=(previews_live(connection)
                                     if pressure["level"] == "critical" else 0))
    label = f"Builds at once: {bao['value']} ({'auto' if bao['auto'] else 'pinned'})"
    waiting = f" · {queued} queued, waiting for {probe.shortfall}" if queued and probe.shortfall \
        else (f" · {queued} queued" if queued else "")
    # JOB SLOTS: what the operator saved in Setup › Agent capacity; until then derived from
    # this machine (derived_worker_slots): builds give their heavy slot back while they think,
    # so a small host runs more builds than heavy slots without running more heavy work.
    configured_workers = _state(connection, "agent_capacity").get("worker_slots")
    light_mb = load_profile(connection, "light_agent").request_mb
    auto_workers = derived_worker_slots(cap, int(bao["value"] or 1), profile.request_mb, light_mb)
    if type(configured_workers) is int:
        workers = max(1, min(MAX_JOB_SLOTS, configured_workers))
        workers_why = f"Saved in Setup. Auto would be {auto_workers['value']}: {auto_workers['why']}"
    else:
        workers, workers_why = int(auto_workers["value"]), auto_workers["why"]
    if bao.get("boost") and workers < min(MAX_JOB_SLOTS, int(bao["value"])):
        # A heavy slot the doctor added is never left idle for want of a job slot.
        workers = min(MAX_JOB_SLOTS, int(bao["value"]))
        workers_why = f"Raised to {workers} with the heavy builds the system doctor added. " + workers_why
    return {"worker_slots": workers, "worker_slots_auto": type(configured_workers) is not int,
            "worker_slots_why": workers_why, "builds_at_once": bao, "running": in_flight,
            "max_concurrent_builds": build_cap,
            "thinking": counts["light"] + counts["waiting"],
            "waiting_for_slot": counts["waiting"], "queued_for_capacity": queued,
            "agents_at_once": _agents_for_setup(connection, cap, int(bao["value"] or 1),
                                                profile.request_mb, light_mb),
            "max_job_slots": MAX_JOB_SLOTS,
            "next_build": probe.as_dict(), "label": label + waiting,
            "pressure": {"level": pressure["level"], "reasons": pressure["reasons"],
                         "oom": bool(pressure["oom"]),
                         "does": memory_pressure.DOES["oom" if pressure["oom"]
                                                      else pressure["level"]]},
            "level": current_level(connection, cap)}


def respawn_allowed(engine: Any, settings: Any = None) -> bool:
    """Boot respawn of a preview only with headroom and below the pressure rung (spec §4a.6)."""
    from . import memory_pressure

    cap = sample()
    if memory_pressure.from_capacity(cap)["oom"]:
        return False
    with engine.begin() as c:
        if current_level(c, cap) >= L1:
            return False
        prof = load_profile(c, "preview_node")
    return cap.total_mb <= 0 or cap.spare_mb >= prof.request_mb
