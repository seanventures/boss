"""Start the API: uvicorn, trusting forwarded headers ONLY from BOSS_TRUSTED_PROXIES.

    python -m apps.api.serve --host 0.0.0.0 --port 8000 [any other uvicorn option]

Uvicorn believes X-Forwarded-For from 127.0.0.1 on its own (its default `forwarded_allow_ips`),
and rewrites the request's client address before BOSS sees it. On a source install the console
reaches the API over loopback, so whatever a caller wrote in that header became the address the
collector's rate limits count — even with BOSS_TRUSTED_PROXIES set to trust nobody (re-check 4,
item 3). Here uvicorn is given the same list the collector reads: its IP and CIDR entries. A
NAME in the list (compose's `web`) is resolved per request by the collector itself
(apps/api/app/routers/improve.py client_ip), never handed to uvicorn, which would only compare
it as a literal.
"""
from __future__ import annotations

import ipaddress
import sys


def forwarded_allow_ips(trusted: str) -> str:
    """The IP and CIDR entries of a BOSS_TRUSTED_PROXIES value, as uvicorn's option. Empty →
    uvicorn trusts no proxy at all."""
    keep: list[str] = []
    for entry in (trusted or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            keep.append(str(ipaddress.ip_network(entry, strict=False)))
        except ValueError:
            continue
    return ",".join(keep)


#: The ASGI scope key holding the SOCKET peer, recorded before the forwarded headers are applied
#: (F2: identity's trusted-proxy decisions read the peer that actually connected; uvicorn's own
#: proxy handling overwrote scope["client"] and kept nothing of it).
RAW_PEER_KEY = "boss.raw_peer"
APP_TARGET = "apps.api.serve:asgi"


class RecordRawPeer:
    """Outermost ASGI layer: keep the connecting peer, then hand on to the proxy-header layer."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket") and scope.get("client"):
            scope[RAW_PEER_KEY] = scope["client"][0]
        await self.app(scope, receive, send)


def build_asgi(app, trusted: str):
    """The served app: the raw peer recorded, then X-Forwarded-For believed ONLY from
    BOSS_TRUSTED_PROXIES (uvicorn's own middleware, applied here instead of by its CLI)."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    return RecordRawPeer(ProxyHeadersMiddleware(app, trusted_hosts=forwarded_allow_ips(trusted)))


def __getattr__(name: str):
    """`asgi` is built on first use (uvicorn imports APP_TARGET), so importing this module for its
    helpers never imports the whole API."""
    if name == "asgi":
        from boss_engine.config import get_settings
        from apps.api.app.main import app

        built = build_asgi(app, str(getattr(get_settings(), "trusted_proxies", "") or ""))
        globals()["asgi"] = built
        return built
    raise AttributeError(name)


def uvicorn_argv(argv: list[str], trusted: str) -> list[str]:
    """`argv` for uvicorn's CLI with the app filled in. Forwarded headers are applied by the app
    itself (build_asgi, from BOSS_TRUSTED_PROXIES), after the raw peer is recorded, so uvicorn's
    own proxy handling is off and any --forwarded-allow-ips on the command line is dropped."""
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == "--forwarded-allow-ips":
            skip = True
            continue
        if arg.startswith("--forwarded-allow-ips="):
            continue
        if arg in ("--proxy-headers", "--no-proxy-headers"):
            continue
        out.append(arg)
    out = [a for a in out if a != "apps.api.app.main:app"]
    if APP_TARGET not in out:
        out.insert(0, APP_TARGET)
    return [*out, "--no-proxy-headers"]


def _option(argv: list[str], name: str) -> str | None:
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


#: May the API run more than one worker process? Yes, now that every piece of state it kept in
#: memory as a source of truth is in the database (BOSSAPP-1640/1642; the inventory and its
#: guard: apps/api/tests/test_the_api_keeps_no_truth_in_memory.py, which fails if this is True
#: while any `truth` entry is left). BOSS_API_WORKERS (default `auto`: the host profile's count) is
#: served, held to what the database connection budget fits (db_sizing, BOSSAPP-1644).
MULTI_WORKER_READY = True
WORKERS_TICKET = "BOSSAPP-1640"


def available_cores() -> int:
    """Whole cores this process may use: its CPU affinity, capped by a cgroup CPU limit (a
    container's `cpus`, a pod's limits.cpu) when one is set. At least 1."""
    import math
    import os

    try:
        cores = len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max", encoding="ascii").read().split()[:2]
        if quota != "max" and int(period) > 0:
            cores = min(cores, max(1, math.ceil(int(quota) / int(period))))
    except (OSError, ValueError):
        pass
    return max(1, cores)


#: The memory one API worker process holds (measured on the 8 GB laptop install, 2027-01-01:
#: 744 MB RSS for the one process that also ran every background loop; builds run in the
#: build-runner service, not in these processes). Under a container memory limit `auto` never
#: starts more workers than the limit holds at this much each, and never more than the memory
#: available at start holds.
WORKER_MEMORY_BYTES = 768 * 1024 ** 2


def _host_sizing():
    """engine/boss_engine/services/host_sizing.py: the #644 host profiles (8, 16, 32 GB), the
    one plan every container's size comes from."""
    from boss_engine.services import host_sizing

    return host_sizing


def container_memory_limit() -> int | None:
    """This container's cgroup memory limit in bytes (v2 memory.max, v1 limit_in_bytes); None
    when there is none."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = open(path, encoding="ascii").read().strip()
        except OSError:
            continue
        if raw and raw != "max" and raw.isdigit() and int(raw) < (1 << 60):
            return int(raw)
    return None


def host_memory() -> tuple[int | None, int | None]:
    """(MemTotal, MemAvailable) in bytes: inside a container, the Docker engine's memory (the
    number the host profiles are chosen by). (None, None) when unreadable."""
    import os

    info: dict[str, int] = {}
    try:
        for line in open("/proc/meminfo", encoding="ascii"):
            name, _, rest = line.partition(":")
            if name in ("MemTotal", "MemAvailable"):
                info[name] = int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    if "MemTotal" not in info:
        try:
            info["MemTotal"] = int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
        except (ValueError, OSError, AttributeError):
            pass
    return info.get("MemTotal"), info.get("MemAvailable")


def workers_by_memory(memory: int | None) -> int | None:
    """How many workers that memory holds at WORKER_MEMORY_BYTES each, at least 1; None: no cap."""
    if memory is None:
        return None
    return max(1, int(memory // WORKER_MEMORY_BYTES))


def memory_caps(*, total: int | None, available: int | None,
                limit: int | None) -> list[tuple[int, str]]:
    """Each memory reason `auto` holds the count to, as (workers, why):

    * the host profile (host_sizing.api_workers: 2 on 8 GB, 4 on 16 GB, 8 on 32 GB), chosen by
      the Docker engine's memory, the same profile every container's cap comes from (#644);
    * a container memory limit, at WORKER_MEMORY_BYTES each;
    * the memory available at start, at WORKER_MEMORY_BYTES each (a host already short)."""
    caps: list[tuple[int, str]] = []
    sizing = _host_sizing()
    if total:
        mb = total / 1024 ** 2
        caps.append((sizing.api_workers(mb),
                     f"the {sizing.profile_for(mb)} GB host profile ({int(mb)} MB)"))
    per = WORKER_MEMORY_BYTES // 1024 ** 2
    if limit is not None:
        caps.append((workers_by_memory(limit) or 1,
                     f"the container's memory limit ({limit // 1024 ** 2} MB) at {per} MB each"))
    if available is not None:
        caps.append((workers_by_memory(available) or 1,
                     f"the memory available now ({available // 1024 ** 2} MB) at {per} MB each"))
    return caps


def resolve_workers(value: str | None, *, cores: int | None = None,
                    ready: bool | None = None) -> tuple[int, int, str]:
    """(requested, served, why) for BOSS_API_WORKERS: `auto` (the default, also empty or junk) is
    the available cores; a number is that many, at least 1. Served is 1 while
    MULTI_WORKER_READY is False."""
    cores = available_cores() if cores is None else cores
    ready = MULTI_WORKER_READY if ready is None else ready
    raw = (value or "auto").strip().lower()
    if raw in ("", "auto"):
        requested, how = cores, f"auto: {cores} core(s)"
    else:
        try:
            requested, how = max(1, int(raw)), "set"
        except ValueError:
            requested, how = cores, f"{raw!r} is not a number, so auto: {cores} core(s)"
    if requested > 1 and not ready:
        return requested, 1, (f"BOSS_API_WORKERS {how} -> {requested} requested; serving with 1 "
                              f"until the API keeps no state in memory ({WORKERS_TICKET})")
    return requested, requested, f"BOSS_API_WORKERS {how} -> {requested} worker(s)"


def preview_listen_env(argv: list[str]) -> dict[str, str]:
    """Ask the API to serve the preview origin too (apps/api/app/preview_origin.py), on the API's
    own host and BOSS_PREVIEW_PORT. Every worker process keeps it; the port decides which one
    serves at a time, and another takes over when that one stops (BOSSAPP-1643)."""
    return {"BOSS_PREVIEW_LISTEN": "1", "BOSS_PREVIEW_HOST": _option(argv, "--host") or "127.0.0.1"}


def with_workers(argv: list[str], configured: str | None) -> list[str]:
    """`argv` with the worker count this API serves with: BOSS_API_WORKERS, resolved and held to
    1 until MULTI_WORKER_READY (a `--workers` on the command line is held the same way). One
    line on stdout says what was asked and what runs."""
    given = _option(argv, "--workers")
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == "--workers":
            skip = True
            continue
        if arg.startswith("--workers="):
            continue
        out.append(arg)
    asked = given if given is not None else configured
    _requested, served, why = resolve_workers(asked)
    print(f"[serve] {why}", flush=True)
    if served > 1:
        served = capped_workers(served, auto=str(asked or "auto").strip().lower() in ("", "auto"))
    # ALWAYS explicit, 1 included: with no --workers uvicorn falls back to WEB_CONCURRENCY (a base
    # image's or a platform's), and would start that many while this line says one.
    return [*out, "--workers", str(served)]


def capped_workers(served: int, *, auto: bool,
                   caps: list[tuple[int, str]] | None = None) -> int:
    """`served` held to what the database connection budget fits and, for `auto`, to the memory
    reasons (memory_caps: the host profile, a container limit, the memory available now; an
    explicit number is the operator's word on memory). One line says each reason that lowered
    it, and the count it serves."""
    import os

    from boss_engine import db_sizing

    reasons = []
    fit = db_sizing.workers_that_fit(os.environ, served)
    if fit < served:
        reasons.append(f"the database connection budget (BOSS_API_DB_CONNECTIONS, "
                       f"{db_sizing.budget(os.environ, served)}) fits {fit}")
        served = fit
    if auto:
        if caps is None:
            total, available = host_memory()
            caps = memory_caps(total=total, available=available, limit=container_memory_limit())
        for count, why in caps:
            if count < served:
                reasons.append(f"{why} holds {count}")
                served = count
    if reasons:
        print(f"[serve] serving with {served} worker(s): " + "; ".join(reasons), flush=True)
    return served


#: Environment uvicorn would read a worker count from instead of the command line.
WORKER_COUNT_ENV = ("WEB_CONCURRENCY",)


def drop_foreign_worker_counts(environ: dict) -> list[str]:
    """Remove every variable uvicorn could take a worker count from (the count is BOSS_API_WORKERS,
    on the command line); the names removed."""
    return [name for name in WORKER_COUNT_ENV if environ.pop(name, None) is not None]


def connection_environment(environ: dict, served: int) -> dict[str, str]:
    """The pool sizes each of `served` worker processes takes (boss_engine/db_sizing.split: the
    API's one connection budget divided among them), and the count itself for the start-up
    check (BOSS_API_SERVED_WORKERS). Says what each holds."""
    from boss_engine import db_sizing

    sized, line = db_sizing.split(environ, served)
    print(f"[serve] {line}", flush=True)
    return {**sized, "BOSS_API_SERVED_WORKERS": str(served)}


#: How long a LIVE worker process may go without answering the supervisor before it is treated
#: as hung and replaced. uvicorn's own rule is 5 seconds, then SIGKILL: a host that stalls for 5 s
#: (swap exhausted, an IO stall, a laptop's Docker VM catching up after sleep) killed a worker
#: that was serving hour-long builds in its request threads, and every build it held died with
#: "Server disconnected without sending a response" (crun_8ccd3707, crun_897c8acf, 2026-12-27).
#: BOSS_API_WORKER_HUNG_SECONDS overrides it; a worker that has EXITED is replaced at once.
WORKER_HUNG_SECONDS = 600.0
#: A gap this long between two supervisor checks means the supervisor itself was frozen (the
#: same stall), so a missing answer across it is no evidence against the worker.
SUPERVISOR_GAP_SECONDS = 30.0


def _clock() -> float:
    import time

    return time.monotonic()


def worker_hung_seconds(environ=None) -> float:
    import os

    raw = (environ if environ is not None else os.environ).get("BOSS_API_WORKER_HUNG_SECONDS")
    try:
        value = float(raw) if raw not in (None, "") else WORKER_HUNG_SECONDS
    except ValueError:
        value = WORKER_HUNG_SECONDS
    return max(10.0, value)


def patient_is_alive(self, timeout: float = 5) -> bool:  # noqa: ARG001 - uvicorn's signature
    """uvicorn's Process.is_alive, without the 5-second death sentence: dead means EXITED, or
    silent for worker_hung_seconds() while the supervisor itself kept running. Never blocks the
    supervisor (one ping outstanding at a time, answers read when they are there)."""
    if not self.process.is_alive():
        return False
    now = _clock()
    last_check = getattr(self, "_boss_last_check", None)
    if last_check is None or now - last_check > SUPERVISOR_GAP_SECONDS:
        self._boss_last_answer = now  # first look, or the supervisor was frozen too
        self._boss_waiting = False
    self._boss_last_check = now
    try:
        while self.parent_conn.poll(0):
            self.parent_conn.recv()
            self._boss_last_answer = now
            self._boss_waiting = False
        if not self._boss_waiting:
            self.parent_conn.send(b"ping")
            self._boss_waiting = True
    except (OSError, EOFError):
        return False
    return now - self._boss_last_answer <= worker_hung_seconds()


def install_patient_supervisor() -> None:
    """Make uvicorn's multi-worker supervisor replace only workers that exited or are truly hung
    (patient_is_alive). Applied before uvicorn starts; a single worker has no supervisor."""
    from uvicorn.supervisors import multiprocess

    multiprocess.Process.is_alive = patient_is_alive


def main(argv: list[str] | None = None) -> None:
    import os

    from boss_engine.config import get_settings
    import uvicorn.main

    install_patient_supervisor()
    for name in drop_foreign_worker_counts(os.environ):
        print(f"[serve] {name} ignored: the worker count is BOSS_API_WORKERS", flush=True)
    given = with_workers(list(sys.argv[1:] if argv is None else argv),
                         os.environ.get("BOSS_API_WORKERS"))
    for key, value in preview_listen_env(given).items():
        os.environ.setdefault(key, value)
    os.environ.update(connection_environment(os.environ, int(_option(given, "--workers") or 1)))
    args = uvicorn_argv(given, str(getattr(get_settings(), "trusted_proxies", "") or ""))
    uvicorn.main.main(args=args, prog_name="uvicorn")


if __name__ == "__main__":
    main()
