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


#: May the API run more than one worker process? Not until every piece of state it keeps in
#: memory as a source of truth has moved to the database (BOSSAPP-1640; the inventory and its
#: guard: apps/api/tests/test_the_api_keeps_no_truth_in_memory.py, which fails if this turns True
#: while any `truth` entry is left). Until then BOSS_API_WORKERS is read, resolved and reported,
#: and the API serves with one.
MULTI_WORKER_READY = False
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
    """Ask the API process to serve the preview origin too (apps/api/app/preview_origin.py), on
    the API's own host and BOSS_PREVIEW_PORT. Not with several workers: each would race for the
    one port, and one listener in one process is the whole design."""
    try:
        workers = int(_option(argv, "--workers") or "1")
    except ValueError:
        workers = 1
    if workers > 1:
        return {}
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
    _requested, served, why = resolve_workers(given if given is not None else configured)
    print(f"[serve] {why}", flush=True)
    if served > 1:
        import os

        from boss_engine import db_sizing

        fit = db_sizing.workers_that_fit(os.environ, served)
        if fit < served:
            print(f"[serve] {served} worker(s) do not fit the database connection budget "
                  f"(BOSS_API_DB_CONNECTIONS, {db_sizing.budget(os.environ, served)}); serving "
                  f"with {fit}", flush=True)
            served = fit
    # ALWAYS explicit, 1 included: with no --workers uvicorn falls back to WEB_CONCURRENCY (a base
    # image's or a platform's), and would start that many while this line says one.
    return [*out, "--workers", str(served)]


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


def main(argv: list[str] | None = None) -> None:
    import os

    from boss_engine.config import get_settings
    import uvicorn.main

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
