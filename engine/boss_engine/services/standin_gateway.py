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

Each stand-in is recorded beside its directory (`standin.json`: port and host) so the API starts
it again at boot (`resume_all`), and so the reload-URL allowlist (config_deploy.reload_problem)
and the deploy roots (config_deploy.deploy_roots) know it on the worker as on the API.
"""
from __future__ import annotations

import contextlib
import errno
import http.server
import json
import logging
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
REGISTRY = "standin.json"
ENVIRONMENTS = ("staging", "production")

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


def environment_dir(settings: Any, project_id: str, environment: str) -> Path:
    base = root(settings)
    if base is None:
        raise RuntimeError("BOSS has no artifacts directory, so a stand-in gateway has nowhere to live.")
    safe = re.sub(r"[^a-z0-9-]", "-", str(project_id).lower())[:80] or "project"
    env = environment if environment in ENVIRONMENTS else "staging"
    return base / safe / env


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
        if not self.directory.is_dir():
            return found
        for f in self.directory.glob("*.y*ml"):
            with contextlib.suppress(OSError):
                found |= set(_ROUTE.findall(f.read_text(errors="replace")))
        return found

    def tenants(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.name for p in self.directory.glob("*.y*ml"))


_RUNNING: dict[tuple[str, str], _Running] = {}
_GUARD = threading.Lock()


def _ports_in_use() -> set[int]:
    return {r.port for r in _RUNNING.values()}


def _handler(gw: _Running):
    class Handler(http.server.BaseHTTPRequestHandler):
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
                                   "tenants": gw.tenants(), "sample": True}).encode()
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


def _write_registry(gw: _Running) -> None:
    folder = gw.directory.parent
    folder.mkdir(parents=True, exist_ok=True)
    (folder / REGISTRY).write_text(json.dumps({
        "project_id": gw.project_id, "environment": gw.environment, "host": gw.host,
        "port": gw.port, "directory": str(gw.directory)}, indent=2) + "\n", encoding="utf-8")


def _read_registry(folder: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads((folder / REGISTRY).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def describe(gw: _Running) -> dict[str, Any]:
    return {"project_id": gw.project_id, "environment": gw.environment, "host": gw.host,
            "port": gw.port, "url": gw.url, "directory": str(gw.directory),
            "reload_url": f"{gw.url}/-/reload", "health_url": f"{gw.url}/readyz",
            "running": gw.server is not None, "reloads": gw.reloads, "tenants": gw.tenants()}


def start(settings: Any, project_id: str, environment: str, *, port: Optional[int] = None,
          host: Optional[str] = None) -> dict[str, Any]:
    """Start (or find) the stand-in for this project's environment. Without `port`: the one it
    was recorded on, else the environment's default. Raises PortBusy with a free port BOSS
    found when the port is taken by another process."""
    env = environment if environment in ENVIRONMENTS else "staging"
    key = (project_id, env)
    directory = tenants_dir(settings, project_id, env)
    recorded = _read_registry(directory.parent) or {}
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
            server = http.server.ThreadingHTTPServer(("0.0.0.0", wanted), _handler(gw))
        except OSError as error:
            if error.errno in (errno.EADDRINUSE, errno.EACCES) or "in use" in str(error).lower():
                raise PortBusy(wanted, suggest_port(avoid=(wanted,))) from None
            raise
        server.daemon_threads = True
        gw.server = server
        threading.Thread(target=server.serve_forever, name=f"standin-{env}-{wanted}",
                         daemon=True).start()
        _RUNNING[key] = gw
        _write_registry(gw)
        return describe(gw)


def stop(project_id: str, environment: str, *, _locked: bool = False) -> bool:
    def _stop() -> bool:
        gw = _RUNNING.pop((project_id, environment), None)
        if gw is None or gw.server is None:
            return False
        with contextlib.suppress(Exception):
            gw.server.shutdown()
            gw.server.server_close()
        return True

    if _locked:
        return _stop()
    with _GUARD:
        return _stop()


def stop_all() -> int:
    """Stop every stand-in this process runs (tests; never called at runtime)."""
    with _GUARD:
        keys = list(_RUNNING)
    return sum(1 for p, e in keys if stop(p, e))


def status(settings: Any, project_id: str, environment: str) -> Optional[dict[str, Any]]:
    """The stand-in for this environment: running in this process, or only recorded (not
    running: the API restarted and could not start it again). None when there is none."""
    gw = _RUNNING.get((project_id, environment))
    if gw is not None:
        return describe(gw)
    directory = tenants_dir(settings, project_id, environment)
    recorded = _read_registry(directory.parent)
    if not recorded:
        return None
    host, port = str(recorded.get("host") or this_host()), int(recorded.get("port") or 0)
    url = f"http://{host}:{port}"
    return {"project_id": project_id, "environment": environment, "host": host, "port": port,
            "url": url, "directory": str(directory), "reload_url": f"{url}/-/reload",
            "health_url": f"{url}/readyz", "running": False, "reloads": 0,
            "tenants": sorted(p.name for p in directory.glob("*.y*ml")) if directory.is_dir() else []}


def recorded_urls(settings: Any) -> set[tuple[str, int]]:
    """Every recorded stand-in's (host, port), read from disk: the worker sees the same files."""
    base = root(settings)
    found: set[tuple[str, int]] = set()
    if base is None or not base.is_dir():
        return found
    for reg in base.glob(f"*/*/{REGISTRY}"):
        data = _read_registry(reg.parent) or {}
        with contextlib.suppress(TypeError, ValueError):
            found.add((str(data.get("host") or "").lower(), int(data.get("port") or 0)))
    return found


def is_standin_url(settings: Any, url: Any) -> bool:
    """A reload/health URL that is one of BOSS's own recorded stand-ins."""
    try:
        parts = urlsplit(str(url or ""))
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    if not host or not port:
        return False
    return (host, int(port)) in recorded_urls(settings)


def deploy_root(settings: Any) -> Optional[str]:
    base = root(settings)
    return posixpath.normpath(str(base)) if base is not None else None


def reset_files(settings: Any, project_id: str) -> list[str]:
    """Put the stand-ins' directories back as shipped: no deployed tenant file, no kept
    versions. Returns what was removed (names only)."""
    import shutil

    removed: list[str] = []
    for env in ENVIRONMENTS:
        folder = environment_dir(settings, project_id, env)
        tenants = folder / "tenants"
        if tenants.is_dir():
            for f in tenants.iterdir():
                if f.is_file():
                    removed.append(f"{env}/{f.name}")
                    f.unlink()
        versions = folder / ".boss-versions"
        if versions.is_dir():
            shutil.rmtree(versions, ignore_errors=True)
    return removed


def resume_all(settings: Any) -> list[dict[str, Any]]:
    """At API boot: start every recorded stand-in again, on its recorded port. Returns each one's
    description, with `moved_from` when this machine's address changed since it was recorded
    (the caller points the targets at the new address). A port now taken is logged, not fatal."""
    base = root(settings)
    out: list[dict[str, Any]] = []
    if base is None or not base.is_dir():
        return out
    for reg in sorted(base.glob(f"*/*/{REGISTRY}")):
        data = _read_registry(reg.parent) or {}
        project_id, env = str(data.get("project_id") or ""), str(data.get("environment") or "")
        if not project_id or env not in ENVIRONMENTS:
            continue
        before = str(data.get("host") or "")
        try:
            got = start(settings, project_id, env, port=int(data.get("port") or 0) or None)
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
