"""The install's containers, read through the docker CLI (never their environment or secrets).

Every call has a timeout and fails soft: a reading that cannot be taken is `None`, and the gate
reports a criterion it could not measure as NOT MEASURED rather than passing it.
"""
from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Optional

#: Build sandbox uids (services/sandbox_identity: the uid pool builds run as).
SANDBOX_UIDS = range(61000, 62000)


def run(args: list[str], timeout: float = 20.0) -> Optional[str]:
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def exec_(container: str, script: str, *, user: Optional[str] = None,
          timeout: float = 20.0) -> Optional[str]:
    args = ["docker", "exec"] + (["-u", user] if user else []) + [container, "sh", "-c", script]
    return run(args, timeout=timeout)


def containers(prefix: str) -> list[str]:
    out = run(["docker", "ps", "-a", "--format", "{{.Names}}"]) or ""
    return sorted(n for n in out.split() if n.startswith(prefix + "-"))


def inspect(names: list[str]) -> dict[str, dict[str, Any]]:
    if not names:
        return {}
    out = run(["docker", "inspect"] + names, timeout=30)
    if not out:
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for c in json.loads(out):
        st = c.get("State") or {}
        rows[c["Name"].lstrip("/")] = {
            "status": st.get("Status"), "oom_killed": bool(st.get("OOMKilled")),
            "exit_code": st.get("ExitCode"), "started_at": st.get("StartedAt"),
            "restart_count": c.get("RestartCount", 0),
            "health": (st.get("Health") or {}).get("Status"),
        }
    return rows


def _bytes(text: str) -> int:
    m = re.match(r"([\d.]+)\s*([KMGT]?i?B)", text.strip())
    if not m:
        return 0
    mult = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
            "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}[m.group(2)]
    return int(float(m.group(1)) * mult)


def stats(names: list[str]) -> dict[str, dict[str, Any]]:
    """docker stats once: memory use / limit (MB) and CPU % per running container."""
    if not names:
        return {}
    out = run(["docker", "stats", "--no-stream", "--format", "{{json .}}"] + names, timeout=40)
    rows: dict[str, dict[str, Any]] = {}
    for line in (out or "").splitlines():
        try:
            s = json.loads(line)
        except json.JSONDecodeError:
            continue
        used, _, limit = (s.get("MemUsage") or "").partition("/")
        rows[s.get("Name", "")] = {"mem_mb": _bytes(used) // 2 ** 20,
                                   "limit_mb": _bytes(limit) // 2 ** 20,
                                   "cpu_pct": float((s.get("CPUPerc") or "0%").rstrip("%") or 0),
                                   "pids": int(s.get("PIDs") or 0)}
    return rows


CGROUP_READ = ("cat /sys/fs/cgroup/memory.stat 2>/dev/null | grep -E '^(anon|file|shmem) '; "
               "echo ---; cat /sys/fs/cgroup/memory.events 2>/dev/null; "
               "echo ---; cat /sys/fs/cgroup/memory.swap.current 2>/dev/null")


def cgroup(container: str) -> Optional[dict[str, int]]:
    """RSS (anon), page cache, swap and the cgroup's own oom / oom_kill counters."""
    out = exec_(container, CGROUP_READ, timeout=10)
    if out is None:
        return None
    return parse_cgroup(out)


def parse_cgroup(out: str) -> dict[str, int]:
    stat, events, swap = (out.split("---") + ["", "", ""])[:3]
    row: dict[str, int] = {}
    for line in stat.splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            row[{"anon": "rss_mb", "file": "cache_mb", "shmem": "shmem_mb"}[k]] = int(v) // 2 ** 20
    for line in events.splitlines():
        k, _, v = line.partition(" ")
        if k in ("oom", "oom_kill") and v.strip().isdigit():
            row[k] = int(v)
    if swap.strip().isdigit():
        row["swap_mb"] = int(swap.strip()) // 2 ** 20
    return row


def meminfo(container: str) -> Optional[dict[str, int]]:
    """The Docker VM's /proc/meminfo (not namespaced), in MB."""
    out = exec_(container, "cat /proc/meminfo", timeout=10)
    if out is None:
        return None
    keys = {"MemTotal": "total_mb", "MemAvailable": "available_mb",
            "SwapTotal": "swap_total_mb", "SwapFree": "swap_free_mb"}
    row: dict[str, int] = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        if k in keys:
            row[keys[k]] = int(v.split()[0]) // 1024
    if "swap_total_mb" in row and "swap_free_mb" in row:
        row["swap_used_mb"] = row["swap_total_mb"] - row["swap_free_mb"]
    return row


PS = "ps -eo pid=,ppid=,uid=,stat=,etimes=,rss=,comm= 2>/dev/null"


def processes(container: str) -> Optional[list[dict[str, Any]]]:
    out = exec_(container, PS, timeout=15)
    if out is None:
        return None
    return parse_ps(out)


def parse_ps(out: str) -> list[dict[str, Any]]:
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "uid": int(parts[2]),
                     "stat": parts[3], "etimes": int(parts[4]), "rss_kb": int(parts[5]),
                     "comm": parts[6]})
    return rows


def process_census(procs: list[dict[str, Any]]) -> dict[str, Any]:
    """Zombies, and ORPHANS: a sandbox-uid process re-parented to init (pid 1), i.e. one whose
    owner (the build or preview that started it) is gone. Also the API server's worker pids (the
    children of the `python -m apps.api.serve` parent that are python)."""
    zombies = sum(1 for p in procs if p["stat"].startswith("Z"))
    orphans = [p for p in procs if p["uid"] in SANDBOX_UIDS and p["ppid"] in (0, 1)
               and not p["stat"].startswith("Z")]
    sandbox = sum(1 for p in procs if p["uid"] in SANDBOX_UIDS and not p["stat"].startswith("Z"))
    # The serve parent is the oldest python under init; its python children are the workers.
    pythons = sorted((p for p in procs if p["comm"].startswith("python")), key=lambda p: -p["etimes"])
    parent = next((p for p in pythons if p["ppid"] in (0, 1)), None)
    workers = sorted(p["pid"] for p in pythons
                     if parent and p["ppid"] == parent["pid"] and p["etimes"] > 0
                     and p["rss_kb"] > 50_000)
    return {"zombies": zombies, "orphans": len(orphans),
            "orphan_comms": sorted({p["comm"] for p in orphans})[:10],
            "sandbox_procs": sandbox, "api_workers": workers, "total": len(procs)}


def logs_since(container: str, since: str) -> Optional[str]:
    try:
        out = subprocess.run(["docker", "logs", "--since", since, container],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (out.stdout or "") + (out.stderr or "")


#: What a killed or restarted API worker leaves in the API's log (uvicorn's supervisor, and BOSS's
#: own watchdog / drain lines).
WORKER_RESTART = re.compile(
    r"Child process \[\d+\] died|Waiting for child process \[\d+\]|worker \S+ (?:was )?killed"
    r"|Worker \(pid:\d+\) was sent SIG|WORKER TIMEOUT|api_worker\.(?:restarted|killed)", re.I)
OOM_LINE = re.compile(r"Out of memory|oom-kill|oom_reaper|Killed process \d+", re.I)


def count_worker_restarts(log: str) -> int:
    return sum(1 for line in log.splitlines() if WORKER_RESTART.search(line))


def dmesg_ooms(container: str) -> Optional[int]:
    """OOM lines in the Docker VM's kernel log, where the kernel lets a container read it."""
    out = exec_(container, "dmesg 2>/dev/null", user="0", timeout=10)
    if not out:
        return None
    return sum(1 for line in out.splitlines() if OOM_LINE.search(line))


PG = ("psql -U \"$POSTGRES_USER\" -d \"${POSTGRES_DB:-postgres}\" -Atc "
      "\"SELECT coalesce(state,'none'), count(*) FROM pg_stat_activity "
      "WHERE backend_type = 'client backend' GROUP BY 1\" 2>/dev/null")


def pg_connections(container: str) -> Optional[dict[str, int]]:
    out = exec_(container, PG, timeout=15)
    if out is None:
        return None
    row: dict[str, int] = {}
    for line in out.splitlines():
        state, _, n = line.partition("|")
        if n.strip().isdigit():
            row[state.strip() or "none"] = int(n)
    row["total"] = sum(v for k, v in row.items() if k != "total")
    return row


def disk(container: str, path: str = "/") -> Optional[dict[str, Any]]:
    out = exec_(container, f"df -Pk {path} | tail -1", timeout=10)
    if not out:
        return None
    parts = out.split()
    try:
        size, used, avail = int(parts[1]), int(parts[2]), int(parts[3])
    except (IndexError, ValueError):
        return None
    return {"path": path, "free_gb": round(avail / 2 ** 20, 1),
            "used_pct": round(100 * used / max(size, 1), 1)}


SCRIPTED_PROBE = ('printf "%s|%s|%s" "${BOSS_SCRIPTED_ENGINE:-}" '
                  '"$([ -d "${BOSS_SCRIPTED_FIXTURE:-/nonexistent}" ] && echo yes)" '
                  '"$([ -f "${BOSS_SCRIPTED_DESIGN:-/nonexistent}" ] && echo yes)"')


def scripted_status(container: str) -> dict[str, bool]:
    """Is the scripted engine switched on in this container, with its fixture and plan mounted?
    Reads the flag and two paths' existence only: never any other environment value."""
    out = exec_(container, SCRIPTED_PROBE, timeout=10)
    flag, fixture, design = ((out or "||").split("|") + ["", "", ""])[:3]
    return {"engine": flag.strip().lower() in ("1", "true", "yes"),
            "fixture": fixture == "yes", "design": design == "yes"}


def mounts(container: str) -> Optional[dict[str, dict[str, Any]]]:
    """{target: {"type", "mode"}} of a container's ACTUAL mounts (tmpfs mode from HostConfig)."""
    out = run(["docker", "inspect", container], timeout=20)
    if not out:
        return None
    try:
        c = json.loads(out)[0]
    except (ValueError, IndexError):
        return None
    rows: dict[str, dict[str, Any]] = {}
    for m in c.get("Mounts") or []:
        rows[str(m.get("Destination"))] = {"type": m.get("Type"), "mode": None}
    for m in (c.get("HostConfig") or {}).get("Mounts") or []:
        row = rows.setdefault(str(m.get("Target")), {"type": m.get("Type"), "mode": None})
        if m.get("Type") == "tmpfs":
            row["mode"] = (m.get("TmpfsOptions") or {}).get("Mode")
    return rows


def services(project: str) -> dict[str, list[str]]:
    """{compose service: [its RUNNING container names]} for one compose project, by the labels
    compose sets (not by name, so a scaled or renamed container is not missed)."""
    out = run(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
               "--format", '{{.Names}}\t{{.Label "com.docker.compose.service"}}']) or ""
    rows: dict[str, list[str]] = {}
    for line in out.splitlines():
        name, _, svc = line.partition("\t")
        if name.strip() and svc.strip():
            rows.setdefault(svc.strip(), []).append(name.strip())
    return {k: sorted(v) for k, v in sorted(rows.items())}


_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_PATH = re.compile(r"^/[A-Za-z0-9_./-]+$")


def model_probe(names: list[str], homes: list[str], login_files: list[str]) -> str:
    """A shell script that prints, for a container, ONLY the names of the model variables that are
    set (never a value), the CLI login files that exist, and the provider lock (a harness name)."""
    names = [n for n in names if _NAME.match(n)]
    roots = [h for h in homes if _PATH.match(h)]
    files = [f for f in login_files if re.match(r"^[A-Za-z0-9_.-]+$", f)]
    env = " ".join(names)
    # ANYWHERE under each root (HOME), not a list of CLI dirs: a login in a place nobody named
    # is still found. Existence and non-empty only; never opened.
    named = " -o ".join(f"-name {f}" for f in files) or "-name __none__"
    return (f'for n in {env}; do eval "v=\\${{$n:-}}"; [ -n "$v" ] && printf "env:%s\\n" "$n"; done; '
            f'unset v; for r in {" ".join(roots)}; do [ -d "$r" ] && find "$r" -maxdepth 6 '
            f'-type f \\( {named} \\) -size +0 2>/dev/null | sed "s/^/login:/"; done; '
            'printf "lock:%s\\n" "${BOSS_PROVIDER_LOCK:-}"; '
            'printf "pause:%s\\n" "${BOSS_SOAK_PAUSE_CLI_LOGINS:-}"')


def parse_model_probe(out: Optional[str]) -> Optional[dict[str, Any]]:
    if out is None:
        return None
    row: dict[str, Any] = {"env": [], "logins": [], "provider_lock": "", "logins_paused": False}
    for line in out.splitlines():
        kind, _, val = line.partition(":")
        if kind == "env":
            row["env"].append(val.strip())
        elif kind == "login":
            row["logins"].append(val.strip())
        elif kind == "lock":
            row["provider_lock"] = val.strip()
        elif kind == "pause":
            row["logins_paused"] = val.strip().lower() in ("1", "true", "yes", "on")
    return row


def model_access(container: str, names: list[str], homes: list[str],
                 login_files: list[str]) -> Optional[dict[str, Any]]:
    """Which model credentials this container can reach: variable NAMES that are set, login files
    that exist, and its provider lock. None when the container could not be read."""
    return parse_model_probe(exec_(container, model_probe(names, homes, login_files), timeout=10))
