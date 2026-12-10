"""THE BUNDLED STAND-IN GATEWAY (BOSSAPP-1592, wireframe A11): what a sample project's staging
and production deploy to when the person has no gateway of their own yet.

A sample's config targets are config directories under BOSS's own sample root
(`<artifacts>/sample-gateways/<project>/<environment>/tenants`), on the artifacts volume the API
and the worker share. The worker writes the tenant files there (config_deploy.apply_config); this
stand-in, run by the API process, serves what the repository's contract tests ask of a gateway:

  GET /healthz, /readyz      200
  GET <a route a deployed tenant file declares>   401 without a token
  GET anything else          404
  POST /-/reload             204 (counted)
  GET /-/status              {"environment", "reloads", "tenants"}

It listens on this machine's network address, not loopback: the worker (another container) and
the Acceptance sandbox (which may reach the run's target, never loopback) both reach it. It is
the same stand-in the onboarding journey's driver ran by hand (tests/e2e/gate/onboarding_chain.py),
moved here so the console's sample sets it up and the journey proves that path.

Each stand-in is recorded in BOSS's registry, OUTSIDE every deployable folder
(`<artifacts>/sample-gateway-registry/<project>/<environment>.json`: port and host), so the API
starts it again at boot (`resume_all`) and the worker, re-checking a deploy, knows it as the API
does.

ONE PROCESS SERVES EACH, AND EVERY PROCESS KNOWS WHICH (BOSSAPP-1642). A stand-in is a socket one
API worker process binds. Which process serves it is the `standin_gateways` row (owner_process);
a status or a stop that lands on another process asks the owner (owner_requests), and a start
finds the stand-in the owner already serves instead of binding the port a second time. An owner
that died leaves the port free: the next start (or a worker's boot, resume_all) takes it over. The exceptions it opens are narrow (config_deploy._sample_dir): a SAMPLE project's own
folder `<root>/<project>/<environment>/tenants`, on this machine only, and a reload URL equal to
that project's own recorded stand-in on a private address.
"""
from __future__ import annotations

import contextlib
import errno
import http.server
import json
import logging
import os
import posixpath
import re
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

#: The ports BOSS tries first, per environment (wireframe J: "starting staging on :18080").
DEFAULT_PORTS = {"staging": 18080, "production": 18081}
#: Where a free port is looked for when the default is taken (wireframe L1: "Use :18090").
SUGGEST_FROM = 18090
SUGGEST_SPAN = 200
ENVIRONMENTS = ("staging", "production")
#: Requests one stand-in serves at once; more wait for none (closed).
MAX_CONCURRENT = 16
PORT_RANGE = (1024, 65535)

_ROUTE = re.compile(r"(?m)^\s*- path: [\"']?([^\"'\s]+)[\"']?\s*$")


class PortBusy(RuntimeError):
    """The port is taken by another process. `suggested` is a free one BOSS found (or None)."""

    def __init__(self, port: int, suggested: Optional[int]):
        super().__init__(f"{port} in use by another process")
        self.port = port
        self.suggested = suggested


def root(settings: Any) -> Optional[Path]:
    """BOSS's own sample root: `<artifacts>/sample-gateways`. None when the settings name no
    artifacts directory (a unit test's bare namespace)."""
    base = getattr(settings, "artifact_root", None) or getattr(settings, "artifact_dir", None)
    if not base:
        return None
    path = Path(base)
    if not path.is_absolute():
        path = path.resolve()
    return path / "sample-gateways"


def _safe(project_id: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", str(project_id).lower())[:80] or "project"


def _own_dir(path: Optional[Path]) -> Optional[Path]:
    """`path` resolved, only when it is BOSS's own real folder: not a symlink itself, and
    resolving to exactly its resolved parent plus its own name (so no link above it moved it
    elsewhere either). Made when missing — mkdir never follows a link at the last component.
    None when it is not (every caller then refuses: nothing is read, written or removed)."""
    if path is None:
        return None
    if os.path.islink(path):
        return None
    try:
        os.mkdir(path, 0o755)
    except FileExistsError:
        pass
    except OSError:
        return None
    if os.path.islink(path) or not os.path.isdir(path):
        return None
    canonical = Path(os.path.realpath(path))
    if canonical != Path(os.path.realpath(path.parent)) / path.name:
        return None
    return canonical


def registry_root(settings: Any) -> Optional[Path]:
    """Where stand-ins are recorded: beside the sample root, never inside a deployable folder,
    and never through a symlink."""
    base = root(settings)
    return _own_dir(base.parent / "sample-gateway-registry") if base is not None else None


def _registry_file(settings: Any, project_id: str, environment: str) -> Path:
    reg = registry_root(settings)
    if reg is None:
        raise RuntimeError("BOSS has no artifacts directory, so a stand-in gateway has nowhere to live.")
    return reg / _safe(project_id) / f"{environment}.json"


def canonical_root(settings: Any) -> Optional[Path]:
    """The sample root as this machine resolves IT (never a path below it): every sample folder
    is this, then `<project>/<environment>/tenants` with no symlink in between. None — and every
    sample folder refused — when the root itself is a symlink or resolves elsewhere."""
    return _own_dir(root(settings))


def environment_dir(settings: Any, project_id: str, environment: str) -> Path:
    base = canonical_root(settings)
    if base is None:
        raise RuntimeError("BOSS has no artifacts directory, so a stand-in gateway has nowhere to live.")
    env = environment if environment in ENVIRONMENTS else "staging"
    return base / _safe(project_id) / env


def symlink_below_root(settings: Any, path: Path) -> Optional[str]:
    """The first component of `path` BELOW the sample root that is a symlink (or not under the
    root at all), else None. A symlinked sample folder would let a deploy, a reset or the stand-in
    reach wherever it points (another project's folder, /etc)."""
    base = canonical_root(settings)
    if base is None:
        return str(path)
    try:
        rel = Path(path).relative_to(base)
    except ValueError:
        return str(path)
    here = base
    for part in rel.parts:
        here = here / part
        if os.path.islink(here):
            return str(here)
    return None


def tenants_dir(settings: Any, project_id: str, environment: str) -> Path:
    return environment_dir(settings, project_id, environment) / "tenants"


def this_host() -> str:
    """This machine's address on its network (a container's own IP), loopback only when nothing
    else resolves."""
    try:
        address = socket.gethostbyname(socket.gethostname())
    except OSError:
        address = ""
    if not address or address.startswith("127.") or address == "::1":
        # NEVER LOOPBACK when anything else exists: the Acceptance sandbox may reach the run's
        # target, never loopback (a loopback health URL stops Acceptance up front). The address
        # this machine would leave by — a UDP "connect" sends nothing.
        with contextlib.suppress(OSError):
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as s:
                s.connect(("192.0.2.1", 9))
                address = s.getsockname()[0] or address
    return address or "127.0.0.1"


def port_free(port: int, host: str = "0.0.0.0") -> bool:
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, int(port)))
        except OSError:
            return False
    return True


def suggest_port(avoid: tuple[int, ...] = ()) -> Optional[int]:
    for port in range(SUGGEST_FROM, SUGGEST_FROM + SUGGEST_SPAN):
        if port not in avoid and port not in _ports_in_use() and port_free(port):
            return port
    return None


@dataclass
class _Running:
    project_id: str
    environment: str
    directory: Path
    host: str
    port: int
    server: Any = None
    reloads: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def routes(self) -> set[str]:
        found: set[str] = set()
        if not self.directory.is_dir() or self.directory.is_symlink():
            return found
        for f in self.directory.glob("*.y*ml"):
            if f.is_symlink() or not f.is_file():
                continue
            with contextlib.suppress(OSError):
                found |= set(_ROUTE.findall(f.read_text(errors="replace")))
        return found

    def tenants(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.name for p in self.directory.glob("*.y*ml"))


_RUNNING: dict[tuple[str, str], _Running] = {}
_GUARD = threading.Lock()


# ── which process serves it: a row (BOSSAPP-1642) ─────────────────────────────────────────────

def _owner(project_id: str, environment: str) -> Optional[dict[str, Any]]:
    """The row of the stand-in, when a LIVE process other than this one serves it."""
    from sqlalchemy import text

    from . import owner_requests
    from .api_processes import current_id

    try:
        with owner_requests._db() as c:
            row = c.execute(text(
                "SELECT owner_process, host, port FROM standin_gateways "
                "WHERE project_id = :p AND environment = :e"),
                {"p": project_id, "e": environment}).mappings().first()
    except Exception:  # noqa: BLE001 — no answer: this process decides alone, as before
        log.debug("stand-in owner not read", exc_info=True)
        return None
    if row is None or not row["owner_process"] or row["owner_process"] == current_id():
        return None
    return dict(row) if owner_requests.alive(row["owner_process"]) else None


def _record_owner(gw: "_Running", owner: Optional[str]) -> None:
    from sqlalchemy import text

    from . import owner_requests

    try:
        with owner_requests._db() as c:
            c.execute(text(
                "INSERT INTO standin_gateways (project_id, environment, host, port, owner_process) "
                "VALUES (:p, :e, :h, :port, :o) ON CONFLICT (project_id, environment) DO UPDATE "
                "SET host = EXCLUDED.host, port = EXCLUDED.port, "
                "owner_process = EXCLUDED.owner_process, updated_at = now()"),
                {"p": gw.project_id, "e": gw.environment, "h": gw.host, "port": gw.port, "o": owner})
    except Exception:  # noqa: BLE001
        log.warning("stand-in owner not recorded", exc_info=True)


def _release_owner(project_id: str, environment: str) -> None:
    from sqlalchemy import text

    from . import owner_requests
    from .api_processes import current_id

    me = current_id()

    def release() -> None:
        with owner_requests._db() as c:
            c.execute(text("UPDATE standin_gateways SET owner_process = NULL, updated_at = now() "
                           "WHERE project_id = :p AND environment = :e AND owner_process = :o"),
                      {"p": project_id, "e": environment, "o": me})

    owner_requests.release_until_done(release, f"stand-in {project_id}/{environment}")


def _ask(owner: dict[str, Any], kind: str, project_id: str, environment: str) -> Any:
    from . import owner_requests

    return owner_requests.ask(owner["owner_process"], kind,
                              {"project_id": project_id, "environment": environment})


def _ports_in_use() -> set[int]:
    return {r.port for r in _RUNNING.values()}


def _handler(gw: _Running):
    class Handler(http.server.BaseHTTPRequestHandler):
        #: A client that stops talking is dropped after this (it never holds a slot for long).
        timeout = 10
        def _send(self, code: int, body: bytes = b"", kind: str = "text/plain") -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/healthz", "/readyz"):
                return self._send(200, b"ok")
            if path == "/-/status":
                body = json.dumps({"environment": gw.environment, "reloads": gw.reloads,
                                   "sample": True}).encode()
                return self._send(200, body, "application/json")
            return self._send(401 if path in gw.routes() else 404, b"no")

        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] == "/-/reload":
                with gw.lock:
                    gw.reloads += 1
                return self._send(204)
            return self._send(404, b"no")

        def log_message(self, *args: Any) -> None:
            return

    return Handler


class _CappedServer(http.server.ThreadingHTTPServer):
    """A thread per request, at most MAX_CONCURRENT at once; past that a request is closed."""

    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _write_registry(settings: Any, gw: _Running) -> None:
    path = _registry_file(settings, gw.project_id, gw.environment)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "project_id": gw.project_id, "environment": gw.environment, "host": gw.host,
        "port": gw.port, "directory": str(gw.directory)}, indent=2) + "\n", encoding="utf-8")


def _read_file(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        port = int(data.get("port") or 0)
    except (TypeError, ValueError):
        return None
    if not PORT_RANGE[0] <= port <= PORT_RANGE[1]:
        return None
    return {**data, "port": port}


def _read_registry(settings: Any, project_id: str, environment: str) -> Optional[dict[str, Any]]:
    try:
        return _read_file(_registry_file(settings, project_id, environment))
    except RuntimeError:
        return None


def describe(gw: _Running) -> dict[str, Any]:
    return {"project_id": gw.project_id, "environment": gw.environment, "host": gw.host,
            "port": gw.port, "url": gw.url, "directory": str(gw.directory),
            "reload_url": f"{gw.url}/-/reload", "health_url": f"{gw.url}/readyz",
            "running": gw.server is not None, "reloads": gw.reloads, "tenants": gw.tenants()}


class _BindLost(Exception):
    """The port was taken while this process tried to bind it."""

    def __init__(self, port: int):
        super().__init__(port)
        self.port = port


def start(settings: Any, project_id: str, environment: str, *, port: Optional[int] = None,
          host: Optional[str] = None) -> dict[str, Any]:
    """Start (or find) the stand-in for this project's environment (see _start). A bind lost to a
    sibling that serves it answers that sibling's description; asked outside _GUARD."""
    try:
        return _start(settings, project_id, environment, port=port, host=host)
    except _BindLost as lost:
        from . import owner_requests

        env = environment if environment in ENVIRONMENTS else "staging"
        raced = _owner(project_id, env)
        if raced is not None and int(raced["port"]) == lost.port:
            try:
                got = _ask(raced, "standin.describe", project_id, env)
                if got:
                    return got
            except (owner_requests.OwnerGone, owner_requests.OwnerRequestFailed, TimeoutError):
                pass
        raise PortBusy(lost.port, suggest_port(avoid=(lost.port,))) from None


def _start(settings: Any, project_id: str, environment: str, *, port: Optional[int] = None,
           host: Optional[str] = None) -> dict[str, Any]:
    """Start (or find) the stand-in for this project's environment. Without `port`: the one it
    was recorded on, else the environment's default. Raises PortBusy with a free port BOSS
    found when the port is taken by another process."""
    env = environment if environment in ENVIRONMENTS else "staging"
    key = (project_id, env)
    directory = tenants_dir(settings, project_id, env)
    if symlink_below_root(settings, directory) is not None:
        raise RuntimeError("The sample's gateway folder is a symlink; BOSS serves only its own folder.")
    recorded = _read_registry(settings, project_id, env) or {}
    elsewhere = _owner(project_id, env) if key not in _RUNNING else None
    if elsewhere is not None:
        from . import owner_requests

        if not port or int(port) == int(elsewhere["port"]):
            try:
                got = _ask(elsewhere, "standin.describe", project_id, env)
                if got:
                    return got
                # The row names it, but it serves nothing (a release still on its way): this
                # process starts it.
            except (owner_requests.OwnerGone, owner_requests.OwnerRequestFailed, TimeoutError):
                pass
        else:
            try:
                _ask(elsewhere, "standin.stop", project_id, env)
            except owner_requests.OwnerGone:
                pass
    with _GUARD:
        running = _RUNNING.get(key)
        wanted = int(port or recorded.get("port") or DEFAULT_PORTS[env])
        if not port and not recorded.get("port") and wanted in _ports_in_use():
            # The default is another sample's stand-in (another organization's): the next free one.
            wanted = suggest_port() or wanted
        if running is not None and running.server is not None:
            if running.port == wanted:
                return describe(running)
            stop(project_id, env, _locked=True)
        directory.mkdir(parents=True, exist_ok=True)
        gw = _Running(project_id=project_id, environment=env, directory=directory,
                      host=host or this_host(), port=wanted)
        try:
            # ON THIS MACHINE'S NETWORK ADDRESS ONLY, the one the targets name (never 0.0.0.0).
            server = _CappedServer((gw.host, wanted), _handler(gw))
        except OSError as error:
            if error.errno in (errno.EADDRINUSE, errno.EACCES) or "in use" in str(error).lower():
                # A sibling may have bound it a moment ago: asked below, never under _GUARD.
                raise _BindLost(wanted) from None
            raise
        gw.server = server
        threading.Thread(target=server.serve_forever, name=f"standin-{env}-{wanted}",
                         daemon=True).start()
        _RUNNING[key] = gw
        _write_registry(settings, gw)
        from . import owner_requests
        from .api_processes import current_id

        _record_owner(gw, current_id())
        owner_requests.serving()
        return describe(gw)


def stop(project_id: str, environment: str, *, _locked: bool = False) -> bool:
    """Stop the stand-in, wherever it is served (a sibling is asked to)."""
    def _stop() -> bool:
        gw = _RUNNING.pop((project_id, environment), None)
        if gw is None or gw.server is None:
            return False
        with contextlib.suppress(Exception):
            gw.server.shutdown()
            gw.server.server_close()
        _release_owner(project_id, environment)
        return True

    if (project_id, environment) not in _RUNNING:
        elsewhere = _owner(project_id, environment)
        if elsewhere is not None:
            from . import owner_requests

            try:
                return bool(_ask(elsewhere, "standin.stop", project_id, environment))
            except owner_requests.OwnerGone:
                return False
    if _locked:
        return _stop()
    with _GUARD:
        return _stop()


def stop_all() -> int:
    """Stop every stand-in this process runs (tests; never called at runtime)."""
    with _GUARD:
        keys = list(_RUNNING)
    return sum(1 for p, e in keys if stop(p, e))


def _registered() -> None:
    from . import owner_requests

    @owner_requests.handles("standin.describe")
    def _describe(args: dict) -> Optional[dict[str, Any]]:
        gw = _RUNNING.get((args["project_id"], args["environment"]))
        return describe(gw) if gw is not None else None

    @owner_requests.handles("standin.stop")
    def _stop(args: dict) -> bool:
        if (args["project_id"], args["environment"]) not in _RUNNING:
            return False
        return stop(args["project_id"], args["environment"])


_registered()


def status(settings: Any, project_id: str, environment: str) -> Optional[dict[str, Any]]:
    """The stand-in for this environment: running in this process, or only recorded (not
    running: the API restarted and could not start it again). None when there is none."""
    gw = _RUNNING.get((project_id, environment))
    if gw is not None:
        return describe(gw)
    elsewhere = _owner(project_id, environment)
    if elsewhere is not None:
        from . import owner_requests

        try:
            got = _ask(elsewhere, "standin.describe", project_id, environment)
            if got:
                return got
        except (owner_requests.OwnerGone, owner_requests.OwnerRequestFailed, TimeoutError):
            pass
    directory = tenants_dir(settings, project_id, environment)
    recorded = _read_registry(settings, project_id, environment)
    if not recorded:
        return None
    host, port = str(recorded.get("host") or this_host()), int(recorded.get("port") or 0)
    url = f"http://{host}:{port}"
    return {"project_id": project_id, "environment": environment, "host": host, "port": port,
            "url": url, "directory": str(directory), "reload_url": f"{url}/-/reload",
            "health_url": f"{url}/readyz", "running": False, "reloads": 0,
            "tenants": sorted(p.name for p in directory.glob("*.y*ml")) if directory.is_dir() else []}


def _private_address(host: str) -> bool:
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (ip.is_private or ip.is_loopback) and not (
        ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved)


def is_standin_url(settings: Any, url: Any, project_id: str) -> bool:
    """A reload URL that is THIS project's own recorded stand-in: the same private address and
    port BOSS recorded for one of its environments. Nothing else, whatever a registry says."""
    try:
        parts = urlsplit(str(url or ""))
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    if not host or not port or not _private_address(host):
        return False
    for env in ENVIRONMENTS:
        rec = _read_registry(settings, project_id, env)
        if rec and str(rec.get("host") or "").lower() == host and rec["port"] == int(port) \
                and str(rec.get("project_id") or "") == str(project_id):
            return True
    return False


def project_sample_dir(connection: Any, settings: Any, project_id: str,
                       directory: str) -> Optional[str]:
    """`directory` when it is exactly a SAMPLE project's own stand-in folder (one of its
    environments' `tenants`), else None. A project without a sample key has none."""
    from sqlalchemy import text

    if canonical_root(settings) is None or not directory:
        return None
    is_sample = connection.execute(text(
        "SELECT 1 FROM projects WHERE id = :p AND sample_key IS NOT NULL AND archived_at IS NULL"),
        {"p": project_id}).first()
    if is_sample is None:
        return None
    norm = posixpath.normpath(str(directory))
    for env in ENVIRONMENTS:
        # THE EXPECTED PATH, BUILT FROM THE RESOLVED ROOT — never the candidate's own realpath,
        # which a symlinked folder would make equal to wherever it points.
        mine = tenants_dir(settings, project_id, env)
        if norm == posixpath.normpath(str(mine)) and symlink_below_root(settings, mine) is None:
            return str(mine)
    return None


def reset_files(settings: Any, project_id: str) -> list[str]:
    """Put the stand-ins' directories back as shipped: no deployed tenant file, no kept
    versions. Returns what was removed (names only)."""
    import shutil

    removed: list[str] = []
    if canonical_root(settings) is None:
        log.warning("reset left the sample's gateway files alone: its root is not BOSS's own folder")
        return removed
    for env in ENVIRONMENTS:
        folder = environment_dir(settings, project_id, env)
        tenants = folder / "tenants"
        if symlink_below_root(settings, tenants) is not None:
            # A symlinked folder is never followed: what it points at is not the sample's.
            log.warning("reset left %s alone: a symlink below the sample root", env)
            continue
        if tenants.is_dir():
            for f in tenants.iterdir():
                if f.is_file() and not f.is_symlink():
                    removed.append(f"{env}/{f.name}")
                    f.unlink()
                elif f.is_symlink():
                    f.unlink()       # the link itself, never its target
        versions = folder / ".boss-versions"
        if versions.is_dir() and not versions.is_symlink():
            shutil.rmtree(versions, ignore_errors=True)
    return removed


def forget(settings: Any, project_id: str) -> None:
    """A project that is gone or archived: its stand-ins stopped, its folders and records removed."""
    import shutil

    for env in ENVIRONMENTS:
        stop(project_id, env)
    for path in (canonical_root(settings), registry_root(settings)):
        # Only through BOSS's own folders, never through a link at or below them.
        if path is None:
            continue
        mine = path / _safe(project_id)
        if os.path.islink(mine):
            mine.unlink()            # the link itself, never what it points at
            continue
        shutil.rmtree(mine, ignore_errors=True)


def resume_all(settings: Any, alive: Optional[Any] = None) -> list[dict[str, Any]]:
    """At API boot: start every recorded stand-in again, on its recorded port. `alive(project_id)`
    says whether its project is still a live sample; one that is not is forgotten (stopped,
    folders removed). Returns each started one's description, with `moved_from` when this
    machine's address changed since it was recorded (the caller points the targets at the new
    address). A port now taken is logged, not fatal."""
    reg = registry_root(settings)
    out: list[dict[str, Any]] = []
    if reg is None or not reg.is_dir():
        return out
    for path in sorted(reg.glob("*/*.json")):
        data = _read_file(path) or {}
        project_id, env = str(data.get("project_id") or ""), str(data.get("environment") or "")
        if not project_id or env not in ENVIRONMENTS or path.stem != env \
                or path.parent.name != _safe(project_id):
            continue
        if alive is not None and not alive(project_id):
            forget(settings, project_id)
            continue
        before = str(data.get("host") or "")
        try:
            got = start(settings, project_id, env, port=int(data["port"]))
        except PortBusy as busy:
            log.warning("the sample stand-in for %s %s did not start again: %s", project_id, env, busy)
            continue
        except Exception:  # noqa: BLE001 — one stand-in never stops another
            log.warning("the sample stand-in for %s %s did not start again", project_id, env,
                        exc_info=True)
            continue
        if before and before != got["host"]:
            got["moved_from"] = f"http://{before}:{got['port']}"
        out.append(got)
    return out
