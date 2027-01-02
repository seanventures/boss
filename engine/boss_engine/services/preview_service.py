"""Tier-1 "1-box" app previews.

After a code task produces a green PR, an operator wants to *see the working website*
before merging. This runs the built app from its branch as a managed, auto-expiring local
process on the dev box and hands back a live preview URL — zero extra compute.

Process-based (not containerized) for v1: simplest, works with loopback-binding apps on
macOS where container host-networking is awkward. Containerized isolation is the v2 hardening.
"""
from __future__ import annotations

import contextlib
import html
import http.client
import json
import shlex
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import text

from ..config import Settings
from . import owned_process
from ..db import begin, spawn_thread
from .code_task_service import load_code_task_run
from .core import emit_event, make_id
from .verification_target import NPM_INSTALL_CMD
from .github_connections import github_credential, github_token_for
from .execution_substrate import ExecutionSubstrate, normalize_build_substrate
from .sandbox_provider import MicroVMProvider

from .scheduling import low_priority

logger = logging.getLogger(__name__)

PREVIEW_ROOT = Path(os.environ.get("BOSS_PREVIEW_ROOT", "/tmp/boss-previews"))


# ------------------------------------------------------------------------------------------ #
# THE PREVIEW SANDBOX. A preview runs an app an agent (or a template, or a deliberately insecure
# demo) wrote. It ran as the control plane's own uid, so it could read whatever the API can: the
# identity master key, /proc/<api>/environ (DATABASE_URL, provider keys), every other run's
# directory, the database over the network. Now every process preview runs the way a build does
# (sandbox_identity, IDENTITY.md §7.6): its own pool uid, leased for the preview's life
# (`acquire`, released by `_teardown`), its tree inside that uid's 2770 run directory, the
# sandbox environment (no control-plane variable), and the entrypoint's network fence: loopback
# and its OWN preview port, the API and egress (allowlisted outbound) and the link gateway; never
# another preview's port, the database or anything else. Its log lives OUTSIDE its tree (the app
# could otherwise swap the log for a link to a BOSS file and have BOSS read it back).
# ------------------------------------------------------------------------------------------ #

def _preview_root() -> Path:
    PREVIEW_ROOT.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(PREVIEW_ROOT, 0o700)
    return PREVIEW_ROOT


def preview_log_path(preview_id: str) -> str:
    """Where a preview's output goes: BOSS's directory, never the app's tree."""
    return str(_preview_root() / f"{preview_id}.log")


# ------------------------------------------------------------------------------------------ #
# ONE ID PER PREVIEW (G27/G28, Marquee Retail 2026-12). start_preview_async hands out an id and
# its row; each substrate it then tried made an id of its own, and the outcome was copied onto the
# first row and the substrate's row deleted. Everything else stayed keyed by the substrate's id:
# the log file (named prev_548c… under a row prev_5f1e…), the sandbox uid, and the preview's own
# database lease. With that id's row gone, the build-services reaper of another process saw no
# live preview for the database and dropped it five minutes in ("FATAL 57P01 terminating
# connection due to administrator command"): the store API died under a preview still marked
# running. Now the substrate takes the id already handed out (`_attempt_preview_id`) and writes
# the same row (`_preview_row_sql`): one id for the row, the log, the uid and the database.
# ------------------------------------------------------------------------------------------ #
import contextvars as _contextvars

_RESERVED_PREVIEW_ID: _contextvars.ContextVar[Optional[str]] = _contextvars.ContextVar(
    "boss_reserved_preview_id", default=None)


def _attempt_preview_id() -> str:
    """The id a substrate's preview takes: the one start_preview_async already handed out (and
    holds a `starting` row for), else a new one."""
    return _RESERVED_PREVIEW_ID.get() or make_id("prev")


@contextlib.contextmanager
def reserved_preview_id(preview_id: str):
    """Within this block every substrate attempt writes preview `preview_id`'s row."""
    token = _RESERVED_PREVIEW_ID.set(preview_id)
    try:
        yield preview_id
    finally:
        _RESERVED_PREVIEW_ID.reset(token)


_INSERT_COLUMNS = re.compile(r"INSERT\s+INTO\s+app_previews\s*\(([^)]*)\)", re.I)


def _preview_row_sql(sql: str) -> str:
    """A preview row insert that also writes an existing row of the same id (the
    `starting` row start_preview_async made). An attempt that failed while a later substrate may
    still serve keeps the row `starting` (its error is recorded; the caller writes the outcome),
    so a poller or a waiting workflow never stops on an intermediate failure."""
    match = _INSERT_COLUMNS.search(sql)
    if not match:
        raise ValueError("not an app_previews insert")
    cols = [c.strip() for c in match.group(1).split(",") if c.strip()]
    sets = []
    for col in cols:
        if col in ("id", "project_id", "run_id"):
            continue
        if col == "status":
            sets.append("status = CASE WHEN app_previews.status = 'starting' "
                        "AND EXCLUDED.status = 'failed' THEN 'starting' ELSE EXCLUDED.status END")
        else:
            sets.append(f"{col} = EXCLUDED.{col}")
    return f"{sql.rstrip()} ON CONFLICT (id) DO UPDATE SET {', '.join(sets)}"


def _preview_sandbox(preview_id: str):
    """The preview's own sandbox uid, held until `_teardown` (None when isolation is off, or
    `auto` without the helper). Raises SandboxUnavailable when isolation is required and
    impossible: the preview then fails, it never runs as the control plane."""
    from . import sandbox_identity

    return sandbox_identity.acquire(preview_id, what="preview")


def _release_preview_sandbox(preview_id: Optional[str]) -> None:
    if not preview_id:
        return
    with contextlib.suppress(Exception):
        from . import sandbox_identity

        sandbox_identity.release(str(preview_id))
    # Its throwaway database ends with it (after its processes: nothing still writes). The
    # reaper drops one this process no longer holds (preview_database_ids keeps live ones).
    with contextlib.suppress(Exception):
        from . import build_services

        build_services.teardown(str(preview_id), reason="preview_ended")


def preview_needs_database(run: Optional[dict], workdir: Optional[Path]) -> list[str]:
    """Why this preview needs its own Postgres, or [] when it does not.

    A PREVIEW OF A BUILD THAT HAD A DATABASE GETS ONE TOO. The build ran its tests against its
    throwaway Postgres (build_services) and passed, then the preview started the same app with
    no DATABASE_URL: it exited on ECONNREFUSED 127.0.0.1:5432, the preview step failed, and the
    deploy step — which requires a reviewed preview — could never run. Same rule as the build:
    the build's recorded decision (state.build_database), else the app's own code says Postgres;
    the project's Never wins."""
    state = (run or {}).get("state") or {}
    if isinstance(state, str):
        try:
            state = json.loads(state)
        except ValueError:
            state = {}
    decided = state.get("build_database") if isinstance(state, dict) else None
    decided = decided if isinstance(decided, dict) else {}
    from . import build_services

    if decided.get("mode") == build_services.NEVER:
        return []
    if decided.get("postgres"):
        return ["the build ran with a Postgres database"] + [str(w) for w in (decided.get("why") or [])][:3]
    if workdir is not None:
        try:
            return build_services.detect_in_code(workdir)[:3]
        except Exception:  # noqa: BLE001 — detection is a hint; the build's record decides
            logger.debug("preview database detection failed", exc_info=True)
    return []


def provision_preview_database(engine, run: Optional[dict], preview_id: str,
                               workdir: Optional[Path]) -> Optional[str]:
    """Give preview `preview_id` its own throwaway database when it needs one. Returns None when
    it is ready or not needed, else why it could not be made (the preview fails with that reason
    instead of starting an app that cannot reach its database).

    The lease is keyed by the PREVIEW id, so owned_process injects DATABASE_URL / PG* into the
    preview's own processes only (Owner("preview", preview_id) — `preview` is a workload kind),
    after the app's environment filter; the password is scrubbed like a build's."""
    why = preview_needs_database(run, workdir)
    if not why:
        return None
    from . import build_services

    install = ""
    with contextlib.suppress(Exception):
        from .resource_ledger import install_id

        with begin(engine) as c:
            install = install_id(c)
    try:
        lease = build_services.provision(preview_id, install=install)
    except build_services.BuildServicesUnavailable as exc:
        return f"this app needs PostgreSQL ({why[0]}), but its preview database could not be made: {exc}"
    with contextlib.suppress(Exception), begin(engine) as c:
        project_id = (run or {}).get("project_id") or ""
        emit_event(c, project_id, "app_preview.database_ready", "boss", "app_preview", preview_id,
                   {"run_id": (run or {}).get("id"), "database": lease.name, "host": lease.host,
                    "port": lease.port, "env": list(build_services.ENV_NAMES), "why": why})
    return None


def keep_preview_data(engine, preview_id: str, workdir: Path, *, project_id: Optional[str],
                      repo: Optional[str], ident=None) -> list[str]:
    """THE APP'S DATA, BACK BEFORE IT STARTS (preview_data): what an earlier preview of this app
    saved is written into this tree (as the preview's uid when it has one), and this tree is
    noted so its data is kept when it ends."""
    from . import preview_data

    try:
        return preview_data.mark_restored(preview_id, workdir, preview_data.app_key(project_id, repo),
                                          uid=ident.uid if ident is not None else None)
    except Exception as exc:  # noqa: BLE001 — a preview without its old data still runs
        logger.warning("preview %s: kept data not restored (%s)", preview_id, type(exc).__name__)
        return []


def _end_and_keep_data(preview_id: Optional[str]) -> None:
    """STOP THE PREVIEW'S UID, THEN keep what its app wrote (preview_data.capture), before its
    tree is removed. Whichever process holds the lease — this one, or none after an API restart
    (sandbox_identity.stop_owner finds the uid from the run directory). A uid that could not be
    stopped is never read: a live app could swap a link under BOSS's read (review of #223, B2)."""
    if not preview_id:
        return
    from . import preview_data, sandbox_identity

    try:
        ident = sandbox_identity.stop_owner(str(preview_id))
    except Exception as exc:  # noqa: BLE001 — not stopped: not read
        logger.warning("preview %s: data not kept, its processes could not be stopped (%s)",
                       preview_id, type(exc).__name__)
        preview_data.forget(str(preview_id))
        return
    preview_data.capture(str(preview_id), owner_uid=ident.uid if ident is not None else None)


def reset_preview_data(engine, settings: Settings, run_id: str) -> bool:
    """"Fresh data": delete what is kept for the app this build previews (every branch and every
    preview of it share it). True when there was something to delete."""
    from . import preview_data

    with begin(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        raise ValueError(f"code task run not found: {run_id}")
    spec = run.get("spec") or {}
    owner = spec.get("owner") or settings.target_github_owner
    repo = spec.get("repo") or settings.target_github_repo
    return preview_data.reset(preview_data.app_key(run.get("project_id"), f"{owner}/{repo}"))


def _preview_workdir(preview_id: str, ident) -> Path:
    if ident is not None:
        return ident.workspace(f"{preview_id}-")
    return Path(tempfile.mkdtemp(prefix=f"{preview_id}-", dir=str(_preview_root())))


def _open_to_sandbox(root: Path) -> None:
    """What BOSS copied into a sandboxed preview's tree becomes editable by its uid (npm install
    writes beside the sources). Only that uid and BOSS can enter the 2770 run directory, so this
    opens nothing to anyone else. Never follows a symlink."""
    from . import workspace_perms

    workspace_perms.open_tree(root)  # executables stay executable (workspace_perms.usable_mode)


def _sandboxed_preview_port(ident) -> int:
    """The port the fence opens to this preview's own uid (BOSS_PREVIEW_SELF), when free; any
    free preview port otherwise (the app then cannot call itself on its port)."""
    if ident is not None:
        from .sandbox_identity import preview_port_for_uid

        own = preview_port_for_uid(ident.uid)
        if own is not None:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                # As servers bind (SO_REUSEADDR): the last preview's closed connections in
                # TIME_WAIT do not make the port busy; a live listener still does.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind(("0.0.0.0", own))
                    return own
                except OSError:
                    pass
    return app_preview_port()


def _unfenced_internal_slice(width: int = 10) -> Optional[tuple[int, int]]:
    """With no sandbox uid (isolation off) nothing fences loopback, but the app is still told
    its internal ports (app_runtime_contract): `width` consecutive free ports."""
    import random

    for _ in range(40):
        start = 31000 + random.randrange(0, 900) * width
        try:
            for port in range(start, start + width):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.bind(("127.0.0.1", port))
        except OSError:
            continue
        return start, start + width - 1
    return None


def preview_internal_ports(ident) -> dict[str, str]:
    """The internal-service ports of this launch (app_runtime_contract): the sandbox uid's own
    loopback slice, the only loopback ports the fence lets it reach; a free slice unfenced."""
    from .app_runtime_contract import INTERNAL_PORT_END_ENV, INTERNAL_PORT_START_ENV

    rng = None
    if ident is not None:
        if not getattr(ident, "sealed", False):
            with contextlib.suppress(Exception):
                rng = ident.loopback_port_range
    else:
        rng = _unfenced_internal_slice()
    if not rng:
        return {}
    return {INTERNAL_PORT_START_ENV: str(rng[0]), INTERNAL_PORT_END_ENV: str(rng[1])}


def ports_listened_by(uid: int, tables: tuple[str, ...] = ("/proc/net/tcp", "/proc/net/tcp6")
                      ) -> Optional[set[int]]:
    """TCP ports with a LISTEN socket owned by `uid` (/proc/net/tcp, tcp6), or None where /proc
    cannot say (a developer's Mac: no sandbox there either)."""
    found: set[int] = set()
    seen_any = False
    for table in tables:
        try:
            with open(table, encoding="ascii", errors="ignore") as fh:
                next(fh, None)
                seen_any = True
                for line in fh:
                    f = line.split()
                    if len(f) > 7 and f[3] == "0A" and f[7] == str(int(uid)):
                        found.add(int(f[1].rsplit(":", 1)[1], 16))
        except OSError:
            continue
    return found if seen_any else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_loopback_url(url: Optional[str]) -> bool:
    if not url:
        return False
    lowered = url.strip().lower()
    return (
        "://127." in lowered
        or "://localhost" in lowered
        or "://[::1]" in lowered
        or "://0.0.0.0" in lowered
        or lowered.startswith("127.")
        or lowered.startswith("localhost")
        or lowered.startswith("[::1]")
        or lowered.startswith("0.0.0.0")
    )


def _preview_public_base(
    explicit: Optional[str] = None, *, settings: Optional[Settings] = None
) -> str:
    """Operator-facing origin for View URLs. Loopback bases are rejected (fail closed
    to relative gateway paths) so a mis-set BOSS_PREVIEW_PUBLIC_BASE cannot reintroduce
    127.0.0.1 into operator-facing URLs.

    An explicit ``public_base`` wins (and a loopback explicit value still fail-closes).
    Otherwise prefer ``settings.preview_public_base``, then ``BOSS_PREVIEW_PUBLIC_BASE``
    in the process environment so a Settings object constructed without the field
    (or with an empty default) cannot hide a live-set public origin.
    """
    if explicit is not None:
        raw = explicit
    else:
        raw = ""
        if settings is not None:
            raw = getattr(settings, "preview_public_base", None) or ""
        if not str(raw or "").strip():
            raw = os.environ.get("BOSS_PREVIEW_PUBLIC_BASE", "") or ""
    base = (raw or "").strip().rstrip("/")
    if not base:
        return ""
    if _is_loopback_url(base):
        return ""
    return base


# THE PREVIEW ORIGIN (security finding #4). A previewed app is someone else's code; served on
# the console's origin, one path spelling the console's matcher missed (`/v1/previews/x/%77eb/`)
# dropped the sandbox and the app read the CSRF token from /v1/identity/me. So previews no longer
# share an origin with the console at all: apps/api/app/preview_origin.py serves ONLY the preview
# capability paths on their own port, stripped of every cookie and credential header, and the
# console redirects any preview path it receives to that origin (app/v1/[...path]/route.ts).
#
#   BOSS_PREVIEW_ORIGIN  the absolute origin a browser opens previews at, e.g.
#                        https://previews.example.com. Loopback is fine here: it is a different
#                        origin from a loopback console by its port. Set it behind TLS.
#   BOSS_PREVIEW_PORT    the port the preview-only listener binds (default 3001; 0 or off = none).
#                        With BOSS_PREVIEW_ORIGIN unset, the origin is the console's own host on
#                        this port (console http://localhost:3000 -> previews http://localhost:3001).
PREVIEW_ORIGIN_ENV = "BOSS_PREVIEW_ORIGIN"
PREVIEW_PORT_ENV = "BOSS_PREVIEW_PORT"
DEFAULT_PREVIEW_PORT = 3001


def preview_port() -> Optional[int]:
    """The preview-only listener's port, or None when it is switched off."""
    raw = (os.environ.get(PREVIEW_PORT_ENV) or "").strip().lower()
    if raw in ("0", "off", "false", "no", "none"):
        return None
    if not raw:
        return DEFAULT_PREVIEW_PORT
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_PREVIEW_PORT
    return port if 0 < port < 65536 else DEFAULT_PREVIEW_PORT


def _origin_key(origin: str) -> Optional[tuple[str, str, int]]:
    """(scheme, host, port) of an origin, the default port filled in; None when it is not one."""
    parts = urllib.parse.urlsplit(str(origin or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return parts.scheme, parts.hostname.lower(), int(port)


def boss_origins(host_header: Optional[str] = None,
                 scheme: str = "http") -> set[tuple[str, str, int]]:
    """BOSS'S OWN ORIGINS: the console/API a browser reached (`host_header`), and BOSS_PUBLIC_URL.
    A preview origin must never be one of them (see PREVIEW_ORIGIN_SANDBOX_CSP)."""
    out: set[tuple[str, str, int]] = set()
    if host_header:
        key = _origin_key(f"{'https' if scheme == 'https' else 'http'}://{host_header.strip()}")
        if key:
            out.add(key)
    try:
        from ..config import get_settings

        key = _origin_key(str(get_settings().public_url or ""))
        if key:
            out.add(key)
    except Exception:  # noqa: BLE001 — no settings: the request's own origin still counts
        pass
    return out


def is_boss_origin(origin: str, host_header: Optional[str] = None, scheme: str = "http") -> bool:
    key = _origin_key(origin)
    return key is not None and key in boss_origins(host_header, scheme)


def configured_preview_origin() -> str:
    """BOSS_PREVIEW_ORIGIN as a bare origin (scheme://host[:port]), or "" when unset/invalid —
    or when it names BOSS's own public origin: a preview is never served where BOSS is."""
    raw = (os.environ.get(PREVIEW_ORIGIN_ENV) or "").strip()
    if not raw:
        return ""
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return ""
    origin = f"{parts.scheme}://{parts.netloc}"
    if is_boss_origin(origin):
        logger.warning("BOSS_PREVIEW_ORIGIN %s is BOSS's own origin; previews are not served "
                       "there", origin)
        return ""
    return origin


_PREVIEW_LABEL_ID = re.compile(r"[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*")


def preview_host_label(preview_id: str) -> str:
    """The DNS label for one preview. An underscore is not legal in a host, so it is written as a
    hyphen (`prev_aaa` → `prev-aaa`). An id that already contains a hyphen has no label: it must
    not collapse onto the underscored id."""
    if not _PREVIEW_LABEL_ID.fullmatch(str(preview_id or "")):
        return ""
    label = str(preview_id).lower().replace("_", "-")
    return label if 1 <= len(label) <= 63 else ""


def _ipv4(host: str) -> bool:
    parts = host.split(".")
    return len(parts) == 4 and all(part.isdigit() and int(part) <= 255 for part in parts)


def per_preview_origin(base: str, preview_id: str) -> str:
    """`base` with this preview's label in front of the host, so two previews are two origins.
    An IP address cannot take a label; the parent becomes localhost, which browsers resolve."""
    label = preview_host_label(preview_id)
    parts = urllib.parse.urlsplit(str(base or "").strip())
    if not label or parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    try:
        port = parts.port
    except ValueError:
        return ""
    parent = "localhost" if ":" in host or _ipv4(host) else host
    netloc = f"{label}.{parent}" + (f":{port}" if port else "")
    origin = f"{parts.scheme}://{netloc}"
    return "" if is_boss_origin(origin) else origin


def preview_origin_for(host_header: Optional[str], scheme: str = "http",
                       preview_id: Optional[str] = None) -> str:
    """Where a browser that reached BOSS at `host_header` opens previews: BOSS_PREVIEW_ORIGIN, or
    the same host on BOSS_PREVIEW_PORT. "" when neither can be said (no port, no usable host) —
    and "" when the answer would be BOSS's own origin (BOSS_PREVIEW_PORT set to the console's
    port, BOSS_PREVIEW_ORIGIN naming the console): a preview page may keep its own cookies
    (allow-same-origin) only because it never shares an origin with BOSS.

    With a `preview_id`, the origin is that preview's own host (`<label>.localhost:3001`), never
    the one host every preview used to share (BOSSAPP-947)."""
    configured = configured_preview_origin()
    if configured:
        origin = "" if is_boss_origin(configured, host_header, scheme) else configured
    else:
        port = preview_port()
        if port is None:
            return ""
        # A Host header is `name[:port]` or `[v6][:port]`, nothing else: anything more is refused.
        found = re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.\-]+)(?::\d{1,5})?", (host_header or "").strip())
        if not found:
            return ""
        hostname = found.group(1)
        origin = f"{'https' if scheme == 'https' else 'http'}://{hostname}:{port}"
        if is_boss_origin(origin, host_header, scheme):
            return ""
    if not origin:
        return ""
    return per_preview_origin(origin, preview_id) if preview_id else origin


def public_preview_url(preview_id: str, host_header: Optional[str] = None, scheme: str = "http",
                       *, settings: Optional[Settings] = None) -> str:
    """The ABSOLUTE address a person's browser (or a provider calling back) reaches this
    preview at — the preview origin, else BOSS_PREVIEW_PUBLIC_BASE — or "" when BOSS cannot
    say one. Never `app_previews.url`: that is the app's port inside the API container
    (http://127.0.0.1:19769), reachable from nowhere a browser or a webhook runs."""
    from urllib.parse import quote

    path = f"/v1/previews/{quote(str(preview_id), safe='')}/web"
    origin = preview_origin_for(host_header, scheme, preview_id)
    if origin:
        return origin + path
    base = _preview_public_base(None, settings=settings)
    return base + path if base else ""


def operator_preview_open_url(
    preview_id: str,
    *,
    public_base: Optional[str] = None,
    settings: Optional[Settings] = None,
) -> str:
    """URL a browser can open for the preview (reverse-proxied by the BOSS API).

    The preview process binds 127.0.0.1 inside the API host; only this gateway path is
    reachable from an operator browser or agent on the tailnet. When
    ``BOSS_PREVIEW_PUBLIC_BASE`` (or ``public_base``) is set to a non-loopback origin,
    returns an absolute URL; otherwise a relative gateway path.
    """
    path = f"/v1/previews/{preview_id}/web/"
    # The preview origin first: it is a separate origin even on loopback (another port).
    preview_origin = configured_preview_origin() if public_base is None else ""
    if preview_origin:
        # The configured host is the listener. The page itself is this preview's host on it.
        labeled = per_preview_origin(preview_origin, preview_id)
        return f"{labeled}{path}" if labeled else path
    base = _preview_public_base(public_base, settings=settings)
    if base:
        return f"{base}{path}"
    return path


def publicize_preview(
    record: dict,
    *,
    public_base: Optional[str] = None,
    settings: Optional[Settings] = None,
) -> dict:
    """Never hand out the preview's internal address as the primary ``url``.

    ``app_previews.url`` holds the sandbox-internal address
    (``http://127.0.0.1:43053``), reachable from the API process and from nowhere a
    browser runs. Listing that column as ``url`` is how operators and agents were
    told to open an unreachable address.

    The internal address is preserved under ``internal_url`` for diagnostics and
    for the in-process reverse proxy, which still probes the loopback port.

    When ``BOSS_PREVIEW_PUBLIC_BASE`` is set, operator-facing ``url`` / ``open_url``
    become absolute under that origin. A loopback public base is rejected.
    """
    out = dict(record)
    preview_id = out.get("id")
    internal = out.get("url")
    if internal is not None:
        out["internal_url"] = internal
    if not preview_id:
        # Still strip loopback from primary url if someone handed us a bare record.
        if _is_loopback_url(out.get("url")):
            out["url"] = None
        return out
    # Any record that ever had a live bind (or is still marked running) gets a
    # gateway open URL as the primary `url`. Failed/never-started rows with no
    # bind stay url=null so the console does not offer a dead "Open" link.
    if internal is not None or str(out.get("status") or "").lower() == "running":
        open_url = operator_preview_open_url(
            str(preview_id), public_base=public_base, settings=settings
        )
        out["open_url"] = open_url
        out["url"] = open_url
    # Hard invariant: primary operator URL must never be loopback, even if a
    # non-gateway absolute slipped into the DB column without publicize rewrite.
    if _is_loopback_url(out.get("url")):
        open_url = operator_preview_open_url(
            str(preview_id), public_base=public_base, settings=settings
        )
        out["open_url"] = open_url
        out["url"] = open_url
    return out


FIXTURE_MODE = "fixture"

FIXTURE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>BOSS preview fixture</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 36rem; margin: 3rem auto; padding: 0 1rem; }
    .badge { display: inline-block; border: 1px solid #888; border-radius: 999px; padding: 2px 10px; font-size: 12px; }
  </style>
</head>
<body>
  <p class="badge">fixture — not a sandboxed app</p>
  <h1>Preview View path is live</h1>
  <p>This page is served by the BOSS API gateway at <code>/v1/previews/{preview_id}/web/</code>.
     It is a no-spend fixture so operators can prove View HTML without a microVM rootfs.</p>
  <p data-testid="preview-fixture">ok</p>
</body>
</html>
"""


def create_fixture_preview(
    engine,
    settings: Settings,
    *,
    project_id: str,
    actor: str,
    ttl_minutes: int = 60,
) -> dict:
    """No-spend running preview that serves fixture HTML through the gateway.

    Does not clone a repo, start a process, or claim a microVM. Status is
    ``running`` with ``mode=fixture`` so View HTML can be proven while sandbox
    claims stay frozen. Never advertised as a real app preview.
    """
    preview_id = make_id("prev")
    ttl = max(5, min(int(ttl_minutes), 180))
    expires = datetime.now(timezone.utc) + timedelta(minutes=ttl)
    with begin(engine) as connection:
        connection.execute(
            text(
                """
                INSERT INTO app_previews (
                    id, project_id, run_id, repo, branch, command, port, url,
                    mode, substrate, status, error, expires_at
                )
                VALUES (
                    :id, :project_id, NULL, NULL, NULL, 'fixture', NULL, NULL,
                    :mode, 'preview_host', 'running',
                    'fixture — not a sandboxed app', :expires
                )
                """
            ),
            {
                "id": preview_id,
                "project_id": project_id,
                "mode": FIXTURE_MODE,
                "expires": expires,
            },
        )
        emit_event(
            connection,
            project_id,
            "preview.fixture_started",
            actor,
            "app_preview",
            preview_id,
            {"mode": FIXTURE_MODE, "ttl_minutes": ttl, "simulated": True},
        )
        row = connection.execute(
            text("SELECT * FROM app_previews WHERE id = :id"),
            {"id": preview_id},
        ).mappings().first()
    record = publicize_preview(dict(row), settings=settings)
    record["fixture"] = True
    record["simulated"] = True
    return record


def fixture_html(preview_id: str) -> bytes:
    return FIXTURE_HTML.replace("{preview_id}", html.escape(preview_id)).encode("utf-8")


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def app_preview_port() -> int:
    """A free port for a PREVIEW's app, from BOSS_PREVIEW_PORTS (default 19000-19999). Previews live in
    their own range so the sandbox fence can refuse it to every build (a build reaches another
    app's preview only through the link gateway, F5 §5.4) and the link gateway can refuse
    anything outside it as an upstream. Falls back to any free port only if the range is full."""
    import random

    from ..app_links.service import preview_ports

    pool = preview_ports()
    span = pool.high - pool.low + 1
    start = random.randrange(span)
    for i in range(span):
        port = pool.low + (start + i) % span
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError:
                continue
        return port
    logger.warning("BOSS_PREVIEW_PORTS is full; this preview takes an ephemeral port")
    return _free_port()


def preview_link_environment(engine, *, project_id: str, run_id: Optional[str], preview_id: str,
                             expires_at, rotate: bool, app_env=None) -> dict[str, str]:
    """What cross-app links add to a preview (F5 §5.3): as a consumer, BOSS_LINK_<ALIAS>_* and
    this preview's link pass; as a provider, BOSS_TEST_USERS (rotated on a NEW preview). Never
    fails the preview: a link that cannot be resolved is logged by name and left out. Also the
    app's own environment (`app_env`, a preview_app_environment; links win on a name clash)."""
    if app_env is None:
        app_env = preview_app_environment(engine, project_id=project_id, run_id=run_id,
                                          preview_id=preview_id)
    try:
        from ..app_links import service as _links

        with begin(engine) as c:
            env = _links.workload_environment(c, project_id=project_id, run_id=run_id, env="preview",
                                              consumer_kind="preview", consumer_id=preview_id,
                                              expires_at=expires_at, rotate=rotate)
    except Exception as exc:  # noqa: BLE001
        logger.warning("preview %s starts without its link environment (%s)", preview_id, type(exc).__name__)
        return dict(app_env.values)
    if env:
        logger.info("preview %s gets %s", preview_id, ", ".join(sorted(env)))
    return {**app_env.values, **env}


def _read_log(log_path: str) -> str:
    try:
        return Path(log_path).read_text(errors="ignore")
    except OSError:
        return ""


def _app_dir_of_plan(workdir: Path, plan: Optional["AppRun"]) -> Path:
    rel = "."
    if plan is not None:
        if plan.declared_in:
            rel = plan.declared_in
        elif plan.entry and plan.entry[0] in ("node", "static", "java") and plan.entry[1]:
            rel = plan.entry[1]
    return workdir if rel in ("", ".") else workdir / rel


def app_dir_of(workdir: Path, changed: Optional[list[str]] = None, *,
               app_map: Any = None, require_map: bool = False) -> Path:
    """The directory of the app a runner starts (where its .env.example and boss.deploy.yaml
    live): the stored App Map's `root_path` when supplied (never falling back to root for a
    subfolder app), else the declared command's directory, a resolved Node/static app's, else
    the root (refusing when `require_map=True`)."""
    from . import app_map as _app_map

    entry = _app_map.coerce_entry(app_map)
    if entry is not None:
        return entry.resolved_dir(workdir)
    if require_map:
        res = _app_map.resolve_for_stage(workdir, require_map=True)
        if res.path is None:
            raise _app_map.AppMapRequiredError(res.refusal or _app_map.NO_MAP_REFUSAL,
                                               candidates=list(res.candidates))
        return res.path
    try:
        plan = how_app_runs(workdir, changed)
    except Exception:  # noqa: BLE001 — an ambiguous repo is the launcher's to report
        plan = None
    return _app_dir_of_plan(workdir, plan)


def record_demo_logins(engine, preview_id: str, app_env) -> list[str]:
    """Name, on the preview's row, the demo logins it signs in with (run_env.RunEnvironment.shown:
    a demo/seed password BOSS generated), so its card can say where the reviewer reads the
    password (the app's Setup › Demo logins). Names only. Never fails the preview."""
    names = list(getattr(app_env, "shown", None) or [])
    if not names:
        return []
    try:
        with begin(engine) as c:
            c.execute(text("UPDATE app_previews SET demo_logins = CAST(:d AS JSONB) WHERE id = :id"),
                      {"id": preview_id, "d": json.dumps(names)})
    except Exception as exc:  # noqa: BLE001
        logger.warning("preview %s: demo logins not recorded (%s)", preview_id, type(exc).__name__)
    return names


def preview_app_environment(engine, *, project_id: str, run_id: Optional[str], preview_id: str,
                            app_dir: Optional[Path] = None):
    """What the app declares, resolved for a preview (oidc_provider.app_sign_in.
    preview_run_environment, run_env's rule): its `preview` secrets (never live), a FRESH value
    for each secret BOSS generates, APP_BASE_URL, and its Sign in with BOSS redirect URI. Never
    fails the preview: an error is logged by kind and the app's own files still count."""
    from ..templates.run_env import needs_from_app_dir, resolve

    try:
        from ..oidc_provider.app_sign_in import preview_run_environment

        with begin(engine) as c:
            env = preview_run_environment(c, project_id=project_id, run_id=run_id,
                                          preview_id=preview_id, app_dir=app_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("preview %s starts without its app secrets (%s)", preview_id, type(exc).__name__)
        env = resolve(needs_from_app_dir(app_dir), purpose="preview")
    # The preview's own database (provision_preview_database, keyed by the preview id) wins over
    # "listed/unset", as the build's does in its proof.
    env.supply(_build_services_env(owned_process.Owner("preview", preview_id)))
    if env.values:
        logger.info("preview %s gets %s", preview_id, ", ".join(sorted(env.values)))
    return env


def _low_priority(command: list[str]) -> list[str]:
    """Run a preview build at LOW CPU/IO priority.

    The diagnosis this docstring used to carry — `npm install` + `vite build` run inside the api
    container and at normal priority starve it into returning 404s ("Reconnecting to the control
    plane") — was RIGHT, and was applied to preview builds only. The code agent and the sandbox
    do the same work for far longer and were never given the same treatment.

    So the rule moved to services/scheduling.py and all three call it. This wrapper stays because
    it is the name the preview paths already use.
    """
    return low_priority(command)


# Single source of truth for "which python file starts this app". Kept as one constant because
# the host path (_detect_command) and the container path (_generate_dockerfile) MUST agree --
# they previously carried separate copies of this tuple, and an app whose entrypoint was named
# serve.py failed to launch in both while the test fallback reported a misleading 'verified'.
_PY_ENTRYPOINTS = ("server.py", "serve.py", "app.py", "wsgi.py", "main.py")
# Directories a static build drops its index.html into, in priority order ("." = repo root).
_STATIC_DIRS = (".", "web", "public", "dist", "site", "static")
# Basename prefixes that SUGGEST a Python entrypoint. A suggestion only: see
# python_source_is_program for why a name is never enough on its own.
_PY_ENTRY_PREFIXES = ("serve", "server", "app", "main", "wsgi")

# Calls that construct or start an HTTP server/app object. Matched on the called name's last
# component, so `http.server.ThreadingHTTPServer(...)` and `ThreadingHTTPServer(...)` both count.
_PY_SERVER_CALLS = frozenset({
    "Flask", "FastAPI", "Starlette", "Quart", "Sanic", "Bottle", "Application",
    "HTTPServer", "ThreadingHTTPServer", "TCPServer", "ThreadingTCPServer",
    "make_server", "serve_forever", "run_app", "run_simple",
})


def _called_name(node) -> str:
    import ast
    func = node.func if isinstance(node, ast.Call) else None
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def python_source_is_program(source: str) -> bool:
    """True when running this file as a script would DO something, not merely define things.

    WHY. lead_triage_core/approvals.py was previewed as the Lead Triage Inbox app (boss-1,
    crun_3e370c114b95425d8a7c, PR paramg/boss-sandbox#218) because its name starts with "app".
    It is a library module: imports, dataclasses, functions — and relative imports, so running
    it as `python3 lead_triage_core/approvals.py` died at once with "ImportError: attempted
    relative import with no known parent package". The preview waited for a port that nothing
    would ever open and reported a timeout, twice.

    A name says what a file is CALLED. Whether it is a program is in its body: an
    `if __name__ == "__main__":` block, a top-level call that runs something (`app.run()`,
    `serve()`, `print(...)`), or construction of a known server/app object (`Flask(__name__)`,
    `ThreadingHTTPServer(...)`). A module of definitions is none of those, whatever its name.

    A file that does not parse is judged by the `__main__` guard alone, textually — a syntax
    error is the build's problem to report, not a reason to stop recognising its entrypoint.
    """
    import ast
    try:
        tree = ast.parse(source or "")
    except (SyntaxError, ValueError):
        return bool(re.search(r"""__name__\s*==\s*['"]__main__['"]""", source or ""))
    for node in tree.body:
        if isinstance(node, ast.If):
            test = node.test
            if (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                    and test.left.id == "__name__"):
                return True
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(
                getattr(node, "value", None), ast.Call):
            if _called_name(node.value) in _PY_SERVER_CALLS:
                return True
    return False


def python_source_has_main_guard(source: str) -> bool:
    """True when the file has a top-level `if __name__ == "__main__":` block."""
    import ast
    try:
        tree = ast.parse(source or "")
    except (SyntaxError, ValueError):
        return bool(re.search(r"""__name__\s*==\s*['"]__main__['"]""", source or ""))
    return any(isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
               and isinstance(n.test.left, ast.Name) and n.test.left.id == "__name__"
               for n in tree.body)


def python_source_has_run_path(source: str) -> bool:
    """PE-K (BOSSAPP-789): True when running the file actually executes a server/run path.

    Building an app object (`app = FastAPI()` or `app = Flask(__name__)`) at import time is NOT
    serving — running `python3 app.py` on such a file exits 0 with an empty log. Require a real
    run path (`if __name__ == '__main__'`, `uvicorn.run`, `.run(`, `serve_forever`, `run_app`,
    or `HTTPServer`/`ThreadingHTTPServer` instantiation + serve) before ranking as a server.
    """
    import ast

    try:
        tree = ast.parse(source or "")
    except (SyntaxError, ValueError):
        return bool(re.search(r"""__name__\s*==\s*['"]__main__['"]""", source or ""))
    if python_source_has_main_guard(source):
        return True
    _RUN_CALLS = frozenset({
        "run", "serve_forever", "run_app", "run_simple", "start_server", "serve",
    })
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and _called_name(sub) in _RUN_CALLS:
                return True
    return False


def python_entry_strength(source: str) -> int:
    """How surely a program is an app: 0 serves HTTP with a run path, 1 has a __main__ block,
    2 merely calls or builds an app object without serving.

    python_source_is_program counts ANY top-level call, so a config module app_settings.py that
    runs load_dotenv() is "a program" — and in changed-list order it beat the server.py the same
    build wrote. Being a program qualifies a candidate; this ranks the qualified ones.
    """
    if python_source_serves(source) and python_source_has_run_path(source):
        return 0
    return 1 if python_source_has_main_guard(source) else 2


def python_source_serves(source: str) -> bool:
    """True when RUNNING this file would construct or start an HTTP server/app object.

    Reachable from what runs, not merely present. This walked the whole file, so a CLI whose
    `serve` subcommand handler built a ThreadingHTTPServer counted as a server; the serve proof
    then ran it bare, argparse exited 2 with its usage line, and a CLI build was blocked by a
    gate nothing may ship past (second review of f16b5d4). Code that runs is the module's
    top-level statements (its `__main__` block included) plus every top-level function or class
    they call BY NAME, followed transitively. A handler reached only through `args.func(args)`
    or a subcommand table is not reached, and that is the point: a bare start never runs it.
    """
    import ast
    try:
        tree = ast.parse(source or "")
    except (SyntaxError, ValueError):
        return False
    _defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    defined = {n.name: n for n in tree.body if isinstance(n, _defs)}
    pending = [n for n in tree.body if not isinstance(n, _defs)]
    entered: set[str] = set()
    while pending:
        for node in ast.walk(pending.pop()):
            if not isinstance(node, ast.Call):
                continue
            if _called_name(node) in _PY_SERVER_CALLS:
                return True
            func = node.func
            if isinstance(func, ast.Name) and func.id in defined and func.id not in entered:
                entered.add(func.id)
                pending.append(defined[func.id])
    return False


def _read_py(workdir: Path, rel: str) -> Optional[str]:
    try:
        return (workdir / rel).read_text(errors="ignore")
    except OSError:
        return None


def _is_py_test_path(rel: str) -> bool:
    p = "/" + rel.replace("\\", "/").lower()
    base = p.rsplit("/", 1)[-1]
    return (any(seg in p for seg in ("/tests/", "/test/", "/e2e/"))
            or base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py")


def python_entry_invocation(workdir: Path, rel: str) -> tuple[str, list[str]]:
    """(directory to run from, argv) for ONE Python entry file. The only place that decides it.

    A module inside a package (its directory holds __init__.py) is run as
    `python3 -m pkg.module` from the directory ABOVE the outermost package, which is what makes
    its relative imports resolve. `python3 pkg/module.py` puts pkg/ itself on sys.path with no
    parent package, and any `from .x import y` in it dies with "attempted relative import with
    no known parent package" — the error the Lead Triage Inbox preview hit (crun_3e370c11).
    A file that is not in a package runs as a plain script, exactly as before.
    """
    rel = rel.strip()
    if rel.startswith("./"):
        rel = rel[2:]
    path = Path(rel)
    parts = list(path.parent.parts)
    pkg_start = len(parts)
    while pkg_start > 0 and (workdir.joinpath(*parts[:pkg_start]) / "__init__.py").is_file():
        pkg_start -= 1
    if pkg_start == len(parts):
        return ".", ["python3", rel]
    module = ".".join(parts[pkg_start:] + [path.stem])
    run_dir = str(Path(*parts[:pkg_start])) if pkg_start else "."
    return run_dir, ["python3", "-m", module]



# The file a build writes to say WHICH app it produced, as "<kind>:<value>" (e.g.
# "py:serve_scorecard.py", "node:bugbox", "static:web-nqueens"). See declare_app_entry.
DECLARED_APP_FILE = "boss.preview.app"


def declare_app_entry(paths, read=None) -> Optional[str]:
    """The app entry a build produced, derived ONLY from the files that build wrote.

    WHY THIS EXISTS — the fix for a bug fixed five times.

    Every previous fix taught resolve_app_entry one more repo shape, and the next shape broke
    it again: a task that added serve_nqueens.py previewed SUDOKU (PR #62); a task that wrote
    bugbox/ previewed the repo root (PR #161); a Python task previewed a vite root that had no
    entry module. The constant is not the shapes, it is that the preview RE-DERIVES a fact the
    build already knew, from a repository that has accumulated one more app on every run — nine
    runnable apps by the time the interview-scorecard build ran, ten by the next.

    The signal is strongest at build time and decays afterwards. So the decision is made once,
    here, against this run's OWN files, and committed to the branch. Later previews read it
    instead of guessing, and no amount of accumulation in the repository can mislead them.

    Returns None when this run's files do not clearly identify one app — a build that touched
    only tests or docs, or one that somehow produced two servers. None means "say nothing and
    let the existing resolver try", never "guess".
    """
    # Contents known means programs can be told from modules (python_source_is_program); a
    # caller with only paths gets the older name-only rule rather than nothing.
    contents_known = read is not None
    read = read or (lambda _p: "")
    owned = [str(p).strip().lstrip("./") for p in (paths or []) if str(p).strip()]

    def _dir_of(path: str) -> str:
        head, _, _tail = path.rpartition("/")
        return head or "."

    # A server this run wrote outranks static assets the same run wrote: serving an app's
    # index.html without its API is a page that loads and does nothing.
    node_dirs, py_entries, static_dirs = [], [], []
    for path in owned:
        name = path.rpartition("/")[2]
        if name == "package.json":
            try:
                scripts = (json.loads(read(path) or "{}") or {}).get("scripts") or {}
            except (ValueError, TypeError):
                scripts = {}
            if str(scripts.get("start") or "").strip():
                node_dirs.append(_dir_of(path))
        elif name.endswith(".py") and contents_known:
            # WITH THE SOURCE IN HAND, A NAME IS NOT THE TEST. A module that only defines things
            # is never the app (approvals.py, crun_3e370c11), and a server that lives inside its
            # package — lead_triage_core/server.py — is, even though it is not at the root.
            # A non-root file must both be a program and construct a server: that is what keeps
            # `myapp/server_helpers.py` from being declared on a prefix match.
            if _is_py_test_path(path):
                continue
            source = read(path) or ""
            if not python_source_is_program(source):
                continue
            if "/" not in path and (name in _PY_ENTRYPOINTS or name.startswith(("serve", "server"))):
                py_entries.append(path)
            elif python_source_serves(source):
                py_entries.append(path)
        elif "/" not in path and name.endswith(".py") and (
            name in _PY_ENTRYPOINTS or name.startswith(("serve", "server"))
        ):
            # ROOT LEVEL ONLY, matching resolve_app_entry's own scope. Without this, an ordinary
            # module like `myapp/server_helpers.py` reads as an entrypoint on a prefix match and
            # gets declared as the app — a wrong declaration is worse than none, because every
            # later preview trusts it instead of falling back to detection.
            py_entries.append(path)
        elif name == "index.html":
            static_dirs.append(_dir_of(path))

    for kind, found in (("node", node_dirs), ("py", py_entries), ("static", static_dirs)):
        unique = sorted(set(found))
        if not unique:
            continue
        # Two servers from one build is not a thing this can name. Stay silent rather than
        # commit a declaration that sends every future preview to the wrong one.
        if len(unique) > 1:
            return None
        return f"{kind}:{unique[0]}"
    return None


# The file in which a BUILD states how to run what it built: one shell command that starts
# the app and serves HTTP on $PORT. Equivalent: `"boss": {"preview": {"command": ...}}` in a
# package.json. The command runs from the directory holding the declaration.
RUN_DECLARATION_FILE = "boss.preview.command"


def _strip_cd_into_itself(directory: Path, command: str) -> str:
    """A declared command runs FROM the directory that declares it. One written for the
    repository root (`cd helpdesk-ai && npm …`, in helpdesk-ai/boss.preview.command) failed
    `can't cd to helpdesk-ai` and the app read as not serving (crun_cb6e15f4). A leading cd into
    the declaring directory itself, which does not exist inside it, is dropped."""
    import re as _re

    m = _re.match(r"\s*cd\s+(?:\./)?([\w.\-]+)/?\s*&&\s*(.+)$", command, _re.S)
    if m and m.group(1) == directory.name and not (directory / m.group(1)).exists():
        return m.group(2).strip()
    return command


def _declared_command_in(directory: Path) -> Optional[str]:
    """The run command declared in ONE directory, from either form, or None."""
    report = directory / "boss.preview.report"
    if report.is_file():
        from .report_preview import report_path

        example = ('write it as {"path": "report.html", "prepare": "<command that writes '
                   'report.html>"}')
        try:
            config = json.loads(report.read_text(errors="replace"))
        except ValueError as error:
            raise ValueError(f"boss.preview.report is not valid JSON ({error}); {example}") from None
        if not isinstance(config, dict) or not isinstance(config.get("path"), str):
            raise ValueError(f"boss.preview.report has no HTML path; {example}")
        prepare = config.get("prepare", "")
        if not isinstance(prepare, str):
            raise ValueError(f"boss.preview.report's prepare must be one shell command; {example}")
        report_path(directory, config["path"])
        source = Path(__file__).with_name("report_preview.py").read_text()
        return shlex.join(["python3", "-c", source, config["path"], "--prepare", prepare])
    hint = directory / RUN_DECLARATION_FILE
    if hint.is_file():
        command = hint.read_text(errors="ignore").strip()
        if command:
            return _strip_cd_into_itself(directory, command)
    package = directory / "package.json"
    if package.is_file():
        try:
            payload = json.loads(package.read_text()) or {}
        except (OSError, ValueError):
            payload = {}
        configured = ((payload.get("boss") or {}).get("preview") or {}).get("command") \
            if isinstance(payload, dict) else None
        if isinstance(configured, str) and configured.strip():
            return _strip_cd_into_itself(directory, configured.strip())
    return None


def find_run_declaration(workdir: Path, changed: Optional[list[str]] = None
                         ) -> Optional[tuple[str, str]]:
    """(directory, command) the build DECLARED for running its app, or None.

    WHY THIS OUTRANKS EVERY RULE IN resolve_app_entry. That function has been patched once per
    incident — Sudoku for N-Queens (PR #62), the repo root for BugBox, a vite root with no
    entry, and lead_triage_core/approvals.py for the Lead Triage Inbox (crun_3e370c11) — because
    it infers at preview time a fact only the build knows. The implement stage is now required
    to write this declaration, and the build proves it serves (prove_app_serves) before the run
    can pass, so the preview runs a command that is already known to work.

    Only a declaration THIS lineage wrote counts when the lineage is known: a shared repo
    accumulates apps, and a declaration another app left at the root must not hijack this one.
    With no lineage at all (changed is None or empty) a root declaration is honoured, as it
    always was.
    """
    owned = [str(c).strip() for c in (changed or []) if str(c).strip()]
    for rel in owned:
        name = rel.rsplit("/", 1)[-1]
        if name not in (RUN_DECLARATION_FILE, "boss.preview.report", "package.json"):
            continue
        rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else "."
        directory = workdir if rel_dir == "." else workdir / rel_dir
        command = _declared_command_in(directory)
        if command:
            return rel_dir, command
    if not owned:
        command = _declared_command_in(workdir)
        if command:
            return ".", command
    return None


_INSTALLS = re.compile(r"\b(npm\s+(install|ci|i)\b|pnpm\s+(install|i)\b|yarn(\s+install)?\s*(&&|$))")


_BUILDS_NEXT = re.compile(r"\bnext\s+build\b|\b(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b")
_RUNS_START_SCRIPT = re.compile(r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?start\b")
_NEXT_START = re.compile(r"\bnext\s+start\b")
#: A virtualenv interpreter the command names, relative to where it runs (`.venv/bin/python`,
#: `api/.venv/bin/uvicorn`). Plain path characters only: it is put back into a shell command.
_VENV_BIN = re.compile(r"(?:^|[\s;&|(\"'])(?:\./)?((?:[\w.\-]+/)*\.?venv)/bin/[\w.\-]+")
_MAKES_VENV = re.compile(r"-m\s+venv\b|\bvirtualenv\b|\buv\s+venv\b")
#: A leading `cd <dir> &&` or `cd <dir>;`, the directory bare or quoted.
_LEADING_CD = re.compile(r"""\s*cd\s+(?:'([^']*)'|"([^"]*)"|([^\s;&|'"]+))\s*(?:&&|;)\s*(.+)$""", re.S)
_PLAIN_PATH = re.compile(r"^[\w.\-/]+$")
#: Written into a virtualenv only once its requirements installed: a venv a failed install left
#: behind is installed into again on the next start, never trusted as ready.
VENV_READY_MARKER = ".boss-deps-installed"
#: A Python program at a command position (`python3 -m app.main`, `uvicorn app:app`,
#: `exec gunicorn …`): the start runs Python, so the directory's Python dependencies are its own.
_RUNS_PYTHON = re.compile(
    r"(?:^|[\s;&|(])(?:exec\s+)?(?:python(?:3(?:\.\d+)?)?|uvicorn|gunicorn|hypercorn|flask|"
    r"streamlit|daphne|waitress-serve)(?=\s|$)")
#: The command installs Python dependencies itself.
_INSTALLS_PYTHON = re.compile(r"\bpip3?\s+install\b|\buv\s+(?:pip|sync)\b|\bpoetry\s+install\b")
#: Where BOSS puts the dependencies of a Python start that names no virtualenv of its own.
PREVIEW_VENV = ".venv"


def python_deps_install(directory: Path) -> Optional[str]:
    """The pip arguments that install the Python dependencies `directory` declares, or None.

    requirements.txt first; else an installable project (pyproject.toml with a [project],
    [build-system] or [tool.poetry] table, or setup.py). A pyproject.toml holding only tool
    settings (ruff, pytest) declares nothing to install.
    """
    if (directory / "requirements.txt").is_file():
        return "-r requirements.txt"
    try:
        pyproject = (directory / "pyproject.toml").read_text(errors="ignore")
    except OSError:
        pyproject = ""
    if re.search(r"(?m)^\[(?:project|build-system|tool\.poetry)\]", pyproject) \
            or (directory / "setup.py").is_file():
        return "."
    return None


def python_env_steps(directory: Path) -> list[str]:
    """Steps that give a Python start the dependencies `directory` declares, or [].

    THE CLASS (2027-01-01): a FastAPI app declared `python3 -m app.main` beside its
    requirements.txt and a stub package.json. The recipe ran `npm install` for the stub and
    nothing for Python, and every preview died on `No module named 'prometheus_client'`. Only
    a command that NAMED a venv (`.venv/bin/python`) ever had its requirements installed; a
    bare `python3`/`uvicorn`/`gunicorn` start relied on whatever the host happened to hold.

    Now a Python start whose directory declares dependencies gets them in an isolated
    `.venv` (with the host's site packages visible, so what the image ships still imports),
    ready only once the install succeeded (VENV_READY_MARKER), and the command runs with that
    venv's bin first on PATH, so its `python3`, `uvicorn`, … are the venv's.
    """
    args = python_deps_install(directory)
    if args is None:
        return []
    v, marker = shlex.quote(PREVIEW_VENV), shlex.quote(f"{PREVIEW_VENV}/{VENV_READY_MARKER}")
    pip = f"{v}/bin/python -m pip install --quiet --disable-pip-version-check"
    return [f"{{ [ -f {marker} ] || {{ python3 -m venv --system-site-packages {v} && "
            f"{pip} {args} && touch {marker}; }}; }}",
            f'VIRTUAL_ENV="$PWD/{PREVIEW_VENV}" && PATH="$PWD/{PREVIEW_VENV}/bin:$PATH" && '
            f"export VIRTUAL_ENV PATH"]


def _manifest(directory: Path) -> dict:
    try:
        payload = json.loads((directory / "package.json").read_text())
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _plain_rel(value: str) -> Optional[str]:
    """`value` as a relative path of plain characters inside the tree, or None."""
    rel = value.strip().rstrip("/")
    if rel.startswith("./"):
        rel = rel[2:]
    if not rel or not _PLAIN_PATH.match(rel) or rel.startswith("/") \
            or any(part in ("", "..") for part in rel.split("/")):
        return None
    return rel


def node_package_manager(directory: Path) -> str:
    """"pnpm", "yarn" or "npm": what the app's lockfile says installs it."""
    if (directory / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (directory / "yarn.lock").is_file():
        return "yarn"
    return "npm"


def _node_install(manager: str) -> str:
    """The install for `manager`, devDependencies included (BOSS's image sets
    NODE_ENV=production). Without that manager on the host, npm installs from package.json."""
    if manager == "npm":
        return NPM_INSTALL_CMD
    return (f"if command -v {manager} >/dev/null 2>&1; then NODE_ENV=development {manager} "
            f"install; else {NPM_INSTALL_CMD}; fi")


def _node_build(manager: str, has_script: bool) -> str:
    if not has_script:
        return "npx next build"
    if manager == "npm":
        return "npm run build"
    return (f"if command -v {manager} >/dev/null 2>&1; then {manager} run build; "
            f"else npm run build; fi")


def start_recipe(directory: Path, command: str) -> str:
    """THE ONE START RECIPE: `command` with what it needs to start from a FRESH tree in front.

    The app-start proof runs in a copy of the build's workspace, where the agent's `.venv`,
    `node_modules` and `.next` already exist; a preview runs from a clone of the branch, where
    none of them does (they are ignored by git). So a command the proof passed failed every
    preview: CSV Quality Desk declared `.venv/bin/python app.py` ("No such file or directory"),
    and Recipe Box ran `next start` with no production build ("Could not find a production
    build in the '.next' directory") — ENT-CONC-01. Every runner that starts an app from a
    command it did not compose itself (a declaration, a Procfile) goes through here, the proof
    and the preview alike, so both start the same way:

      * a Node app's dependencies, with the package manager its lockfile names, unless the
        command installs them;
      * a Next.js production start (`next start`, directly or through the start script) its
        build, when neither the command nor the start script builds and `.next/BUILD_ID` is
        not there;
      * a Python virtualenv the command names (`.venv/bin/python`, `api/.venv/bin/python`) and
        the requirements beside it, until an install into it has succeeded (VENV_READY_MARKER).
      * a Python start that names no venv (`python3 -m app.main`, `uvicorn …`) the
        dependencies its directory declares, in a `.venv` put first on PATH (python_env_steps)
        — whether or not a package.json sits beside it.

    THE COMMAND STAYS ONE COMMAND: the steps run first, joined with &&, and the command runs
    as written inside `{ …\\n}`, so a failed install stops the start and the command's own
    `&`, `||` and `;` mean what they meant.
    """
    lead = _LEADING_CD.match(command)
    if lead:
        rel = _plain_rel(next(g for g in lead.groups()[:3] if g is not None))
        if rel and (directory / rel).is_dir():
            rest = start_recipe(directory / rel, lead.group(4).strip())
            return f"cd {shlex.quote(rel)} && {rest}"
    steps: list[str] = []
    if (directory / "package.json").is_file():
        manifest = _manifest(directory)
        scripts = manifest.get("scripts") if isinstance(manifest.get("scripts"), dict) else {}
        deps = {**(manifest.get("dependencies") or {}), **(manifest.get("devDependencies") or {})}
        manager = node_package_manager(directory)
        # A Python start beside a package.json with nothing to install (a stub, scripts only)
        # gets no npm install: that manifest is not what this app needs prepared.
        stub_beside_python = bool(_RUNS_PYTHON.search(command)) and not (
            deps or manifest.get("optionalDependencies") or manifest.get("workspaces"))
        if not stub_beside_python and not _INSTALLS.search(command):
            steps.append(_node_install(manager))
        start_script = str(scripts.get("start") or "")
        through_script = bool(_RUNS_START_SCRIPT.search(command))
        starts_next = bool(_NEXT_START.search(command)) or (
            through_script and bool(_NEXT_START.search(start_script)))
        builds = bool(_BUILDS_NEXT.search(command)) or (
            through_script and bool(_BUILDS_NEXT.search(start_script)))
        if "next" in deps and starts_next and not builds:
            steps.append(f"{{ [ -f .next/BUILD_ID ] || "
                         f"{_node_build(manager, bool(scripts.get('build')))}; }}")
    names_venv = bool(_VENV_BIN.search(command))
    if not names_venv and _RUNS_PYTHON.search(command) and not _MAKES_VENV.search(command) \
            and not _INSTALLS_PYTHON.search(command):
        steps.extend(python_env_steps(directory))
    if not _MAKES_VENV.search(command):
        seen: set[str] = set()
        for found in _VENV_BIN.finditer(command):
            venv = _plain_rel(found.group(1))
            if not venv or venv in seen:
                continue
            seen.add(venv)
            home = venv.rsplit("/", 1)[0] if "/" in venv else ""
            base = directory / home if home else directory
            if home and not base.is_dir():
                continue
            prefix = f"{home}/" if home else ""
            v, marker = shlex.quote(venv), shlex.quote(f"{venv}/{VENV_READY_MARKER}")
            pip = f"{v}/bin/python -m pip install --quiet --disable-pip-version-check"
            if (base / "requirements.txt").is_file():
                install = f" && {pip} -r {shlex.quote(prefix + 'requirements.txt')}"
            elif (base / "pyproject.toml").is_file():
                install = f" && {pip} {shlex.quote(prefix or '.')}"
            else:
                install = ""
            steps.append(f"{{ [ -f {marker} ] || {{ python3 -m venv {v}{install} && "
                         f"touch {marker}; }}; }}")
    if not steps:
        return command
    return " && ".join(steps) + " && {\n" + command + "\n}"


def run_declared_command(rel_dir: str, command: str,
                         workdir: Optional[Path] = None) -> list[str]:
    """The argv for a declared command, run from the directory that declared it.

    PREPARED THE SAME WAY AS EVERY OTHER RUN (start_recipe). A declared command is proven by
    the build in the agent's workspace, where `node_modules` already exists, and then run by a
    preview from a fresh clone, where it does not. docs-freshness-board declared `npm run build
    && node server/dist/index.js`, passed its proof, and every preview of it died on "tsc: not
    found" (2026-10-03); CSV Quality Desk and Recipe Box the same way on a missing venv and a
    missing Next.js build (ENT-CONC-01).
    """
    base = workdir if rel_dir in ("", ".") or workdir is None else workdir / rel_dir
    if workdir is not None:
        command = start_recipe(base, command)
    if rel_dir in ("", "."):
        return ["sh", "-lc", command]
    return ["sh", "-lc", f"cd {shlex.quote(rel_dir)} && {command}"]


def parse_declared_app(text: str) -> Optional[tuple[str, str]]:
    """Read back what declare_app_entry wrote. Unknown kinds are ignored, not trusted."""
    kind, sep, value = (text or "").strip().partition(":")
    if not sep or kind not in {"node", "py", "static"} or not value.strip():
        return None
    return kind, value.strip()


class AmbiguousAppError(RuntimeError):
    """The repo holds several runnable apps and this task gave no signal which one is its own.

    Raised rather than guessed. The previous behaviour returned the first convention match,
    which showed an operator an application their task never touched — and in a repo shared
    across customers, another tenant's app entirely.
    """

    def __init__(self, candidates: list[str]) -> None:
        self.candidates = candidates
        super().__init__(
            "cannot tell which app this task built: the repository contains "
            f"{len(candidates)} runnable apps ({', '.join(candidates)}) and the run recorded "
            "no implementation files identifying one. Refusing to preview an arbitrary app. "
            "Retry the task so it records what it built, or add a boss.preview.command file."
        )


# The branch a run was built ON is the app it changes.
_WORK_BRANCH = re.compile(r"^boss/code/(crun_[a-z0-9]+)$", re.IGNORECASE)


def app_root_run_id(engine, run: dict) -> Optional[str]:
    """The run that ESTABLISHED this app, following every link BOSS records.

    Lineage was read from root_run_id and deferred_from_run only. Work started as its own task
    on an existing app's branch -- which is what "change this app" and every follow-up build
    does -- records neither: it records `spec.base_branch = boss/code/<run>`. So its file list
    was just the files that attempt happened to touch.

    For "Official bugbox - honest verify + JTBD e2e" that was the verification and e2e files.
    No index.html among them, so resolve_app_entry fell through to repo conventions and picked
    the repo ROOT, whose package.json has a `preview` script and no app to preview: rollup had
    no entry module to load and the preview timed out. The app it should have served --
    bugbox/, with its own index.html and server -- was never considered.

    The branch is the link. Walking it makes every attempt at an app resolve to the same app,
    for every stack, which is the property the three earlier fixes to this file were each
    reaching for one case at a time.
    """
    seen: set[str] = set()
    current = run
    for _ in range(10):                       # a cycle here would hang the preview
        fctx = current.get("finalize_ctx") or {}
        run_id = current.get("id")
        if run_id in seen:
            break
        if run_id:
            seen.add(run_id)
        root = fctx.get("root_run_id")
        if root and root != run_id:
            nxt = root
        else:
            spec = current.get("spec") or {}
            base = spec.get("base_branch") or ""
            matched = _WORK_BRANCH.match(str(base))
            nxt = matched.group(1) if matched else None
            if nxt == run_id:
                nxt = None
        if not nxt:
            return run_id
        with begin(engine) as c:
            row = c.execute(
                text("SELECT id, spec, finalize_ctx FROM code_task_runs WHERE id=:i"),
                {"i": nxt},
            ).mappings().first()
        if not row:
            # The branch names a run that no longer exists; this run is as far back as we go.
            return run_id
        current = dict(row)
    return current.get("id")


def lineage_impl_files(engine, run: dict) -> list[str]:
    """Every implementation file THIS TASK'S LINEAGE has written, newest attempt first.

    `state.impl_files` is per-ATTEMPT. On a repair it holds only the touched-up files — for
    crun_9b8e732b that was ["README.md", "nqueens_core/levels.py"], with no trace of the
    web-nqueens/ app the task exists to build. resolve_app_entry then finds no index.html
    among them and falls back to the repo-wide serve.py, so the preview served SUDOKU for an
    N-Queens task. Again.

    The branch holds the whole lineage's work, so the file list must too. (Deriving it with
    `git diff base...HEAD` is not an option: the preview clones --depth 1 --branch X, so the
    base ref does not exist in that workdir.)
    """
    root = _lineage_root(engine, run)
    if not root:
        return list((run.get("state") or {}).get("impl_files") or [])
    with begin(engine) as c:
        rows = c.execute(
            text(f"""
                SELECT state->'impl_files' AS f
                FROM code_task_runs
                WHERE {_LINEAGE_WHERE}
                ORDER BY created_at DESC
            """),
            {"root": root},
        ).mappings().all()
    out: list[str] = []
    for r in rows:
        for path in (r["f"] or []):
            if isinstance(path, str) and path not in out:
                out.append(path)
    return out


#: The runs of one lineage (bound :root): the root, its retries and repairs, and the
#: deferred-findings follow-ups spawned from any of them (lineage_impl_files).
_LINEAGE_WHERE = """(COALESCE(finalize_ctx->>'root_run_id', id) = :root
                   OR finalize_ctx->>'deferred_from_run' IN (
                        SELECT id FROM code_task_runs
                        WHERE COALESCE(finalize_ctx->>'root_run_id', id) = :root))"""


def _lineage_root(engine, run: dict) -> Optional[str]:
    """The root run id of `run`'s lineage (see lineage_impl_files)."""
    fctx = run.get("finalize_ctx") or {}
    root = fctx.get("root_run_id")
    if not root and fctx.get("deferred_from_run"):
        # A deferred-findings FOLLOW-UP is spawned as its own root, so its file list is only the
        # findings it fixed — for crun_022620a9 that was ["nqueens_core/levels.py"], with no app
        # in it at all. It builds on the SAME branch as the run it came from, so its preview must
        # inherit that run's lineage. Resolved here rather than by writing root_run_id on the
        # follow-up, which would make the pipeline treat it as a retry and change its stages.
        with begin(engine) as c:
            parent = c.execute(
                text("SELECT COALESCE(finalize_ctx->>'root_run_id', id) AS r "
                     "FROM code_task_runs WHERE id=:i"),
                {"i": fctx["deferred_from_run"]},
            ).mappings().first()
        if parent:
            root = parent["r"]
    # Follow base_branch as well, so work started as its own task on an existing app's branch
    # inherits that app's files instead of only what this attempt touched.
    return root or app_root_run_id(engine, run) or run.get("id")


#: Serve-proof records that say nothing about whether the app starts: nothing was started.
_NOT_A_START_VERDICT = ("no_runnable_change", "not_declared")


def lineage_start_failure(engine, run: dict) -> Optional[dict]:
    """The lineage's LAST real app-start verdict, when it was a failure; else None.

    ENT-REC-09: a repair build seeded from a parent whose app crashed on start wrote nothing
    runnable, so its proof took the "nothing this build wrote can change what starts" shortcut,
    passed, and the build completed green with an ordinary pull request — about an app that
    still crashed. The shortcut is only true when what the build sits on is not already known
    not to start: "unchanged" inherits the base's verdict, and a failed one is not a pass. A
    record that started nothing (a shortcut, an undeclared build, a check BOSS could not run)
    is not a verdict, and the newest real one wins: a later green start clears an older crash.
    The run's own earlier proofs count too: a convergence round that writes nothing runnable
    after its first proof failed has not fixed anything either.
    """
    root = _lineage_root(engine, run)
    if not root:
        return None
    with begin(engine) as c:
        rows = c.execute(text(f"""
            SELECT e.data FROM events e
            WHERE e.event_type = 'code_task.app_serve_checked'
              AND e.entity_id IN (SELECT id FROM code_task_runs WHERE {_LINEAGE_WHERE})
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT 50
        """), {"root": root}).mappings().all()
    for row in rows:
        data = row["data"] if isinstance(row["data"], dict) else {}
        if data.get("harness") or data.get("source") in _NOT_A_START_VERDICT:
            continue
        return None if data.get("ok") else data
    return None


#: A file a browser opens: a build that wrote one is an APP to preview; one that wrote none is a
#: service or a library (auto_preview_after_pr's quick read of what the build WROTE).
BROWSABLE_SUFFIXES: tuple[str, ...] = (".html", ".jsx", ".tsx", ".vue", ".svelte")

#: What a workflow's Preview step records when the build is a service or a library and its
#: preview did not come up: the step is skipped, the run goes on (BOSSAPP-1308).
SERVICE_PREVIEW_SKIPPED = "preview skipped (service)"


def builds_a_browsable_app(files: Optional[Iterable[str]]) -> bool:
    return any(str(p).endswith(BROWSABLE_SUFFIXES) for p in (files or []))


#: Files that make a tree a UI: pages, components, styles and server-side templates (Go
#: html/template, Rails ERB, Jinja, EJS, Handlebars, Razor, JSP, Astro, Liquid, HEEx…).
UI_FILE_SUFFIXES: tuple[str, ...] = (
    ".html", ".htm", ".jsx", ".tsx", ".vue", ".svelte", ".astro", ".css", ".scss", ".sass",
    ".less", ".gohtml", ".tmpl", ".tpl", ".erb", ".haml", ".slim", ".ejs", ".hbs",
    ".handlebars", ".mustache", ".pug", ".jinja", ".jinja2", ".j2", ".njk", ".twig",
    ".cshtml", ".razor", ".jsp", ".liquid", ".heex", ".eex", ".leex")
#: A package.json dependency that makes its project a web front end.
FRONTEND_DEPENDENCIES = frozenset({
    "react", "react-dom", "vue", "svelte", "@sveltejs/kit", "next", "nuxt", "@angular/core",
    "vite", "astro", "solid-js", "preact", "@remix-run/react", "gatsby", "ember-source", "lit",
    "@vitejs/plugin-react", "react-scripts", "@builder.io/qwik", "alpinejs", "htmx.org"})
#: Never a sign of what the app IS: dependencies, build output, tests, fixtures and docs.
_KIND_SKIP_DIRS = frozenset({
    "node_modules", ".git", "vendor", "dist", "build", "target", ".venv", "venv", "env",
    "__pycache__", "coverage", "testdata", "fixtures", "test", "tests", "__tests__", "spec",
    "e2e", "docs", "doc", ".github", ".next", ".nuxt", ".svelte-kit", ".cache", "examples"})
_KIND_MAX_FILES = 6000
#: Server code whose string literals may hold a page, read at most this many files per tree.
_SERVER_CODE_SUFFIXES = (".go", ".py", ".rb", ".java", ".kt", ".rs", ".php", ".ex", ".cs",
                         ".js", ".mjs", ".ts")
_KIND_MAX_READS = 400
_HTML_MARKUP = re.compile(r"(?i)<!doctype\s+html|<html[\s>]|<body[\s>]")
_HTML_CONTENT_TYPE = re.compile(r"(?i)text/html")
_TEST_FILE = re.compile(r"(?i)(?:_test\.|\.test\.|\.spec\.|^test_)")


def app_tree_kind(tree: Optional[Path | str]) -> tuple[str, str]:
    """("app" | "service" | "unknown", why) — what the APP'S TREE says it is, never what one
    build happened to write: a feature added to a web app that touched only `server.js` is
    still a web app. An app has a page (an index.html, any UI file or server-side template),
    a front-end dependency in a package.json, or a front-end service (stacks.detect_services).
    A service has a manifest (go.mod, pyproject.toml, package.json, pom.xml…) and none of
    those. "unknown" — no tree, no manifest — is never a service: a failed preview of it still
    fails (BOSSAPP-1308)."""
    from .app_root import APP_MANIFESTS

    if not tree:
        return "unknown", "no tree"
    base = Path(tree)
    if not base.is_dir():
        return "unknown", "no tree"
    manifests: list[str] = []
    seen = 0
    read = 0
    serves_html: Optional[str] = None
    for dirpath, dirnames, filenames in os.walk(base):
        rel_dir = Path(dirpath).relative_to(base)
        dirnames[:] = [d for d in dirnames if d not in _KIND_SKIP_DIRS and not d.startswith(".")
                       and len(rel_dir.parts) < 6]
        for name in filenames:
            seen += 1
            if seen > _KIND_MAX_FILES:
                break
            rel = (rel_dir / name).as_posix()
            if name.lower().endswith(UI_FILE_SUFFIXES):
                return "app", f"it has a page or UI file ({rel})"
            if name == "package.json":
                try:
                    pkg = json.loads((Path(dirpath) / name).read_text(errors="ignore") or "{}")
                except (OSError, ValueError):
                    pkg = {}
                deps: set[str] = set()
                for key in ("dependencies", "devDependencies", "peerDependencies"):
                    if isinstance(pkg.get(key), dict):
                        deps |= set(pkg[key])
                front = sorted(deps & FRONTEND_DEPENDENCIES)
                if front:
                    return "app", f"{rel} depends on {', '.join(front[:3])}"
            if name in APP_MANIFESTS or name in ("Gemfile", "composer.json", "mix.exs"):
                manifests.append(rel)
            if (name.lower().endswith(_SERVER_CODE_SUFFIXES) and read < _KIND_MAX_READS
                    and not _TEST_FILE.search(name)):
                # A PAGE SERVED FROM CODE (#174 review): a Go or Python app that writes its
                # HTML in a string literal has no .html file, and is still an app.
                read += 1
                try:
                    with open(Path(dirpath) / name, encoding="utf-8", errors="ignore") as fh:
                        code = fh.read(200_000)
                except OSError:
                    code = ""
                if _HTML_MARKUP.search(code):
                    return "app", f"it serves a page from code ({rel})"
                if serves_html is None and _HTML_CONTENT_TYPE.search(code):
                    serves_html = rel
        if seen > _KIND_MAX_FILES:
            break
    try:
        from .stacks import detect_services

        front = [svc.rel for svc in detect_services(base) if svc.role == "frontend"]
    except Exception:  # noqa: BLE001 — the files above still decide
        front = []
    if front:
        return "app", f"it has a web front end ({front[0]})"
    if serves_html:
        # It answers text/html but no page is in sight: not provably a service — ask.
        return "unknown", (f"{serves_html} answers text/html, and no page is in the tree: "
                           "it may serve one")
    if manifests:
        return "service", (f"{manifests[0]} and no page, UI file, template or front-end "
                           "dependency anywhere in the app")
    return "unknown", "no manifest and no page"


def record_app_kind(engine, run_id: str, tree: Optional[Path | str], *,
                    overwrite: bool = False) -> Optional[str]:
    """Write app_tree_kind(tree) on the build (state.app_kind), the fact is_service_build reads.
    The build records it from its own app folder; a preview records it from the branch it cloned
    when the build did not. Never fails its caller."""
    try:
        kind, why = app_tree_kind(tree)
        guard = "" if overwrite else " AND COALESCE(state->'app_kind'->>'kind', '') = ''"
        with begin(engine) as c:
            c.execute(text(
                "UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) "
                "|| jsonb_build_object('app_kind', CAST(:k AS jsonb)) WHERE id = :r" + guard),
                {"r": run_id, "k": json.dumps({"kind": kind, "why": why[:300]})})
        return kind
    except Exception:  # noqa: BLE001
        logger.warning("could not record the app kind of %s", run_id, exc_info=True)
        return None


def is_service_build(engine, run_id: str) -> Optional[bool]:
    """Is the build `run_id` a service or a library, by its APP'S TREE (state.app_kind, written
    by record_app_kind from the build's app folder or the preview's clone)? None when BOSS has
    no such record: unknown is never a service, so a failed preview of it still fails."""
    if not run_id:
        return None
    try:
        with begin(engine) as c:
            kind = c.execute(text("SELECT state->'app_kind'->>'kind' FROM code_task_runs "
                                  "WHERE id = :i"), {"i": run_id}).scalar()
    except Exception:  # noqa: BLE001 — unknown, never a guess
        logger.debug("is_service_build: could not read %s", run_id, exc_info=True)
        return None
    if kind == "service":
        return True
    if kind == "app":
        return False
    return None


def _changed_dirs(changed: Optional[list[str]]) -> list[str]:
    """Directories this task touched, in the order they appear in the diff."""
    out: list[str] = []
    for c in changed or []:
        d = c.rsplit("/", 1)[0] if "/" in c else "."
        if d not in out:
            out.append(d)
    return out


# Conventional frontend folders of a full-stack app. Walking UP through these to find
# package.json `start` is correct (bugbox/web → bugbox). Walking from a sibling product
# directory (web-nqueens) up to an unrelated root start is how we once previewed the
# wrong tenant's application — so those stop before the repo root.
_FRONTEND_DIR_NAMES = frozenset({
    "web", "public", "dist", "src", "frontend", "client", "app", "ui", "static", "www",
})


def _has_start_script(directory: Path) -> bool:
    """True when directory/package.json declares a non-empty scripts.start."""
    manifest = directory / "package.json"
    if not manifest.is_file():
        return False
    try:
        scripts = json.loads(manifest.read_text()).get("scripts") or {}
    except (json.JSONDecodeError, OSError):
        return False
    return bool(str(scripts.get("start") or "").strip())


def _owning_node_server(workdir: Path, rel_dir: str) -> Optional[str]:
    """Nearest ancestor of rel_dir (inclusive) that declares scripts.start, or None.

    Used so a task that touched `bugbox/web/index.html` still runs `bugbox`'s Express
    server instead of `python3 -m http.server` on the SPA. A sibling static app
    (`web-nqueens/`) is not treated as owned by a root start.
    """
    parts: list[str] = [] if rel_dir in (".", "") else list(Path(rel_dir).parts)
    while True:
        candidate = workdir.joinpath(*parts) if parts else workdir
        if _has_start_script(candidate):
            return "." if not parts else str(Path(*parts))
        if not parts:
            return None
        if len(parts) == 1 and parts[0] not in _FRONTEND_DIR_NAMES:
            return None
        parts.pop()


def _node_server_dir(workdir: Path, changed: Optional[list[str]] = None) -> Optional[str]:
    """The directory of a package.json that declares a real `start` server, or None.

    A `start` script is the signal that something must be RUN, not served. Without this the
    resolver reached its static branch first -- and a Vite app has an `index.html` at its root,
    so an app with a working Express backend was classified `static:.` and published as raw
    source files. In the ApproveIt build the frontend loaded and every /api call 404'd, and the
    operator reasonably concluded the agent had built a shell.

    Subdirectories are checked before the root, and directories the task actually touched
    (including ancestors of `web/` / `public/`) before those it did not, so a repo holding
    several apps runs the one this task built.

    `dev`/`build` alone are deliberately NOT enough: a frontend-only Vite app has those and is
    correctly deployed as static output. Only `start` means "there is a server here".
    """
    seen: list[str] = []
    for touched in _changed_dirs(changed):
        owner = _owning_node_server(workdir, touched)
        if owner is not None and owner not in seen:
            seen.append(owner)
    for manifest in sorted(workdir.glob("*/package.json")):
        if _has_start_script(manifest.parent):
            rel = manifest.parent.name
            if rel not in seen:
                seen.append(rel)
    if _has_start_script(workdir) and "." not in seen:
        seen.append(".")
    # One unambiguous server wins. Several means the same ambiguity the static path refuses,
    # and guessing is what once previewed another tenant's application.
    return seen[0] if seen else None


def resolve_app_entry(workdir: Path, changed: Optional[list[str]] = None) -> tuple[str, str]:
    """THE single decision about which app a preview launches: ("py"|"static"|"node"|"", value).

    Both the host path (_detect_command) and the container path (_generate_dockerfile) call
    THIS. They previously each carried their own copy of the preference logic, and the copies
    drifted twice:

      PR #62  — the host path learned to prefer the entrypoint the task built; the container
                path did not, and previewed Sudoku for an N-Queens build.
      crun_9b8e732b — both paths then preferred a CHANGED .py entrypoint, but neither applied
                the same preference to STATIC dirs. _STATIC_DIRS tries "." first, and a task
                that built `web-nqueens/index.html` in a repo whose root already held the
                Sudoku app previewed Sudoku again — this time via the repo-wide serve.py.

    Hence one function. "What this task built" outranks "what the repo happens to contain",
    for every stack, and there is exactly one place to change that rule.
    """
    touched = _changed_dirs(changed)

    # 1. An entrypoint THIS task wrote — a PROGRAM, not a name.
    #
    # This rule took any changed .py whose basename began with serve/server/app/main/wsgi, so
    # lead_triage_core/approvals.py ("app…") was chosen over the server the same build wrote,
    # run as a script, and died on its own relative imports (crun_3e370c11). A candidate must
    # now be a program (python_source_is_program). A name-matched program wins first, as
    # before; a program that constructs a server is the app whatever it is called. Package
    # modules are run with -m by command_for_entry, so choosing one here is safe.
    #
    # Among the qualified, what the file DOES ranks before what it is called and where it sits
    # in the changed list: a server beats a __main__ script beats a module that merely makes a
    # top-level call. Otherwise app_settings.py calling load_dotenv() is "a program" named like
    # an app, and outranks the server.py written beside it.
    ranked = []
    for order, cand in enumerate(
            [c for c in (changed or []) if c.endswith(".py") and not _is_py_test_path(c)]):
        source = _read_py(workdir, cand)
        if source is None or not python_source_is_program(source):
            continue
        named = cand.rsplit("/", 1)[-1].startswith(_PY_ENTRY_PREFIXES)
        strength = python_entry_strength(source)
        if named or strength == 0:
            ranked.append((strength, 0 if named else 1, order, cand))
    if ranked:
        return ("py", min(ranked)[3])
    # 2. A static app THIS task built. Ranked ABOVE the repo-wide python fallback: a task that
    #    ships web-nqueens/index.html means that app, not whatever serve.py predates it.
    #
    #    A start server that OWNS that index.html outranks the static file. BugBox/ApproveIt
    #    lineage lists `bugbox/web/index.html`; returning static here previewed the SPA and
    #    every /api call came back as the Vite 404 HTML page. The owning check walks ancestors
    #    (bugbox/web → bugbox) and refuses to let a root start steal a sibling product dir.
    for d in touched:
        if (workdir / d / "index.html").is_file():
            owner = _owning_node_server(workdir, d)
            if owner is not None:
                return ("node", owner)
            return ("static", d)
    # 3. Repo conventions — but ONLY when the repo is unambiguous.
    #
    # FAIL CLOSED ON AMBIGUITY. This used to walk the conventions and return the first hit, so
    # a task whose own output revealed no app previewed whatever the repo happened to contain.
    # A deferred-findings follow-up touching only nqueens_core/levels.py showed the operator
    # the SUDOKU app sitting at the repo root. In a repo holding one customer's work that is a
    # confusing preview; in a repo holding several it is showing someone another tenant's
    # application. Serving the wrong app is strictly worse than serving nothing, so when the
    # repo offers more than one candidate and the task gives no signal, we refuse and say why.
    # A CANDIDATE MUST BE ABLE TO RUN.
    #
    # boss-sandbox's ROOT package.json carries `"preview": "vite preview"` and the root holds
    # no index.html and no src/ -- it is a monorepo root, not an app. Anything that selected it
    # produced `rollup ... loadEntryModule` and a preview that never served, reported to the
    # operator as "app did not serve HTTP within timeout": a timeout for a build that could
    # never have succeeded. A directory whose node scripts have nothing to build is not a
    # candidate, whatever else the conventions say about it.
    def _node_dir_can_build(rel: str) -> bool:
        base = workdir / rel if rel != "." else workdir
        manifest = base / "package.json"
        if not manifest.is_file():
            return False
        try:
            scripts = (json.loads(manifest.read_text()) or {}).get("scripts") or {}
        except (ValueError, OSError):
            return False
        # A server entry can serve without an index.html; a bundler cannot.
        if scripts.get("start"):
            return True
        if not any(k in scripts for k in ("dev", "build", "preview")):
            return False
        return (base / "index.html").is_file()

    candidates: list[tuple[str, str]] = []

    def _root_program(name: str) -> bool:
        # Same rule as step 1: a module of definitions named app_utils.py is not an app, and
        # counting it made a repo with one real server look ambiguous (or chose the module).
        source = _read_py(workdir, name)
        return source is not None and python_source_is_program(source)

    for entry in _PY_ENTRYPOINTS:
        if (workdir / entry).exists() and _root_program(entry):
            candidates.append(("py", entry))
    for cand in sorted(workdir.glob("*.py")):
        if cand.name.startswith(_PY_ENTRY_PREFIXES) and _root_program(cand.name):
            if ("py", cand.name) not in candidates:
                candidates.append(("py", cand.name))
    # A runnable server outranks its own static assets: serving an app's index.html without
    # its API is a page that loads and does nothing.
    server_dir = _node_server_dir(workdir, changed)
    if server_dir is not None and _node_dir_can_build(server_dir):
        return ("node", server_dir)
    for rel in _STATIC_DIRS:
        if (workdir / rel / "index.html").is_file():
            candidates.append(("static", rel))
    # Any OTHER top-level directory holding an index.html is a candidate too. Counting only the
    # convention names made a multi-app repo look unambiguous: boss-sandbox holds web/ (Sudoku),
    # web-stock/ and web-nqueens/, but only "web" is a convention, so a task with no signal got
    # a confident answer of SUDOKU rather than the refusal this function promises. Ambiguity has
    # to be measured against what the repo actually contains.
    for cand in sorted(workdir.glob("*/index.html")):
        rel = cand.parent.name
        if ("static", rel) not in candidates:
            candidates.append(("static", rel))
    # Last-resort root node app -- but only if the root can actually build. A monorepo root
    # whose package.json exists purely to hold a `preview` script is not an app, and choosing
    # it produced a preview that could never serve.
    if not candidates and (workdir / "package.json").exists() and _node_dir_can_build("."):
        candidates.append(("node", "."))
    # A Java service (pom.xml / build.gradle) in THE APP'S directory: build the jar and run it.
    # The root only when the app lives there (app_root): a shared repository's root pom.xml is
    # another app's, never the one this lineage built in its own folder.
    if not candidates:
        from . import app_root

        where, build = app_root.java_build(workdir, changed=changed)
        if build:
            rel = where.relative_to(workdir).as_posix() if where != workdir else "."
            return ("java", rel)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise AmbiguousAppError([f"{k}:{v}" for k, v in candidates])
    return ("", "")


class AppRun:
    """What runs a lineage's app: the argv, where that answer came from, and the app it names.

    `source` is "declared" (the build's boss.preview.command), "derived" (the app the build
    recorded in boss.preview.app) or "resolved" (the preview resolver's inference). `entry` is
    the (kind, value) of the app when one is known; a declared command names no entry.
    """

    __slots__ = ("command", "source", "entry", "declared_in", "declared_command")

    def __init__(self, command: Optional[list[str]], source: str,
                 entry: Optional[tuple[str, str]] = None,
                 declared_in: Optional[str] = None,
                 declared_command: Optional[str] = None) -> None:
        self.command = command
        self.source = source
        self.entry = entry
        # For a declared command: the directory that declared it and the command as written,
        # which runs FROM that directory.
        self.declared_in = declared_in
        self.declared_command = declared_command

    def shell(self) -> str:
        """The command as ONE shell string, for runners that take a string (a container CMD)."""
        argv = self.command or []
        if argv[:2] == ["sh", "-lc"] and len(argv) == 3:
            return argv[2]
        return shlex.join(argv)


def declared_app_run(workdir: Path, changed: Optional[list[str]] = None) -> Optional[AppRun]:
    """What THE BUILD declared about running its app, or None: its boss.preview.command
    (find_run_declaration), else the command for the app its boss.preview.app names. The first
    answer of how_app_runs, and the one fact no folder a run happens to record may override.

    G23 (Marquee Retail, crun_8fe4d3f0): the change declared a root boss.preview.command and
    boss.preview.app = node:apps/web, and the run's stale app map named apps/api. The preview
    asked local_preview_command, which went straight into the NAMED folder and ran
    `@lumen/api dev` — `no_page_at_root`, twice — while how_app_runs, asked the same question,
    answered with the declaration. Every start path now asks this first."""
    # HOW THE BUILD SAID TO RUN IT beats everything, including which app BOSS derived: the
    # build wrote the command and proved it served before it passed (find_run_declaration).
    run_declaration = find_run_declaration(workdir, changed)
    if run_declaration:
        return AppRun(run_declared_command(*run_declaration, workdir=workdir), "declared",
                      declared_in=run_declaration[0], declared_command=run_declaration[1])

    # WHAT THE BUILD DECLARED BEATS ANYTHING INFERRED LATER. The build knew which app it
    # produced; everything below is this function trying to work that out again from a
    # repository that has gained apps since. Read the declaration first and skip the guessing.
    #
    # The same ownership rule as the run declaration: when the lineage is known, a
    # boss.preview.app naming an app it never wrote is another app's (a root file merged in
    # from elsewhere) and must not decide what this lineage runs — least of all at deploy,
    # where an operator's app_entry hint rides in `changed` and the wrong app is served
    # publicly.
    declared = workdir / DECLARED_APP_FILE
    if declared.is_file():
        entry = parse_declared_app(declared.read_text(errors="ignore"))
        owned = [_repo_rel(c) for c in (changed or []) if str(c).strip()]
        if entry and owned and not _entry_is_the_lineages(entry, owned):
            entry = None
        if entry:
            command = command_for_entry(workdir, entry[0], entry[1])
            if command:
                return AppRun(command, "derived", entry)
            logger.warning(
                "preview: build declared %s:%s but no command could be built for it — "
                "falling back to detection", *entry)

    return None


def how_app_runs(workdir: Path, changed: Optional[list[str]] = None, *,
                 app_map: Any = None, require_map: bool = False) -> Optional[AppRun]:
    """THE answer to "what command runs this lineage's app". Every runner asks this function.

    WHY ONE FUNCTION. The serve proof (prove_app_serves) asked find_run_declaration about this
    run's diff alone while the preview asked it about the whole lineage (lineage_impl_files). A
    follow-up build of a declared FastAPI app — its boss.preview.command written by the run
    before — never saw the declaration, fell back to heuristics, proved `python3 main.py`, and
    failed; the preview would have run the declared uvicorn command and worked (second review
    of f16b5d4). And the deploy ran `python {entry}`, ignoring both. Three runners, three
    answers. Now the preview, the proof and the container preview all call this with the
    lineage's files, so "it served when the build checked" is a claim about the command the
    preview later runs. The deploy deliberately does NOT: a declaration is a preview and
    build-proof contract, and production keeps its own commands (npm start; python3 -m for a
    package module) — running a declared preview command in a production container broke
    apps that needed devDependencies (fourth review).

    When `app_map` is supplied (BOSSAPP-555), detection is scoped strictly to `app_map.root_path`
    — never reading the repository root for a subfolder app. Raises AmbiguousAppError or
    AppMapRequiredError rather than guessing.
    """
    from . import app_map as _app_map

    entry_map = _app_map.coerce_entry(app_map)
    if entry_map is None and require_map:
        res = _app_map.resolve_for_stage(workdir, require_map=True)
        if res.entry is None:
            raise _app_map.AppMapRequiredError(res.refusal or _app_map.NO_MAP_REFUSAL,
                                               candidates=list(res.candidates))
        entry_map = res.entry

    if entry_map is not None:
        rel = entry_map.root_path
        target = entry_map.resolved_dir(workdir)
        declared_cmd = str((entry_map.run or {}).get("command") or "").strip()
        if declared_cmd:
            cmd = (
                ["sh", "-lc", declared_cmd]
                if rel == "."
                else ["sh", "-lc", f"cd {shlex.quote(rel)} && {declared_cmd}"]
            )
            return AppRun(cmd, "app_map", declared_in=rel, declared_command=declared_cmd)
        if not target.is_dir():
            return None
        scoped_changed = _changed_inside(changed, rel) if rel != "." else changed
        inner = how_app_runs(target, scoped_changed or None)
        if inner is None:
            return None
        if rel == ".":
            return inner
        inner_cmd = inner.command
        if inner_cmd:
            shell_str = inner_cmd[2] if inner_cmd[:2] == ["sh", "-lc"] and len(inner_cmd) == 3 else shlex.join(inner_cmd)
            prefix = f"cd {shlex.quote(rel)} && "
            if not shell_str.startswith(prefix):
                shell_str = prefix + shell_str
            inner_cmd = ["sh", "-lc", shell_str]
        declared_in = rel if not inner.declared_in or inner.declared_in == "." else f"{rel}/{inner.declared_in}"
        scoped_entry = inner.entry
        if scoped_entry and scoped_entry[1]:
            val = rel if scoped_entry[1] in ("", ".") else f"{rel}/{scoped_entry[1]}"
            scoped_entry = (scoped_entry[0], val)
        return AppRun(inner_cmd, inner.source, scoped_entry, declared_in=declared_in,
                      declared_command=inner.declared_command)
    declared = declared_app_run(workdir, changed)
    if declared is not None:
        return declared

    app_rel = "."
    # REFUSE, DO NOT FALL BACK TO THE ROOT: an AmbiguousAppError propagates. Swallowing it
    # turned a precise, actionable refusal ("the repository contains 9 runnable apps and the
    # run recorded no implementation files identifying one") into a silent guess at the repo
    # root — the directory resolution had just declined to choose. Callers record it as
    # failure_kind 'ambiguous_app'. Fail closed and say why.
    kind, value = resolve_app_entry(workdir, changed)
    entry = (kind, value) if kind and value else None
    # A RESOLVED PYTHON APP IS THE ANSWER, NOT A REASON TO GO READ THE ROOT MANIFEST.
    #
    # Only node/static were honoured here, so a task whose app is a Python service fell
    # through to _detect_command_in(root) — and in a repo whose root package.json declares
    # vite, the Vite branch fired before anything asked about Python. The interview-scorecard
    # run built scorecard_core/ + serve_scorecard.py, resolution answered
    # `py:serve_scorecard.py` correctly, and the preview ran `npx vite build` at the
    # workspaces root: "Build failed in 6ms | Could not resolve entry module index.html",
    # nothing listened, "app did not serve HTTP within timeout" — for an app that was never
    # started.
    if kind in ("py", "java") and value:
        command = command_for_entry(workdir, kind, value)
        return AppRun(command, "resolved", entry) if command else None
    if kind in {"node", "static"} and value not in {"", "."}:
        app_rel = value
    command = _detect_command_in(workdir if app_rel == "." else workdir / app_rel, changed)
    if command and app_rel != "." and command[:2] == ["sh", "-lc"]:
        # Run it where the app is. `npm install` in the wrong directory installs the wrong
        # dependency tree, which is the other half of why this failed the way it did.
        command = ["sh", "-lc", f"cd {shlex.quote(app_rel)} && {command[2]}"]
    return AppRun(command, "resolved", entry) if command else None


def _detect_command(workdir: Path, changed: Optional[list[str]] = None) -> Optional[list[str]]:
    """Build the run command FOR THE APP resolve_app_entry chose — via how_app_runs.

    THE BUG THIS FIXED. resolve_app_entry is the single decision about which app a preview
    launches, and this function ignored it: it read `workdir/package.json` -- the repo ROOT --
    and built a command from that. In boss-sandbox the root is a monorepo root whose
    devDependencies contain `vite`, so the Vite branch fired and ran `npx vite build` at a
    directory with no index.html and no src. Rollup had nothing to load
    ("ModuleLoader.loadEntryModule"), nothing ever listened, and the operator was told "app did
    not serve HTTP within timeout" -- three times, while resolution was correct all along and
    answered `node:bugbox` every time. The decision now lives in how_app_runs, which every
    runner shares.
    """
    plan = how_app_runs(workdir, changed)
    if plan is None:
        return None
    logger.info("preview: running the %s command %s", plan.source, plan.command)
    return plan.command


def named_app_directory(run: Optional[dict], connection=None) -> Optional[str]:
    """The app folder the project already names, or None when the root is the app.

    The brief or pinned benchmark, else the folder recorded on the run, else the
    component path stored for the app. "." is not a named folder.
    """
    if not run:
        return None
    from . import app_map as _app_map
    from .app_root import clean_rel, recorded_app_dir
    from .verification_target import app_scope

    spec = run.get("spec") if isinstance(run.get("spec"), dict) else {}
    fctx = run.get("finalize_ctx") if isinstance(run.get("finalize_ctx"), dict) else {}
    stored = _app_map.entry_from_run_context(run, spec=spec, finalize_ctx=fctx)
    if stored is not None:
        return stored.rel_or_none()
    named = clean_rel(app_scope(spec, fctx)) or clean_rel(fctx.get("app_dir"))
    if named or connection is None:
        return named
    return recorded_app_dir(connection, run)


def _changed_inside(changed: Optional[list[str]], rel: str) -> list[str]:
    prefix = rel.rstrip("/") + "/"
    inside: list[str] = []
    for raw in changed or []:
        path = str(raw or "").lstrip("./")
        if path.startswith(prefix):
            rest = path[len(prefix):]
            if rest:
                inside.append(rest)
    return inside


def local_preview_command(workdir: Path, changed: Optional[list[str]] = None,
                          named: Optional[str] = None) -> Optional[list[str]]:
    """The preview command. Install and run in the app directory the project names.

    launch_app's cwd is the sandbox root. A monorepo root with its own start script is
    otherwise the directory npm install runs in, and a nested app (apps/<name>) is invisible
    to one-level discovery. The copy stays the whole workspace; only the command changes.
    """
    from .app_root import clean_rel

    rel = clean_rel(named)
    if rel and not (workdir / rel).is_dir():
        rel = None
    elif rel:
        # A recorded folder this tree contradicts is not the app (app_root.home_on_tree).
        from .app_root import home_on_tree

        rel = home_on_tree(workdir, rel) or None
    # WHAT THE BUILD DECLARED OUTRANKS THE FOLDER A RUN RECORDED (G23). The named folder comes
    # from the run's context (its app map, app_dir), which can be stale: a lineage that added a
    # web app and declared it was previewed as the API the map still named. how_app_runs puts
    # the declaration first; so does every start path through here.
    declared = declared_app_run(workdir, changed)
    if declared is not None and declared.command:
        logger.info("preview: running the %s command %s", declared.source, declared.command)
        return declared.command
    app = workdir / rel if rel else None
    if rel and app is not None and (app / "package.json").is_file():
        command = _detect_command(app, _changed_inside(changed, rel))
        if command:
            if command[:2] == ["sh", "-lc"] and len(command) == 3:
                inner = command[2]
            else:
                inner = shlex.join(command)
            prefix = f"cd {shlex.quote(rel)} && "
            if not inner.startswith(prefix):
                inner = prefix + inner
            return ["sh", "-lc", inner]
    return _detect_command(workdir, changed)


def _detect_command_in(workdir: Path, changed: Optional[list[str]] = None) -> Optional[list[str]]:
    """Detect the declared preview command for ONE app directory."""
    configured = _declared_command_in(workdir)
    if configured:
        return ["sh", "-lc", start_recipe(workdir, configured)]
    package = workdir / "package.json"
    if package.is_file():
        try:
            payload = json.loads(package.read_text())
        except (OSError, json.JSONDecodeError):
            payload = {}
        scripts = payload.get("scripts") or {}
        deps = {**(payload.get("dependencies") or {}), **(payload.get("devDependencies") or {})}
        is_vite = ("vite" in deps or (workdir / "vite.config.ts").exists()
                   or (workdir / "vite.config.js").exists())
        # A DEPENDENCY IS NOT AN APPLICATION.
        #
        # `vite` in package.json says the toolchain is available, not that anything was built
        # with it. A task seeded with the full-stack scaffold and then written as a Python
        # service ships exactly that: the scaffold's package.json, and no index.html anywhere.
        # `vite build` then fails in 11ms with "Could not resolve entry module index.html",
        # the preview times out waiting for a port, and the operator is told to retry a task
        # that completed perfectly well and opened PR #161.
        #
        # Vite cannot build without an entry, so if there is no index.html to be found this is
        # not a Vite app whatever the manifest claims — fall through to the other detectors,
        # which can find the Python or Node server that IS there.
        if is_vite and not any((workdir / d / "index.html").is_file() for d in _STATIC_DIRS):
            logger.info(
                "preview: package.json declares vite but no index.html exists under %s — "
                "not treating this as a Vite app",
                ", ".join(_STATIC_DIRS),
            )
            is_vite = False
        # A Vite app: BUILD it and serve the STATIC output — do NOT run the dev server. The dev
        # server emits origin-absolute ES-module imports (/node_modules/.vite/deps, /src, /@vite)
        # that the browser resolves against the API origin root, NOT the /v1/previews/<id>/web
        # proxy prefix, so every module 404s and the page renders blank. A production build bundles
        # to RELATIVE-path assets (base=./) that resolve correctly under any proxy prefix via the
        # injected <base href>. Served by Python's stdlib http.server (guaranteed present).
        if is_vite and (scripts.get("build") or "vite" in deps):
            # A Vite app WITH a server of its own: build the frontend, then run that server.
            #
            # This branch used to fire on `vite` alone and serve dist/ with http.server, which
            # is right for a frontend-only app and silently wrong for a full-stack one: the
            # page loads, looks finished, and every /api call returns 404. BugBox shipped a
            # working Express + SQLite backend and previewed as "Error: HTTP 404" because
            # nothing was running it.
            #
            # How it is BUILT is node_build_step's one decision: the app's own build, with
            # base=./ added for a Vite entry it has found (absolute /assets/... 404 under the
            # /v1/previews/<id>/web prefix, and the injected <base href> cannot rescue them).
            build = node_build_step(workdir, payload)
            if scripts.get("start"):
                return [
                    "sh", "-lc",
                    f"{NPM_INSTALL_CMD} && "
                    f"{build}npm start",
                ]
            return [
                "sh", "-lc",
                f"{NPM_INSTALL_CMD} && "
                f"{build}"
                'python3 -m http.server "$PORT" --bind 0.0.0.0 --directory dist',
            ]
        script = "dev" if scripts.get("dev") else "start" if scripts.get("start") else None
        # PE-K (BOSSAPP-789): never run a monorepo workspace root `dev` script as "the app".
        if script == "dev" and _is_monorepo_root_package(workdir, payload, str(scripts.get("dev") or "")):
            logger.info(
                "preview: skipping monorepo root package.json dev script in %s; resolving app entry instead",
                workdir,
            )
            script = "start" if scripts.get("start") and not _is_monorepo_root_package(
                workdir, payload, str(scripts.get("start") or "")
            ) else None
        if script:
            suffix = " -- --host 0.0.0.0" if script == "dev" else ""
            # `start` RUNS the app; it does not compile it. A TypeScript service whose start
            # script is `node dist/server.js` needs `dist/` to exist first, and this branch went
            # straight from install to start — so the app died on MODULE_NOT_FOUND and the
            # operator watched "Starting preview…" for minutes before it timed out. Shorty, a
            # complete and correct URL shortener, could not be previewed for exactly this reason.
            #
            # The build was already run on the two Vite branches above and in the Dockerfile
            # path; this branch and no other was missed, which is the whole shape — the same
            # requirement expressed in four places and satisfied in three.
            #
            # `dev` is excluded deliberately: a dev server compiles on the fly, and building
            # first would only slow it down. `--if-present` makes this a no-op for an app that
            # has no build script, so nothing that worked before changes.
            build = "" if script == "dev" else "npm run build --if-present && "
            return [
                "sh", "-lc",
                f"{NPM_INSTALL_CMD} && "
                f"{build}npm run {script}{suffix}",
            ]
    procfile = workdir / "Procfile"
    if procfile.is_file():
        for line in procfile.read_text(errors="ignore").splitlines():
            kind, sep, command = line.partition(":")
            if sep and kind.strip().lower() == "web" and command.strip():
                return ["sh", "-lc", start_recipe(workdir, command.strip())]
    makefile = workdir / "Makefile"
    if makefile.is_file():
        content = makefile.read_text(errors="ignore")
        for target in ("dev", "run"):
            if re.search(rf"(?m)^{target}\s*:", content):
                return ["make", target]
    # PREFER WHAT THIS TASK BUILT. Selection used to walk a fixed filename list over the whole
    # repo, so a task that added `serve_nqueens.py` to a repo already containing the Sudoku
    # `serve.py` previewed SUDOKU — serve.py sorts earlier and serve_nqueens.py was not on the
    # list at all. The preview faithfully launched the wrong application (PR #62).
    # ONE decision, shared with the container path (see resolve_app_entry).
    kind, value = resolve_app_entry(workdir, changed)
    return command_for_entry(workdir, kind, value)


_VITE_CONFIG_NAMES = ("vite.config.ts", "vite.config.js", "vite.config.mts", "vite.config.mjs")


def node_build_step(app_root: Path, manifest: dict) -> str:
    """The shell fragment that BUILDS a Node app for preview: "" or a command ending in `&& `.

    THE APP'S OWN BUILD IS THE ONLY BUILD. Both Node paths used to replace it with BOSS's guess,
    `npx vite build --base=./` at the app root, whenever `vite` was a dependency.
    docs-freshness-board (boss-sandbox PR #219) keeps its frontend in web/ and builds with
    `tsc -p server/... && vite build --config web/vite.config.ts`; the guess ran vite where there
    is no index.html ("Could not resolve entry module", 10ms) and skipped the server compile
    `npm start` needs. Adding a rebuild AFTER the app's build is the same mistake smaller: it
    empties the outDir the app's build just wrote (tsc output, prerendered pages).

    BOSS adds only what the preview proxy needs — RELATIVE asset URLs, because absolute
    /assets/... 404 under the /v1/previews/<id>/web/ prefix — and only where it is the app's own
    command that receives it: a vite app whose build script ENDS in `vite build` gets
    `npm run build -- --base=./` (npm appends the flag to that last command). A vite app with no
    build script at all, and its index.html at the root, gets `npx vite build --base=./`.
    Anything else is built exactly as the app builds itself.
    """
    scripts = manifest.get("scripts") or {}
    deps = {**(manifest.get("dependencies") or {}), **(manifest.get("devDependencies") or {})}
    uses_vite = "vite" in deps or any((app_root / name).is_file() for name in _VITE_CONFIG_NAMES)
    build_script = str(scripts.get("build") or "").strip()
    if build_script:
        last = re.split(r"&&|\|\||;", build_script)[-1]
        if uses_vite and re.search(r"(^|\s)vite\s+build\b", last):
            return "npm run build -- --base=./ && "
        return "npm run build && "
    if uses_vite and (app_root / "index.html").is_file():
        return "npx vite build --base=./ && "
    return ""


_MONOREPO_DEV_MARKERS = re.compile(
    r"(?i)\b(?:pnpm\s+-r|pnpm\s+--recursive|turbo\s+run|nx\s+run-many|lerna\s+run|"
    r"npm-run-all|concurrently|workspaces)\b"
)


def _is_monorepo_root_package(workdir: Path, payload: dict[str, Any], script_cmd: str) -> bool:
    """PE-K (BOSSAPP-789): detect a monorepo workspace root package.json so its root dev script
    is never launched as a single app preview."""
    has_workspaces = bool(payload.get("workspaces")) or (workdir / "pnpm-workspace.yaml").is_file()
    if has_workspaces and not (workdir / "index.html").is_file():
        return True
    return bool(_MONOREPO_DEV_MARKERS.search(script_cmd or ""))


def infer_pythonpath_entries(workdir: Path) -> list[str]:
    """PE-K (BOSSAPP-789): infer PYTHONPATH entries for guessed Python entries from pyproject.toml
    or standard repo source layouts (e.g., engine/, src/), so guessed runs do not fail with
    ModuleNotFoundError (e.g., No module named boss_engine)."""
    entries: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        clean = rel.strip().strip("/")
        if not clean or clean in seen:
            return
        if (workdir / clean).is_dir():
            seen.add(clean)
            entries.append(clean)

    pyproject = workdir / "pyproject.toml"
    if pyproject.is_file():
        raw = pyproject.read_text(errors="ignore")
        for m in re.finditer(r"""pythonpath\s*=\s*\[([^\]]+)\]""", raw, re.I | re.S):
            for item in re.findall(r"""['"]([^'"]+)['"]""", m.group(1)):
                _add(item)
        for m in re.finditer(r"""where\s*=\s*\[([^\]]+)\]""", raw, re.I | re.S):
            for item in re.findall(r"""['"]([^'"]+)['"]""", m.group(1)):
                _add(item)

    makefile = workdir / "Makefile"
    if makefile.is_file():
        raw_mk = makefile.read_text(errors="ignore")
        for m in re.finditer(r"""PYTHONPATH\s*[:?]?=\s*([^\s;#]+)""", raw_mk):
            for seg in m.group(1).split(":"):
                seg = seg.strip().lstrip("./")
                if seg and not seg.startswith("$"):
                    _add(seg)

    for candidate in ("engine", "src"):
        if (workdir / candidate).is_dir() and any((workdir / candidate).glob("*/__init__.py")):
            _add(candidate)
    return entries


def command_for_entry(workdir: Path, kind: str, value: str) -> Optional[list[str]]:
    """The command that runs ONE resolved app entry. The only place an entry becomes a command.

    Extracted so the app BOSS declared at build time and the app a heuristic resolved at
    preview time go through identical construction. Two copies of this is the recurring bug in
    this file, not a hypothetical: `_detect_command` once built its own command from the repo
    root while `resolve_app_entry` was answering correctly, and every symptom of that — vite
    building a directory with no entry, a preview launching another task's app — was a second
    copy of this logic disagreeing with the first.
    """
    if kind == "node":
        # Run the app's OWN server, from its OWN directory, so `npm install` and the start
        # script resolve that app's manifest rather than the repository root's. The root check
        # above only ever looked at `workdir/package.json`, so an app built in a subdirectory
        # fell through to the static branch and was published without its backend.
        app_dir = "" if value in (".", "") else f"cd {shlex.quote(value)} && "
        app_root = workdir if value in (".", "") else workdir / value
        try:
            manifest = json.loads((app_root / "package.json").read_text())
        except (OSError, json.JSONDecodeError):
            manifest = {}
        build = node_build_step(app_root, manifest if isinstance(manifest, dict) else {})
        return [
            "sh", "-lc",
            f"{app_dir}{NPM_INSTALL_CMD} && "
            f"{build}npm start",
        ]
    if kind == "py":
        # python_entry_invocation decides script vs `-m` — a package module run as a script
        # cannot resolve its relative imports (crun_3e370c11).
        run_dir, argv = python_entry_invocation(workdir, value)
        pypaths = infer_pythonpath_entries(workdir)
        env_prefix = ""
        if pypaths:
            joined = ":".join(shlex.quote(str((workdir / p).resolve())) for p in pypaths)
            env_prefix = f"PYTHONPATH={joined}:${{PYTHONPATH:-}} "
        # The same dependencies a declared Python start gets (python_env_steps): from the
        # directory it runs in when that declares them, else the app's root.
        body = f"{env_prefix}{shlex.join(argv)}"
        enter = "" if run_dir == "." else f"cd {shlex.quote(run_dir)} && "
        steps = python_env_steps(workdir / run_dir) if run_dir != "." else []
        if steps:
            return ["sh", "-lc", f"{enter}{' && '.join(steps)} && {body}"]
        steps = python_env_steps(workdir)
        if steps:
            return ["sh", "-lc", f"{' && '.join(steps)} && {enter}{body}"]
        if run_dir == ".":
            if env_prefix:
                return ["sh", "-lc", body]
            return argv
        return ["sh", "-lc", f"{enter}{body}"]
    if kind == "java":
        from . import toolchains

        app_root = workdir if value in (".", "") else workdir / value
        build = toolchains.detect_java(app_root)
        if build is None:
            return None
        if not toolchains.has("java"):
            return ["sh", "-lc", "echo " + shlex.quote(toolchains.missing_message(
                "java", toolchains.build_file(build))) + " >&2; exit 78"]
        argv = toolchains.java_preview_command(app_root, build)
        return argv if value in (".", "") else ["sh", "-lc", f"cd {shlex.quote(value)} && {argv[2]}"]
    if kind == "static":
        # A static site still needs a SERVER — ES modules refuse to load over file:// — so a
        # bare index.html is a runnable app, not a library.
        return ["sh", "-lc",
                f'python3 -m http.server "$PORT" --bind 0.0.0.0 --directory {value}']
    return None


def _detect_verification(workdir: Path) -> Optional[str]:
    """A library/CLI/module build has no server to preview — the way you 'run' it is its test
    suite. Detect that so the preview can report an honest 'verified by tests' result instead of a
    misleading 'you forgot to add a preview command' error. Returns a human-readable test command."""
    package = workdir / "package.json"
    if package.is_file():
        try:
            scripts = (json.loads(package.read_text()).get("scripts") or {})
        except (OSError, json.JSONDecodeError):
            scripts = {}
        if scripts.get("test"):
            return "npm test"
    makefile = workdir / "Makefile"
    if makefile.is_file() and re.search(r"(?m)^test\s*:", makefile.read_text(errors="ignore")):
        return "make test"
    has_py_tests = (
        any(workdir.glob("test_*.py")) or any(workdir.glob("*_test.py"))
        or any(workdir.glob("**/test_*.py")) or (workdir / "tests").is_dir()
    )
    if has_py_tests:
        if (workdir / "pytest.ini").is_file() or (workdir / "pyproject.toml").is_file():
            return "python3 -m pytest -q"
        return "python3 -m unittest discover -v"
    return None


def _descendant_pids(pid: int) -> list[int]:
    pids = [pid]
    try:
        out = owned_process.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=5, sandboxed=False).stdout
        for child in out.split():
            pids.extend(_descendant_pids(int(child)))
    except Exception:
        pass
    return pids


def _url_ok(url: str, *, headers: Optional[dict[str, str]] = None, check_body: bool = False) -> bool:
    try:
        request = urllib.request.Request(url, headers=headers or {})
        response = urllib.request.urlopen(request, timeout=2)
        status = int(response.status)
        if not (200 <= status < 400):
            return False
        # APP-4 (#94): the primary-route smoke must see real served content, not just a socket. A
        # blank body or a rendered error overlay on a 2xx no longer counts as healthy. (An SPA shell
        # is non-blank and not an error page, so it still passes — full render rubric is the headless gate.)
        if check_body and 200 <= status < 300:
            body = response.read(65536).decode("utf-8", "ignore")
            if not body.strip():
                return False
            from .visual_gate import is_error_page
            if is_error_page(body):
                return False
        return True
    except urllib.error.HTTPError:
        # A framework error page is not a healthy preview.
        return False
    except Exception:
        return False


HEALTH_DECLARATION_FILE = "boss.preview.health"
#: The readiness twin of boss.preview.health: a service may declare where it is READY instead.
READY_DECLARATION_FILE = "boss.preview.ready"

#: Where a SERVICE says it is up when nothing is declared, asked in this order after the
#: declared path. An API gateway answers 404 at `/` by design — it routes only what its config
#: names — and serves /healthz and /readyz (northgate-gateway, wfr_51eb3963, BOSSAPP-1308).
SERVICE_HEALTH_PATHS: tuple[str, ...] = ("/healthz", "/readyz")


def _declared_path_in(workdir: Optional[Path], name: str) -> Optional[str]:
    try:
        line = (Path(workdir) / name).read_text(errors="ignore").strip()
    except (OSError, TypeError):
        return None
    line = line.splitlines()[0].strip() if line else ""
    if line.startswith("/") and "://" not in line and len(line) < 300:
        return line
    return None


def preview_health_path(workdir: Optional[Path]) -> str:
    """The path a preview's health check asks for: the one line of boss.preview.health, else
    boss.preview.ready, else the health check the app's own boss.deploy.yaml declares, else `/`.

    ONE DECLARATION OF HEALTH, NOT TWO. An API with nothing at `/` (a JSON order service, a
    Dropwizard `/hello`) declares `health: [{url: http://127.0.0.1:8000/health}]` for its deploy
    and was then failed by its preview as "no page at the site root — check that the build
    produced a UI and not only an API", because the preview only read its own file. The deploy
    manifest is the app saying where it is healthy; the preview asks the same path."""
    return (_declared_path_in(workdir, HEALTH_DECLARATION_FILE)
            or _declared_path_in(workdir, READY_DECLARATION_FILE)
            or _declared_deploy_health_path(workdir) or "/")


def service_health_paths(declared: str = "/") -> list[str]:
    """The paths that say a SERVICE is up, in the order they are asked: the declared health or
    ready path (preview_health_path), then /healthz, then /readyz."""
    out = [declared] if declared and declared != "/" else []
    return out + [p for p in SERVICE_HEALTH_PATHS if p not in out]


def _declared_deploy_health_path(workdir: Optional[Path]) -> Optional[str]:
    """The path of the first health check in the app's boss.deploy.yaml, or None."""
    from .app_deploy_manifest import DEFAULT_MANIFEST_PATH, ManifestError, load_manifest

    if workdir is None:
        return None
    try:
        manifest = load_manifest(Path(workdir) / DEFAULT_MANIFEST_PATH)
    except (OSError, TypeError, ValueError, ManifestError):
        return None
    for check in manifest.health:
        path = health_url_path(check.url)
        if path:
            return path
    return None


def health_url_path(url: Any) -> Optional[str]:
    """The path of a health check URL, or None. A deploy check is written against its target
    ("{target.public_url}/healthz", or with a port, "{target.public_url}:8080/healthz"): the
    placeholder and any `:port` after it are the host, the rest is the path. Read whole it held
    a `{` and was dropped, so northgate-gateway's preview asked `/` (BOSSAPP-1308)."""
    from urllib.parse import urlsplit

    raw = re.sub(r"^\{[^{}]*\}(?::\d+)?", "", str(url or "").strip())
    path = urlsplit(raw).path if "://" in raw else raw.split("?", 1)[0].split("#", 1)[0]
    if path.startswith("/") and len(path) < 300 and "{" not in path:
        return path
    return None


def preview_start_timeout(workdir: Optional[Path], default: float = 180.0, *,
                          changed: Optional[list[str]] = None,
                          limit: Optional[float] = None,
                          command: Optional[list[str]] = None) -> float:
    """A Java service builds its jar (and downloads its dependencies) before it binds. `workdir`
    is the app's directory, or a checkout whose app app_root finds from `changed`.

    PASS `changed` FOR A SHARED REPOSITORY. Without it the app is placed from the checkout alone,
    and a pom.xml at the root of a repository that holds a Node app among others made that Node
    app "Java": its preview waited 600 s instead of 180 s (crun_16c5e245, 2026-10-18). That
    repository has its package.json at the root beside the pom.xml, so even `changed` places the
    app at the root: given the `command` that will start it, the Java window applies only when
    that command builds or runs Java. `limit` caps the answer for a caller that must not wait
    that long whatever the app is."""
    from . import app_root

    try:
        seconds = (max(default, 600.0)
                   if workdir and (command is None or _command_is_java(command))
                   and app_root.java_build(workdir, changed=changed)[1]
                   else default)
    except OSError:
        seconds = default
    return min(seconds, limit) if limit else seconds


_JAVA_LAUNCHERS = frozenset({"mvn", "mvnw", "gradle", "gradlew", "java", "jbang"})


def _command_is_java(command) -> bool:
    """Does this start command build or run Java (`./mvnw spring-boot:run`, `java -jar …`)?"""
    words = command if isinstance(command, (list, tuple)) else [str(command or "")]
    for word in re.split(r"[\s;&|()]+", " ".join(str(w) for w in words)):
        if word.rsplit("/", 1)[-1] in _JAVA_LAUNCHERS:
            return True
    return False


def _http_ok(port: int, path: str = "/") -> bool:
    return _url_ok(f"http://127.0.0.1:{port}{path if path != '/' else ''}", check_body=True)


def _answers_2xx(port: int, path: str) -> bool:
    """Does `path` on `port` answer 2xx? A health route's body is its own business (an empty 200
    or `ok` is a healthy service), so only the status counts."""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=2)
        try:
            conn.request("GET", path or "/")
            return 200 <= int(conn.getresponse().status) < 300
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — nothing answering is not up
        return False


def _serving(port: int, health_path: str = "/", *, service: bool = False) -> bool:
    """Is the app on `port` up for a preview?

    A page at the health path (`/` unless declared) is up, as before. A SERVICE is up when its
    health says so: when the app DECLARED a health/ready path (preview_health_path), or its tree
    is a service (app_tree_kind, `service=True`), the declared path, /healthz and /readyz are
    asked in that order and a 2xx on any is up. northgate-gateway answered 404 at `/` and 200 at
    /healthz, and its preview was failed as "no page at the site root" (BOSSAPP-1308). A UI
    never passes on its /healthz: a web app whose static build is missing answers 404 at `/`
    and must still fail.

    THE RULE FOR A 404 AT `/` ON A SERVICE (ENT-REC-11): it is up only when it HAS a health
    route — one it declared that answers 2xx, or a /healthz or /readyz that answers 2xx while a
    path no app routes (NO_SUCH_ROUTE) does not. An app that answers 2xx at every path but 404s
    at `/` has no health route at all: its /healthz is its catch-all, and its one missing route
    is the home it lost. That is failed ("GET / returned 404"), never up."""
    if _http_ok(port, health_path):
        return True
    declared = health_path not in ("", "/")
    if not (declared or service):
        return False
    if declared and _answers_2xx(port, health_path):
        return True     # the app's own word for its health route
    return _has_health_route(port, health_path)


#: A path no app routes: what a catch-all handler answers (_serving's rule for a service).
NO_SUCH_ROUTE = "/__boss_no_such_route__"


def _has_health_route(port: int, health_path: str = "/") -> bool:
    """Does a conventional health path (/healthz, /readyz) answer 2xx as a ROUTE of its own,
    rather than as a catch-all that answers 2xx at every path?"""
    fallbacks = [p for p in service_health_paths(health_path) if p != health_path]
    if not any(_answers_2xx(port, p) for p in fallbacks):
        return False
    return not _answers_2xx(port, NO_SUCH_ROUTE)


#: Statuses that say the ROUTE is not there, as opposed to "not ready yet". An app answering
#: one has bound and is routing requests; waiting longer does not grow it a route.
ABSENT_ROUTE_STATUSES = (404, 410)

#: How long a port may keep answering ABSENT_ROUTE_STATUSES at the health path before discovery
#: calls it a failure. A short grace, not zero, for a server that binds a moment before it
#: mounts its routes — but seconds, never the start window: the Onboarding Path Builder's
#: preview answered 404 at `/` from its first second and was polled for 600 s, holding its
#: build's job (and the build's follow-ups) the whole time.
ABSENT_ROUTE_GRACE_SECONDS = 15.0

#: How long the serve proof waits for the ASSIGNED port once the app already serves on a port
#: of its own choosing (_discover_working_port `assigned_first`): an app that bound 5999 is not
#: about to bind $PORT as well, but a log naming another URL a moment before $PORT binds is.
WRONG_PORT_GRACE_SECONDS = 5.0


def _route_absent(port: int, path: str = "/") -> Optional[int]:
    """The status when `path` on `port` answers one of ABSENT_ROUTE_STATUSES, else None."""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=2)
        try:
            conn.request("GET", path or "/")
            status = int(conn.getresponse().status)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — nothing answering is "not ready", not "absent"
        return None
    return status if status in ABSENT_ROUTE_STATUSES else None


def _diagnose_listening_port(log_path: str, port_hint: int,
                             health_path: str = "/",
                             internal_ports: Optional[Iterable[int]] = None) -> Optional[str]:
    """Why a port that IS listening still failed the health check.

    "app did not serve HTTP within timeout" describes two opposite situations and distinguishes
    neither: nothing ever bound (the build failed), or the app bound fine and answered the probe
    with something _http_ok rejects. The interview-scorecard app was the second — it serves
    /api/* and /metrics and has no route at all for "/", so the probe's 404 read as dead. The
    log said "Serving the interview scorecard app on http://0.0.0.0:47053" and the operator was
    told it never served, which sent everyone looking at the wrong half of the system.

    Returns a sentence naming the port and what the health path (`/` unless the app declares
    one — preview_health_path) actually answered, or None when nothing is listening (in which
    case the generic timeout really is the right description). It asks the SAME path the
    readiness check asked: a JSON API declaring `/health` that 404s there was reported as
    "GET / returned 404", a path nobody had asked about.
    """
    path = health_path if (health_path or "").startswith("/") else "/"
    for port in _candidate_ports(log_path, port_hint, internal_ports):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                continue
        try:
            response = urllib.request.urlopen(
                f"http://127.0.0.1:{port}{path if path != '/' else ''}", timeout=2)
            status, body = int(response.status), response.read(65536)
            if not body.strip():
                return (f"the app IS listening on port {port}, but GET {path} returned {status} "
                        f"with an empty body, so there is no page to preview.")
            from .visual_gate import error_page_marker

            # THE REASON, never "the health check rejected the page": _url_ok rejects a 2xx
            # body only when it renders an error page, so name the words it rendered.
            marker = error_page_marker(body.decode("utf-8", "ignore"))
            if marker:
                return (f"the app IS listening on port {port} and GET {path} returned {status}, "
                        f"but the page it rendered is an error page (it shows "
                        f"\"{marker.strip()}\").")
            # It answers with a real page NOW: it was slow, not broken.
            return (f"the app IS listening on port {port} and GET {path} now returns {status} "
                    f"with a page, but it did not answer within the start window.")
        except urllib.error.HTTPError as http_error:
            if path != "/":
                return (f"the app IS listening on port {port}, but GET {path} returned "
                        f"{http_error.code}. It serves no health route at the path it declares "
                        f"(boss.deploy.yaml health / boss.preview.health) — fix the route or the "
                        f"declaration.")
            if http_error.code in ABSENT_ROUTE_STATUSES and _answers_2xx(port, NO_SUCH_ROUTE):
                return (f"the app IS listening on port {port}, but GET / returned "
                        f"{http_error.code} while every other path answers 2xx (a catch-all), "
                        f"so it has no health route either: the home route `/` is missing. "
                        f"Serve `/` (or declare the service's health path in "
                        f"boss.preview.health / boss.deploy.yaml health).")
            return (f"the app IS listening on port {port}, but GET / returned "
                    f"{http_error.code}, and neither "
                    f"{' nor '.join(SERVICE_HEALTH_PATHS)} answered 2xx. It serves no page "
                    f"at the site root and no health route — a UI must serve `/`; a service "
                    f"declares its health path (boss.preview.health / boss.preview.ready, or "
                    f"health in boss.deploy.yaml) or serves /healthz.")
        except Exception:  # noqa: BLE001 — a port that will not answer is a port that failed
            return (f"the app IS listening on port {port} but GET {path} did not complete.")
    return None


#: What the preview checker tells the operator to do, per failure kind. One table, so anything
#: that must recognise the checker's OWN words — rather than the failure's — can read them all:
#: `turn_subject.cause_marks` refuses to count an answer that only repeats this advice as one
#: that used the recorded failure (the port_timeout misdiagnosis was exactly that).
START_FAILURE_ADVICE: dict[str, str] = {
    # BOSSAPP-860: the app ran, but its own HTTPS origin (BOSS_PREVIEW_EXPOSE) was not verified.
    "expose_failed": ("The app started, but BOSS could not give it its own HTTPS origin and "
                      "verify it from outside: check the boss-expose helper and its backend "
                      "(tailscale serve or Caddy), or turn BOSS_PREVIEW_EXPOSE off."),
    "no_page_at_root": ("The app started but serves nothing at '/'. Check that the build "
                        "produced a UI and not only an API, then preview it again."),
    "no_health_route": ("The app started but its declared health path answered 404. Fix the "
                        "route, or the health path in boss.deploy.yaml / boss.preview.health, "
                        "then preview it again."),
    "clone_failed": "Check repository access and the task branch, then retry.",
    "command_missing": "Add boss.preview.command or retry with an explicit command.",
    "port_timeout": ("Inspect startup logs, ensure HOST/PORT are honored, or retry in Docker "
                     "mode."),
    "boot_crash": ("The app crashed while starting — read the error in its log (an import or "
                   "syntax error is a code fix, not a port), fix it, then preview again."),
    "migration_needed": ("The app needs database migrations applied before it can start — "
                         "check its migration files and DATABASE_URL, then preview again."),
    # The app runtime contract (app_runtime_contract, docs/community/APP_RUNTIME_CONTRACT.md).
    "port_refused": ("A connect on loopback was refused: bind internal services to a port "
                     "between $BOSS_SANDBOX_LOOPBACK_PORT_START and _END (the only loopback ports "
                     "the sandbox allows besides $PORT), then preview again."),
    "prerender_needs_api": ("`next build` failed prerendering a page that reads the API: make "
                            "data-driven pages dynamic (force-dynamic / cache: 'no-store') with an "
                            "'unavailable' state, then preview again."),
}

#: The checker's own wrapper sentences around a failure, as they appear in a step's error.
CHECKER_LABELS: tuple[str, ...] = (
    "app did not serve HTTP within timeout",
    "container did not serve HTTP",
    "the preview it started finished as",
    "Traceback (most recent call last)",
)


#: What a cold-DB / pending-migration error looks like in an app's own output.
MIGRATION_MARKERS: tuple[str, ...] = (
    "migration_needed",
    "needs db migration",
    "undefinedtable",
    "no such table",
    "pendingmigrationerror",
    "unapplied migration",
    "you have unapplied migrations",
    "target database is not up to date",
    "can't locate revision identified by",
    "p2021",
    "p3005",
    "alembic upgrade",
    "prisma migrate",
    "database is not migrated",
    "schema has not been initialized",
)

_MIGRATION_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(r'(?:relation|table)\s+["\']?[\w.]+["\']?\s+does not exist', re.I),
    re.compile(r'column\s+["\']?[\w.]+["\']?\s+(?:of relation\s+\S+\s+)?does not exist', re.I),
)


def _is_migration_error(lowered: str) -> bool:
    if any(marker in lowered for marker in MIGRATION_MARKERS):
        return True
    return any(pattern.search(lowered) for pattern in _MIGRATION_REGEXES)


#: What a CRASH looks like in an app's own output, as opposed to an app that is slow to bind.
#: Lower-case; matched against the failure message, which carries the log's error lines.
CRASH_MARKERS: tuple[str, ...] = (
    "traceback (most recent call last)",
    "importerror",
    "modulenotfounderror",
    "syntaxerror",
    "cannot find module",
    "err_module_not_found",
    "the app exited",
    "segmentation fault",
    "panic:",
)


def _classify_start_failure(message: str, *, exited: Optional[bool] = None) -> tuple[str, str]:
    lowered = message.lower()
    if lowered.startswith("expose:"):
        return "expose_failed", START_FAILURE_ADVICE["expose_failed"]
    # AN APP THAT IS LISTENING DID NOT TIME OUT. Checked before the generic "port" rule below,
    # which matches the word in this message too and labelled it port_timeout — telling the
    # operator to "ensure HOST/PORT are honored" about an app that honoured both and bound
    # exactly as asked. The fix here is a UI, not a port.
    if "prerender_needs_api:" in lowered or "error occurred prerendering page" in lowered:
        kind = "prerender_needs_api"
    elif "port_refused:" in lowered:
        kind = "port_refused"
    elif "no page at the site root" in lowered:
        kind = "no_page_at_root"
    elif "no health route at the path it declares" in lowered:
        kind = "no_health_route"
    elif "clone" in lowered:
        kind = "clone_failed"
    elif _is_migration_error(lowered):
        kind = "migration_needed"
    # A CRASH IS A CRASH, whatever wrapper sentence it arrives in. boss-1, 2026-10-02: a
    # Preview step died on an ImportError at import time; the message said "app did not serve
    # HTTP within timeout … ImportError …", the "did not serve" rule below won, and the row was
    # labelled port_timeout with "ensure HOST/PORT are honored" — sending the operator, and the
    # agent asked about it, after a port that was never the problem. A process that exited, or
    # a log that shows a traceback, is checked BEFORE the timeout rule.
    elif exited or any(marker in lowered for marker in CRASH_MARKERS):
        kind = "boot_crash"
    elif "detect" in lowered or "command" in lowered:
        kind = "command_missing"
    elif "did not serve" in lowered or "port" in lowered:
        kind = "port_timeout"
    else:
        kind = "boot_crash"
    return kind, START_FAILURE_ADVICE[kind]


def _detect_migration_command(workdir: Path) -> Optional[str]:
    """Detect a database migration command from the previewed repository, or None."""
    if (workdir / "alembic.ini").is_file() or (workdir / "alembic").is_dir():
        if (workdir / ".venv" / "bin" / "alembic").is_file():
            return ".venv/bin/alembic upgrade head"
        return f"{shlex.quote(sys.executable)} -m alembic upgrade head"
    if (workdir / "prisma" / "schema.prisma").is_file():
        if (workdir / "prisma" / "migrations").is_dir():
            return "npx prisma migrate deploy"
        return "npx prisma db push --skip-generate"
    if (workdir / "manage.py").is_file() and any(workdir.glob("**/migrations")):
        return f"{shlex.quote(sys.executable)} manage.py migrate --noinput"
    pkg = workdir / "package.json"
    if pkg.is_file():
        try:
            scripts = (json.loads(pkg.read_text(encoding="utf-8")) or {}).get("scripts") or {}
        except (OSError, ValueError, TypeError):
            scripts = {}
        if isinstance(scripts, dict):
            for key in ("db:migrate", "migrate"):
                val = str(scripts.get(key) or "").strip()
                if val:
                    return f"npm run {key}"
    for rel in ("migrations", "db/migrations"):
        mdir = workdir / rel
        if mdir.is_dir() and sorted(mdir.glob("*.sql")):
            return (
                f"{shlex.quote(sys.executable)} -c "
                "\"import os, pathlib, psycopg; "
                "url = os.environ.get('DATABASE_URL', ''); "
                "assert url, 'DATABASE_URL is not set for SQL migration'; "
                "conn = psycopg.connect(url); "
                f"files = sorted(pathlib.Path({rel!r}).glob('*.sql')); "
                "with conn.transaction(): "
                "[conn.execute(f.read_text(encoding='utf-8')) for f in files]; "
                "conn.close()\""
            )
    return None


def _run_preview_migration(workdir: Path, *, preview_id: str, project_id: Optional[str],
                           env: dict[str, str], cmd: str) -> tuple[bool, str]:
    """Run one bounded database migration inside the preview's own sandbox/DB owner."""
    try:
        proc = owned_process.run(
            ["sh", "-lc", cmd],
            cwd=str(workdir),
            env=env,
            owner=owned_process.Owner("preview", preview_id, project_id),
            timeout=120,
            capture_output=True,
            text=True,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode == 0, output[-2000:]
    except subprocess.TimeoutExpired:
        return False, "database migration timed out after 120s"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _candidate_ports(log_path: str, port_hint: int,
                     internal_ports: Optional[Iterable[int]] = None) -> list[int]:
    """Ordered candidates that unambiguously belong to THIS app:
    1) the URL/port the framework printed in its own log, then
    2) the PORT we injected via env (apps that honour it).
    Deliberately NOT process-tree lsof — on a dev box that picks up unrelated local services
    (Docker, Neo4j, IDEs) that also answer HTTP.

    NEVER AN INTERNAL SERVICE'S PORT (`internal_ports`, launch_internal_ports): the app runtime
    contract puts an API behind the web app on the loopback slice, and it logs "listening on
    http://127.0.0.1:24050" seconds before `next build` lets the storefront bind $PORT. Taken as
    the web port, the preview answered 404 at `/` and the serve proof failed the build as
    "listening on 24050, expected $PORT" (G25, the Marquee Retail builds). The assigned $PORT is
    always a candidate, even inside the slice."""
    ordered: list[int] = []
    seen: set[int] = set(int(p) for p in (internal_ports or ()) if int(p) != int(port_hint))

    def add(p: int):
        if p not in seen:
            seen.add(p)
            ordered.append(p)

    try:
        log = open(log_path, errors="ignore").read()
        for m in re.finditer(r"https?://[^\s/]*?:(\d{2,5})\b", log):
            add(int(m.group(1)))
        for m in re.finditer(r"(?:port|listening on)\D{0,8}(\d{3,5})\b", log, re.I):
            add(int(m.group(1)))
    except Exception:
        pass
    add(port_hint)
    return ordered


#: Lines that carry the REASON a build died, as opposed to the frames underneath it.
_ERROR_LINE_MARKERS = (
    "error", "err!", "failed", "cannot find", "could not resolve", "not found",
    "unexpected", "syntaxerror", "typeerror", "referenceerror", "eaddrinuse",
    "permission denied", "enoent", "missing", "does not exist", "undefinedtable",
    "no such table", "pendingmigration", "unapplied migration",
)


def _why_it_failed(log_path: str, limit: int = 900) -> str:
    """The part of a build log that says what went wrong.

    The old version kept the LAST 300 characters, which for a Node stack trace is the least
    informative end of the file — the operator got three frames of
    `rollup/dist/es/shared/parseAst.js` and no error message. Real example, repeated 49 times,
    with nothing anywhere naming the cause.

    So: surface the error LINES first, then the tail for context. A diagnostic that reliably
    omits the diagnosis is worse than no diagnostic, because it looks like one.
    """
    try:
        text = Path(log_path).read_text(errors="ignore")
    except Exception:  # noqa: BLE001
        return "log unavailable."
    return why_it_failed_text(text, limit)


def why_it_failed_text(text: str, limit: int = 900) -> str:
    """_why_it_failed over text in hand — the APP's own section of a start's log
    (app_start.split_output), so an install step's lines are never read as the app's error."""
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return "log was empty."
    culprits = [ln for ln in lines
                if any(m in ln.lower() for m in _ERROR_LINE_MARKERS)
                and not ln.lstrip().startswith("at ")]  # stack frames are not the reason
    parts = []
    if culprits:
        # The LAST few matching lines: a build often warns early and dies late.
        parts.append("error: " + " | ".join(culprits[-3:])[:limit])
    parts.append("log tail: " + " ".join(lines[-6:])[:limit])
    return " ".join(parts)


def _discover_working_port(log_path: str, port_hint: int, timeout: float = 20.0,
                           proc: Optional[subprocess.Popen] = None,
                           health_path: str = "/", listener_uid: Optional[int] = None,
                           absent_grace: float = ABSENT_ROUTE_GRACE_SECONDS,
                           service: bool = False,
                           assigned_first: bool = False,
                           internal_ports: Optional[Iterable[int]] = None) -> Optional[int]:
    """Return the port the app actually serves HTTP on — its log-announced port first, then the
    injected PORT — each health-checked, so a neighboring local service is never mistaken for it.

    Given the process, stop waiting the moment it exits: an app that died on an ImportError at
    import time will never bind, and waiting out the full window only delays the real error.

    STOP WAITING THE MOMENT THE ANSWER IS "NO SUCH ROUTE", too. A port that keeps answering
    404/410 at the health path for ABSENT_ROUTE_GRACE_SECONDS has bound and is routing; it is
    not slow, it has nothing there. That was polled every 0.8 s for the whole window — 600 s
    for a build — before it was reported, while the caller held its job.

    `assigned_first` (the build's serve proof): THE PORT BOSS ASSIGNED is asked first, and a
    logged port that serves is returned only once the assigned one has stayed silent for
    WRONG_PORT_GRACE_SECONDS — so the caller can tell "serves on $PORT" from "serves, but on a
    port of its own" (ENT-REC-10), and a log line naming some other URL never outruns $PORT.

    `internal_ports` (launch_internal_ports): the ports of the app's INTERNAL services (its
    declared boss.preview.services, the contract's loopback slice). They are never the web port:
    the root page is asked of the web service only (G25)."""
    elsewhere_since: Optional[float] = None
    internal = frozenset(int(p) for p in (internal_ports or ()))

    def candidates() -> list[int]:
        ports = _candidate_ports(log_path, port_hint, internal)
        if assigned_first:
            ports = [port_hint] + [p for p in ports if p != port_hint]
        if listener_uid is None:
            return ports
        # A SANDBOXED preview's port is one ITS uid listens on. The log is the app's to write:
        # "listening on 8000" must not make BOSS's own API (or another preview) its preview.
        mine = ports_listened_by(listener_uid)
        return ports if mine is None else [p for p in ports if p in mine]

    deadline = time.time() + timeout
    absent_since: dict[int, float] = {}
    while time.time() < deadline:
        for port in candidates():
            if _serving(port, health_path, service=service):
                if not assigned_first or port == port_hint:
                    return port
                elsewhere_since = elsewhere_since or time.time()
                if time.time() - elsewhere_since >= WRONG_PORT_GRACE_SECONDS:
                    return port
                continue
            if _route_absent(port, health_path) is None:
                absent_since.pop(port, None)
            elif time.time() - absent_since.setdefault(port, time.time()) >= absent_grace:
                return None
        if proc is not None and proc.poll() is not None:
            # One last look: a server that forked and exited its parent may be up by now.
            for port in candidates():
                if _serving(port, health_path, service=service):
                    return port
            return None
        time.sleep(0.8)
    if assigned_first:
        # A slow start can consume the wrong-port grace period. At the deadline,
        # check the assigned port first and verify any logged alternative still serves.
        for port in candidates():
            if _serving(port, health_path, service=service):
                return port
    return None


# Names the coding agent's allow-list passes ON PURPOSE because the AGENT needs them to buy
# model turns — and that an app it wrote has no business holding (see app_environment).
_MODEL_CREDENTIAL_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "OPENAI_")


def _is_model_or_credential(name: str) -> bool:
    from .agent_env import SECRET_SHAPED

    upper = name.upper()
    return upper.startswith(_MODEL_CREDENTIAL_PREFIXES) or any(m in upper for m in SECRET_SHAPED)


def app_environment(workdir: Path, port: int, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The environment an app BOSS starts (preview or serve proof) runs with.

    Agent-written code, so the agent's rules: agent_environment withholds DATABASE_URL, deploy
    tokens and every credential-shaped name. This was `{**os.environ, ...}`, so the serve proof
    ran a build's app — code an agent wrote minutes earlier — on the worker with the worker's
    whole environment (second review of f16b5d4), the same exposure that let an agent's test
    suite clear a production database on 2026-09-02 (see agent_env).

    AND THEN LESS THAN THE AGENT. agent_environment is the CODING AGENT's allow-list, and it
    lets ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN and ANTHROPIC_BASE_URL through on purpose:
    the agent cannot work without its model credential. b63717c handed that list to the app as
    is, so every serve proof and every host preview started agent-written code holding the
    install's model credential — an app that logs its environment, or a dependency that ships
    it somewhere, spends the operator's model account (third review of b63717c). The app never
    needs it, so every ANTHROPIC_*/CLAUDE_*/OPENAI_* name and every credential-shaped name an
    operator let through BOSS_AGENT_ENV_ALLOW for the agent is removed here.

    PORT and HOST are set AFTER the filter: they are values BOSS chose for this launch, not
    anything inherited, and agent_environment's allow-list (built for the coding agent) does
    not name them. HOME and the npm cache point at the (writable) workdir: the container's
    /home/boss/.npm is owned by root (from the global claude-code install), so `npm install`
    would fail with EACCES ("chown -R 100:101 /home/boss/.npm").
    """
    from .agent_env import agent_environment

    env = agent_environment(os.environ, {
        "PYTHONUNBUFFERED": "1", "npm_config_cache": str(workdir / ".npm-cache"),
        "npm_config_fund": "false", "npm_config_audit": "false",
        "npm_config_update_notifier": "false"})
    env = {k: v for k, v in env.items() if not _is_model_or_credential(k)}
    env.update({"PORT": str(port), "HOST": "0.0.0.0", "HOME": str(workdir)})
    # THE APP RUNTIME CONTRACT's version (app_runtime_contract): every app BOSS starts is told
    # it runs under the contract (PORT, the internal slice, DATABASE_URL).
    from .app_runtime_contract import contract_environment

    env.update(contract_environment())
    # Cross-app links (F5): values BOSS computed for THIS launch (preview_link_environment),
    # added after the filter like PORT, never inherited.
    env.update(extra or {})
    # ...and never over the launch's own PORT/HOST: launch_app waits on the port it returns, so
    # an `extra` PORT (a boss.deploy.yaml literal `PORT: "3000"`) had the app bind one port
    # while BOSS probed another (the release gate's known-good app, 2026-11-07).
    env.update({"PORT": str(port), "HOST": "0.0.0.0"})
    return env


def launch_app(workdir: Path, command: list[str], log_path: str, *,
               owner: Optional["owned_process.Owner"] = None,
               expires_at=None, port: Optional[int] = None,
               extra_env: Optional[dict[str, str]] = None) -> tuple[subprocess.Popen, int]:
    """Start ONE app the way a preview does: PORT/HOST injected, output to log_path, low
    priority, its own process group. Returns (process, the PORT it was given).

    The single launcher. The build's serve proof (prove_app_serves) and the host preview both
    call it, so "it served when the build checked" and "it serves in preview" are the same
    claim about the same invocation, not two launchers that can drift apart.
    """
    port_hint = port or _free_port()
    env = app_environment(workdir, port_hint, extra_env)
    # THE APP'S OWN OUTPUT, TOLD APART (app_start.marked): an install chained in front of the
    # start prints a marker first, so a failure quotes the app, never npm install's last line.
    from . import app_start as _app_start

    command = _app_start.marked(list(command))
    logf = os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                             0o600), "w")
    try:
        # OWNED (owned_process): the serve proof belongs to the build that runs it (the
        # enclosing owner scope) and dies with it; a preview passes its own `owner`, so it
        # outlives the build that started it and ends when the preview does.
        proc = owned_process.popen(_low_priority(command), cwd=str(workdir), env=env, stdout=logf,
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   owner=owner, expires_at=expires_at,
                                   resource="process_group")
    finally:
        logf.close()
    return proc, port_hint


def wrong_port_note(port: Optional[int], assigned: Optional[int]) -> Optional[str]:
    """The preview's note when the app serves on a port of its own instead of the $PORT BOSS
    gave it (ENT-REC-10), else None."""
    if not port or not assigned or int(port) == int(assigned):
        return None
    return (f"the app is listening on {port}, not $PORT ({assigned}): the preview follows it, "
            f"but a deploy gives the app its port and will find nothing there. Read the port "
            f"from the PORT environment variable.")


def _serve_failure(log_path: str, port_hint: int, health_path: str = "/",
                   internal_ports: Optional[Iterable[int]] = None) -> str:
    """Why an app did not serve, in the words the preview has always used. Call BEFORE killing
    it: once it is dead, "never bound" and "bound and served the wrong thing" look the same."""
    listening = _diagnose_listening_port(log_path, port_hint, health_path, internal_ports)
    if listening:
        return listening + " " + _why_it_failed(log_path)
    return "app did not serve HTTP within timeout. " + _why_it_failed(log_path)


# ------------------------------------------------------------------------------------------ #
# THE APP RUNTIME CONTRACT, APPLIED (app_runtime_contract, docs/community/APP_RUNTIME_CONTRACT.md).
# ------------------------------------------------------------------------------------------ #

def _append_boss_line(log_path: Optional[str], line: str) -> None:
    """BOSS's own diagnosis, in the preview's log, marked as BOSS's."""
    if not log_path:
        return
    with contextlib.suppress(OSError):
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "a") as out:
            out.write(f"\n[boss] {line}\n")


def contract_diagnosis(why: str, own_output: str, env: Optional[dict] = None,
                       log_path: Optional[str] = None) -> str:
    """`why` with the contract's own failure named first when the app's output shows it: a
    refused loopback connect (port_refused) or a `next build` prerender failure
    (prerender_needs_api). The sentence also goes into the log."""
    from . import app_runtime_contract as contract

    found = (contract.prerender_failure(own_output)
             or contract.refused_connect_diagnosis(own_output, env or {}))
    if not found or found.split(":", 1)[0] in why:
        return why
    _append_boss_line(log_path, found)
    return f"{found} {why}"


def seed_preview_database(workdir: Path, app_dir: Optional[Path], *, preview_id: str,
                          project_id: Optional[str], extra_env: dict) -> Optional[str]:
    """Run the app's boss.preview.seed (migrate + seed its fresh preview database) before it
    starts. None when done or not declared, else why it failed."""
    from . import app_runtime_contract as contract

    cmd = contract.read_seed_command(app_dir)
    if not cmd:
        return None
    env = app_environment(workdir, 0, extra_env)
    env.pop("PORT", None)
    ok, out = _run_preview_migration(Path(app_dir or workdir), preview_id=preview_id,
                                     project_id=project_id, env=env, cmd=cmd)
    if ok:
        return None
    hint = contract.refused_connect_diagnosis(out, extra_env) or ""
    return (f"migration_needed: the preview database seed `{contract.SEED_FILE}` failed: "
            f"{(out or '').strip()[-300:] or 'it exited non-zero without output'} {hint}").strip()


def declared_services(workdir: Path, app_dir: Optional[Path]):
    """(services, refusal) a launch declares in boss.preview.services: beside the app's own
    directory, else at the tree's root, where a monorepo's root boss.preview.command declares
    every service it starts (the complex-app fixture)."""
    from . import app_runtime_contract as contract

    for where in [d for d in (app_dir, workdir) if d is not None]:
        if (Path(where) / contract.SERVICES_FILE).is_file():
            return contract.read_services(where)
    return [], None


def launch_internal_ports(workdir: Path, app_dir: Optional[Path],
                          env: dict[str, str]) -> frozenset[int]:
    """THE PORTS THAT ARE NEVER THE WEB PORT of one launch (G25): every port its declared
    internal services resolve to (boss.preview.services) and the contract's loopback slice
    ($BOSS_SANDBOX_LOOPBACK_PORT_START.._END) it was handed. The web server binds $PORT; an API
    on the slice answers /healthz first and is not the app's root page. One answer for the
    serve proof, the preview and its respawn (_discover_working_port `internal_ports`)."""
    from . import app_runtime_contract as contract

    ports: set[int] = set()
    allowed = contract.AllowedPorts.from_env(env)
    if allowed.internal and 0 <= allowed.internal[1] - allowed.internal[0] < 1000:
        ports.update(range(allowed.internal[0], allowed.internal[1] + 1))
    declared, _refused = declared_services(workdir, app_dir)
    for svc in declared:
        port = svc.resolve_port(env)
        if port:
            ports.add(int(port))
    web = allowed.web
    return frozenset(p for p in ports if p != web)


def preview_services_health(workdir: Path, app_dir: Optional[Path], *, web_port: int,
                            web_health: str, env: dict, log_path: Optional[str] = None,
                            within: Optional[float] = None) -> tuple[list[dict], dict]:
    """The services a running preview is checked on (its web server and every service its
    boss.preview.services declares, ports resolved), and their first health report: a service
    still starting gets `within` seconds (BOSS_PREVIEW_SERVICES_WAIT, default 30)."""
    from . import app_runtime_contract as contract

    declared, refused = declared_services(workdir, app_dir)
    services = contract.resolved_services(
        web_port, web_health, declared, env,
        web_ready=_declared_path_in(app_dir or workdir, READY_DECLARATION_FILE))
    if within is None:
        try:
            within = float(os.environ.get("BOSS_PREVIEW_SERVICES_WAIT") or 30)
        except ValueError:
            within = 30.0
    report = contract.wait_until_healthy(
        services, within=within if declared else 0.0, env=env,
        log_reader=(lambda: _read_log(log_path)[-16000:]) if log_path else None)
    if refused:
        report["state"] = "degraded"
        report["reasons"] = [refused, *report.get("reasons", [])][:6]
    if report["state"] != "ok":
        _append_boss_line(log_path, "preview degraded: " + "; ".join(report.get("reasons") or []))
    return services, report


def record_preview_health(engine, preview_id: str, report: dict, *,
                          services: Optional[list] = None, project_id: Optional[str] = None,
                          previous: Optional[str] = None, announce: bool = False) -> None:
    """Keep a preview's health on its row; a change of state is an event (degraded/recovered)."""
    try:
        with begin(engine) as c:
            if services is not None:
                c.execute(text("UPDATE app_previews SET services = CAST(:s AS JSONB) WHERE id = :id"),
                          {"id": preview_id, "s": json.dumps(services)})
            c.execute(text("UPDATE app_previews SET health = CAST(:h AS JSONB) WHERE id = :id"),
                      {"id": preview_id, "h": json.dumps(report)})
            state = report.get("state")
            if (announce and state != "ok") or (previous is not None and previous != state):
                kind = "app_preview.degraded" if state != "ok" else "app_preview.recovered"
                emit_event(c, project_id or "", kind, "boss", "app_preview", preview_id,
                           {"reasons": report.get("reasons") or []})
    except Exception as exc:  # noqa: BLE001 — health bookkeeping never fails the preview
        logger.warning("preview %s: health not recorded (%s)", preview_id, type(exc).__name__)


def monitor_preview_health(engine, *, limit: int = 50) -> dict[str, int]:
    """THE PREVIEW KEEPS BEING CHECKED WHILE IT RUNS (G27): every running preview's declared
    services are probed again (the reaper's tick) and a refused connect in its log since is
    named. A dead API under a live storefront reads `degraded` on the preview, with why."""
    from . import app_runtime_contract as contract

    out = {"checked": 0, "degraded": 0}
    with begin(engine) as c:
        rows = [dict(r) for r in c.execute(text(
            "SELECT id, project_id, log_path, container_id, services, health FROM app_previews "
            "WHERE status = 'running' AND jsonb_array_length(COALESCE(services, '[]'::jsonb)) > 0 "
            "ORDER BY created_at DESC LIMIT :n"), {"n": int(limit)}).mappings().all()]
    for row in rows:
        services = row.get("services") or []
        if isinstance(services, str):
            services = json.loads(services or "[]")
        previous = row.get("health") or {}
        if isinstance(previous, str):
            previous = json.loads(previous or "{}")
        env: dict[str, str] = {}
        for svc in services:
            if svc.get("role") == "web" and svc.get("port"):
                env["PORT"] = str(svc["port"])
        # A container preview's log is `docker logs` (Phase 0b-C); a local one's, its file.
        tail = (_read_log(row["log_path"])[-16000:] if row.get("log_path")
                else _docker_log_tail(row.get("container_id")))
        report = contract.check_services(services, log_text=tail)
        out["checked"] += 1
        out["degraded"] += int(report["state"] != "ok")
        if report["state"] != "ok" and report["state"] != (previous or {}).get("state"):
            _append_boss_line(row.get("log_path"),
                              "preview degraded: " + "; ".join(report.get("reasons") or []))
        record_preview_health(engine, row["id"], report, project_id=row.get("project_id"),
                              previous=(previous or {}).get("state") or "ok")
    return out


def get_preview(engine, preview_id: str, settings: Optional[Settings] = None) -> Optional[dict]:
    """One preview, by the id the start handed out (GET /v1/previews/{id}, G28)."""
    with begin(engine) as c:
        row = c.execute(text(
            "SELECT id,project_id,run_id,repo,branch,url,port,mode,substrate,build_substrate,"
            "sandbox_task_id,status,error,failure_kind,expires_at,created_at,steps,demo_logins,"
            "log_path,health,services FROM app_previews WHERE id = :id"),
            {"id": preview_id}).mappings().first()
    if row is None:
        return None
    out = dict(row)
    log = out.pop("log_path", None)
    out["log"] = {"name": Path(log).name if log else None,
                  "url": f"/v1/previews/{preview_id}/logs"}
    return publicize_preview(out, settings=settings)


# What the implement stage is told to produce. Kept here, beside the reader, so the prompt and
# find_run_declaration cannot describe two different files.
RUN_DECLARATION_INSTRUCTION = (
    "- GENERATED HTML REPORTS: a CLI can provide a browser preview without becoming a web app. "
    "Write boss.preview.report in its app directory: a JSON object with path (a relative HTML "
    "file) and prepare (a command that generates it from checked-in demo fixtures in a fresh clone). "
    "BOSS runs prepare and serves only that HTML file over HTTP; use self-contained HTML. "
    "Do not use xdg-open/open or boss.preview.command for this report mode. "
    "Generating a preview is not proof that functional acceptance tests pass.\n"
    "- HOW TO RUN IT (required if what you built serves HTTP — a web app, API or service): "
    "write a `boss.preview.command` file containing ONE shell command that starts the app "
    "and serves HTTP on the port in the `PORT` environment variable (bind 0.0.0.0). Put it in "
    "the app's own directory (the repository root for a root-level app); the command runs from "
    "that directory. For a Python module inside a package use `python3 -m pkg.module`, never "
    "`python3 pkg/module.py` — relative imports fail when a package module runs as a script. "
    "BOSS starts this exact command before the build can pass and fails the build, with the "
    "app's own error, if nothing answers HTTP. A library or CLI with no server writes no such "
    "file; its tests are how it is run.\n"
)
# The runtime contract travels with the run declaration: every stage that writes an
# implementation reads both (governed_code_task_service._run_declaration_rule).
from .app_runtime_contract import CONTRACT_INSTRUCTION as _CONTRACT_INSTRUCTION  # noqa: E402

RUN_DECLARATION_INSTRUCTION = RUN_DECLARATION_INSTRUCTION + _CONTRACT_INSTRUCTION


def _proof_tree(workdir: Path) -> Path:
    """A disposable copy of the build's tree to start the app in.

    In place would be wrong: the sandbox's diff is `git add -A`, so whatever the running app
    writes — a SQLite file, an npm cache, a log — would ride into the pull request. There is no
    micro-VM overlay: a micro-VM build is not proved on the host at all (see
    governed_code_task_service.app_serves_check_skip_reason).

    COPIED, NODE_MODULES INCLUDED. b63717c linked each node_modules into the build workdir to
    save the copy, so a declared `npm install && node server.js` — or any app that writes a cache
    under node_modules — wrote THROUGH the link into the build's own tree, and the proof changed
    the workdir it exists to leave alone (third review of b63717c). Nothing the proof's command
    may write is shared with the build: the whole tree is copied, links inside it kept as links
    (npm's .bin entries and workspace links are relative, so they resolve inside the copy).
    """
    # INSIDE THE RUN'S OWN DIRECTORY when the build is isolated. The app is launched as the run's
    # uid, and a mkdtemp under /tmp is BOSS-owned 0700: the run could not even cd into it, so
    # every declared command failed "can't cd to helpdesk-ai" and the app read as not serving
    # (crun_fe2dbbc8, crun_44005c92). The run directory is <uid>:boss 2770, so the copy is
    # reachable by the run and by BOSS and by no other uid.
    run_dir = None
    try:
        from . import sandbox_identity

        ident = sandbox_identity.current()
        if ident is not None and Path(workdir).resolve().is_relative_to(Path(ident.run_dir).resolve()):
            run_dir = Path(ident.run_dir)
    except Exception:  # noqa: BLE001 — not isolated: the old place
        run_dir = None
    # In the run's directory through the one safe maker (SandboxIdentity.make_dir): never a
    # path-based mkdtemp + chmod the run's uid can race.
    proof = (sandbox_identity.make_run_dir(ident, "boss-serve-proof-", 0o2777) if run_dir is not None
             else Path(tempfile.mkdtemp(prefix="boss-serve-proof-")))
    from .resource_ledger import claim_dir
    claim_dir(proof)
    # workspace_perms.copy_tree, never a bare copytree: the copy is BOSS's and the app runs as
    # the run's uid, so an executable must stay executable for "other" (crun_247435e1:
    # `sh: 1: tsx: Permission denied`, node_modules/tsx/dist/cli.mjs copied 0776).
    from . import workspace_perms

    workspace_perms.copy_tree(workdir, proof,
                              ignore=shutil.ignore_patterns(".git", "__pycache__", ".npm-cache"))
    return proof


# Suffixes of files that can change what an app DOES when started. A build that touched none of
# them (docs, tests, fixtures) changed nothing the serve proof could catch.
_RUNNABLE_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".html", ".vue",
                      ".svelte")
_RUNNABLE_NAMES = frozenset({"package.json", RUN_DECLARATION_FILE, "boss.preview.report", DECLARED_APP_FILE,
                             "Procfile", "requirements.txt", "pyproject.toml"})


def touches_runnable_source(changed: Optional[list[str]]) -> bool:
    """Did this build change anything that could alter how its app starts or what it serves?

    A web follow-up that edited only a README or only tests in boss-sandbox — a repo holding
    several apps — has nothing of its own to start, and asking the shared repo which app it is
    gets an honest "ambiguous". Failing that build for not serving was failing it for the
    repository's shape, not for its change.
    """
    for raw in changed or []:
        rel = str(raw).strip().lstrip("./")
        lowered = "/" + rel.lower()
        name = lowered.rsplit("/", 1)[-1]
        if (_is_py_test_path(rel) or "/docs/" in lowered or "/__tests__/" in lowered
                or ".test." in name or ".spec." in name):
            continue
        if name in {n.lower() for n in _RUNNABLE_NAMES} or name.endswith(_RUNNABLE_SUFFIXES):
            return True
    return False


def _entry_is_the_lineages(entry: tuple[str, str], files: list[str]) -> bool:
    """Did this lineage write the app `entry` names? A boss.preview.app naming an app the
    lineage never wrote (a root file merged in from elsewhere) is another app's (how_app_runs).
    """
    kind, value = entry
    value = value.strip().strip("/")
    if kind == "py":
        return value in files
    if value in ("", "."):
        return bool(files)
    return any(f == value or f.startswith(value + "/") for f in files)


def _repo_rel(path) -> str:
    rel = str(path).strip()
    return rel[2:] if rel.startswith("./") else rel


# How each source of a run command is named to a person reading a failure.
_COMMAND_SOURCES = {
    "declared": "the run command the build declared (boss.preview.command)",
    "derived": "the command for the app the build wrote (boss.preview.app)",
    "resolved": "the command the preview resolver chose",
}


def app_serves_failure_sentence(record: Optional[dict]) -> str:
    """ONE sentence for a failed serve proof, used everywhere it is shown.

    The blocked-run error, the convergence finding and the repair prompt each built their own
    from the record, and each said "BOSS ran `(no run command found)`" when nothing was run,
    ended in a dangling "— " when the record had no error, and never said WHICH command it was
    (declared by the build, or guessed). The record already distinguishes "exited (code N)
    before serving" from "started but did not answer HTTP"; this names what ran and where the
    command came from, and never claims a run that did not happen.
    """
    rec = record or {}
    command = rec.get("command")
    error = str(rec.get("error") or "").strip()
    if command:
        what = _COMMAND_SOURCES.get(str(rec.get("source") or ""), "a run command")
        head = f"BOSS ran {what}, `{command}`"
    else:
        head = "BOSS found no command that runs this app"
    return f"{head}: {error}" if error else f"{head}."


def app_serves_headline(record: Optional[dict]) -> str:
    """The failed serve proof as the ONE line a blocked build leads with: "the app did not start:
    tsx: Permission denied" — the gate that failed and the app's first error line, never the
    command or the log tail (those are in app_serves_failure_sentence and the Checks).

    crun_247435e1 ended "Blocked: the template's tests did not pass" although the template's
    tests passed: the connector smoke check could not run because the app never started, and
    the error named the consequence instead of the gate (app_serves) that failed."""
    rec = record or {}
    error = str(rec.get("error") or "").strip()
    if ((rec.get("needs_secret") and error.startswith("the app needs a secret"))
            or (rec.get("optional_unset") and error.startswith("the app must start without"))):
        # THE VARIABLE, by name (templates.run_env): a secret the app needs, or an optional one
        # it crashed without — never only the crash.
        return error.split(". ", 1)[0][:300]
    verb = ("the app did not start" if rec.get("exit_code") is not None or "exited" in error
            else "the app did not serve a usable page" if "is listening on port" in error.lower()
            else "the app did not serve HTTP")
    line = ""
    if "error: " in error:
        # _why_it_failed's "error: <line> | <line> log tail: …": the first culprit line.
        line = error.split("error: ", 1)[1].split(" log tail:", 1)[0].split(" | ", 1)[0]
    elif error:
        line = error.split(" log tail:", 1)[0]
        if ": " in line and line.startswith("the app "):
            line = line.split(": ", 1)[1]
    line = re.sub(r"^(?:/bin/)?sh: \d+: ", "", line.strip()).strip(" .")
    if not line:
        return verb if rec.get("command") else "BOSS found no command that runs this app"
    return f"{verb}: {line[:300]}"


def probe_route(port: int, path: str, *, timeout: float = 5.0) -> Optional[int]:
    """The HTTP status a GET of `path` on the started app returns (redirects not followed), or
    None when it did not answer."""
    import http.client

    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            conn.request("GET", path)
            return int(conn.getresponse().status)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — no answer is the finding
        return None


def _build_services_env(owner) -> dict[str, str]:
    """The run's (or preview's) own build-services variables (DATABASE_URL, PG*), which BOSS
    supplies to the app it starts and which therefore win over "listed/unset" (run_env.supply).
    owned_process injects the same values into a workload's processes; naming them here keeps
    the record honest and a crash that names them from being blamed on a missing setting."""
    try:
        from . import build_services

        return dict(build_services.env_for_owner(owner) or {})
    except Exception:  # noqa: BLE001 — no lease is no services
        return {}


def app_start_environment(app_dir: Optional[Path], *, needs: Optional[dict] = None,
                          bound: Optional[dict[str, str]] = None, purpose: str = "proof",
                          label: Optional[str] = None):
    """THE ONE RESOLVER for an app BOSS starts to check it (templates.run_env): what its templates
    declare (`needs`), what its own boss.deploy.yaml and .env.example declare (names only — a
    value in .env.example is never passed), the values a person bound, and the run's build
    services (DATABASE_URL, PG*), which win over "listed/unset". The serve proof and a
    multi-service backend (stack_verify: the verify stage and the template gate) both call it;
    the backend was started with HOME alone, so HelpDesk AI's SESSION_SECRET and DEMO_PASSWORD
    were never minted there (crun_f246d330)."""
    from ..templates.run_env import merge, needs_from_app_dir, resolve

    env = resolve(merge(needs or {}, needs_from_app_dir(app_dir, label=label)), purpose=purpose,
                  bound=bound, supplied=_build_services_env(owned_process.current_owner()))
    if label:
        env.app_label = label
    return env


def start_record(*, path: str, command, cwd, run_env, log_path: str, exit_code: Optional[int],
                 ok: bool, error: Optional[str] = None, extra: Optional[dict] = None,
                 label: Optional[str] = None) -> dict:
    """app_start.record for a launch_app start: the variables by name and source, the app's own
    output (redacted, every value BOSS gave the launch included)."""
    from . import app_start

    services = _build_services_env(owned_process.current_owner())
    # Every value the app was GIVEN from its declarations and BOSS's services; `extra` holds
    # BOSS's own URLs for this launch (BACKEND_URL), which the output may name.
    secrets = [*(getattr(run_env, "values", {}) or {}).values(), *services.values()]
    return app_start.record(
        path=path, label=label, command=command, cwd=cwd,
        env=app_start.env_sources(run_env=run_env, build_services=services, extra=extra),
        log_text=app_start.read_log(log_path), exit_code=exit_code, ok=ok, error=error,
        secrets=secrets)


def prove_app_serves(workdir: Path, changed: Optional[list[str]], *,
                     lineage: Optional[list[str]] = None, known_service: bool = False,
                     timeout: float = 180.0, probe_paths: Optional[list[str]] = None,
                     needs: Optional[dict] = None, bound: Optional[dict[str, str]] = None,
                     base_failed: Optional[dict] = None) -> dict:
    """START what the build built and require it to answer HTTP — before the build may pass.

    WITH THE ENVIRONMENT THE APP DECLARES (templates.run_env). `needs` is what its templates
    declare (run_env.app_needs), `bound` the values a person bound for its `build` environment;
    the app directory's boss.deploy.yaml and .env.example are read here. A secret BOSS generates
    (a session key) gets a fresh throwaway value for this proof only — HelpDesk AI
    (crun_db538dff) was blocked for "SESSION_SECRET must be set", a value BOSS makes for every
    deploy but never gave the proof. A required secret only a person can set, and nobody has, is
    a "needs a secret" verdict naming it, and the app is not started to crash on it.

    WHY. The Lead Triage Inbox build (crun_3e370c114b95425d8a7c, PR paramg/boss-sandbox#218)
    passed every gate and completed. Its preview then failed twice with "app did not serve HTTP
    within timeout … ImportError: attempted relative import with no known parent package". The
    app was never once started between "tests pass" and "done", so the first run of it was the
    operator's — and the error was reported as a preview timeout, about a build already called
    finished. Tests that import modules prove the modules; only starting the app proves the app.

    `changed` is THIS run's diff; `lineage` is every file the app's earlier runs wrote
    (lineage_impl_files). WHAT IS STARTED is decided by how_app_runs over both — the function
    the preview and the container preview also call — in a copy of the tree with
    the boss.preview.app this build is about to record laid in, so the proof sees exactly what
    the preview will. Given only the diff, a follow-up of a declared app never saw the
    declaration and proved a different command than the preview runs (second review of
    f16b5d4).

    WHO IS HELD TO SERVING is decided by DECLARATION, never by reading code: the lineage (or
    this run) wrote a run command — boss.preview.command, or boss.preview.command in a
    package.json — or `known_service` (the run builds a named full-stack app, official_app_id).
    Every other build — CLI, library, worker, an app that declared nothing — is left to its
    tests, and the record says "not a declared service".

    WHY NOT INFER IT. Three reviews running, the gate guessed "is this a service" from the
    source, and each guess blocked a build that should have completed (the gate is never
    shipped past): cf8c2d4 launched a CLI main.py; f16b5d4 a CLI whose server sat behind a
    subcommand; b63717c (python_source_serves "reachability") still a CLI whose main() picks
    `serve` with an if/elif or a --serve flag — run bare it does its CLI thing and exits, and
    was failed for not answering HTTP. Every smarter heuristic has a next shape. The implement
    prompt REQUIRES a service to declare its run command (RUN_DECLARATION_INSTRUCTION), so the
    build itself says what it is, and the static reading survives only as the preview's guess at
    what to launch for an undeclared repo — it never blocks a build. `web_app_build` is not
    evidence either: it is set on every build-on-existing/extend, CLIs and libraries included.
    A build whose diff changes nothing that can alter how an app starts (docs, tests) has
    nothing to prove — UNLESS what it builds on is already known not to start (`base_failed`,
    lineage_start_failure): "unchanged" inherits that verdict, so the app is started again and a
    repair build that wrote nothing runnable cannot complete green (ENT-REC-09).

    A DECLARED command is held to serving whatever it prints — the build said it serves.

    Started with launch_app and waited on with _discover_working_port — the preview's own
    primitives. Never raises. If the CHECK itself cannot run (the tree cannot be copied, the
    launcher fails), the record says `harness: true`: a fact about BOSS, not about the code.
    """
    record: dict = {"ok": True, "proven": False, "source": "none", "command": None,
                    "port": None, "error": None, "app_entry": None, "verification": None,
                    "harness": False}
    this_build = [_repo_rel(c) for c in (changed or []) if str(c).strip()]
    files = this_build + [str(f) for f in (lineage or []) if str(f) not in this_build]
    tree = None
    try:
        if changed is not None and not touches_runnable_source(this_build):
            if not base_failed:
                # Docs/tests only: nothing this build wrote can change what starts.
                record.update(source="no_runnable_change")
                return record
            # ...and what it starts from did not start: prove it again, do not inherit a pass.
            record["base_failed"] = str(base_failed.get("error") or "the app did not start")[:300]
        tree = _proof_tree(workdir)
        # The boss.preview.app this run will push (governed _declare_preview_app computes it
        # the same way), so the derived step sees what the preview will see.
        pending = declare_app_entry(this_build, lambda rel: _read_py(tree, rel))
        if pending:
            (tree / DECLARED_APP_FILE).write_text(pending + "\n", encoding="utf-8")

        def _not_a_service(why: str) -> dict:
            record.update(source="not_declared", not_a_service=f"not a declared service: {why}",
                          verification=_detect_verification(tree))
            return record

        # DECLARED OR NAMED, NOTHING ELSE (see WHO IS HELD above). Asked before how_app_runs so
        # an undeclared build is never launched — and never failed for what the repository
        # holds — on the strength of a guess. how_app_runs asks find_run_declaration the same
        # question with the same files first, so a declaration here is the command run below.
        try:
            # A MALFORMED boss.preview.report fails the proof with its own sentence (how to
            # write it), never as an exception out of the build step.
            if not known_service and find_run_declaration(tree, files or None) is None:
                return _not_a_service(
                    "the build wrote no boss.preview.command, so its tests are its proof")
            plan = how_app_runs(tree, files or None)
        except ValueError as exc:
            record.update(ok=False, source="declared", error=str(exc))
            return record
        except AmbiguousAppError as exc:
            record.update(ok=False, source="ambiguous", error=(
                f"this build serves HTTP but did not declare how to run it, and the "
                f"repository is ambiguous: {exc} Write boss.preview.command."))
            return record
        if plan is None or not plan.command:
            record.update(ok=False, error=(
                "this build serves HTTP but declares no way to run it and none could be "
                "found. Write boss.preview.command with the command that starts it."))
            return record
        if plan.entry:
            record["app_entry"] = f"{plan.entry[0]}:{plan.entry[1]}"

        record["source"] = plan.source
        record["command"] = plan.shell()
        app_dir = _app_dir_of_plan(tree, plan)
        _rel = app_dir.relative_to(tree).as_posix() if app_dir != tree else ""
        run_env = app_start_environment(app_dir, needs=needs, bound=bound, purpose="proof",
                                        label=_rel or None)
        record["environment"] = run_env.evidence()
        if run_env.needs:
            record.update(ok=False, needs_secret=[n.name for n in run_env.needs], error=(
                f"the app {run_env.verdict()} (environment build), then retry the build. "
                "BOSS did not start it."))
            return record
        log_path = str(tree / ".boss-serve-proof.log")
        # THE PREVIEW'S CONTRACT, IN THE PROOF (app_runtime_contract): the internal ports the app
        # may bind are named the same way, so its API lands where the preview's will, and is
        # known not to be the web port (G25).
        from . import sandbox_identity as _sandbox_identity

        slice_env = preview_internal_ports(_sandbox_identity.current())
        proc, port_hint = launch_app(tree, plan.command, log_path,
                                     extra_env={**run_env.values, **slice_env})
        launch_env = {**slice_env, "PORT": str(port_hint)}
        internal = launch_internal_ports(tree, app_dir, launch_env)
        from . import app_start as _app_start

        def _app_text() -> str:
            return _app_start.split_output(_read_log(log_path))[1]

        # BOSS's own sentence naming the variable, kept out of the redaction below: "needs a
        # secret: PAYMENTS_API_KEY" reads as a key and its value to the pattern pass, and the
        # person was asked to set "[REDACTED]".
        boss_words = ""
        try:
            health = preview_health_path(tree)
            port = _discover_working_port(log_path, port_hint,
                                          timeout=preview_start_timeout(_app_dir_of_plan(tree, plan), timeout,
                                                                        command=plan.command),
                                          proc=proc,
                                          health_path=health,
                                          service=app_tree_kind(
                                              _app_dir_of_plan(tree, plan))[0] == "service",
                                          assigned_first=True,
                                          internal_ports=internal)
            exit_code = proc.poll()
            if port is not None and port != port_hint:
                # THE PORT BOSS ASSIGNED, NOT THE ONE THE APP CHOSE (ENT-REC-10). The proof
                # followed the port the app logged and passed it, so a server ignoring $PORT
                # was never reported nor repaired — and every runner that gives it a port (a
                # deploy, a container, a sandboxed preview) finds nothing there.
                record.update(ok=False, port=port, wrong_port=port, error=(
                    f"the app is listening on {port}, expected $PORT ({port_hint}): it did not "
                    f"answer HTTP on the port BOSS assigned. Read the port from the PORT "
                    f"environment variable (and bind 0.0.0.0) instead of a fixed {port}."))
            elif port is not None:
                record.update(proven=True, port=port)
                # EVERY DECLARED SERVICE ON ITS OWN HEALTH ROUTE (G25/G27), as the preview checks
                # it: the web page answered; an API it declares in boss.preview.services that
                # never comes up is a build that does not serve, not a pass.
                services, report = preview_services_health(
                    tree, app_dir, web_port=port, web_health=health, env=launch_env,
                    log_path=log_path)
                record["services"] = report
                # Judged on the DECLARED services only: the web server already passed
                # discovery's own rule (_serving), which a bare `/` probe would second-guess.
                internal_names = {str(svc.get("name")) for svc in services
                                  if svc.get("role") == "internal"}
                down = [f"{r.get('name')}: {r.get('detail')}"
                        for r in report.get("services") or []
                        if str(r.get("name")) in internal_names and not r.get("ok")]
                if down:
                    record.update(ok=False, proven=False, error=(
                        "the web app answered on $PORT, but a service it declares is not "
                        "healthy: " + "; ".join(down)[:600]))
                if probe_paths:
                    # A CONNECTOR'S WIRING SMOKE CHECK (templates.gate.connector_smoke): its
                    # routes answer on the app that just started.
                    record["route_probes"] = {p: probe_route(port, p) for p in probe_paths[:8]}
            elif exit_code is not None:
                # It EXITED; it did not time out. "did not serve HTTP within timeout" for a
                # process that died at 0.8s sent the reader looking for a slow start.
                record.update(ok=False, exit_code=exit_code, error=(
                    f"the app exited (code {exit_code}) before serving HTTP: "
                    + why_it_failed_text(_app_text())))
                log_text = _app_text()
                # A declared variable it was not given, or a credential only a person has that
                # its start error names as missing and nothing declares (ENT-REC-13).
                named = run_env.unset_named_in(log_text) or run_env.missing_secret_named_in(log_text)
                if named:
                    boss_words = f"the app {run_env.explain_crash(log_text)}. "
                    # A person's act ONLY for a secret only a person can supply; a crash on a
                    # listed/optional variable is the code's (WORK: the coder's repair round).
                    if run_env.crash_needs_person(log_text):
                        record["needs_secret"] = [named]
                        if named not in run_env.declared:
                            # DECLARED BY THE START ERROR, on the record: the app's Secrets
                            # read the run's evidence (app_declared_env) to accept a value for
                            # build and preview, which the card asks for.
                            run_env.declare_named(
                                named, f"{run_env.app_label}'s start error")
                            record["environment"] = run_env.evidence()
                    else:
                        record["optional_unset"] = [named]
            else:
                listening = _diagnose_listening_port(log_path, port_hint, health, internal)
                # ONE STORY. "did not answer HTTP" followed by "GET / returned 200" contradicted
                # itself (crun_33379dfc): an app that is listening DID answer, so say what it
                # answered instead of claiming it never did.
                head = (f"the app started and kept running but did not serve a usable page "
                        f"within {timeout:g}s: {listening}" if listening else
                        f"the app started and kept running but did not answer HTTP within "
                        f"{timeout:g}s.")
                record.update(ok=False, error=head + " " + why_it_failed_text(_app_text()))
        finally:
            _kill(proc.pid)
            # THE START'S RECORD, on every outcome (app_start): command, cwd, the variables by
            # name and source, the exit code and the app's own output — on the serve record, in
            # app_logs and as a code_task.app_start event.
            try:
                if record.get("error"):
                    # THE CONTRACT'S OWN FAILURE NAMED FIRST (Phase 0b-C): a refused loopback
                    # connect in the app's output says port_refused, as a preview's does.
                    record["error"] = contract_diagnosis(
                        record["error"], _app_text(),
                        {**run_env.values, "PORT": str(port_hint)}, log_path)
                    if str(record["error"]).startswith("port_refused:"):
                        record["failure_kind"] = "port_refused"
                    # The error quotes the app's log, and an app may print what it was given: no
                    # value BOSS handed it (a generated key, the run's database password) is kept
                    # on the record, the app_serve_checked event or the repair prompt.
                    record["error"] = boss_words + _app_start.redactor(
                        [*run_env.values.values(),
                         *_build_services_env(owned_process.current_owner()).values()]
                    )(record["error"])
                record["start"] = start_record(
                    path="serve_proof", label="serve proof", command=record["command"],
                    cwd=app_dir.relative_to(tree).as_posix() if app_dir != tree else ".",
                    run_env=run_env, log_path=log_path, exit_code=record.get("exit_code"),
                    ok=bool(record.get("proven")), error=record.get("error"))
                _app_start.publish(record["start"])
            except Exception:  # noqa: BLE001 — bookkeeping never fails the proof
                logger.debug("serve proof: start record not kept", exc_info=True)
        return record
    except Exception as exc:  # noqa: BLE001 — the check reports, it never crashes the build
        record.update(ok=False, harness=True,
                      error=f"could not start the app to check it: "
                            f"{type(exc).__name__}: {exc}"[:600])
        return record
    finally:
        if tree is not None:
            shutil.rmtree(tree, ignore_errors=True)
            from .resource_ledger import release_dir
            release_dir(tree, "serve_proof_done")


class PreviewNotReady(Exception):
    """A preview was requested for a run that has not produced a reviewable change yet.

    Deliberately NOT a RuntimeError: the API tries several preview substrates in turn and
    treats RuntimeError as "this substrate failed, try the next one". Retrying three ways
    cannot conjure a PR, so this must propagate on the first attempt instead of being
    swallowed into a generic "preview could not start".
    """

    def __init__(self, run_id: str, status: str, phase: str) -> None:
        self.run_id, self.status, self.phase = run_id, status, phase
        super().__init__(
            f"run {run_id} has not opened a pull request yet "
            f"(status={status}, phase={phase}), so there is no completed change to preview"
        )

    def as_detail(self) -> dict:
        return {
            "error": "preview_unavailable_no_pr",
            "message": ("This run has not opened a pull request yet, so there is no completed "
                        "change to preview."),
            "run_id": self.run_id, "run_status": self.status, "run_phase": self.phase,
            "next_action": ("Wait for the run to finish. If it is blocked on a plan-approval "
                            "decision, approve it; if it failed, retry the task."),
        }


def _verify_green(run: dict) -> bool:
    state = run.get("state") or {}
    if state.get("tests_passed") is True:
        return True
    cmd = str(state.get("test_command") or "").lower()
    return state.get("test_exit_code") == 0 and "verify" in cmd


def find_local_run_workspace(run_id: str) -> Optional[Path]:
    """Retained local-subprocess sandbox for a verify-green run (no PR required)."""
    roots = [
        Path(tempfile.gettempdir()) / "boss-sandboxes",
        Path("/app"),
        Path("/var/lib/boss"),
        Path("/tmp"),
        PREVIEW_ROOT.parent,
    ]
    seen: set[str] = set()
    for root in roots:
        try:
            resolved = str(root.resolve())
        except OSError:
            continue
        if resolved in seen or not root.is_dir():
            continue
        seen.add(resolved)
        for cand in root.glob(f"{run_id}*"):
            if not cand.is_dir():
                continue
            if workspace_app_root(cand) is not None:
                return cand
    return None


def workspace_app_root(workspace: Path) -> Optional[Path]:
    """Where the app is inside a retained workspace (app_root's rule): the workspace itself when
    it carries an app manifest (package.json, pyproject.toml, pom.xml, …), else its one app
    folder. Not "a top-level package.json": a Python or Java app, or an app in a subfolder, is
    previewable too (BOSSAPP-920)."""
    from . import app_root as _app_root

    if _app_root._has_manifest(workspace):  # noqa: SLF001 — the module's own manifest rule
        return workspace
    apps = _app_root.subfolder_apps(workspace)
    if len(apps) == 1:
        return workspace / apps[0]
    return None


def _preview_branch(run, run_id):
    """A pushed local change lives on its submitted branch, even after another review."""
    from .local_repo import is_local_owner
    context = run.get("finalize_ctx") or {}
    if context.get("local_change_branch") and is_local_owner((run.get("spec") or {}).get("owner") or ""):
        return context["local_change_branch"]
    return context.get("work_branch") or f"boss/code/{context.get('root_run_id') or run_id}"


def github_wait_mirror(run: dict, settings=None, *, any_status: bool = False) -> Optional[Path]:
    """BOSSAPP-922: the local mirror that holds a GitHub build's branch while GitHub is down.

    A build that ended `waiting_for_github` committed its work into the repository's bare mirror
    (<repo root>/_mirrors/<owner>/<repo>.git); the push and the pull request come later. Until
    then GitHub has no branch to clone, so its preview clones the mirror instead of failing.
    `any_status` also answers for a run in any other state (a GitHub clone that just failed on an
    outage). None when the run's repository is local, has no mirror, or the mirror lacks the
    branch."""
    from . import local_repo
    from .github_outage import WAITING_STATUS

    if not any_status and str(run.get("status") or "") != WAITING_STATUS:
        return None
    spec = run.get("spec") or {}
    owner = str(spec.get("owner") or getattr(settings, "target_github_owner", "") or "")
    repo = str(spec.get("repo") or getattr(settings, "target_github_repo", "") or "")
    if not owner or not repo or local_repo.is_local_owner(owner):
        return None
    branch = _preview_branch(run, run.get("id"))
    try:
        mirror = local_repo.mirror_path(owner, repo, settings)
        if (mirror / "HEAD").is_file() and local_repo.branch_exists(mirror, branch):
            return mirror
    except local_repo.LocalRepoError:
        return None
    return None


def assert_previewable(run: dict, run_id: str) -> None:
    """A preview is meaningful once the work exists as a PR *or* verify-green files.

    Gated on the PR for GitHub-backed runs. A local-subprocess run that already
    passed ``npm run verify`` is also previewable from its retained workspace —
    review-timeout / no-PR must not hide working software.
    """
    if run.get("pull_request_url"):
        return
    if _verify_green(run) and find_local_run_workspace(run_id) is not None:
        return
    # Built and committed while GitHub was down: the work exists, in the local mirror.
    if github_wait_mirror({**run, "id": run.get("id") or run_id}) is not None:
        return
    raise PreviewNotReady(run_id, str(run.get("status") or "?"), str(run.get("phase") or "?"))


def _record_repo_manifests(engine, run_id: str, workdir: Path) -> None:
    """Record what the app's repository declares about how it runs, when the build did not.

    Builds made before the build recorded `repo_manifests` are read here, from the same branch
    head the preview runs, so a retried preview and the deploy after it see the app's own
    boss.deploy.yaml (app_deploy_manifest.app_manifest). Never fails a preview."""
    try:
        from .app_deploy_manifest import manifests_in

        found = manifests_in(workdir)
        with begin(engine) as c:
            c.execute(
                text("UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) "
                     "|| jsonb_build_object('repo_manifests', CAST(:m AS jsonb)) "
                     "WHERE id = :r AND NOT (COALESCE(state, '{}'::jsonb) ? 'repo_manifests')"),
                {"r": run_id, "m": json.dumps(found)})
    except Exception:  # noqa: BLE001
        logger.warning("preview could not record the deploy manifests of %s", run_id,
                       exc_info=True)


def start_preview(engine, settings: Settings, run_id: str, *, ttl_minutes: int = 60,
                  ready_timeout: Optional[float] = None) -> dict:
    """Clone the run's branch, launch the app, discover its port, register an expiring preview.

    `ready_timeout` caps how long the app may take to answer (the auto-preview's bound)."""
    with begin(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        raise ValueError(f"code task run not found: {run_id}")
    assert_previewable(run, run_id)
    spec = run.get("spec") or {}
    owner = spec.get("owner") or settings.target_github_owner
    repo = spec.get("repo") or settings.target_github_repo
    # Iterations reuse the ROOT run's branch (boss/code/{root_run_id}); a run's own
    # id may have no branch. Prefer an explicit work_branch, else the root-derived one.
    _fctx = run.get("finalize_ctx") or {}
    branch = _preview_branch(run, run_id)
    build_substrate = _fctx.get("execution_substrate") or normalize_build_substrate(
        settings.sandbox_provider
    ).value
    project_id = run["project_id"]
    preview_id = _attempt_preview_id()

    log_path = preview_log_path(preview_id)
    workdir = Path(tempfile.gettempdir())     # set below, once the sandbox is held

    def _fail(msg: str, *, command: Optional[str] = None, exited: Optional[bool] = None) -> dict:
        # THE LAUNCH COMMAND IS PART OF THE RECORD. app_previews.command was empty on every
        # failed row, so "it crashed" could not be followed by "running WHAT" — the one fact
        # needed to reproduce it by hand.
        failure_kind, suggested_action = _classify_start_failure(msg, exited=exited)
        _release_preview_sandbox(preview_id)
        from . import preview_data as _preview_data

        _preview_data.forget(preview_id)   # it never served: its kept data stays as it was
        with begin(engine) as c:
            c.execute(text(_preview_row_sql(
                "INSERT INTO app_previews (id,project_id,run_id,repo,branch,command,substrate,"
                "build_substrate,status,error,failure_kind,log_path,expires_at) "
                "VALUES (:id,:p,:r,:repo,:b,:cmd,:sub,:build,'failed',:e,:fk,:lg,now())")),
                {"id": preview_id, "p": project_id, "r": run_id, "repo": f"{owner}/{repo}",
                 "b": branch, "cmd": command, "sub": ExecutionSubstrate.PREVIEW_HOST.value,
                 "build": build_substrate, "e": msg[:500], "fk": failure_kind,
                 "lg": log_path})
            # A FAILURE NOBODY IS TOLD ABOUT.
            #
            # `app_preview.started` was emitted on success and nothing at all on failure, so a
            # preview that died wrote its reason into a row and stopped there. The Activity Log
            # is a projection of events — it cannot show what was never emitted — so an
            # operator sent to the log to find out why their preview failed found agent turns
            # and no preview at all, and reasonably concluded the log was useless.
            emit_event(
                c, project_id, "app_preview.failed", "operator", "app_preview", preview_id,
                {"run_id": run_id, "repo": f"{owner}/{repo}", "branch": branch,
                 "failure_kind": failure_kind, "suggested_action": suggested_action,
                 "error": msg[:500], "log_path": log_path},
            )
        return {"id": preview_id, "status": "failed", "error": msg, "command": command,
                "failure_kind": failure_kind, "suggested_action": suggested_action}

    from .sandbox_identity import SandboxUnavailable

    try:
        ident = _preview_sandbox(preview_id)
    except SandboxUnavailable as exc:
        return _fail(f"the preview sandbox is unavailable: {exc}")
    workdir = _preview_workdir(preview_id, ident)
    local_ws = None if (run.get("pull_request_url") or "") else find_local_run_workspace(run_id)
    if local_ws is not None:
        src = workspace_app_root(local_ws) or local_ws
        try:
            from . import workspace_perms

            # Modes carried over and, sandboxed, opened to the preview's uid executables included.
            workspace_perms.copy_tree(src, workdir, ignore=shutil.ignore_patterns("node_modules"),
                                      symlinks=False, open_to_run=ident is not None)
        except OSError as exc:
            return _fail(f"copy local workspace failed: {exc}")
    else:
        # NOT settings.github_token. That field is the old install-wide way of naming a
        # target repo and is empty wherever the repository was connected through the
        # wizard, so this handed git an anonymous URL for a private repo and every clone
        # died on "could not read Username for 'https://github.com'". See
        # github_connections.github_token_for.
        # The previewed app's code runs in this checkout: no token may be in it (IDENTITY.md
        # §7.10) — through egress under a delegated principal, else in git's environment only.
        from boss_engine.identity import runs as _identity_runs
        from . import local_repo as _local_repo
        from .transient_retry import is_transient_git_error

        def _clone_mirror(mirror: Path):
            # BOSSAPP-922: the branch is committed in the repository's local mirror and GitHub
            # does not have it yet. file://, no credential, no egress.
            return owned_process.boss_run(
                ["git", "clone", "--depth", "1", "--branch", branch,
                 _local_repo.file_url(mirror), str(workdir)],
                capture_output=True, text=True, timeout=120, env=_local_repo._env(),  # noqa: SLF001
                **({"umask": 0} if ident is not None else {}))


        _run_ref = {**run, "id": run.get("id") or run_id}
        waiting_mirror = github_wait_mirror(_run_ref, settings)
        if waiting_mirror is not None:
            clone = _clone_mirror(waiting_mirror)
        else:
            with _identity_runs.repo_access(engine, host=getattr(settings, "target_repo_host", "github") or "github",
                                            owner=owner, repo=repo, project_id=project_id,
                                            credential=github_credential(
                                                engine, settings, project_id, owner, repo)) as _access:
                clone_url = _access.url
                clone = owned_process.boss_run(["git", "clone", "--depth", "1", "--branch", branch, clone_url, str(workdir)],
                                   capture_output=True, text=True, timeout=120, env=_access.boss_environ(),
                                   # BOSS's git, writing a tree the preview's uid must be able to edit
                                   **({"umask": 0} if ident is not None else {}))
            if clone.returncode != 0 and is_transient_git_error(clone.stderr):
                # GitHub did not answer: the mirror has the same branch when the build left it there.
                fallback = github_wait_mirror(_run_ref, settings, any_status=True)
                if fallback is not None:
                    for leftover in list(workdir.iterdir()) if workdir.is_dir() else []:
                        (shutil.rmtree(leftover, ignore_errors=True) if leftover.is_dir()
                         and not leftover.is_symlink() else leftover.unlink(missing_ok=True))
                    clone = _clone_mirror(fallback)
        if clone.returncode != 0:
            return _fail(f"git clone failed: {(clone.stderr or '')[-300:]}")
    _record_repo_manifests(engine, run_id, workdir)
    # WHAT THE APP IS, from the branch it serves (is_service_build), when the build did not say.
    _tree_kind = record_app_kind(engine, run_id, workdir)

    def _verify(cmd_str: str) -> dict:
        """Library/CLI/module build — there is no web server to serve. 'Run it' means run its
        tests: execute the suite one-shot, capture output, and return the result so the user sees
        it work, instead of a misleading 'add a preview command' error."""
        internal = preview_internal_ports(ident)      # the runtime contract's internal ports
        try:
            # The app's own tests: its code, so the preview's sandbox uid and the app's
            # environment, never the control plane's.
            env = app_environment(workdir, 0, internal)
            env.pop("PORT", None)
            proc = owned_process.run(["sh", "-lc", cmd_str], cwd=str(workdir), env=env,
                                  owner=owned_process.Owner("preview", preview_id, project_id),
                                  capture_output=True, text=True, timeout=300)
            output = (proc.stdout or "") + (proc.stderr or "")
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            output, exit_code = "test run exceeded 300s and was stopped", 124
        finally:
            _release_preview_sandbox(preview_id)
        if exit_code != 0:
            # A refused loopback connect is the fence (or a dead service), said in the test log.
            from .app_runtime_contract import refused_connect_diagnosis

            refused = refused_connect_diagnosis(output, internal)
            if refused:
                output = f"{output}\n[boss] {refused}\n"
        try:
            Path(log_path).write_text(output, encoding="utf-8")
        except OSError:
            pass
        passed = exit_code == 0
        status = "verified" if passed else "failed"
        with begin(engine) as c:
            c.execute(text(_preview_row_sql(
                "INSERT INTO app_previews (id,project_id,run_id,repo,branch,command,mode,substrate,"
                "build_substrate,status,failure_kind,error,log_path,expires_at) "
                "VALUES (:id,:p,:r,:repo,:b,:cmd,'test',:sub,:build,:st,:fk,:err,:lg,now())")),
                {"id": preview_id, "p": project_id, "r": run_id, "repo": f"{owner}/{repo}",
                 "b": branch, "cmd": cmd_str, "sub": ExecutionSubstrate.PREVIEW_HOST.value,
                 "build": build_substrate, "st": status,
                 "fk": None if passed else "tests_failed",
                 "err": None if passed else "tests failed — see output", "lg": log_path})
        return {
            "id": preview_id, "status": status, "mode": "test", "kind": "library",
            "command": cmd_str, "exit_code": exit_code, "passed": passed,
            "output": output[-6000:],
            "message": (
                f"Verified by tests — NOT a live app preview. No runnable entrypoint was detected "
                f"(looked for: boss.preview.command, package.json dev/start, Procfile web, Makefile "
                f"dev/run, {'/'.join(_PY_ENTRYPOINTS)}, index.html in {'/'.join(_STATIC_DIRS[1:])}), "
                f"so this is either a library/module or an app whose entrypoint is named something "
                f"unrecognised. Ran its test suite (`{cmd_str}`): "
                f"{'PASSED ✓' if passed else 'FAILED ✗'} (exit {exit_code}). See the output below "
                f"and the PR to review the code."),
        }

    # `impl_files` is what THIS task built — prefer its entrypoint over any
    # pre-existing app already in the repo.
    _changed = lineage_impl_files(engine, run)
    command = local_preview_command(workdir, _changed, named_app_directory(run))
    if not command:
        # No web server, but a library still has a way to 'run it' — its tests. Prefer the test
        # command the pipeline already recorded on the run, else detect one from the repo.
        test_cmd = (run.get("state") or {}).get("test_command") or _detect_verification(workdir)
        if test_cmd:
            return _verify(test_cmd)
        return _fail(
            "no runnable app or test suite found in this build (add boss.preview.command, a "
            "package.json dev/start/test script, a Procfile web command, a Makefile dev/run/test "
            "target, or a Python entrypoint/tests)"
        )

    database_refused = provision_preview_database(engine, run, preview_id, workdir)
    if database_refused:
        return _fail(database_refused, command=" ".join(command))
    _expires = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
    # WHAT THE APP DECLARES, resolved by the rule the build's proof and the deploy use
    # (templates.run_env): a session key BOSS generates is fresh for this preview; a secret only a
    # person can set, and nobody has, is named here instead of crashing the app.
    app_env = preview_app_environment(engine, project_id=project_id, run_id=run_id,
                                      preview_id=preview_id, app_dir=app_dir_of(workdir, _changed))
    if app_env.needs:
        return _fail(f"the app {app_env.verdict()} (environment preview), then start the preview again",
                     command=" ".join(command))
    keep_preview_data(engine, preview_id, workdir, project_id=project_id, repo=f"{owner}/{repo}",
                      ident=ident)
    extra_env = preview_link_environment(engine, project_id=project_id, run_id=run_id,
                                         preview_id=preview_id, expires_at=_expires, rotate=True,
                                         app_env=app_env)
    # THE RUNTIME CONTRACT (app_runtime_contract): the internal ports the app may bind, named.
    extra_env = {**extra_env, **preview_internal_ports(ident)}
    _app_dir = app_dir_of(workdir, _changed)
    seeded = seed_preview_database(workdir, _app_dir, preview_id=preview_id,
                                   project_id=project_id, extra_env=extra_env)
    if seeded:
        return _fail(seeded, command=" ".join(command))
    _web_port = _sandboxed_preview_port(ident)
    proc, port_hint = launch_app(
        workdir, command, log_path,
        owner=owned_process.Owner("preview", preview_id, project_id),
        expires_at=_expires, port=_web_port,
        extra_env=extra_env)

    # Web builds do `npm install` + `vite build` before the static server binds — well past the
    # default 20s window — so give discovery generous headroom (it returns as soon as the port
    # answers, so this never slows the fast case).
    # Given the process, discovery stops the moment it exits — an app that died on an
    # ImportError never binds, and waiting out three minutes only delayed the real error.
    health = preview_health_path(workdir)
    window = preview_start_timeout(workdir, changed=_changed, limit=ready_timeout, command=command)
    # THE WEB SERVICE'S PORT, NEVER ITS API'S (G25): an internal service declared in
    # boss.preview.services, or bound on the contract's loopback slice, is not the page at `/`.
    _internal = launch_internal_ports(workdir, _app_dir, {**extra_env, "PORT": str(port_hint)})
    port = _discover_working_port(log_path, port_hint, timeout=window, proc=proc,
                                  health_path=health,
                                  service=_tree_kind == "service",
                                  listener_uid=ident.uid if ident is not None else None,
                                  internal_ports=_internal)
    if port is None:
        # NAME WHICH FAILURE THIS IS before killing the process — once it is dead, the
        # difference between "never bound" and "bound and served the wrong thing" is gone.
        exit_code = proc.poll()
        from . import app_start as _app_start

        _own = _app_start.split_output(_read_log(log_path))[1]
        why = (
            f"the app exited (code {exit_code}) before serving HTTP: " + why_it_failed_text(_own)
            if exit_code is not None else _serve_failure(log_path, port_hint, health, _internal)
        )
        if _classify_start_failure(why + "\n" + _own, exited=exit_code is not None)[0] == "migration_needed":
            _kill(proc.pid)
            migrate_cmd = _detect_migration_command(workdir)
            if migrate_cmd:
                mig_env = app_environment(workdir, 0, extra_env)
                mig_ok, mig_out = _run_preview_migration(
                    workdir, preview_id=preview_id, project_id=project_id,
                    env=mig_env, cmd=migrate_cmd)
                if mig_ok:
                    with contextlib.suppress(Exception), begin(engine) as c:
                        emit_event(c, project_id, "app_preview.migration_repaired", "boss",
                                   "app_preview", preview_id,
                                   {"run_id": run_id, "command": migrate_cmd})
                    proc, port_hint = launch_app(
                        workdir, command, log_path,
                        owner=owned_process.Owner("preview", preview_id, project_id),
                        expires_at=_expires, port=_sandboxed_preview_port(ident),
                        extra_env=extra_env)
                    _internal = launch_internal_ports(workdir, _app_dir,
                                                      {**extra_env, "PORT": str(port_hint)})
                    port = _discover_working_port(
                        log_path, port_hint, timeout=window, proc=proc,
                        health_path=health, service=_tree_kind == "service",
                        listener_uid=ident.uid if ident is not None else None,
                        internal_ports=_internal)
                    if port is None:
                        exit_code = proc.poll()
                        _own = _app_start.split_output(_read_log(log_path))[1]
                        why = (
                            f"the app exited (code {exit_code}) before serving HTTP: "
                            + why_it_failed_text(_own)
                            if exit_code is not None else _serve_failure(log_path, port_hint,
                                                                         health, _internal)
                        )
                else:
                    why = (f"migration_needed: database migration `{migrate_cmd}` failed: "
                           f"{mig_out.strip()[-300:] or 'migration exited non-zero without output — check the preview log in Activity'}")
                    exit_code = 1
            else:
                why = f"migration_needed: {why}"
    if port is None:
        # THE CONTRACT'S OWN FAILURES, SAID (app_runtime_contract): a connect the fence refused,
        # or `next build` prerendering a page against an API that is not up. Written into the
        # preview's log too, so whoever reads the log reads the cause.
        why = contract_diagnosis(why, _own, {**extra_env, "PORT": str(port_hint)}, log_path)
        # No value the preview was given survives into its failure (an app may print its env);
        # BOSS's own sentence naming the variable is added after, so its name is not redacted.
        why = _app_start.redactor(list(app_env.values.values()))(why)
        needed = app_env.explain_crash(_own)
        if needed:
            why = f"the app {needed}. {why}"
        _kill(proc.pid)
        try:
            _app_start.publish(start_record(
                path="preview", label=f"preview {preview_id}", command=command, cwd=".",
                run_env=app_env, log_path=log_path, exit_code=exit_code, ok=False, error=why),
                engine=engine, project_id=project_id, run_id=run_id)
        except Exception:  # noqa: BLE001 — bookkeeping never hides the preview's own failure
            logger.debug("preview %s: start record not kept", preview_id, exc_info=True)
        return _fail(why, command=" ".join(command), exited=exit_code is not None)

    # ITS OWN HTTPS ORIGIN (BOSSAPP-860), only with BOSS_PREVIEW_EXPOSE on: mapped by the
    # boss-expose helper and verified from outside before the preview is marked running.
    from . import preview_expose

    try:
        _exposed = preview_expose.attach(preview_id, port)
    except preview_expose.ExposeFailed as exc:
        _kill(proc.pid)
        return _fail(f"expose: {exc}", command=" ".join(command), exited=False)

    url = f"http://127.0.0.1:{port}"
    # EVERY DECLARED SERVICE, NOT ONLY `/` (G27): the web server answered; its API (and any
    # other service boss.preview.services declares) is checked on its own health and ready
    # routes, now and by the monitor while the preview runs (monitor_preview_health).
    services, health_report = preview_services_health(
        workdir, _app_dir, web_port=port, web_health=health,
        env={**extra_env, "PORT": str(port_hint)}, log_path=log_path)
    # SHOWN, BUT SAID (ENT-REC-10): the preview follows the port the app chose so a person sees
    # what it serves; every runner that hands it a port (a deploy, a container) finds nothing.
    port_note = wrong_port_note(port, port_hint)
    expires = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
    with begin(engine) as c:
        c.execute(text(_preview_row_sql(
            "INSERT INTO app_previews (id,project_id,run_id,repo,branch,command,port,url,pid,"
            "substrate,build_substrate,status,log_path,expires_at) "
            "VALUES (:id,:p,:r,:repo,:b,:cmd,:port,:url,:pid,:sub,:build,'running',:lg,:exp)")),
            {"id": preview_id, "p": project_id, "r": run_id, "repo": f"{owner}/{repo}", "b": branch,
             "cmd": " ".join(command), "port": port, "url": url, "pid": proc.pid,
             "sub": ExecutionSubstrate.PREVIEW_HOST.value, "build": build_substrate,
             "lg": log_path, "exp": expires})
        emit_event(c, project_id, "app_preview.started", "operator", "app_preview", preview_id,
                   {"run_id": run_id, "url": url, "repo": f"{owner}/{repo}", "branch": branch,
                    **({"note": port_note} if port_note else {})})
    record_preview_health(engine, preview_id, health_report, services=services,
                          project_id=project_id, announce=True)
    demo_logins = record_demo_logins(engine, preview_id, app_env)
    return _with_exposed(engine, preview_id, _exposed, publicize_preview({
        "id": preview_id, "status": "running", "url": url, "port": port, "demo_logins": demo_logins,
        "pid": proc.pid, "expires_at": expires.isoformat(), "run_id": run_id,
        "repo": f"{owner}/{repo}", "branch": branch,
        "substrate": ExecutionSubstrate.PREVIEW_HOST.value,
        "build_substrate": build_substrate, "health": health_report,
        **({"note": port_note} if port_note else {}),
    }, settings=settings))


def _with_exposed(engine, preview_id: str, exposed: Optional[dict], out: dict) -> dict:
    """BOSSAPP-860: record and return the preview's verified own origin. Unchanged when None."""
    if not exposed:
        return out
    with begin(engine) as c:
        c.execute(text("UPDATE app_previews SET exposed_url = :u WHERE id = :id"),
                  {"u": exposed["url"], "id": preview_id})
    return {**out, "exposed_url": exposed["url"], "open_url": exposed["url"]}


def _java_build_of(app_dir: Path) -> Optional[str]:
    """"maven" | "gradle" | None for a directory the app resolver already chose (how_app_runs:
    the declaring directory, or resolve_app_entry's java entry) — never a repository root asked
    on its own (app_root's rule)."""
    from . import toolchains

    if (Path(app_dir) / "package.json").is_file():
        return None                      # a Node app beside a pom.xml is still a Node app
    return toolchains.detect_java(app_dir)


def _generate_dockerfile(workdir: Path, changed: Optional[list[str]] = None) -> int:
    """Ensure the app has a Dockerfile; return the container port the app listens on.
    Generated images set HOST=0.0.0.0 + PORT so deploy-ready apps bind correctly for -p mapping."""
    existing = workdir / "Dockerfile"
    if existing.exists():
        m = re.search(r"EXPOSE\s+(\d{2,5})", existing.read_text(errors="ignore"))
        return int(m.group(1)) if m else 8000
    # Prefer the entrypoint THIS task built. Sharing _PY_ENTRYPOINTS between the host and
    # container paths was not enough: the preference logic lived only in _detect_command, so a
    # docker-mode preview still picked the repo's pre-existing serve.py and launched Sudoku for
    # an N-Queens build (PR #62). Both paths must make the SAME choice, not merely consult the
    # same list.
    #
    # And the same ANSWER as the host preview and the serve proof: how_app_runs. (Not the
    # deploy, which keeps its production commands.)
    # This path read resolve_app_entry alone, so a build's declared run command — the one the
    # build proved serves — was ignored here exactly as the deploy ignored it.
    plan = how_app_runs(workdir, changed)
    if plan is not None and plan.source == "declared":
        rel = plan.declared_in or "."
        app_dir = "/app" if rel == "." else f"/app/{rel}"
        command = json.dumps(plan.declared_command)
        java = _java_build_of(workdir / rel)
        if (workdir / rel / "package.json").is_file():
            port = 3000
            setup = f"RUN {NPM_INSTALL_CMD}\n"
            base = "node:20-slim"
        elif java:
            # A JAVA APP'S OWN RUN COMMAND (`mvn spring-boot:run`, `java -jar …`): it needs
            # the JDK and its build tool, which a python image does not have — this branch used
            # to give every non-Node declaration python:3.11-slim.
            from . import toolchains

            port = toolchains.JAVA_PORT
            setup = ""
            base = toolchains.JAVA_BUILD_IMAGES[java]
        else:
            port = 8000
            setup = ("RUN pip install --no-cache-dir -r requirements.txt\n"
                     if (workdir / rel / "requirements.txt").is_file() else "")
            base = "python:3.11-slim"
        existing.write_text(
            f"FROM {base}\nCOPY . /app\nWORKDIR {app_dir}\n" + setup +
            f"ENV HOST=0.0.0.0 PORT={port} PYTHONUNBUFFERED=1\nEXPOSE {port}\n"
            f'CMD ["sh", "-lc", {command}]\n')
        return port
    kind, value = plan.entry if plan is not None and plan.entry else ("", "")
    if kind == "static":
        # Serve the static app THIS task built. Without this branch the container path fell
        # through to the repo-wide python entrypoint and launched the wrong application.
        port = 8000
        existing.write_text(
            "FROM python:3.11-slim\nWORKDIR /app\nCOPY . .\n"
            f"ENV HOST=0.0.0.0 PORT={port}\nEXPOSE {port}\n"
            f'CMD ["python3", "-m", "http.server", "{port}", "--bind", "0.0.0.0", '
            f'"--directory", "{value}"]\n')
        return port
    py_entry = value if kind == "py" else None
    if py_entry:
        port = 8000
        reqs = "COPY requirements.txt ./\nRUN pip install --no-cache-dir -r requirements.txt\n" \
            if (workdir / "requirements.txt").exists() else ""
        # Same invocation as the host path: a package module runs with -m from above its
        # package, or its relative imports fail exactly as they did on the host.
        run_dir, argv = python_entry_invocation(workdir, py_entry)
        cmd = ", ".join(json.dumps(a) for a in argv)
        app_dir = "/app" if run_dir == "." else f"/app/{run_dir}"
        existing.write_text(
            "FROM python:3.11-slim\nWORKDIR /app\n" + reqs +
            f"COPY . .\nWORKDIR {app_dir}\n"
            f"ENV HOST=0.0.0.0 PORT={port} PYTHONUNBUFFERED=1\nEXPOSE {port}\n"
            f'CMD [{cmd}]\n')
        return port
    if kind == "java":
        # The resolver chose a Java app (pom.xml / build.gradle): build its jar with the build
        # tool's image, run it on a JRE. It used to fall through to "could not infer a stack".
        from . import toolchains

        app_root = workdir if value in (".", "") else workdir / value
        build = _java_build_of(app_root)
        if build:
            existing.write_text(toolchains.java_dockerfile(
                build, value or ".", config=toolchains.java_config_file(app_root)))
            return toolchains.JAVA_PORT
    if kind == "node":
        port = 3000
        app_workdir = "/app" if value in (".", "") else f"/app/{value}"
        existing.write_text(
            "FROM node:20-slim\n"
            "COPY . /app\n"
            f"WORKDIR {app_workdir}\n"
            f"RUN {NPM_INSTALL_CMD}\n"
            "RUN npm run build --if-present || true\n"
            f"ENV HOST=0.0.0.0 PORT={port}\nEXPOSE {port}\n"
            "CMD [\"npm\", \"run\", \"start\"]\n")
        return port
    if (workdir / "package.json").exists():
        port = 3000
        existing.write_text(
            "FROM node:20-slim\nWORKDIR /app\nCOPY package*.json ./\n"
            f"RUN {NPM_INSTALL_CMD}\nCOPY . .\n"
            "RUN npm run build --if-present || true\n"
            f"ENV HOST=0.0.0.0 PORT={port}\nEXPOSE {port}\nCMD [\"npm\", \"run\", \"start\"]\n")
        return port
    raise RuntimeError("no Dockerfile and could not infer a stack (server.py/app.py/package.json)")


# ------------------------------------------------------------------------------------------ #
# PREVIEW HEALTH ON EVERY SUBSTRATE (Phase 0b-C). PR #640 checked a local preview's declared
# services and called it DEGRADED when one failed; a container or rootfs preview was "running"
# as soon as its front door answered, with a dead API behind it. Now:
#   * a CONTAINER preview gets the contract's internal port slice inside the container
#     (CONTAINER_INTERNAL_PORTS), each declared service is published on a loopback host port,
#     and the same checks run against those ports, at start and on every reaper tick;
#   * a ROOTFS preview (served from a micro-VM) is checked at its URL: its tree is not on this
#     host, so its web front door is what BOSS can see, and a dead one reads degraded.
# The refused-port diagnosis reads `docker logs` for a container, as it reads the log file of a
# local preview.
# ------------------------------------------------------------------------------------------ #

#: The internal slice inside a preview container. No sandbox fence runs there, so every port is
#: reachable; the slice is named so the app binds where its declaration says.
CONTAINER_INTERNAL_PORTS = (4100, 4199)


def container_preview_services(app_dir: Optional[Path], *, container_port: int, host_port: int,
                               web_health: str) -> tuple[list[dict], Optional[str], list[str],
                                                         dict[str, str]]:
    """(services, refused, publish argv, env) for a container preview: the web server and every
    service boss.preview.services declares, each with the host port it is probed on
    (`probe_port`), the `-p 127.0.0.1:host:container` flags that publish the internal ones, and
    the contract's environment (no secret: ports and the contract version only)."""
    from . import app_runtime_contract as contract

    env = {contract.INTERNAL_PORT_START_ENV: str(CONTAINER_INTERNAL_PORTS[0]),
           contract.INTERNAL_PORT_END_ENV: str(CONTAINER_INTERNAL_PORTS[1]),
           **contract.contract_environment()}
    declared, refused = contract.read_services(app_dir)
    services = contract.resolved_services(
        container_port, web_health, declared, {**env, "PORT": str(container_port)},
        web_ready=_declared_path_in(app_dir, READY_DECLARATION_FILE) if app_dir else None)
    publish: list[str] = []
    for svc in services:
        svc["reachable_by_app"] = None          # no fence inside the container
        if svc.get("role") == "web":
            svc["probe_port"] = host_port
        elif svc.get("port"):
            hp = _free_port()
            svc["probe_port"] = hp
            publish += ["-p", f"127.0.0.1:{hp}:{int(svc['port'])}"]
    return services, refused, publish, env


def _docker_log_tail(container: Optional[str], lines: int = 200) -> str:
    if not container or shutil.which("docker") is None:
        return ""
    try:
        out = owned_process.boss_run(["docker", "logs", "--tail", str(lines), container],
                                     capture_output=True, text=True, timeout=20)
        return ((out.stdout or "") + (out.stderr or ""))[-16000:]
    except Exception:  # noqa: BLE001 — a log that cannot be read names nothing
        return ""


def container_preview_health(services: list[dict], refused: Optional[str], *, container: str,
                             env: dict, within: Optional[float] = None) -> dict:
    """The first health report of a container preview (as preview_services_health is for a
    local one): declared services get `within` seconds to come up."""
    from . import app_runtime_contract as contract

    if within is None:
        try:
            within = float(os.environ.get("BOSS_PREVIEW_SERVICES_WAIT") or 30)
        except ValueError:
            within = 30.0
    declared = any(s.get("role") != "web" for s in services)
    report = contract.wait_until_healthy(
        services, within=within if declared else 0.0, env=env,
        log_reader=lambda: _docker_log_tail(container))
    if refused:
        report["state"] = "degraded"
        report["reasons"] = [refused, *report.get("reasons", [])][:6]
    return report


def rootfs_preview_services(url: str) -> list[dict]:
    """What a rootfs preview is checked on: its front door, at the URL the sandbox service gave
    (any answer below 500 is up: the proxy may ask for a sign-in first)."""
    return [{"name": "web", "role": "web", "port": None, "url": url, "health": "/",
             "ready": None, "answers_ok": True}]


def start_container_preview(engine, settings: Settings, run_id: str, *, ttl_minutes: int = 60) -> dict:
    """Tier-2 dev-container preview: build a Docker image from the run's branch and run it with a
    mapped port — isolated, reproducible, the same image that later ships to remote compute."""
    if shutil.which("docker") is None:
        raise RuntimeError("docker is not available on this host")
    with begin(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        raise ValueError(f"code task run not found: {run_id}")
    assert_previewable(run, run_id)
    spec = run.get("spec") or {}
    owner = spec.get("owner") or settings.target_github_owner
    repo = spec.get("repo") or settings.target_github_repo
    # Iterations reuse the ROOT run's branch (boss/code/{root_run_id}); a run's own
    # id may have no branch. Prefer an explicit work_branch, else the root-derived one.
    _fctx = run.get("finalize_ctx") or {}
    branch = _preview_branch(run, run_id)
    build_substrate = _fctx.get("execution_substrate") or normalize_build_substrate(
        settings.sandbox_provider
    ).value
    project_id = run["project_id"]
    preview_id = _attempt_preview_id()
    tag = preview_image_tag(preview_id)
    PREVIEW_ROOT.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix=f"{preview_id}-", dir=str(PREVIEW_ROOT)))

    def _fail(msg: str, *, command: Optional[str] = None) -> dict:
        failure_kind, suggested_action = _classify_start_failure(msg)
        with begin(engine) as c:
            c.execute(text(_preview_row_sql(
                "INSERT INTO app_previews (id,project_id,run_id,repo,branch,command,mode,substrate,"
                "build_substrate,status,error,failure_kind,expires_at) "
                "VALUES (:id,:p,:r,:repo,:b,:cmd,'docker',:sub,:build,'failed',:e,:fk,now())")),
                {"id": preview_id, "p": project_id, "r": run_id, "repo": f"{owner}/{repo}",
                 "b": branch, "cmd": command, "sub": ExecutionSubstrate.PREVIEW_DOCKER.value,
                 "build": build_substrate, "e": msg[:500], "fk": failure_kind})
            # Same reason as the host path: a failure that emits nothing cannot appear in a log
            # that is a projection of events.
            emit_event(
                c, project_id, "app_preview.failed", "operator", "app_preview", preview_id,
                {"run_id": run_id, "repo": f"{owner}/{repo}", "branch": branch, "mode": "docker",
                 "failure_kind": failure_kind, "suggested_action": suggested_action,
                 "error": msg[:500]},
            )
        return {"id": preview_id, "status": "failed", "error": msg, "mode": "docker",
                "failure_kind": failure_kind, "suggested_action": suggested_action}

    # NOT settings.github_token — see github_connections.github_token_for. Empty wherever the
    # repository was connected through the wizard, which made every clone of a private repo
    # fail on "could not read Username for 'https://github.com'".
    # The previewed app's code runs in this checkout: no token may be in it (IDENTITY.md
    # §7.10) — through egress under a delegated principal, else in git's environment only.
    from boss_engine.identity import runs as _identity_runs


    with _identity_runs.repo_access(engine, host=getattr(settings, "target_repo_host", "github") or "github",
                                    owner=owner, repo=repo, project_id=project_id,
                                            credential=github_credential(
                                                engine, settings, project_id, owner, repo)) as _access:
        clone_url = _access.url
        clone = owned_process.boss_run(["git", "clone", "--depth", "1", "--branch", branch, clone_url, str(workdir)],
                           capture_output=True, text=True, timeout=120, env=_access.boss_environ())
    if clone.returncode != 0:
        return _fail(f"git clone failed: {(clone.stderr or '')[-300:]}")

    try:
        _changed_ep = lineage_impl_files(engine, run)
        container_port = _generate_dockerfile(workdir, _changed_ep)
    except RuntimeError as exc:
        return _fail(str(exc))

    # LABELLED, so the reaper's substrate sweep finds this image and its container by what
    # they are (boss.owner / boss.preview_id / boss.install_id) even when the row is gone.
    labels = preview_labels(engine, preview_id)
    build = owned_process.boss_run(["docker", "build", *labels, "-t", tag, str(workdir)],
                              capture_output=True, text=True, timeout=600)
    if build.returncode != 0:
        _docker_rmi(tag)
        return _fail(f"docker build failed: {(build.stderr or build.stdout or '')[-400:]}")

    # THE SAME ENVIRONMENT the host preview and the build's proof give the app (templates.run_env),
    # through a mode-600 env file — never `-e NAME=value` in argv, where `ps` would show it.
    app_env = preview_app_environment(engine, project_id=project_id, run_id=run_id,
                                      preview_id=preview_id, app_dir=app_dir_of(workdir, _changed_ep))
    if app_env.needs:
        _docker_rmi(tag)
        return _fail(f"the app {app_env.verdict()} (environment preview), then start the preview again")
    env_file_args: list[str] = []
    env_file_path: Optional[str] = None
    if app_env.values:
        fd, env_file_path = tempfile.mkstemp(prefix="boss-preview-env-")
        with os.fdopen(fd, "w") as fh:
            fh.write("".join(f"{k}={v}\n" for k, v in sorted(app_env.values.items())
                             if "\n" not in v and "\r" not in v))
        env_file_args = ["--env-file", env_file_path]
    host_port = _free_port()
    _health = preview_health_path(workdir)
    # EVERY DECLARED SERVICE, IN THE CONTAINER TOO (Phase 0b-C): published on loopback so BOSS
    # checks its health and ready routes as it does a local preview's.
    services, services_refused, publish_args, contract_env = container_preview_services(
        app_dir_of(workdir, _changed_ep), container_port=container_port, host_port=host_port,
        web_health=_health)
    contract_args = [a for name in sorted(contract_env)
                     for a in ("-e", name + "=" + contract_env[name])]
    docker_argv = ["docker", "run", "-d", "--init", *container_limits("preview_node"), *labels,
                   "--name", tag, "-p", f"{host_port}:{container_port}", *publish_args,
                   "-e", f"PORT={container_port}", "-e", "HOST=0.0.0.0", *contract_args,
                   *env_file_args, tag]
    docker_command = " ".join(docker_argv)
    try:
        run_cmd = owned_process.boss_run(docker_argv, capture_output=True, text=True, timeout=60)
    finally:
        if env_file_path:
            with contextlib.suppress(OSError):
                os.unlink(env_file_path)
    if run_cmd.returncode != 0:
        _docker_rm(tag)
        _docker_rmi(tag)
        return _fail(f"docker run failed: {(run_cmd.stderr or '')[-300:]}", command=docker_command)
    container_id = run_cmd.stdout.strip()[:12]

    url = f"http://127.0.0.1:{host_port}"
    ok = False
    _service = app_tree_kind(workdir)[0] == "service"
    for _ in range(20):
        if _serving(host_port, _health, service=_service):
            ok = True
            break
        time.sleep(1.0)
    if not ok:
        logs = owned_process.boss_run(["docker", "logs", "--tail", "20", tag], capture_output=True,
                                 text=True, timeout=30).stdout
        # The contract's own failure named first (a refused loopback connect), as for a local
        # preview (contract_diagnosis).
        _all_logs = _docker_log_tail(tag)
        _docker_rm(tag)
        _docker_rmi(tag)
        why = contract_diagnosis(f"container did not serve HTTP. logs: {logs[-300:]}",
                                 _all_logs or logs,
                                 # No fence in a container: the slice is not a limit there.
                                 {"PORT": str(container_port)})
        from . import app_start as _app_start

        why = _app_start.redactor(list(app_env.values.values()))(why)
        return _fail(why, command=docker_command)

    health_report = container_preview_health(services, services_refused, container=tag,
                                              env={"PORT": str(container_port)})

    from . import preview_expose

    try:
        _exposed = preview_expose.attach(preview_id, host_port)
    except preview_expose.ExposeFailed as exc:
        _docker_rm(tag)
        _docker_rmi(tag)
        return _fail(f"expose: {exc}", command=docker_command)

    expires = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
    with begin(engine) as c:
        c.execute(text(_preview_row_sql(
            "INSERT INTO app_previews (id,project_id,run_id,repo,branch,command,mode,container_id,"
            "port,url,substrate,build_substrate,status,expires_at) "
            "VALUES (:id,:p,:r,:repo,:b,:cmd,'docker',:cid,:port,:url,:sub,:build,'running',:exp)")),
            {"id": preview_id, "p": project_id, "r": run_id, "repo": f"{owner}/{repo}", "b": branch,
             "cmd": docker_command, "cid": container_id, "port": host_port, "url": url,
             "sub": ExecutionSubstrate.PREVIEW_DOCKER.value, "build": build_substrate,
             "exp": expires})
        emit_event(c, project_id, "app_preview.started", "operator", "app_preview", preview_id,
                   {"run_id": run_id, "url": url, "mode": "docker", "image": tag})
    record_preview_health(engine, preview_id, health_report, services=services,
                          project_id=project_id, announce=True)
    demo_logins = record_demo_logins(engine, preview_id, app_env)
    return _with_exposed(engine, preview_id, _exposed, publicize_preview({
        "id": preview_id, "status": "running", "url": url, "port": host_port, "mode": "docker",
        "demo_logins": demo_logins,
        "container_id": container_id, "image": tag, "expires_at": expires.isoformat(),
        "run_id": run_id, "repo": f"{owner}/{repo}", "branch": branch,
        "substrate": ExecutionSubstrate.PREVIEW_DOCKER.value,
        "build_substrate": build_substrate, "health": health_report,
    }, settings=settings))


def start_rootfs_preview(
    engine, settings: Settings, run_id: str, *, ttl_minutes: int = 60,
    command: str = "",
) -> dict:
    """Serve a micro-VM run from its retained build rootfs (no host-side re-clone)."""
    with begin(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        raise ValueError(f"code task run not found: {run_id}")
    assert_previewable(run, run_id)
    fctx = run.get("finalize_ctx") or {}
    state = run.get("state") or {}
    build_substrate = fctx.get("execution_substrate") or state.get("execution_substrate")
    if build_substrate != ExecutionSubstrate.MICROVM.value:
        raise RuntimeError("rootfs preview is only available for a micro-VM build")
    sandbox_ids = fctx.get("sandbox_task_ids") or state.get("sandbox_task_ids") or []
    sandbox_id = fctx.get("sandbox_task_id") or (sandbox_ids[-1] if sandbox_ids else None)
    if not sandbox_id:
        raise RuntimeError("micro-VM build has no retained sandbox_task_id")

    provider = MicroVMProvider(settings)
    provider.hold(
        sandbox_id,
        ttl_seconds=max(60, int(ttl_minutes) * 60),
        reason=f"rootfs preview for {run_id}",
    )
    served = provider.serve_preview(
        sandbox_id,
        ttl_seconds=max(60, int(ttl_minutes) * 60),
        command=command,
    )
    remote_url = served.get("url") or served.get("proxy_url")
    if not remote_url:
        raise RuntimeError("sandbox service did not return a rootfs preview URL")
    preview_id = _attempt_preview_id()
    spec = run.get("spec") or {}
    owner = spec.get("owner") or settings.target_github_owner
    repo = spec.get("repo") or settings.target_github_repo
    branch = _preview_branch(run, run_id)
    expires = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
    with begin(engine) as c:
        c.execute(
            text(_preview_row_sql(
                "INSERT INTO app_previews (id,project_id,run_id,repo,branch,command,url,mode,"
                "substrate,build_substrate,sandbox_task_id,status,expires_at) "
                "VALUES (:id,:p,:r,:repo,:b,:cmd,:url,'rootfs',:sub,:build,:sid,'running',:exp)")
            ),
            {"id": preview_id, "p": run["project_id"], "r": run_id,
             "repo": f"{owner}/{repo}", "b": branch, "cmd": served.get("command") or command,
             "url": remote_url, "sub": ExecutionSubstrate.PREVIEW_ROOTFS.value,
             "build": build_substrate, "sid": sandbox_id, "exp": expires},
        )
        emit_event(
            c, run["project_id"], "app_preview.started", "operator", "app_preview", preview_id,
            {"run_id": run_id, "mode": "rootfs", "sandbox_task_id": sandbox_id,
             "substrate": ExecutionSubstrate.PREVIEW_ROOTFS.value},
        )
    # ITS FRONT DOOR, CHECKED (Phase 0b-C): once now, then on every reaper tick
    # (monitor_preview_health); a micro-VM whose app died reads degraded, not running.
    from . import app_runtime_contract as _contract

    services = rootfs_preview_services(remote_url)
    health_report = _contract.check_services(services)
    record_preview_health(engine, preview_id, health_report, services=services,
                          project_id=run["project_id"], announce=True)
    return publicize_preview({
        "id": preview_id, "status": "running", "mode": "rootfs", "url": remote_url,
        "substrate": ExecutionSubstrate.PREVIEW_ROOTFS.value,
        "build_substrate": build_substrate, "sandbox_task_id": sandbox_id,
        "health": health_report,
        "expires_at": expires.isoformat(), "run_id": run_id,
        "repo": f"{owner}/{repo}", "branch": branch,
    }, settings=settings)


def _process_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _docker_alive(container_id: Optional[str]) -> bool:
    if not container_id or shutil.which("docker") is None:
        return False
    result = owned_process.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", container_id],
        capture_output=True, text=True, timeout=5, sandboxed=False,
    )
    return result.returncode == 0 and result.stdout.strip().lower() == "true"


def _respawn_process_preview(engine, settings: Settings, preview_id: str) -> None:
    """Re-launch a dead process-mode preview IN PLACE — same preview id, so its
    /v1/previews/<id>/web URL survives an api restart/redeploy. Re-clones the branch, rebuilds,
    serves, then flips the SAME row back to 'running' with the new pid/port. Runs in a background
    thread (the clone+build takes ~60s) so it never blocks api boot."""
    try:
        with begin(engine) as c:
            row = c.execute(text(
                "SELECT run_id,project_id,repo,branch,build_substrate,expires_at FROM app_previews WHERE id=:id"
            ), {"id": preview_id}).mappings().first()
        if row is None:
            return
        project_id = row["project_id"]
        repo_full = row["repo"] or ""
        owner, _, repo = repo_full.partition("/")
        branch = row["branch"]
        if not owner or not repo or not branch:
            return
        # The tree the restart left behind still holds what the app wrote: kept before the
        # lease is taken again (acquire empties the directory).
        _end_and_keep_data(preview_id)
        ident = _preview_sandbox(preview_id)       # SandboxUnavailable: stays stopped (below)
        workdir = _preview_workdir(preview_id, ident)
        log_path = preview_log_path(preview_id)
        # NOT settings.github_token. That field is the old install-wide way of naming a
        # target repo and is empty wherever the repository was connected through the
        # wizard, so this handed git an anonymous URL for a private repo and every clone
        # died on "could not read Username for 'https://github.com'". See
        # github_connections.github_token_for.
        # The previewed app's code runs in this checkout: no token may be in it (IDENTITY.md
        # §7.10) — through egress under a delegated principal, else in git's environment only.
        from boss_engine.identity import runs as _identity_runs


        with _identity_runs.repo_access(engine, host=getattr(settings, "target_repo_host", "github") or "github",
                                        owner=owner, repo=repo, project_id=project_id,
                                            credential=github_credential(
                                                engine, settings, project_id, owner, repo)) as _access:
            clone_url = _access.url
            clone = owned_process.run(
            ["git", "clone", "--depth", "1", "--branch", branch, clone_url, str(workdir)],
            capture_output=True, text=True, timeout=120, env=_access.boss_environ(), sandboxed=False,
            **({"umask": 0} if ident is not None else {}))
        if clone.returncode != 0:
            _release_preview_sandbox(preview_id)
            return
        _changed = lineage_impl_files(engine, {"id": row["run_id"]})
        with begin(engine) as c:
            _run = load_code_task_run(c, row["run_id"]) if row.get("run_id") else None
        command = local_preview_command(
            workdir, _changed, named_app_directory(_run) if _run else None)
        if not command:
            _release_preview_sandbox(preview_id)
            return
        if provision_preview_database(engine, _run, preview_id, workdir):
            _release_preview_sandbox(preview_id)
            return
        # The one launcher, so a respawned preview gets the same filtered environment as the
        # first start (app_environment) instead of the worker's own.
        app_env = preview_app_environment(engine, project_id=project_id, run_id=row.get("run_id"),
                                          preview_id=preview_id, app_dir=app_dir_of(workdir, _changed))
        if app_env.needs:
            _release_preview_sandbox(preview_id)
            return
        record_demo_logins(engine, preview_id, app_env)
        keep_preview_data(engine, preview_id, workdir, project_id=project_id, repo=repo_full,
                          ident=ident)
        extra_env = preview_link_environment(engine, project_id=project_id, run_id=row.get("run_id"),
                                             preview_id=preview_id, expires_at=row.get("expires_at"),
                                             rotate=False, app_env=app_env)
        # The same internal ports as the first start (app_runtime_contract), so the respawned
        # app's API lands where its declaration and the web port's discovery expect it.
        extra_env = {**extra_env, **preview_internal_ports(ident)}
        _respawn_app_dir = app_dir_of(workdir, _changed)
        proc, port_hint = launch_app(
            workdir, command, log_path,
            owner=owned_process.Owner("preview", preview_id, row.get("project_id")),
            port=_sandboxed_preview_port(ident),
            extra_env=extra_env)
        respawn_timeout = preview_start_timeout(workdir, changed=_changed, command=command)
        respawn_health = preview_health_path(workdir)
        respawn_service = app_tree_kind(workdir)[0] == "service"
        port = _discover_working_port(log_path, port_hint,
                                      timeout=respawn_timeout,
                                      health_path=respawn_health,
                                      service=respawn_service,
                                      listener_uid=ident.uid if ident is not None else None,
                                      internal_ports=launch_internal_ports(
                                          workdir, _respawn_app_dir,
                                          {**extra_env, "PORT": str(port_hint)}))
        if port is None:
            from . import app_start as _app_start

            _own = _app_start.split_output(_read_log(log_path))[1]
            _kill(proc.pid)
            if _classify_start_failure(_own, exited=proc.poll() is not None)[0] == "migration_needed":
                migrate_cmd = _detect_migration_command(workdir)
                if migrate_cmd:
                    mig_ok, _ = _run_preview_migration(
                        workdir, preview_id=preview_id, project_id=project_id,
                        env=app_environment(workdir, 0, extra_env), cmd=migrate_cmd)
                    if mig_ok:
                        proc, port_hint = launch_app(
                            workdir, command, log_path,
                            owner=owned_process.Owner("preview", preview_id, row.get("project_id")),
                            port=_sandboxed_preview_port(ident),
                            extra_env=extra_env)
                        port = _discover_working_port(
                            log_path, port_hint, timeout=respawn_timeout,
                            health_path=respawn_health, service=respawn_service,
                            listener_uid=ident.uid if ident is not None else None,
                            internal_ports=launch_internal_ports(
                                workdir, _respawn_app_dir,
                                {**extra_env, "PORT": str(port_hint)}))
            if port is None:
                _kill(proc.pid)
                _release_preview_sandbox(preview_id)
                return
        url = f"http://127.0.0.1:{port}"
        with begin(engine) as c:
            c.execute(text(
                "UPDATE app_previews SET status='running', pid=:pid, port=:port, url=:url, "
                "log_path=:lg, error=NULL WHERE id=:id"),
                {"pid": proc.pid, "port": port, "url": url, "lg": log_path, "id": preview_id})
    except Exception:  # noqa: BLE001 — best-effort; a failed respawn just leaves it 'stopped'
        _release_preview_sandbox(preview_id)
        return


# How many dead process previews to auto-respawn on boot (newest first) — bounds the rebuild
# cost so a restart with many historical previews doesn't stampede npm builds.
# ONE, and only one worth its rebuild (stability spec §4a.6). Each boot rebuilt up to three
# previews — clone, install, build — while the build the restart interrupted was redoing the
# same, which is a load spike at the worst moment. A preview about to expire is not worth it,
# and none is respawned while the host has no headroom (admission.respawn_allowed).
_RESPAWN_ON_BOOT_LIMIT = 1
_RESPAWN_MIN_REMAINING = timedelta(minutes=10)


def reconcile_previews(engine, settings: Settings) -> dict[str, int]:
    """Idempotently reconcile durable preview rows against their live substrate."""
    with begin(engine) as c:
        rows = c.execute(text(
            "SELECT id,pid,mode,container_id,url,expires_at,sandbox_task_id FROM app_previews "
            "WHERE status='running'"
        )).mappings().all()
    now = datetime.now(timezone.utc)
    alive = stopped = expired = 0
    headers = ({"X-Sandbox-Token": settings.sandbox_token}
               if settings.sandbox_token else {})
    respawn_candidates: list[str] = []   # dead process-mode previews to relaunch in place
    for raw in rows:
        row = dict(raw)
        expires_at = row.get("expires_at")
        mode = row.get("mode") or "process"
        if expires_at and expires_at <= now:
            target_status = "expired"
        else:
            substrate_alive = (
                _docker_alive(row.get("container_id")) if mode == "docker"
                else _url_ok(row.get("url") or "", headers=headers) if mode == "rootfs"
                else _process_alive(row.get("pid"))
            )
            healthy = substrate_alive and _url_ok(
                row.get("url") or "", headers=headers if mode == "rootfs" else None
            )
            target_status = "running" if healthy else "stopped"
        if target_status == "running":
            alive += 1
            continue
        if target_status == "expired":
            _teardown(row, settings)
        with begin(engine) as c:
            c.execute(
                text("UPDATE app_previews SET status=:status, error=COALESCE(error, :why) "
                     "WHERE id=:id AND status='running'"),
                {"status": target_status, "id": row["id"],
                 "why": ("Stopped by BOSS: past its time limit." if target_status == "expired"
                         else "Stopped by BOSS: it stopped answering.")},
            )
        if target_status == "expired":
            expired += 1
        else:
            stopped += 1
            # A process preview (web app) that died with the old container — respawn it IN PLACE so
            # its URL survives the restart. rootfs/docker/test modes reconcile on their own.
            if mode == "process":
                respawn_candidates.append(row["id"])

    # Bound the rebuild cost: only relaunch the newest few (they're the ones anyone is looking at).
    respawned = 0
    if respawn_candidates:
        with begin(engine) as c:
            ordered = [r[0] for r in c.execute(text(
                "SELECT id FROM app_previews WHERE id = ANY(:ids) AND expires_at > :keep "
                "ORDER BY created_at DESC LIMIT :lim"
            ), {"ids": respawn_candidates, "lim": _RESPAWN_ON_BOOT_LIMIT,
                "keep": now + _RESPAWN_MIN_REMAINING}).all()]
        if ordered and not _respawn_allowed(engine, settings):
            ordered = []
        for pid in ordered:
            spawn_thread(_respawn_process_preview, args=(engine, settings, pid),
                         daemon=True, as_background=True)
            respawned += 1
    return {"checked": len(rows), "running": alive, "stopped": stopped, "expired": expired,
            "respawning": respawned}


def _respawn_allowed(engine, settings: Settings) -> bool:
    """Whether the host has room to rebuild a preview now (the admission gate's answer)."""
    try:
        from .admission import respawn_allowed
        return respawn_allowed(engine, settings)
    except ImportError:
        return True
    except Exception:  # noqa: BLE001 — unknown capacity: be conservative at boot
        return False


#: PREVIEWS ARE KEPT WHILE THERE IS ROOM (operator, 2026-11-19: "the preview is very important —
#: retain it if there's enough memory"). An idle or past-its-time preview is stopped only when the
#: host is under pressure or more previews run than the cap; otherwise it keeps running and its
#: time limit is renewed. Both thresholds are settings:
#:   BOSS_PREVIEW_MAX_RUNNING      previews that may run at once (default 6)
#:   BOSS_PREVIEW_MEMORY_FLOOR_PCT the host is "under pressure" below this much free memory
#:                                 (default 20, the admission ladder's L1), or with memory PSI
#:                                 full avg60 >= 2, or load per core >= 1.5
DEFAULT_PREVIEW_MAX_RUNNING = 6
DEFAULT_PREVIEW_MEMORY_FLOOR_PCT = 20.0
#: A kept preview's time limit is renewed when it has less than this left.
_RENEW_WITHIN = timedelta(minutes=10)


def preview_max_running() -> int:
    try:
        return max(1, int(os.environ.get("BOSS_PREVIEW_MAX_RUNNING") or DEFAULT_PREVIEW_MAX_RUNNING))
    except ValueError:
        return DEFAULT_PREVIEW_MAX_RUNNING


def preview_memory_floor_pct() -> float:
    try:
        return float(os.environ.get("BOSS_PREVIEW_MEMORY_FLOOR_PCT") or DEFAULT_PREVIEW_MEMORY_FLOOR_PCT)
    except ValueError:
        return DEFAULT_PREVIEW_MEMORY_FLOOR_PCT


def host_under_pressure(engine=None) -> bool:
    """Is the host short of memory or CPU right now (the admission sample)? Unknown is no."""
    try:
        from .admission import MAX_LOAD_PER_CORE, sample

        cap = sample()
    except Exception:  # noqa: BLE001 — no reading is not pressure
        return False
    if cap.total_mb > 0 and 100.0 * cap.available_mb / cap.total_mb < preview_memory_floor_pct():
        return True
    return cap.psi_full_avg60 >= 2 or cap.load_per_core >= MAX_LOAD_PER_CORE


def reap_previews(engine, settings: Settings, *, idle_minutes: Optional[int] = None,
                  now: Optional[datetime] = None,
                  pressure: Optional[Callable[[], bool]] = None,
                  max_running: Optional[int] = None) -> dict[str, int]:
    """THE PERIODIC PREVIEW REAPER (stability spec §4a.6), MEMORY-AWARE (2026-11-19).

    * its process or container is gone → `stopped` (always: there is nothing to keep);
    * idle (nobody opened it for `idle_minutes`) or past its time limit → a CANDIDATE. A candidate
      is stopped only when the host is under pressure (`pressure()`, default host_under_pressure)
      or more than `max_running` previews run; older previews of the same app go first, and an
      app's latest preview goes only if the pressure is still there after them. A candidate that
      is kept has its time limit renewed. The reason is on the row: "to free memory" / "to make
      room", so the console can say why.
    """
    now = now or datetime.now(timezone.utc)
    if idle_minutes is None:
        idle_minutes = int(os.environ.get("BOSS_PREVIEW_IDLE_MINUTES") or 20)
    pressure = pressure or (lambda: host_under_pressure(engine))
    cap_n = max_running if max_running is not None else preview_max_running()
    with begin(engine) as c:
        rows = [dict(r) for r in c.execute(text(
            "SELECT id, project_id, run_id, repo, pid, mode, container_id, sandbox_task_id, "
            "expires_at, created_at, last_seen_at FROM app_previews WHERE status = 'running'"
        )).mappings().all()]
    out = {"checked": len(rows), "expired": 0, "dead": 0, "idle": 0, "memory": 0, "room": 0,
           "kept": 0}

    def aware(v):
        return v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v

    def stop(row: dict, status: str, why: str, key: str) -> None:
        try:
            _teardown(row, settings)
        except Exception:  # noqa: BLE001 — mark it anyway; the substrate sweep follows up
            pass
        with begin(engine) as c:
            changed = c.execute(text(
                "UPDATE app_previews SET status = :s, error = :e "
                "WHERE id = :id AND status = 'running'"),
                {"s": status, "e": f"Stopped by BOSS: {why}.", "id": row["id"]}).rowcount
            if changed:
                try:
                    with c.begin_nested():
                        emit_event(c, row.get("project_id") or "", f"app_preview.{status}",
                                   "boss", "app_preview", row["id"],
                                   {"reason": key, "detail": why})
                except Exception:  # noqa: BLE001 — the stop stands without its log line
                    pass
        out[key] += 1

    alive: list[dict] = []
    candidates: list[dict] = []
    for row in rows:
        mode = row.get("mode") or "process"
        if mode == FIXTURE_MODE:
            continue
        if mode == "process" and not _process_alive(row.get("pid")):
            stop(row, "stopped", "its process exited", "dead")
            continue
        if mode == "docker" and not _docker_alive(row.get("container_id")):
            stop(row, "stopped", "its container exited", "dead")
            continue
        alive.append(row)
        expires = aware(row.get("expires_at"))
        seen = aware(row.get("last_seen_at") or row.get("created_at"))
        row["_expired"] = expires is not None and expires <= now
        row["_idle"] = bool(idle_minutes and seen is not None
                            and now - seen > timedelta(minutes=idle_minutes))
        row["_seen"] = seen or now
        if row["_expired"] or row["_idle"]:
            candidates.append(row)

    # EACH APP'S LATEST PREVIEW (same project and repository, else the same build) is the one
    # kept longest.
    newest: dict[tuple, str] = {}
    for row in sorted(alive, key=lambda r: aware(r.get("created_at")) or now):
        newest[(row.get("project_id"), row.get("repo") or row.get("run_id") or row["id"])] = row["id"]
    latest_ids = set(newest.values())
    older = sorted((r for r in candidates if r["id"] not in latest_ids), key=lambda r: r["_seen"])
    latest = sorted((r for r in candidates if r["id"] in latest_ids), key=lambda r: r["_seen"])

    def why_of(row: dict, cause: str) -> str:
        quiet = (f"nobody opened it for {idle_minutes} min" if row["_idle"]
                 else "past its time limit")
        return f"{cause} ({quiet})"

    def ended(row: dict) -> str:
        return "expired" if row["_expired"] and not row["_idle"] else "stopped"

    stopped: set[str] = set()
    if candidates and pressure():
        for row in older:
            stop(row, ended(row), why_of(row, "to free memory"), "memory")
            stopped.add(row["id"])
        if latest and (not older or pressure()):
            for row in latest:
                stop(row, ended(row), why_of(row, "to free memory"), "memory")
                stopped.add(row["id"])
    running = len(alive) - len(stopped)
    for row in older + latest:
        if running <= cap_n:
            break
        if row["id"] in stopped:
            continue
        stop(row, ended(row), why_of(row, f"to make room (more than {cap_n} previews were running)"),
             "room")
        stopped.add(row["id"])
        running -= 1
    # KEPT: renew a kept preview's time limit before it runs out (list_previews would expire it).
    for row in alive:
        if row["id"] in stopped:
            continue
        expires = aware(row.get("expires_at"))
        if expires is not None and expires - now < _RENEW_WITHIN:
            with begin(engine) as c:
                c.execute(text("UPDATE app_previews SET expires_at = :e WHERE id = :id "
                               "AND status = 'running'"),
                          {"e": now + timedelta(minutes=60), "id": row["id"]})
        if row in candidates:
            out["kept"] += 1
    # The old counters: what ended idle or past its limit, whatever made room for it.
    out["idle"] += sum(1 for r in candidates if r["id"] in stopped and r["_idle"])
    out["expired"] += sum(1 for r in candidates if r["id"] in stopped and not r["_idle"])
    # STILL SERVING IS NOT STILL HEALTHY (G27): the declared services of every preview that is
    # left running are checked again on this tick.
    try:
        out["degraded"] = monitor_preview_health(engine).get("degraded", 0)
    except Exception as exc:  # noqa: BLE001 — the reaper's own work stands
        logger.debug("preview health monitor skipped (%s)", type(exc).__name__)
    return out


def preview_log_snapshot(engine, preview_id: str, *, tail_chars: int = 12000) -> dict:
    """A preview's log tail, read-only, and — when none is left — WHY (re-walk 6, R6-3: both
    "Crashed on boot" previews read "No log yet", so nobody could see why they crashed).

    Tried in order: the row's `log_path`; the archive a reclaimed workdir's log is kept in; the
    default path under PREVIEW_ROOT; then the container's own output. With nothing readable,
    `log_missing` says why in words (the file is gone, or the preview never wrote one), and the
    exit code when the recorded error names one."""
    with begin(engine) as c:
        row = c.execute(text(
            "SELECT status,mode,log_path,container_id,failure_kind,error FROM app_previews WHERE id=:id"
        ), {"id": preview_id}).mappings().first()
    if row is None:
        raise ValueError("preview not found")
    content = ""
    tried: list[str] = []
    for candidate in (row["log_path"], str(_preview_log_archive(preview_id)), preview_log_path(preview_id)):
        if not candidate or candidate in tried:
            continue
        tried.append(candidate)
        try:
            content = Path(candidate).read_text(errors="ignore")[-tail_chars:]
        except OSError:
            continue
        if content.strip():
            break
    if not content.strip() and row["mode"] == "docker" and row["container_id"] and shutil.which("docker"):
        with contextlib.suppress(Exception):
            result = owned_process.run(
                ["docker", "logs", "--tail", "200", row["container_id"]],
                capture_output=True, text=True, timeout=10, sandboxed=False,
            )
            content = (result.stdout + result.stderr)[-tail_chars:]
    return {"preview_id": preview_id, "status": row["status"], "mode": row["mode"],
            "failure_kind": row["failure_kind"], "error": row["error"], "log": content,
            "log_missing": None if content.strip() else _why_no_log(row)}


def _why_no_log(row: Any) -> str:
    """Words for a preview whose log cannot be read (R6-3): never a bare "No log yet"."""
    error = str(row.get("error") or "")
    code = re.search(r"\(code (-?\d+)\)|exit(?:ed)?(?: with)? code[: ]+(-?\d+)", error)
    exit_words = f"; exit code {code.group(1) or code.group(2)}" if code else ""
    status = str(row.get("status") or "")
    if status in {"starting", "queued", "pending"}:
        return "The preview has not written any output yet."
    if row.get("log_path"):
        return ("The preview's log is no longer on this host: BOSS keeps it in its preview folder, "
                f"which is cleared when the API restarts or the preview is cleaned up{exit_words}.")
    if row.get("mode") == "docker" and row.get("container_id"):
        return f"The preview's container is gone, and its output went with it{exit_words}."
    return f"The preview exited before writing a log{exit_words}."


def stream_preview_logs(engine, preview_id: str):
    """SSE generator that tails startup logs until the preview reaches a terminal state."""
    offset = 0
    for _ in range(600):  # bounded to ten minutes; clients may reconnect
        snapshot = preview_log_snapshot(engine, preview_id)
        content = snapshot["log"]
        if len(content) > offset:
            chunk = content[offset:]
            offset = len(content)
            yield f"event: log\ndata: {json.dumps(chunk)}\n\n"
        else:
            yield ": heartbeat\n\n"
        if snapshot["status"] in {"failed", "stopped", "expired"}:
            yield f"event: end\ndata: {json.dumps(snapshot['status'])}\n\n"
            return
        time.sleep(1)


def _docker_rm(container_id: Optional[str]) -> None:
    if container_id:
        try:
            owned_process.boss_run(["docker", "rm", "-f", "-v", container_id], capture_output=True,
                              timeout=60)
        except Exception:  # noqa: BLE001 — the reaper's substrate sweep is the backstop
            pass


def _docker_rmi(tag: Optional[str]) -> None:
    """A preview's image goes with it. Teardown was `rm -f` only: 82 `boss-prev-*` images
    (29 GB nominal) were left on one laptop, one per preview ever started."""
    if tag:
        try:
            owned_process.boss_run(["docker", "rmi", "-f", tag], capture_output=True, timeout=120)
        except Exception:  # noqa: BLE001
            pass


def preview_image_tag(preview_id: str) -> str:
    return f"boss-prev-{preview_id.replace('_', '-').lower()}"


def preview_labels(engine, preview_id: str) -> list[str]:
    """`--label` args every preview container and image carries (stability spec §4a.6)."""
    install = ""
    try:
        from .resource_ledger import install_id
        with begin(engine) as c:
            install = install_id(c)
    except Exception:  # noqa: BLE001 — unlabelled by install still has owner + preview id
        install = ""
    out = ["--label", "boss.owner=preview", "--label", f"boss.preview_id={preview_id}"]
    if install:
        out += ["--label", f"boss.install_id={install}"]
    return out


def container_limits(kind: str) -> list[str]:
    """The resource envelope a preview container runs in (workload_profiles): a memory cap,
    a reservation, CPUs, a pids bound, and the OOM killer's first pick — so one preview can
    never take the machine the control plane runs on."""
    from .workload_profiles import container_args
    return container_args(kind)


def _kill(pid: Optional[int]) -> None:
    """End a preview's process TREE. The one this process started is ended through its owner
    (group + token, verified); a pid read back from a row after a restart falls back to its
    group, never to a bare pid that may since belong to something else."""
    if not pid:
        return
    for proc in owned_process.live():
        if proc.pid == int(pid):
            proc.end(reason="preview_stopped", grace=2.0)
            return
    try:
        owned_process.terminate_tree(int(pid), None, grace=2.0)
    except Exception:  # noqa: BLE001 — best effort; the reaper's orphan sweep is the backstop
        pass


#: What the shim keeps in `window.name` (per tab, kept across a reload) so the preview origin's
#: root-path bootstrap (apps/api/app/preview_origin.py) can send a reload back to its preview.
PREVIEW_TAB_NAME = "boss-preview:"


def _inject_shim(html: bytes, prefix: str, *, at_root: bool = False) -> bytes:
    """Make a path-prefixed preview behave like an app mounted at `/`.

    The server-side rewrite handles initial markup/CSS; the client shim covers
    dynamic DOM, fetch/XHR, history routing, WebSocket/EventSource, and captures
    preview-anchored operator feedback.

    `at_root` (the preview ORIGIN, which serves previews and nothing else): THE APP'S ROUTER SEES
    ITS OWN PATHS. A client-side router (React Router's BrowserRouter, createBrowserRouter, any
    router reading `location.pathname`) matched "/v1/previews/<id>/web/" against its "/" route,
    matched nothing and rendered a blank page (HelpDesk AI, 2026-10-16) — and nothing an app can
    do about a prefix it never heard of. So before the app's scripts run the shim replaces the
    address with the app's own path ("/v1/previews/<id>/web/tickets" → "/tickets"), and history
    calls stay unprefixed (a prefixed one is unprefixed). Requests (fetch, XHR, assets, sockets,
    links and forms) are still sent under the prefix, through the gateway; a RELOAD of "/tickets"
    is sent back to this preview by the origin's bootstrap, from the tab's `window.name`.
    Elsewhere (the API origin) the address keeps its prefix, as before.
    """
    prefix = prefix.rstrip("/")
    p_json = json.dumps(prefix)
    feedback_url = json.dumps(prefix.rsplit("/web", 1)[0] + "/feedback")
    preview_id = prefix.rsplit("/web", 1)[0].rsplit("/", 1)[-1]
    shim = (
        "<base href=\"" + prefix + "/\">"
        "<script data-boss-preview-shim>(function(){var P=" + p_json + ",F=" + feedback_url + ","
        "R=" + ("true" if at_root else "false") + ",I=" + json.dumps(PREVIEW_TAB_NAME + preview_id)
        + ";"
        # AT ROOT: the app's own path in the address bar before any of its scripts reads it.
        "if(R){try{var lp=location.pathname;if(lp===P||lp.indexOf(P+\"/\")===0)"
        "history.replaceState(history.state,\"\",(lp.slice(P.length)||\"/\")+location.search+"
        "location.hash);}catch(e){}"
        "try{var wn=String(window.name||\"\");if(!wn||wn.indexOf(" + json.dumps(PREVIEW_TAB_NAME)
        + ")===0)window.name=I;}catch(e){}}"
        "function path(u){if(typeof URL!==\"undefined\"&&u instanceof URL)u=u.href;"
        "if(typeof u!==\"string\")return u;var o=location.origin;"
        "if(o&&o!==\"null\"&&u.indexOf(o+\"/\")===0&&u.indexOf(o+P)!==0)return o+P+u.slice(o.length);"
        "if(u.charAt(0)===\"/\"&&u.slice(0,2)!==\"//\"&&u.indexOf(P)!==0)return P+u;return u;}"
        "function unpath(u){if(typeof URL!==\"undefined\"&&u instanceof URL)u=u.href;"
        "if(typeof u!==\"string\")return u;var o=location.origin;"
        "if(o&&u.indexOf(o+P)===0)u=u.slice(o.length);if(u===P)return \"/\";"
        "if(u.indexOf(P)===0&&\"/?#\".indexOf(u.charAt(P.length))>=0){u=u.slice(P.length);"
        "return u.charAt(0)===\"/\"?u:\"/\"+u;}return u;}"
        "function srcset(v){return String(v||\"\").split(\",\").map(function(x){var p=x.trim().split(/\\s+/);"
        "p[0]=path(p[0]);return p.join(\" \").trim();}).join(\", \");}"
        "function ws(u){u=path(u);if(typeof u===\"string\"&&u.charAt(0)===\"/\")"
        "return(location.protocol===\"https:\"?\"wss:\":\"ws:\")+\"//\"+location.host+u;return u;}"
        "var of=window.fetch;window.fetch=function(u,o){return of.call(this,path(u),o);};"
        "var xo=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){"
        "arguments[1]=path(u);return xo.apply(this,arguments);};"
        "[\"pushState\",\"replaceState\"].forEach(function(k){var old=history[k];"
        "history[k]=function(s,t,u){return old.call(this,s,t,R?unpath(u):path(u));};});"
        "var OW=window.WebSocket;if(OW){window.WebSocket=function(u,p){"
        "return p===undefined?new OW(ws(u)):new OW(ws(u),p);};window.WebSocket.prototype=OW.prototype;}"
        "var OE=window.EventSource;if(OE){window.EventSource=function(u,o){return new OE(path(u),o);};"
        "window.EventSource.prototype=OE.prototype;}"
        "function fix(root){if(!root||!root.querySelectorAll)return;"
        "root.querySelectorAll(\"[href],[src],[action],[srcset],[style]\").forEach(function(el){"
        "[\"href\",\"src\",\"action\"].forEach(function(a){var v=el.getAttribute(a);"
        "if(v)el.setAttribute(a,path(v));});var ss=el.getAttribute(\"srcset\");if(ss)el.setAttribute(\"srcset\",srcset(ss));"
        "var st=el.getAttribute(\"style\");if(st)el.setAttribute(\"style\",st.replace(/url\\((['\"]?)\\/(?!\\/)/g,\"url($1\"+P+\"/\"));});}"
        "new MutationObserver(function(ms){ms.forEach(function(m){m.addedNodes.forEach(fix);});})"
        ".observe(document.documentElement,{childList:true,subtree:true});"
        "document.addEventListener(\"DOMContentLoaded\",function(){fix(document);"
        "if(document.querySelector(\"[data-boss-feedback]\"))return;var b=document.createElement(\"button\");"
        "b.textContent=\"Send preview feedback\";b.setAttribute(\"data-boss-feedback\",\"1\");"
        "b.style.cssText=\"position:fixed;right:16px;bottom:16px;z-index:2147483647;padding:9px 13px;"
        "border:0;border-radius:999px;background:#111827;color:white;font:600 12px system-ui;cursor:pointer\";"
        "b.onclick=async function(){var message=prompt(\"What should BOSS change here?\");if(!message)return;"
        "var route=location.pathname.indexOf(P)===0?(location.pathname.slice(P.length)||\"/\"):location.pathname;"
        "var a=document.activeElement,sel=a?String(a.tagName||\"\").toLowerCase()+"
        "(a.id?\"#\"+a.id:\"\")+(a.className&&typeof a.className===\"string\"?\".\"+a.className.trim().replace(/\\s+/g,\".\"):\"\"):\"\";"
        "var r=await of.call(window,F,{method:\"POST\",headers:{\"Content-Type\":\"application/json\"},"
        "body:JSON.stringify({message:message,anchor:route,selected_element:sel})});"
        "var d=await r.json();alert(d.question||\"Feedback captured. Confirm the proposed iteration in BOSS.\");};"
        "document.body.appendChild(b);});})();</script>"
    )
    try:
        s = html.decode("utf-8", "ignore")
        # Initial static resources and CSS URLs must be prefixed before the browser
        # starts fetching them. Protocol-relative/external/fragment URLs are untouched.
        def attr_rewrite(match: re.Match) -> str:
            value = match.group("value")
            if value.startswith("/") and not value.startswith("//") and not value.startswith(prefix):
                value = prefix + value
            return f"{match.group('attr')}={match.group('quote')}{value}{match.group('quote')}"

        s = re.sub(
            r"(?P<attr>href|src|action)=(?P<quote>['\"])(?P<value>[^'\"]*)(?P=quote)",
            attr_rewrite, s, flags=re.I,
        )
        def srcset_rewrite(match: re.Match) -> str:
            candidates = []
            for candidate in match.group("value").split(","):
                pieces = candidate.strip().split()
                if pieces and pieces[0].startswith("/") and not pieces[0].startswith("//"):
                    pieces[0] = prefix + pieces[0]
                candidates.append(" ".join(pieces))
            return f"srcset={match.group('quote')}{', '.join(candidates)}{match.group('quote')}"

        s = re.sub(
            r"srcset=(?P<quote>['\"])(?P<value>[^'\"]*)(?P=quote)",
            srcset_rewrite, s, flags=re.I,
        )
        s = re.sub(r"url\((['\"]?)/(?!/)", rf"url(\1{prefix}/", s, flags=re.I)
        if re.search(r"<head(?:\s[^>]*)?>", s, flags=re.I):
            s = re.sub(r"(<head(?:\s[^>]*)?>)", lambda m: m.group(1) + shim, s, count=1, flags=re.I)
        elif "<html" in s.lower():
            s = re.sub(r"(<html[^>]*>)", lambda m: m.group(1) + "<head>" + shim + "</head>", s,
                       count=1, flags=re.I)
        else:
            s = shim + s
        return s.encode("utf-8")
    except Exception:  # noqa: BLE001
        return html


# A PREVIEW IS SOMEONE ELSE'S CODE ON THE CONSOLE'S ORIGIN. The console serves previews at
# /v1/previews/<id>/web/... on its own host, so without isolation a previewed app's script could
# call /v1/identity/me with the operator's session, read the CSRF token and act as them. Every
# preview response therefore carries a CSP sandbox WITHOUT allow-same-origin: the browser gives
# the document an opaque origin, its requests carry no SameSite cookie, and it can read nothing
# the console's origin serves. The preview reaches only its own capability URL, which carries no
# credential (the console's proxy forwards none there), so a wildcard CORS answer is safe and is
# what lets an opaque-origin page read its own backend.
PREVIEW_SANDBOX_CSP = (
    "sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads"
)
# ON THE PREVIEW ORIGIN, THE APP KEEPS ITS OWN COOKIES (BOSSAPP-946). Without allow-same-origin
# the page's origin is opaque: every fetch to its own backend is cross-site, the browser drops
# the session cookie its sign-in sets, and a login app stops at its sign-in page (the
# local-first HelpDesk on localhost:3001). The preview origin (apps/api/app/preview_origin.py)
# is a listener that serves previews and nothing else, never BOSS's own origin
# (preview_origin_for refuses one), strips every BOSS credential on the way in and relays only
# this preview's tagged cookies on the way out — so the page may have a real origin there.
# The console's own origin keeps PREVIEW_SANDBOX_CSP (opaque): a preview answered there is
# never same-origin with BOSS.
PREVIEW_ORIGIN_SANDBOX_CSP = PREVIEW_SANDBOX_CSP + " allow-same-origin"


def preview_isolation_headers() -> dict[str, str]:
    """The headers every preview web/feedback response carries (see PREVIEW_SANDBOX_CSP)."""
    return {
        "Content-Security-Policy": PREVIEW_SANDBOX_CSP,
        "Access-Control-Allow-Origin": "*",
    }


# HEADERS THE PREVIEWED APP MUST NOT SEE. Everything else is forwarded.
#
# This was an ALLOWLIST of four names, and it broke every app that invented a header of its
# own. The first casualty was ApproveIt's X-Acting-User-Id, which was fixed by appending it to
# the list — the second was an app whose client sends X-Request-ID as an idempotency key on
# POST /api/verifications. Its server, correctly, refuses a request without one:
#
#     ❌ X-Request-ID header is required
#
# The app was right and its client did send the header. The PROXY removed it. An operator sees
# an app BOSS built failing in a preview BOSS serves, with an error that blames the app.
#
# An allowlist cannot work here. BOSS does not know what the apps it writes will invent, and
# adding a name per app means every new app is broken until somebody notices. The real
# requirement is narrow and knowable in advance — do not hand the tenant process BOSS's own
# credentials, and do not forward headers that describe THIS hop rather than the request. So
# the rule is inverted: forward everything except those.
#
# Authorization and X-Boss-Api-Key are the control-plane secrets. Cookie is denied for the
# same reason and it matters more than it looks: previews are served from the API's own origin,
# so the browser attaches BOSS's cookies to preview requests, and forwarding them would hand a
# tenant app the operator's session.
_PREVIEW_BLOCKED_HEADER_NAMES = frozenset({
    # BOSS credentials. Never.
    "authorization", "proxy-authorization", "cookie",
    "x-boss-api-key", "x-ops-token", "x-api-key",
    # This hop, not the request. Forwarding them corrupts the upstream request: the app would
    # be told the wrong Host and a Content-Length that no longer matches the body we send.
    "host", "content-length", "connection", "keep-alive", "proxy-connection",
    "transfer-encoding", "te", "trailer", "upgrade", "expect",
    # What THIS hop can read: the proxy edits HTML, so it asks the app for identity itself
    # (proxy_preview) and the API compresses what it sends on (_plain_body).
    "accept-encoding",
})


def forwarded_preview_headers(
    incoming: Optional[dict] = None,
    *,
    content_type: Optional[str] = None,
) -> dict[str, str]:
    """The incoming headers a preview app may receive: everything not explicitly blocked.

    See _PREVIEW_BLOCKED_HEADER_NAMES for why this is a denylist. In short: an allowlist has to
    be extended for every header an app invents, and until it is, the app fails in the preview
    with an error that reads as the app's fault.
    """
    out: dict[str, str] = {}
    for key, value in (incoming or {}).items():
        if value is None:
            continue
        name = str(key).strip()
        if not name or name.lower() in _PREVIEW_BLOCKED_HEADER_NAMES:
            continue
        out[name] = str(value)
    if content_type and "content-type" not in {k.lower() for k in out}:
        out["Content-Type"] = content_type
    return out


#: Opt-in: send the preview origin's public Host to the app for EVERY preview host, not only
#: `<label>.localhost` ones (preview_public_host_headers). For a custom BOSS_PREVIEW_ORIGIN whose
#: apps check Origin against Host and accept that hostname.
PREVIEW_FORWARD_HOST_ENV = "BOSS_PREVIEW_FORWARD_HOST"
_PUBLIC_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*(?::\d{1,5})?", re.I)


def _preview_parents() -> dict[str, str]:
    """The hosts BOSS serves previews under (`<label>.<parent>`), each with the scheme a browser
    reaches it by ("" when the request's own scheme says): localhost always; BOSS_PREVIEW_ORIGIN's
    host; and BOSS_PUBLIC_URL's host (no preview origin set: previews are on the console's host,
    on the preview port). Anything else is not BOSS's to vouch for."""
    out: dict[str, str] = {"localhost": ""}
    configured = configured_preview_origin()
    candidates = [configured]
    try:
        from ..config import get_settings

        candidates.append(str(get_settings().public_url or ""))
    except Exception:  # noqa: BLE001 — no settings: localhost and the configured origin stand
        pass
    for raw in candidates:
        parts = urllib.parse.urlsplit(raw or "")
        name = (parts.hostname or "").lower()
        if name and parts.scheme in ("http", "https") and not _ipv4(name) and ":" not in name:
            out.setdefault(name, parts.scheme)
    return out


def preview_public_host_headers(incoming: Optional[dict], preview_id: str, *,
                                scheme: str = "http") -> dict[str, str]:
    """WHAT THE APP IS TOLD ABOUT WHERE THE BROWSER IS, on the preview origin (contributed from
    an enterprise install, 2026-11-20).

    The browser sends `Origin: http://prev-abc.localhost:3001`; the app was reached with
    `Host: 127.0.0.1:<port>` (urllib's default: `host` is never forwarded). An app that checks a
    write as same-origin by comparing Origin with Host (CSRF origin checks, SvelteKit form
    actions, Rails, Express middleware) refused every POST with 403.

    But many dev servers allowlist Host (Vite's `allowedHosts`, webpack-dev-server
    `allowedHosts: "auto"`, Angular, Django `ALLOWED_HOSTS`, Rails `config.hosts`) and accept
    localhost, `*.localhost` and IPs only. Sending a hostname they do not know (a preview origin
    on `prev-abc.boss.example.com`) would 403 every request instead. So:

      - X-Forwarded-Host and X-Forwarded-Proto always (the preview origin strips any a client
        sent: preview_origin.stripped_headers), which most frameworks honour;
      - Host itself only for a `<label>.localhost` host, which every such allowlist accepts, or
        when BOSS_PREVIEW_FORWARD_HOST=1 opts in for a custom preview origin;
      - nothing at all unless the WHOLE host is this preview's own: a plain hostname[:port]
        whose first label is THIS preview's and whose parent is one BOSS serves previews under
        (`_preview_parents`: localhost, BOSS_PREVIEW_ORIGIN's host, BOSS_PUBLIC_URL's host).
        `prev-abc.attacker.example` passes the preview origin's first-label check, and an app
        that honours X-Forwarded-Host would build its links on it: it gets neither header.

    X-Forwarded-Proto is the configured origin's scheme when the host is under it (a TLS proxy
    in front of the preview port), else `scheme`."""
    host = next((str(v).strip() for k, v in (incoming or {}).items()
                 if str(k).lower() == "host" and v is not None), "")
    label = preview_host_label(preview_id)
    if not host or not label or not _PUBLIC_HOST.fullmatch(host):
        return {}
    name = host.rsplit(":", 1)[0].lower()
    first, dot, parent = name.partition(".")
    if first != label or not dot:
        return {}
    parents = _preview_parents()
    if parent not in parents:
        return {}
    proto = parents[parent] or (scheme if scheme in ("http", "https") else "http")
    out = {"X-Forwarded-Host": host, "X-Forwarded-Proto": proto}
    opted_in = (os.environ.get(PREVIEW_FORWARD_HOST_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on")
    if parent == "localhost" or opted_in:
        out["Host"] = host
    return out


#: preview id → when its last_seen_at was last written. Idle-stop needs "seen in the last N
#: minutes", not every request: one UPDATE a minute per preview at most.
_SEEN_WRITTEN: dict[str, float] = {}
_SEEN_MAX = 2_048
_SEEN_LOCK = threading.Lock()


def _touch_seen(engine, preview_id: str) -> None:
    now = time.monotonic()
    with _SEEN_LOCK:
        if now - _SEEN_WRITTEN.get(preview_id, 0.0) < 60:
            return
        if len(_SEEN_WRITTEN) >= _SEEN_MAX:
            for k in [k for k, ts in _SEEN_WRITTEN.items() if now - ts >= 60]:
                _SEEN_WRITTEN.pop(k, None)
            while len(_SEEN_WRITTEN) >= _SEEN_MAX:
                _SEEN_WRITTEN.pop(next(iter(_SEEN_WRITTEN)))
        _SEEN_WRITTEN[preview_id] = now
    try:
        with begin(engine) as c:
            c.execute(text("UPDATE app_previews SET last_seen_at = now() WHERE id = :id"),
                      {"id": preview_id})
    except Exception:  # noqa: BLE001 — a missed touch only shortens an idle preview's life
        pass


def proxy_preview(engine, preview_id: str, subpath: str, method: str,
                  query_string: str = "", body: Optional[bytes] = None,
                  content_type: Optional[str] = None,
                  sandbox_token: str = "",
                  incoming_headers: Optional[dict] = None,
                  app_cookie_header: Optional[str] = None,
                  serve_at_root: bool = False,
                  public_scheme: str = "http",
                  timeout: float = 25,
                  self_heal: bool = True):
    """Reverse-proxy a request to a running preview's loopback port → (status, content_type, bytes,
    headers). Only the api can reach the preview's 127.0.0.1 port, so this exposes it via the api's
    own (tailnet-routed) URL. HTML responses get the root-relative path-rewrite shim.

    Cookies (preview_cookies): `app_cookie_header` is the app's OWN cookies, already filtered and
    untagged by the caller (the incoming Cookie header is never forwarded); the app's Set-Cookie
    answers come back under headers["Set-Cookie"] as a LIST, each tagged and scoped to this
    preview's path, the ones naming a BOSS cookie or another path dropped.

    `serve_at_root`: the request came through the preview origin, so the app is shown at its own
    paths (see `_inject_shim`), and is told the public host it was reached at
    (preview_public_host_headers; `public_scheme` is the browser's scheme)."""
    from .preview_cookies import outbound_set_cookie
    import urllib.error
    with begin(engine) as c:
        row = c.execute(text("SELECT url,status,mode FROM app_previews WHERE id=:id"),
                        {"id": preview_id}).mappings().first()
    if row is None:
        return 404, "text/plain", b"preview not found", {}
    if row["status"] != "running":
        return 409, "text/plain", f"preview not running (status={row['status']})".encode(), {}
    _touch_seen(engine, preview_id)
    if str(row.get("mode") or "") == FIXTURE_MODE:
        if subpath and subpath not in {"", "/"}:
            return 404, "text/plain", b"fixture preview has no extra paths", {}
        return 200, "text/html; charset=utf-8", fixture_html(preview_id), {}
    if not row["url"]:
        return 409, "text/plain", f"preview not running (status={row['status']})".encode(), {}
    target = row["url"].rstrip("/") + "/" + (subpath or "")
    if query_string:
        target += "?" + query_string
    req = urllib.request.Request(target, data=body or None, method=method)
    for header_name, header_value in forwarded_preview_headers(
        incoming_headers, content_type=content_type
    ).items():
        req.add_header(header_name, header_value)
    if serve_at_root:
        # WHERE THE BROWSER IS, told to the app (preview_public_host_headers).
        for header_name, header_value in preview_public_host_headers(
                incoming_headers, preview_id, scheme=public_scheme).items():
            req.add_header(header_name, header_value)
    if app_cookie_header:
        req.add_header("Cookie", app_cookie_header)
    # THE APP ANSWERS UNCOMPRESSED (see _plain_body): the browser's Accept-Encoding is not ours
    # to forward, because this hop edits HTML and the API compresses what it sends on.
    req.add_header("Accept-Encoding", "identity")
    if row["mode"] == "rootfs" and sandbox_token:
        req.add_header("X-Sandbox-Token", sandbox_token)
    response_headers: dict = {}

    def _cookies_of(message) -> None:
        made = [c for c in (outbound_set_cookie(preview_id, v) for v in (message.get_all("Set-Cookie") or []))
                if c]
        if made:
            response_headers["Set-Cookie"] = made

    too_large = (502, "text/plain; charset=utf-8",
                 b"This preview's answer is too large to show (over BOSS_PREVIEW_MAX_BODY_MB "
                 b"once decoded).", {})
    body_limit = preview_max_body_bytes()
    try:
        resp = urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)
        status = resp.status
        ctype = resp.headers.get("Content-Type", "application/octet-stream")
        data, encoding = _plain_body(_read_bounded(resp, body_limit), resp.headers.get("Content-Encoding"))
        if resp.headers.get("Location"):
            response_headers["Location"] = resp.headers["Location"]
        _cookies_of(resp.headers)
    except PreviewBodyTooLarge:
        return too_large
    except urllib.error.HTTPError as e:
        status, ctype = e.code, e.headers.get("Content-Type", "text/plain")
        try:
            data, encoding = _plain_body(_read_bounded(e, body_limit), e.headers.get("Content-Encoding"))
        except PreviewBodyTooLarge:
            return too_large
        if e.headers.get("Location"):
            response_headers["Location"] = e.headers["Location"]
        _cookies_of(e.headers)
    except Exception as e:  # noqa: BLE001 — process gone (e.g. after an api restart): self-heal
        # A TIMEOUT IS NEVER PROOF THE PROCESS DIED. A slow route (/metrics, /docs) under a short
        # probe timeout raised here and the preview was marked stopped while healthy. 504, and
        # the row is not touched. Nor is it when the caller only probes (self_heal=False).
        if _is_timeout(e):
            return 504, "text/plain; charset=utf-8", (
                b"The preview did not answer in time. It is still running; try again."), {}
        if not self_heal:
            return 502, "text/plain; charset=utf-8", f"preview did not answer: {e}"[:300].encode(), {}
        try:
            with begin(engine) as c2:
                c2.execute(text("UPDATE app_previews SET status='stopped', error=COALESCE(error, "
                                "'Stopped by BOSS: its process ended.') "
                                "WHERE id=:id AND status='running'"),
                           {"id": preview_id})
        except Exception:
            pass
        return 502, "text/html", (
            "<div style=\"font-family:system-ui;padding:24px;max-width:520px\">"
            "<h3>Preview is no longer running</h3>"
            "<p>Its process ended (this happens after a redeploy). Go back to the code task and click "
            "<b>Run preview</b> to regenerate it.</p>"
            f"<p style=\"color:#888;font-size:12px\">{html.escape(str(e))}</p></div>"
        ).encode(), {}
    location = response_headers.get("Location")
    if location:
        response_headers["Location"] = _gateway_location(preview_id, location)
    if encoding:
        # Still encoded (an encoding this host cannot decode): passed on byte for byte, labelled
        # as it came, and never edited — splicing text into compressed bytes is what garbled it.
        response_headers["Content-Encoding"] = encoding
    elif "text/html" in (ctype or ""):
        data = _inject_shim(data, f"/v1/previews/{preview_id}/web", at_root=serve_at_root)
    return status, ctype, data, response_headers


def _is_timeout(exc: BaseException) -> bool:
    """A read or connect that ran out of time (TimeoutError / socket.timeout, or a URLError whose
    reason is one) — never evidence that the previewed process ended."""
    import socket
    import urllib.error

    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        return isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason)
    return False


class PreviewBodyTooLarge(Exception):
    """An upstream body that decodes past BOSS_PREVIEW_MAX_BODY_MB."""


#: Encodings stacked deeper than this are passed on undecoded (each layer multiplies a bomb).
_MAX_STACKED_ENCODINGS = 2


def preview_max_body_bytes() -> int:
    try:
        return max(1, int(float(os.environ.get("BOSS_PREVIEW_MAX_BODY_MB") or 32) * 1024 * 1024))
    except ValueError:
        return 32 * 1024 * 1024


def _read_bounded(stream: Any, limit: int) -> bytes:
    """Read upstream response bytes in 1 MiB chunks, raising PreviewBodyTooLarge past `limit`."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(1 << 20)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise PreviewBodyTooLarge()
        chunks.append(chunk)


def _inflate(raw: bytes, wbits: int, limit: int) -> bytes:
    """zlib-decode `raw` (every gzip member) without ever holding more than `limit` + 1 bytes of
    output: decompressobj with max_length, fed its unconsumed tail. PreviewBodyTooLarge past it."""
    import zlib

    out = bytearray()
    data = raw
    while data:
        d = zlib.decompressobj(wbits)
        while data and not d.eof:
            out += d.decompress(data, limit + 1 - len(out))
            if len(out) > limit:
                raise PreviewBodyTooLarge()
            data = d.unconsumed_tail
        if not d.eof:
            out += d.flush(limit + 1 - len(out))
            if len(out) > limit:
                raise PreviewBodyTooLarge()
            if not d.eof:
                raise zlib.error("truncated stream")
        # Another gzip member follows (gzip.decompress reads them all); anything else ends it.
        data = d.unused_data if wbits == 31 and d.unused_data[:2] == b"\x1f\x8b" else b""
    return bytes(out)


def _decode_one(coding: str, data: bytes, limit: int) -> Optional[bytes]:
    """`data` without one layer of `coding`, bounded by `limit`; None for an encoding this host
    does not decode. br is never decoded here: the brotli module cannot bound its output."""
    import zlib

    if coding in ("gzip", "x-gzip"):
        return _inflate(data, 31, limit)
    if coding == "deflate":
        try:
            return _inflate(data, 15, limit)        # RFC 1950 (zlib-wrapped), what the RFC says
        except zlib.error:
            return _inflate(data, -15, limit)       # raw deflate, what some servers send
    return None


def _plain_body(raw: bytes, content_encoding: Optional[str]) -> tuple[bytes, str]:
    """An upstream body without its Content-Encoding → (bytes, "") — or, when it is not undone
    here, (the bytes as they came, the encoding they still carry).

    A PREVIEW OPENED AS BINARY GARBAGE (recipe-box, 2026-11-18). The browser's
    `Accept-Encoding: gzip, br` was forwarded, Next.js gzipped its HTML, and the shim was
    spliced into the COMPRESSED bytes: `_inject_shim` decoded them as UTF-8 (dropping every
    invalid byte, 0x8b first), found no <head>, prepended itself, and the API's GZip middleware
    compressed the result once more. The browser undid one layer and showed the other as text;
    every Next chunk was a gzip stream served as JavaScript. The proxy now asks for identity,
    and an app that compresses anyway (gzip, deflate) is decoded here before anything reads or
    edits the body.

    AND NEVER INTO A BOMB (review of #223): a preview app is untrusted and may ignore the
    identity request — 0.5 MB of gzip is 512 MB decoded, in the API process. Decoding is
    bounded (BOSS_PREVIEW_MAX_BODY_MB, default 32; PreviewBodyTooLarge past it), at most two
    stacked encodings are undone, and br (unboundable here) is passed on undecoded."""
    codings = [c.strip().lower() for c in (content_encoding or "").split(",") if c.strip()]
    codings = [c for c in codings if c != "identity"]
    limit = preview_max_body_bytes()
    if not codings:
        if len(raw) > limit:
            raise PreviewBodyTooLarge()
        return raw, ""
    if len(codings) > _MAX_STACKED_ENCODINGS:
        return raw, ", ".join(codings)
    data = raw
    for i in range(len(codings) - 1, -1, -1):
        try:
            decoded = _decode_one(codings[i], data, limit)
        except PreviewBodyTooLarge:
            raise
        except Exception:  # noqa: BLE001 — a body that lies about its encoding is sent as it is
            logger.debug("preview body did not decode as %s", codings[i], exc_info=True)
            return data, ", ".join(codings[: i + 1])
        if decoded is None:
            return data, ", ".join(codings[: i + 1])
        data = decoded
    return data, ""


def _is_boss_oidc(parsed: urllib.parse.SplitResult) -> bool:
    """A redirect to BOSS's OWN OIDC provider (Sign in with BOSS) at its public origin. On a local
    install that origin is loopback too (http://localhost:<port>), and the loopback rule below would
    glue the authorize URL under the preview's prefix: every sign-in inside a preview broke."""
    try:
        from ..config import get_settings

        own = urllib.parse.urlsplit(str(get_settings().public_url or "").strip())
    except Exception:  # noqa: BLE001
        return False
    if not own.scheme or not own.netloc:
        return False
    return (parsed.scheme.lower(), parsed.netloc.lower()) == (own.scheme.lower(), own.netloc.lower()) \
        and parsed.path.startswith("/oidc/")


def _gateway_location(preview_id: str, location: str) -> str:
    """A previewed app's redirect, pointed back through the gateway.

    The app is reached at 127.0.0.1:<port>, so a framework that builds ABSOLUTE redirects sends
    `http://127.0.0.1:<port>/login` — which in the operator's browser is their own machine.
    Root-relative and loopback-absolute redirects both become the gateway path; a redirect to
    any other host (an OAuth provider) is the app's business and passes unchanged.
    """
    prefix = f"/v1/previews/{preview_id}/web"
    # READ IT AS THE BROWSER WILL (the "preview gateway open redirect"). A browser strips C0
    # controls and spaces, drops tabs/newlines anywhere, and reads `\` as `/`, so `\/evil.com`,
    # `/\evil.com` and `//evil.com` are all another host. Classified as written they slipped
    # past both branches below and left the gateway as a redirect to anywhere, or were glued
    # under the prefix as a path. Normalise first, then classify, then emit the normal form.
    location = re.sub(r"[\t\n\r]", "", location).strip("\x00\x01\x02\x03\x04\x05\x06\x07\x08"
                                                        "\x0b\x0c\x0e\x0f\x10\x11\x12\x13"
                                                        "\x14\x15\x16\x17\x18\x19\x1a\x1b"
                                                        "\x1c\x1d\x1e\x1f ")
    scheme_match = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*):", location)
    if scheme_match is None or scheme_match.group(1).lower() in ("http", "https"):
        location = location.replace("\\", "/")
    scheme_relative = location.startswith("//")
    if location.startswith("/") and not scheme_relative:
        return f"{prefix}{location}"
    # Scheme-relative is another host: judged as one (and kept scheme-relative if it passes).
    parsed = urllib.parse.urlsplit("http:" + location if scheme_relative else location)
    if parsed.scheme.lower() not in ("http", "https"):
        if not parsed.scheme:
            return location   # `login`, `../x`: resolved against the gateway URL it came from
        # javascript:, data:, file:… never a place a preview may send the browser.
        return f"{prefix}/"
    if _is_loopback_url(parsed.geturl()) and not _is_boss_oidc(parsed):
        rest = parsed.path or "/"
        return f"{prefix}{rest}" + (f"?{parsed.query}" if parsed.query else "") + (
            f"#{parsed.fragment}" if parsed.fragment else "")
    return location


def smoke_test(
    engine,
    preview_id: str,
    checks: Optional[list[dict]] = None,
    settings: Optional[Settings] = None,
) -> dict:
    """Tier-3 smoke canary: hit the live preview URL with a set of checks and assert each — proves
    the deployed app actually works, not just that it serves a page. Records a receipt event.
    Each check: {method, path, body?, expect_status?, expect_contains?}. Default: GET / -> 2xx."""
    import urllib.request
    with begin(engine) as c:
        row = c.execute(text("SELECT project_id,url,status,run_id FROM app_previews WHERE id=:id"),
                        {"id": preview_id}).mappings().first()
    if row is None:
        raise ValueError("preview not found")
    if row["status"] != "running" or not row["url"]:
        raise ValueError(f"preview not running (status={row['status']})")
    base = row["url"].rstrip("/")
    checks = checks or [{"method": "GET", "path": "/", "expect_status": 200}]
    results, passed = [], 0
    for chk in checks:
        method = (chk.get("method") or "GET").upper()
        path = chk.get("path") or "/"
        if method not in {"GET", "HEAD"} or not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise ValueError("preview smoke supports only GET/HEAD on relative paths")
        want_status = chk.get("expect_status")
        want_contains = chk.get("expect_contains")
        data = json.dumps(chk["body"]).encode() if chk.get("body") is not None else None
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        ok, status, detail = False, None, ""
        try:
            resp = urllib.request.urlopen(req, timeout=8)
            status = resp.status
            text_body = resp.read(8000).decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            status = e.code
            text_body = (e.read(2000).decode("utf-8", "ignore") if hasattr(e, "read") else "")
        except Exception as e:  # noqa: BLE001
            detail = str(e)[:160]
            text_body = ""
        if status is not None:
            ok = ((want_status is None or status == want_status)
                  and (want_contains is None or want_contains in text_body))
            if not ok and not detail:
                detail = (f"status {status}" + (f" != {want_status}" if want_status and status != want_status else "")
                          + ("; missing expected text" if want_contains and want_contains not in text_body else ""))
        results.append({"method": method, "path": path, "status": status, "ok": ok, "detail": detail})
        if ok:
            passed += 1
    all_ok = passed == len(checks)
    with begin(engine) as c:
        emit_event(c, row["project_id"], "app_preview.smoke", "operator", "app_preview", preview_id,
                   {"run_id": row["run_id"], "passed": passed, "total": len(checks),
                    "ok": all_ok, "results": results})
    return {
        "preview_id": preview_id,
        "url": operator_preview_open_url(preview_id, settings=settings),
        "internal_url": base,
        "open_url": operator_preview_open_url(preview_id, settings=settings),
        "ok": all_ok,
        "passed": passed,
        "total": len(checks),
        "results": results,
    }


def _teardown(row, settings: Optional[Settings] = None) -> None:
    # Its own origin goes first (BOSSAPP-860; a no-op unless BOSS_PREVIEW_EXPOSE is on), so
    # nothing outside keeps reaching a port about to be reused.
    from . import preview_expose

    preview_expose.detach(str(row.get("id") or ""))
    if row.get("mode") == "docker":
        _docker_rm(row.get("container_id"))
        if row.get("id"):
            _docker_rmi(preview_image_tag(str(row["id"])))
    elif row.get("mode") == "rootfs":
        sandbox_id = row.get("sandbox_task_id")
        if settings and sandbox_id:
            # Explicitly stop/release the retained rootfs when the preview is stopped
            # or expires. Both operations are best-effort and bounded by service TTL.
            base = (settings.sandbox_agent_url or "").rstrip("/")
            headers = ({"X-Sandbox-Token": settings.sandbox_token}
                       if settings.sandbox_token else {})
            try:
                import httpx
                with httpx.Client(timeout=15.0) as client:
                    client.delete(
                        f"{base}/v1/sandbox/tasks/{sandbox_id}/preview", headers=headers
                    )
            except Exception:  # noqa: BLE001
                pass
            MicroVMProvider(settings).release(sandbox_id)
    else:
        _kill(row.get("pid"))
        # What the app saved is the app's, not this preview's: kept before the tree goes.
        _end_and_keep_data(row.get("id"))
        # The preview's uid: every process it left is killed, its tree removed, the uid freed.
        _release_preview_sandbox(row.get("id"))


def stop_preview(engine, preview_id: str, settings: Optional[Settings] = None) -> dict:
    with begin(engine) as c:
        row = c.execute(text(
            "SELECT id,pid,mode,container_id,sandbox_task_id FROM app_previews WHERE id=:id"
        ),
                        {"id": preview_id}).mappings().first()
        if row is None:
            raise ValueError("preview not found")
        _teardown(dict(row), settings)
        c.execute(text("UPDATE app_previews SET status='stopped' WHERE id=:id"), {"id": preview_id})
    # Its link passes die with it (the gateway also refuses a stopped preview on every request).
    try:
        from ..app_links import service as _links

        with begin(engine) as c:
            _links.revoke_passes_of(c, "preview", preview_id)
    except Exception:  # noqa: BLE001 — a schema without links has no passes to revoke
        pass
    # Its Sign in with BOSS redirect URI goes with it.
    try:
        from ..oidc_provider.app_sign_in import preview_stopped

        with begin(engine) as c:
            run_id = c.execute(text("SELECT run_id, project_id FROM app_previews WHERE id = :id"),
                               {"id": preview_id}).first()
            if run_id is not None:
                preview_stopped(c, project_id=run_id[1], run_id=run_id[0], preview_id=preview_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("preview %s: its sign-in redirect was not removed (%s)", preview_id, type(exc).__name__)
    return {"id": preview_id, "status": "stopped"}


def _attempt_chain(mode: str):
    """Which substrates to try, in order. `auto` prefers isolation and falls back."""
    if mode == "process":
        return [start_preview]
    if mode == "docker":
        return [start_container_preview]
    if mode == "rootfs":
        return [start_rootfs_preview]
    return [start_rootfs_preview, start_container_preview, start_preview]


#: What each substrate is called when it is being tried, so the ledger reads as English.
_SUBSTRATE_LABELS = {
    "start_rootfs_preview": "Reuse the build's retained rootfs",
    "start_container_preview": "Build and run a container",
    "start_preview": "Run as a managed host process",
}


def run_preview_attempts(engine, settings: Settings, run_id: str, *,
                         ttl_minutes: int = 60, mode: str = "auto",
                         steps=None) -> dict:
    """Try each substrate until one serves. Raises the domain errors unchanged.

    `steps` is an optional StepRecorder. `auto` tries three substrates in order, and when it
    ended in "preview could not start" there was no way to tell whether that meant one thing
    was tried and failed or three were — so each attempt records itself, with the reason it
    was passed over.
    """
    last: Optional[dict] = None
    for fn in _attempt_chain(mode):
        name = getattr(fn, "__name__", "attempt")
        label = _SUBSTRATE_LABELS.get(name, name)
        if steps is None:
            try:
                res = fn(engine, settings, run_id, ttl_minutes=ttl_minutes)
            except RuntimeError as exc:
                last = {"status": "failed", "error": str(exc)}
                continue
            if res.get("status") == "running":
                return res
            last = res
            continue
        with steps.step(name, label=label) as st:
            try:
                res = fn(engine, settings, run_id, ttl_minutes=ttl_minutes)
            except RuntimeError as exc:
                st.failed(str(exc)[:400])
                last = {"status": "failed", "error": str(exc)}
                continue
            if res.get("status") == "running":
                st.log(f"serving at {res.get('url') or 'a local URL'}")
                return res
            # Not a crash — this substrate simply could not serve, and the NEXT one may. That
            # is a skip with a reason, not a failure.
            st.skip((res.get("error") or res.get("failure_kind") or "did not serve")[:400])
            last = res
    return last or {"status": "failed", "error": "preview could not start"}


class PreviewRefused(RuntimeError):
    """A preview start refused before it began (memory critical, Phase 0b-C). The message is
    the person's: what is running and what to do. The API answers 503 with it."""

    def __init__(self, message: str, *, code: str = "memory_critical"):
        super().__init__(message)
        self.code = code


def admit_preview_start(engine) -> None:
    """Raise PreviewRefused when memory is critical; anything unreadable admits."""
    from . import admission

    try:
        with begin(engine) as c:
            verdict = admission.admit_preview(c)
    except Exception:  # noqa: BLE001 — an unreadable host never blocks a preview
        return
    if not verdict.admitted:
        raise PreviewRefused(str(verdict.shortfall or verdict.reason), code=verdict.code)


def start_preview_async(engine, settings: Settings, run_id: str, *,
                        ttl_minutes: int = 60, mode: str = "auto",
                        actor: str = "operator") -> dict:
    """Begin a preview and RETURN, leaving the build to finish in the background.

    Starting a preview clones, installs dependencies, builds and launches — minutes of work,
    and it was done inside the request. The console gives up after 120s, so the operator was
    shown "the control plane did not answer within 120s" under a heading reading "Preview /
    tests failed", while the build was still running and would often go on to succeed. Worse,
    until the attempt finished there was NO ROW AT ALL: nothing in the previews list, nothing
    in the Activity Log, nothing to poll. The operator was blind by construction.

    So a row exists from the first moment, in the `starting` state the schema already
    documented and nothing used. The console polls previews already; now there is something to
    poll. Exactly one row per attempt: whatever the substrate creates is folded back onto this
    id and its own row removed, so the id handed out here is the id that ends up terminal.
    """
    with begin(engine) as c:
        run = c.execute(text(
            "SELECT project_id, pull_request_url FROM code_task_runs WHERE id=:r"),
            {"r": run_id}).mappings().first()
    if not run:
        raise ValueError(f"code task run not found: {run_id}")
    # MEMORY CRITICAL REFUSES A NEW PREVIEW (Phase 0b-C), before any row or work: a preview's
    # install and build on a machine already swapping out is what took the API down with it.
    admit_preview_start(engine)

    preview_id = make_id("prev")
    project_id = run["project_id"]
    with begin(engine) as c:
        c.execute(text(
            "INSERT INTO app_previews (id,project_id,run_id,status,mode) "
            "VALUES (:id,:p,:r,'starting',:m)"),
            {"id": preview_id, "p": project_id, "r": run_id,
             "m": mode if mode in ("process", "docker", "rootfs") else "process"})
        emit_event(c, project_id, "app_preview.starting", actor, "app_preview", preview_id,
                   {"run_id": run_id, "mode": mode, "ttl_minutes": ttl_minutes})

    def _finish() -> None:
        from .deployment_steps import StepRecorder

        steps = StepRecorder(engine, preview_id, table="app_previews", set_duration=False)
        try:
            # Every substrate writes THIS row, under THIS id (log, uid, database: G27/G28).
            with reserved_preview_id(preview_id):
                res = run_preview_attempts(engine, settings, run_id,
                                           ttl_minutes=ttl_minutes, mode=mode, steps=steps)
            child = res.get("id")
            with begin(engine) as c:
                if child and child != preview_id:
                    # Fold the substrate's row onto the id already handed out, then drop it, so
                    # a caller polling that id sees the outcome instead of a row stuck at
                    # 'starting' beside a second row it never heard about.
                    c.execute(text(
                        "UPDATE app_previews AS t SET status=s.status, url=s.url, port=s.port, "
                        "pid=s.pid, command=s.command, repo=s.repo, branch=s.branch, "
                        "mode=s.mode, substrate=s.substrate, build_substrate=s.build_substrate, "
                        "container_id=s.container_id, sandbox_task_id=s.sandbox_task_id, "
                        "error=s.error, failure_kind=s.failure_kind, log_path=s.log_path, "
                        "expires_at=s.expires_at "
                        "FROM app_previews AS s WHERE t.id=:tid AND s.id=:sid"),
                        {"tid": preview_id, "sid": child})
                    c.execute(text("DELETE FROM app_previews WHERE id=:sid"), {"sid": child})
                else:
                    status = res.get("status") or "failed"
                    error = (res.get("error") or "")[:500] or None
                    c.execute(text(
                        "UPDATE app_previews SET status=:st, error=:e, "
                        "command=COALESCE(:cmd, command), "
                        "failure_kind=COALESCE(:fk, failure_kind) WHERE id=:id"),
                        {"st": status, "e": error, "id": preview_id,
                         "cmd": res.get("command"), "fk": res.get("failure_kind")})
                    # A FAILURE THAT IS RETURNED IS STILL A FAILURE.
                    #
                    # The exception path below emits app_preview.failed; this one — the
                    # ordinary return carrying status='failed' — emitted nothing. That is the
                    # path a build error takes: "port_timeout: app did not serve HTTP within
                    # timeout … Could not resolve entry module index.html" was written to the
                    # preview row and to no event, so an operator who went to the Activity log
                    # to find out why found an empty screen and concluded the error had been
                    # swallowed. It had — by the log, not by the preview.
                    if status == "failed":
                        emit_event(c, project_id, "app_preview.failed", actor, "app_preview",
                                   preview_id,
                                   {"run_id": run_id,
                                    "failure_kind": res.get("failure_kind") or "start_failed",
                                    "error": error or ""})
        except Exception as exc:  # noqa: BLE001 — the thread must never die silently
            kind = "ambiguous_app" if isinstance(exc, AmbiguousAppError) else (
                "not_ready" if isinstance(exc, PreviewNotReady) else "start_crashed")
            try:
                with begin(engine) as c:
                    c.execute(text(
                        "UPDATE app_previews SET status='failed', error=:e, failure_kind=:k "
                        "WHERE id=:id"),
                        {"e": str(exc)[:500], "k": kind, "id": preview_id})
                    emit_event(c, project_id, "app_preview.failed", actor, "app_preview",
                               preview_id, {"run_id": run_id, "failure_kind": kind,
                                            "error": str(exc)[:500]})
            except Exception:  # noqa: BLE001
                logger.exception("preview %s failed and could not be recorded", preview_id)

        # THE APP'S OWN OUTPUT, not only BOSS's record of it.
        #
        # Everything above writes what BOSS observed: a status, a failure_kind, a 500-char
        # error. The container's actual log — the stack trace, the missing module, the port it
        # tried to bind — stayed on the preview host behind `read_preview_log`, reachable by an
        # agent with a prev_ id and by no one reading the Activity log. This copies the tail
        # into app_logs so it lands on that screen next to the step that caused it.
        #
        # Outside the try/except above ON PURPOSE: it must run whether the preview succeeded or
        # crashed, and a failed build is exactly the case whose log is worth having.
        try:
            from .preview_log_ingest import ingest_preview_log

            ingest_preview_log(engine, preview_id, project_id=project_id, run_id=run_id)
        except Exception:  # noqa: BLE001 — never let log capture break the preview
            logger.debug("preview %s: log ingest failed", preview_id, exc_info=True)

    spawn_thread(_finish, name=f"preview-{preview_id}", daemon=True, as_background=True)
    return {"id": preview_id, "status": "starting", "run_id": run_id,
            "message": "Preview is building. It appears in the previews list as it progresses."}


def list_previews(
    engine, project_id: str, limit: int = 50, settings: Optional[Settings] = None
) -> list[dict]:
    """Reap expired previews (tear down, mark, and eventually forget) and return recent ones."""
    with begin(engine) as c:
        expired = c.execute(text(
            "SELECT id,pid,mode,container_id,sandbox_task_id FROM app_previews "
            "WHERE status='running' AND expires_at < now()")).mappings().all()
        for r in expired:
            _teardown(dict(r), settings)
            c.execute(text("UPDATE app_previews SET status='expired' WHERE id=:id"), {"id": r["id"]})

        # AND THEN FORGET THE OLD ONES.
        #
        # Expiring marked rows but never removed them, so `app_previews` only grew. Measured on
        # a live deployment: 50 rows, of which 47 expired, 1 failed, 1 stopped and 1 running.
        #
        # That is not merely untidy. This query returns the newest N rows whatever their status
        # and callers filter for live ones afterwards, so a window that is 94% dead can push a
        # genuinely running preview for an older app out of it entirely — the preview exists,
        # and the app's card cannot see it.
        #
        # Seven days, and only for previews that are already finished. A preview's life is an
        # hour; a week-old expired row has no reader. The run history it belonged to lives in
        # code_task_runs and is untouched.
        c.execute(text(
            "DELETE FROM app_previews "
            "WHERE status IN ('expired','stopped','failed') "
            "  AND COALESCE(expires_at, created_at) < now() - interval '7 days'"))

        rows = c.execute(text(
            "SELECT id,run_id,repo,branch,url,port,mode,substrate,build_substrate,sandbox_task_id,"
            "status,error,failure_kind,expires_at,created_at,steps,demo_logins,health "
            "FROM app_previews WHERE project_id=:p ORDER BY created_at DESC LIMIT :l"),
            {"p": project_id, "l": int(limit)}).mappings().all()
    # Publicize at the boundary: DB keeps loopback for the proxy; callers get open_url.
    return [publicize_preview(dict(r), settings=settings) for r in rows]


def start_preview_for_run(engine, settings: Settings, run_id: str, *, ttl_minutes: int = 60,
                          ready_timeout: Optional[float] = None) -> dict:
    """Start a preview the same way the console's button does: try the substrates in order.

    Exists so the pipeline's auto-preview and the API endpoint share ONE launch policy. The
    endpoint used to own the ordering inline, and anything else calling a single start_* would
    have silently used a different strategy — the same drift that made the container path pick
    a different app from the host path.
    """
    attempts = (start_rootfs_preview, start_container_preview, start_preview)
    last: dict = {"status": "failed", "error": "preview could not start"}
    for fn in attempts:
        try:
            # Only the host launch waits on the app for long; the others bound their own waits.
            bound = ({"ready_timeout": ready_timeout}
                     if fn is start_preview and ready_timeout else {})
            res = fn(engine, settings, run_id, ttl_minutes=ttl_minutes, **bound)
        except (PreviewNotReady, AmbiguousAppError):
            raise
        except (ValueError, RuntimeError) as exc:
            last = {"status": "failed", "error": str(exc)}
            continue
        if res.get("status") == "running":
            return res
        last = res
    return last


# --------------------------------------------------------------------------- #
# Reclaiming preview workdirs
# --------------------------------------------------------------------------- #
#: Terminal preview states. A preview in one of these can never serve again, so its tree is
#: dead weight — but note `running` is deliberately absent: that process is serving FROM its
#: workdir and deleting it pulls the floor out from under a live preview.
_TERMINAL_PREVIEW_STATES = ("failed", "stopped", "expired")

#: How long an unrecognised directory must sit before it is reclaimed. A workdir is created
#: BEFORE its row is inserted, so a young orphan may simply be a preview mid-start.
ORPHAN_WORKDIR_AFTER_HOURS = 6


def _preview_log_archive(preview_id: str) -> Path:
    """Where a reclaimed preview's log is kept.

    The log lives INSIDE the workdir (`workdir/_preview.log`), so deleting the tree destroys the
    evidence — and that log is exactly what identified `MODULE_NOT_FOUND` three levels down when
    a finished app could not be previewed. Keep the log, drop the 300 MB of node_modules around
    it: the diagnosis is a few KB, the waste is everything else.
    """
    return PREVIEW_ROOT / "_logs" / f"{preview_id}.log"


def reclaim_preview_workdir(preview_id: str) -> int:
    """Delete a terminal preview's tree, preserving its log. Returns bytes reclaimed.

    Never raises: reclaiming space must not be able to fail a caller that was doing something
    else, and a directory that has already gone is a success, not an error.
    """
    freed = 0
    # A tree nobody tore down (its process died with an old container) still holds what the
    # app wrote: its uid stopped and its data kept first. A no-op once a teardown has kept it.
    _end_and_keep_data(preview_id)
    try:
        if not PREVIEW_ROOT.exists():
            return 0
        archive = _preview_log_archive(preview_id)
        for d in PREVIEW_ROOT.glob(f"{preview_id}-*"):
            if not d.is_dir():
                continue
            try:
                log = d / "_preview.log"
                if log.is_file() and not archive.exists():
                    archive.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(log, archive)
            except Exception:  # noqa: BLE001
                pass  # a lost log is regrettable; a full disk is an outage
            try:
                for root, _dirs, files in os.walk(d):
                    for f in files:
                        try:
                            freed += os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass
            except Exception:  # noqa: BLE001
                pass
            shutil.rmtree(d, ignore_errors=True)
    except Exception:  # noqa: BLE001
        logger.debug("reclaim_preview_workdir_failed preview=%s", preview_id, exc_info=True)
    return freed


def sweep_preview_workdirs(engine, *, dry_run: bool = False) -> dict:
    """Reclaim the tree of every preview that can no longer serve.

    THE SWEEP IS THE MECHANISM, not a backstop. `start_preview` has several launch paths, each
    with its own `_fail` closure, and cleanup wired into call sites is precisely how the same
    rule ends up expressed in four places and satisfied in three (S3). This joins the FILESYSTEM
    against the DATABASE, so a path that forgets to call anything is still covered — including
    one that does not exist yet.

    Two populations:
      * previews in a terminal state that still have a tree;
      * directories with no row at all — a process that died between mkdtemp and INSERT. Those
        are reclaimed only after a grace period, because a workdir is created BEFORE its row.
    """
    import time as _time

    if not PREVIEW_ROOT.exists():
        return {"reclaimed": 0, "bytes": 0, "orphans": 0, "dry_run": dry_run}

    known: dict[str, str] = {}
    try:
        with begin(engine) as c:
            for r in c.execute(text("SELECT id, status FROM app_previews")).mappings():
                known[str(r["id"])] = str(r["status"] or "")
    except Exception:  # noqa: BLE001
        logger.debug("sweep_preview_workdirs_db_failed", exc_info=True)
        return {"reclaimed": 0, "bytes": 0, "orphans": 0, "error": "db unavailable"}

    reclaimed, orphans, freed = [], 0, 0
    cutoff = _time.time() - ORPHAN_WORKDIR_AFTER_HOURS * 3600
    for d in PREVIEW_ROOT.iterdir():
        if not d.is_dir() or d.name.startswith("_"):
            continue  # _logs is ours
        preview_id = d.name.rsplit("-", 1)[0] if "-" in d.name else d.name
        status = known.get(preview_id)
        if status is None:
            try:
                if d.stat().st_mtime > cutoff:
                    continue  # may be starting right now
            except OSError:
                continue
            orphans += 1
        elif status not in _TERMINAL_PREVIEW_STATES:
            continue  # running, or starting — its process is serving from this tree
        if not dry_run:
            freed += reclaim_preview_workdir(preview_id)
        reclaimed.append(preview_id)

    if reclaimed and not dry_run:
        logger.info("preview_workdirs_reclaimed count=%d orphans=%d mb=%.1f",
                    len(reclaimed), orphans, freed / 1_000_000)
    return {"reclaimed": len(reclaimed), "bytes": freed, "orphans": orphans,
            "ids": reclaimed[:10], "dry_run": dry_run}
