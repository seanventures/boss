"""SMALL-HOST SIZING: one memory cap for every BOSS container, from the host's real memory
(Phase 0b-B; WS1 memory, 2026-12-28).

The laptop install ran an 8 GB Docker VM with its swap exhausted. Only the worker's cap was
derived from the host (35% of Docker's memory); the API, which runs every build inside its own
container, had no cap at all, so one heavy build pushed the whole VM into swap instead of being
stopped inside the API's envelope. The other caps were fixed numbers that summed to more than
the machine. Nothing said, at install or later, that the machine was too small to build on.

THIS MODULE IS THE ONE PLAN. Three profiles (8, 16 and 32 GB of Docker memory) give every
container its cap; the API gets what is left, so the caps sum to the machine less a headroom
(10%, at least 768 MB) for the kernel, Docker itself and page cache:

* the caps are CEILINGS, not reservations: a container uses what it needs and is stopped at its
  cap, and under a cap the kernel kills the container's own most killable process first (a build
  runs at oom_score_adj +500), never the machine;
* an operator's value (in .env, or exported when the installer runs) is KEPT, and the API's
  share is what is left after it. `0` means "no cap" for that container;
* `fits_run` / `fits_builds`: does the API's share hold the control plane (API_RUN_MIN_MB) and a
  build beside it (API_BUILD_MIN_MB)? A host too small for builds still runs packs and apps;
  install.sh and the System Doctor say so in those words.

Standard library only: scripts/install/host_mem_limits.sh runs this file BY PATH on the host
(`python3 host_sizing.py env --docker-mb N ...`), where BOSS's packages are not installed. The
System Doctor and the worker's derivation (scripts/install/worker_mem_limit.sh) use the same
numbers. README.md and scripts/install/README.md state the minimums it implies.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from typing import Mapping, Optional

#: The .env key of each container's cap, in the order they are written.
KEYS: dict[str, str] = {
    "db": "BOSS_DB_MEM_LIMIT",
    "worker": "BOSS_WORKER_MEM_LIMIT",
    "build-services": "BOSS_BUILD_SERVICES_MEM_LIMIT",
    "egress": "BOSS_EGRESS_MEM_LIMIT",
    "model-gateway": "BOSS_MODEL_GATEWAY_MEM_LIMIT",
    "mcp-tools": "BOSS_MCP_TOOLS_MEM_LIMIT",
    "kg-mcp": "BOSS_KG_MCP_MEM_LIMIT",
    "web": "BOSS_WEB_MEM_LIMIT",
    "db-test": "BOSS_TEST_DB_MEM_LIMIT",
    "api": "BOSS_API_MEM_LIMIT",
}

#: Containers with a fixed cap in compose that the plan counts when they run (MB).
#: Prometheus and Grafana start with the console (profiles web, monitoring).
MONITORING_MB = {"prometheus": 512, "grafana": 384}

#: Per profile (MB). Measured on the laptop (docker stats, 2026-12-28): mcp-tools 12, kg-mcp 8,
#: model-gateway 6, web 118, egress up to 305 while cloning, db 1.2-1.9 GB with 90 idle sessions
#: (pool_shape now keeps ~25-35), worker 106 idle and ~300 per thinking agent.
PROFILES: dict[str, dict[str, int]] = {
    "8": {"db": 2048, "worker": 768, "build-services": 512, "egress": 512,
          "model-gateway": 256, "mcp-tools": 256, "kg-mcp": 128, "web": 512, "db-test": 1024},
    "16": {"db": 2560, "worker": 3072, "build-services": 1024, "egress": 512,
           "model-gateway": 384, "mcp-tools": 512, "kg-mcp": 256, "web": 768, "db-test": 2048},
    "32": {"db": 6144, "worker": 8192, "build-services": 2048, "egress": 768,
           "model-gateway": 512, "mcp-tools": 768, "kg-mcp": 384, "web": 1024, "db-test": 3072},
}
#: Docker memory (MB) from which the 16 and 32 GB profiles apply. Between profiles the API's
#: share grows with the machine (it takes what is left).
PROFILE_FROM_MB = {"8": 0, "16": 15 * 1024, "32": 28 * 1024}

#: API worker processes per profile (apps/api/serve.py, BOSS_API_WORKERS=auto). The API serves
#: requests only (its background loops run in the worker service, perf/loops-off-api), and reads
#: are CPU-bound under the GIL, so one process queued every concurrent read behind the one before
#: (perf audit 2027-01-01). `auto` is also held to the cores, the database connection budget
#: (db_sizing) and the memory a container limit holds (serve.memory_caps).
API_WORKERS: dict[str, int] = {"8": 2, "16": 4, "32": 8}


def api_workers(total_mb: float) -> int:
    """API worker processes on a machine of `total_mb` of Docker memory."""
    return API_WORKERS[profile_for(total_mb)]


HEADROOM_SHARE = 0.10
HEADROOM_MIN_MB = 768
#: The API's control plane: one worker process (~600-700 MB) and a preview beside it.
API_RUN_MIN_MB = 1024
#: The control plane and one build's process tree (measured up to 2.3 GB: ts-node, next-server,
#: Playwright and Chromium) side by side.
API_BUILD_MIN_MB = 3072
#: The worker's cap, measured by worker_mem_limit.sh, stays inside these bounds.
WORKER_MIN_MB = 512
WORKER_MAX_MB = 8192

_VALUE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmgt]?)i?b?\s*$", re.IGNORECASE)


def parse_mb(raw: object) -> Optional[int]:
    """A compose memory value ("512m", "2g", "1536", "0") in MB; None when it is not one."""
    text = str(raw if raw is not None else "").strip().strip("\"'")
    if not text:
        return None
    m = _VALUE.match(text)
    if not m:
        return None
    number, unit = float(m.group(1)), m.group(2).lower()
    if unit == "":
        # compose reads a bare number as bytes; "0" is "no cap".
        return 0 if number == 0 else max(1, int(number // 2 ** 20))
    scale = {"k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 * 1024}[unit]
    return int(number * scale)


def profile_for(total_mb: float) -> str:
    """The profile a machine of `total_mb` of Docker memory gets."""
    name = "8"
    for candidate, start in sorted(PROFILE_FROM_MB.items(), key=lambda kv: kv[1]):
        if total_mb >= start:
            name = candidate
    return name


def worker_mb(total_mb: float) -> int:
    """The worker's cap on a machine of `total_mb` (worker_mem_limit.sh's derivation)."""
    value = PROFILES[profile_for(total_mb)]["worker"]
    return int(min(WORKER_MAX_MB, max(WORKER_MIN_MB, value)))


def headroom_mb(total_mb: float) -> int:
    return int(max(HEADROOM_MIN_MB, total_mb * HEADROOM_SHARE))


@dataclass
class Plan:
    total_mb: int
    profile: str
    headroom_mb: int
    limits_mb: dict[str, int]                  # container -> cap (0: no cap)
    kept: list[str] = field(default_factory=list)   # containers whose cap the operator set
    counted: dict[str, int] = field(default_factory=dict)  # every container in the sum
    sum_mb: int = 0
    fits_run: bool = True
    fits_builds: bool = True
    notes: list[str] = field(default_factory=list)
    room_mb: int = 0                           # what the API and its builds can really use

    @property
    def api_mb(self) -> int:
        return self.limits_mb.get("api", 0)

    def env_lines(self) -> list[str]:
        return [f"{KEYS[name]}={value}m" if value else f"{KEYS[name]}=0"
                for name, value in self.limits_mb.items()]

    def verdict(self) -> str:
        """One sentence a person reads at install and in the System Doctor."""
        gb = self.total_mb / 1024
        if self.kept and not self.fits_builds:
            default = plan(self.total_mb, dev="db-test" in self.counted,
                           monitoring="prometheus" in self.counted,
                           secret_store="infisical" in self.counted)
            if default.fits_builds or (default.fits_run and not self.fits_run):
                names = ", ".join(KEYS[k] for k in self.kept)
                return (f"This machine gives Docker {gb:.1f} GB, but the caps set in .env "
                        f"({names}) leave the API and its builds only {self.room_mb} MB. Remove "
                        f"them (BOSS then sizes every container) or lower them, and run "
                        f"boss update.")
        if not self.fits_run:
            return (f"This machine gives Docker {gb:.1f} GB. BOSS needs about 8 GB to run "
                    f"(packs and apps) and 10 GB to build with agents (16 GB recommended). It "
                    f"will start, but expect it to stall; give Docker more memory.")
        if not self.fits_builds:
            return (f"This machine gives Docker {gb:.1f} GB: enough to run packs and apps, too "
                    f"little to build with agents (10 GB minimum, 16 GB recommended). A build "
                    f"that needs more than the API's {self.room_mb} MB is stopped instead of "
                    f"slowing the machine down.")
        return (f"This machine gives Docker {gb:.1f} GB: room to run packs and to build with "
                f"agents (the API and its builds may use {self.room_mb} MB).")

    def as_dict(self) -> dict[str, object]:
        return {"total_mb": self.total_mb, "profile": self.profile,
                "headroom_mb": self.headroom_mb, "limits_mb": dict(self.limits_mb),
                "kept": list(self.kept), "sum_mb": self.sum_mb, "fits_run": self.fits_run,
                "fits_builds": self.fits_builds, "room_mb": self.room_mb, "notes": list(self.notes),
                "verdict": self.verdict()}


def plan(total_mb: float, *, kept: Optional[Mapping[str, object]] = None, dev: bool = False,
         monitoring: bool = True, secret_store: bool = False) -> Plan:
    """Every container's cap on a machine with `total_mb` of Docker memory.

    `kept`: container name or .env key -> the operator's value ("2g", "0"), kept as it is.
    `dev`: the test database (profile dev) runs and is counted. `monitoring`: Prometheus and
    Grafana run with the console. `secret_store`: Infisical (1 GB) runs."""
    total = int(total_mb)
    name = profile_for(total)
    base = dict(PROFILES[name])
    by_key = {v: k for k, v in KEYS.items()}
    operator: dict[str, int] = {}
    for key, raw in (kept or {}).items():
        container = by_key.get(str(key), str(key))
        value = parse_mb(raw)
        if container in KEYS and value is not None:
            operator[container] = value
    limits: dict[str, int] = {}
    for container in KEYS:
        if container == "api":
            continue
        limits[container] = operator.get(container, base.get(container, 0))
    head = headroom_mb(total)
    counted = {c: v for c, v in limits.items() if c != "db-test" or dev}
    if monitoring:
        counted.update(MONITORING_MB)
    if secret_store:
        counted["infisical"] = 1024
    notes: list[str] = []
    for container, value in counted.items():
        if value == 0:
            notes.append(f"{container} has no cap ({KEYS.get(container, container)}=0), so the "
                         "sum cannot promise it fits")
    others = sum(counted.values())
    free = total - head - others
    # Caps in .env larger than the profile's (or uncapped) are what squeeze the API: an upgrade.
    squeezed = any(c != "api" and (v == 0 or v > base.get(c, 0)) for c, v in operator.items())
    if "api" in operator:
        api = operator["api"]
    elif free >= API_BUILD_MIN_MB or (not squeezed and free >= API_RUN_MIN_MB):
        # The API gets what is left. On a fresh small host that is a cap too: a build that
        # outgrows it is stopped inside the API's envelope instead of swapping the machine.
        api = free
    else:
        # Caps already in .env (an upgrade) leave too little: capping the API now would stop
        # builds that run today. It stays uncapped, and the verdict names the caps to change.
        api = 0
        notes.append(f"the API is left uncapped: the other caps leave it {max(0, free)} MB")
    limits["api"] = api
    counted["api"] = api
    total_sum = sum(counted.values())
    if total_sum + head > total:
        notes.append(f"the caps sum to {total_sum} MB, more than this machine's {total} MB less "
                     f"{head} MB of headroom")
    # What the API and its builds can really use: its cap, and never more than the host has
    # left after everything else (an explicit 0, no cap, is only the latter).
    room = min(api, free) if api else free
    plan_ = Plan(total_mb=total, profile=name, headroom_mb=head, limits_mb=limits,
                 kept=sorted(operator), counted=counted, sum_mb=total_sum,
                 fits_run=room >= API_RUN_MIN_MB, fits_builds=room >= API_BUILD_MIN_MB,
                 notes=notes, room_mb=max(0, room))
    return plan_


# ------------------------------------------------------------------------------------------ #
# auto caps follow Docker's memory (fix/memory-caps-follow-docker, 2027-01-01)
# ------------------------------------------------------------------------------------------ #
#
# A student raised Docker Desktop's memory after the install and BOSS kept the old caps: every
# line the installer had appended to .env read as the operator's own. The helpers now record the
# caps THEY write (host_mem_limits.sh keeps a list next to .env, no secret in it); a cap whose
# value is still the recorded one is BOSS's and follows Docker's memory on every start, upgrade
# and install. A cap edited by hand no longer matches the record and is kept as it is.
#
# Installs from before the record: a cap equal to what a profile writes is BOSS's (the migration).

def _written(mb: int) -> str:
    return f"{mb}m" if mb else "0"


def _profile_values(container: str) -> set[str]:
    return {_written(values[container]) for values in PROFILES.values() if container in values}


def _api_was_planned(api: str, others_migrated: bool) -> bool:
    """An older install's API cap: the plan wrote "the rest" as `<N>m`, beside caps that are all
    the profile's. Any share is possible, so the form and its neighbours decide: an explicit 0
    (no cap), a hand-written form ("4g") or a set with a hand-set cap beside it stays the
    operator's (capping differently could stop builds that run today)."""
    target = parse_mb(api)
    return bool(target) and _written(target or 0) == api.strip() and others_migrated


def resize(total_mb: float, *, auto: Mapping[str, str], legacy: Mapping[str, str],
           kept: Mapping[str, str], dev: bool = False, monitoring: bool = True,
           secret_store: bool = False) -> list[tuple[str, str, str, str]]:
    """What .env needs for Docker's `total_mb` now: (key, new, old, kind) per line to write.

    `auto`: caps BOSS wrote (their value is still the recorded one); `legacy`: caps in .env with
    no record (an install from before it); `kept`: the operator's (hand-set, or exported).
    kind: "new" (no line yet), "resize" (BOSS's cap, changed to fit Docker now), "mark" (a legacy
    cap found to be BOSS's and unchanged: only recorded), "kept" (a legacy cap that is the
    operator's: named, never written)."""
    current = {**legacy, **auto, **kept}
    migrated: set[str] = set()
    by_key = {v: k for k, v in KEYS.items()}
    for key, value in legacy.items():
        container = by_key.get(key)
        if container and container != "api" and value.strip() in _profile_values(container):
            migrated.add(key)
    api_key = KEYS["api"]
    if api_key in legacy:
        others = [k for k in legacy if k != api_key]
        if _api_was_planned(legacy[api_key], all(k in migrated for k in others)):
            migrated.add(api_key)
    hand = {k: v for k, v in current.items() if k not in auto and k not in migrated}
    got = plan(total_mb, kept=hand, dev=dev, monitoring=monitoring, secret_store=secret_store)
    out: list[tuple[str, str, str, str]] = []
    for line in got.env_lines():
        key, _, new = line.partition("=")
        old = current.get(key, "")
        if key in hand:
            # The operator's: never changed. One exported with no line in .env yet is written as
            # it is ("new"; the helper skips a key .env already holds, and names it kept).
            out.append((key, hand[key], hand[key], "kept") if key in legacy
                       else (key, hand[key], "", "new"))
            continue
        if key not in auto and key not in migrated:
            out.append((key, new, "", "new"))
        elif parse_mb(old) != parse_mb(new):
            out.append((key, new, old, "resize"))
        elif key in migrated:
            out.append((key, old, old, "mark"))
    return out


# ------------------------------------------------------------------------------------------ #
# the command line (scripts/install/host_mem_limits.sh, worker_mem_limit.sh)
# ------------------------------------------------------------------------------------------ #

def _kept_from(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs:
        key, _, value = pair.partition("=")
        if key and value.strip():
            out[key.strip()] = value.strip()
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("env", "verdict", "worker", "resize"):
        p = sub.add_parser(cmd)
        p.add_argument("--docker-mb", type=float, required=True)
        p.add_argument("--kept", action="append", default=[],
                       help="KEY=VALUE an operator set (kept as it is)")
        p.add_argument("--dev", action="store_true")
        p.add_argument("--no-monitoring", action="store_true")
        p.add_argument("--secret-store", action="store_true")
        if cmd == "resize":
            p.add_argument("--auto", action="append", default=[],
                           help="KEY=VALUE BOSS wrote (still the recorded value)")
            p.add_argument("--legacy", action="append", default=[],
                           help="KEY=VALUE in .env with no record (an older install)")
    args = parser.parse_args(argv)
    if args.docker_mb <= 0:
        return 2
    if args.cmd == "worker":
        print(f"{worker_mb(args.docker_mb)}m")
        return 0
    if args.cmd == "resize":
        for key, new, old, kind in resize(
                args.docker_mb, auto=_kept_from(args.auto), legacy=_kept_from(args.legacy),
                kept=_kept_from(args.kept), dev=args.dev, monitoring=not args.no_monitoring,
                secret_store=args.secret_store):
            print(f"{key}|{new}|{old}|{kind}")
        return 0
    got = plan(args.docker_mb, kept=_kept_from(args.kept), dev=args.dev,
               monitoring=not args.no_monitoring, secret_store=args.secret_store)
    if args.cmd == "env":
        for line in got.env_lines():
            print(line)
    else:
        print(("ok" if got.fits_builds else "run-only" if got.fits_run else "too-small")
              + "\t" + got.verdict())
    return 0


if __name__ == "__main__":
    sys.exit(main())
