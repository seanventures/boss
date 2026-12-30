"""THE APP RUNTIME CONTRACT: what every app BOSS builds, previews or tests is told about where it
runs, and what BOSS checks back (docs/community/APP_RUNTIME_CONTRACT.md).

Why it exists (Marquee Retail, Stage A, 2026-12): a monorepo with a Next.js storefront, an Express
API and Postgres. Five separate failures each came from something the app was never told:

* the API listened on 127.0.0.1:4100. The sandbox fence lets a pool uid reach only its own $PORT
  and its loopback slice (BOSS_SANDBOX_LOOPBACK_PORT_START.._END, BOSSAPP-1537). Nothing told the
  app, and the refused connect was silent: every page rendered "Categories are unavailable";
* the preview's health check asked `/` only, so a dead API under a live storefront read as
  "running" for as long as anyone looked;
* `next build` prerendered `/` against an API that was not up yet and baked the error page in;
* the preview's database was reaped mid-review (preview_service: one id per preview, now).

One module so the build prompt, the preview, its monitor and the docs cannot drift: the names
below are what the app reads, `CONTRACT_INSTRUCTION` is what the build agents read, and the
probe/diagnosis helpers are what the preview (and its periodic monitor) apply.
"""
from __future__ import annotations

import http.client
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

#: Bumped when a name below changes meaning; set in every app launch as CONTRACT_ENV.
CONTRACT_VERSION = "1"
CONTRACT_ENV = "BOSS_APP_RUNTIME_CONTRACT"

#: The one port the app's web (public) server binds; BOSS probes and proxies it.
WEB_PORT_ENV = "PORT"
HOST_ENV = "HOST"
#: The inclusive loopback port slice the app's INTERNAL services (an API, a worker's admin port)
#: bind on 127.0.0.1. Set by the sandbox (sandbox_identity.SandboxIdentity.env); every other
#: loopback port is refused to the app by the network fence.
INTERNAL_PORT_START_ENV = "BOSS_SANDBOX_LOOPBACK_PORT_START"
INTERNAL_PORT_END_ENV = "BOSS_SANDBOX_LOOPBACK_PORT_END"
#: The app's own Postgres (a build's throwaway database, or the preview's: never shared).
DATABASE_URL_ENV = "DATABASE_URL"

#: Where an app declares its services beyond the web one (JSON; see `read_services`).
SERVICES_FILE = "boss.preview.services"
#: Optional: one shell command BOSS runs against the preview's fresh database before the app
#: starts (migrate + seed). The declared command may do the same itself.
SEED_FILE = "boss.preview.seed"
DOC_PATH = "docs/community/APP_RUNTIME_CONTRACT.md"

#: What the build agents are told (appended to preview_service.RUN_DECLARATION_INSTRUCTION, so
#: every stage that writes an implementation carries it).
CONTRACT_INSTRUCTION = (
    "- THE APP RUNTIME CONTRACT (" + DOC_PATH + "), for every build, preview and test run:\n"
    "  * the web server binds 0.0.0.0:$PORT. Nothing else is public.\n"
    "  * internal services (an API behind the web app, a worker's port) bind 127.0.0.1 on a port "
    "between $" + INTERNAL_PORT_START_ENV + " and $" + INTERNAL_PORT_END_ENV + " (inclusive; "
    "usually 10 ports). EVERY OTHER FIXED LOOPBACK PORT IS REFUSED by the sandbox: a hard-coded "
    "4100, 5000 or 8080 fails with ECONNREFUSED. Read the port from the environment with a "
    "fallback for local runs, e.g. API_PORT=${" + INTERNAL_PORT_START_ENV + ":-4100}. A test's "
    "own random port (`listen(0)` on 127.0.0.1, supertest, Playwright's webServer) works: the "
    "sandbox lets a run reach the kernel's ephemeral ports on 127.0.0.1 when the listener is "
    "its own.\n"
    "  * the database is $DATABASE_URL (also PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE): "
    "empty at start, the app's own, dropped when the run or preview ends. Migrate and seed it "
    "from the start command, or write " + SEED_FILE + " (one command BOSS runs first).\n"
    "  * declare each internal service in " + SERVICES_FILE + " (JSON list beside "
    "boss.preview.command): {\"name\": \"api\", \"port_env\": \"" + INTERNAL_PORT_START_ENV + "\", "
    "\"health\": \"/healthz\", \"ready\": \"/readyz\"}. BOSS checks every declared health and "
    "ready route at start and while the preview runs, and reports the preview DEGRADED when one "
    "fails. `ready` must check the database.\n"
    "  * a start command that runs several processes exits when ANY of them exits (`wait -n`, "
    "never `wait $A $B`), and a database pool has an error handler (a dropped connection is "
    "reconnected, never an uncaught crash).\n"
    "  * DATA-DRIVEN PAGES ARE RENDERED AT REQUEST TIME: `next build` runs before the API is up, "
    "so a page that fetches the API is dynamic (`export const dynamic = 'force-dynamic'`, or "
    "fetch with `cache: 'no-store'`), never prerendered against it, and renders a clear "
    "'unavailable' state when the API does not answer. A build that fails prerendering a page "
    "is reported as `prerender_needs_api`.\n"
)


# ------------------------------------------------------------------------------- declarations
@dataclass
class DeclaredService:
    name: str
    port: Optional[int] = None          # a literal port
    port_env: Optional[str] = None      # or the environment variable that holds it
    port_offset: Optional[int] = None   # or an offset into the internal slice
    health: Optional[str] = None
    ready: Optional[str] = None

    def resolve_port(self, env: Mapping[str, str]) -> Optional[int]:
        if self.port is not None:
            return self.port
        if self.port_env:
            raw = str(env.get(self.port_env) or "").strip()
            return int(raw) if raw.isdigit() else None
        if self.port_offset is not None:
            start = str(env.get(INTERNAL_PORT_START_ENV) or "").strip()
            return int(start) + self.port_offset if start.isdigit() else None
        return None


def _route(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.startswith("/") and "://" not in value and len(value) < 300:
        return value
    return None


def parse_services(text: str) -> tuple[list[DeclaredService], Optional[str]]:
    """The services a boss.preview.services file declares, and why it was refused (or None).

    A JSON list (or {"services": [...]}) of objects: `name`; one of `port` (int), `port_env`
    (a variable name) or `port_offset` (int, into the internal slice); `health` and `ready`
    (absolute paths). Anything else is refused by name, never guessed."""
    try:
        data = json.loads(text or "")
    except ValueError as exc:
        return [], f"{SERVICES_FILE} is not JSON ({exc.msg})"
    if isinstance(data, dict):
        data = data.get("services")
    if not isinstance(data, list):
        return [], f"{SERVICES_FILE} must be a JSON list of services"
    out: list[DeclaredService] = []
    for i, raw in enumerate(data):
        if not isinstance(raw, dict):
            return [], f"{SERVICES_FILE}: entry {i} is not an object"
        name = str(raw.get("name") or f"service-{i + 1}")[:40]
        port = raw.get("port")
        port_env = raw.get("port_env")
        offset = raw.get("port_offset")
        if port is not None and not (isinstance(port, int) and 0 < port < 65536):
            return [], f"{SERVICES_FILE}: {name}.port must be a port number"
        if port_env is not None and not (isinstance(port_env, str)
                                         and re.fullmatch(r"[A-Z_][A-Z0-9_]*", port_env)):
            return [], f"{SERVICES_FILE}: {name}.port_env must be an environment variable name"
        if offset is not None and not (isinstance(offset, int) and 0 <= offset < 1000):
            return [], f"{SERVICES_FILE}: {name}.port_offset must be a small integer"
        if port is None and port_env is None and offset is None:
            return [], f"{SERVICES_FILE}: {name} names no port (port, port_env or port_offset)"
        health, ready = _route(raw.get("health")), _route(raw.get("ready"))
        if health is None and ready is None:
            return [], f"{SERVICES_FILE}: {name} declares no health or ready path"
        out.append(DeclaredService(name=name, port=port, port_env=port_env, port_offset=offset,
                                   health=health, ready=ready))
    return out, None


def read_services(app_dir: Optional[Path]) -> tuple[list[DeclaredService], Optional[str]]:
    if app_dir is None:
        return [], None
    path = Path(app_dir) / SERVICES_FILE
    try:
        if not path.is_file() or path.is_symlink():
            return [], None
        return parse_services(path.read_text(errors="ignore")[:20000])
    except OSError:
        return [], None


def read_seed_command(app_dir: Optional[Path]) -> Optional[str]:
    if app_dir is None:
        return None
    path = Path(app_dir) / SEED_FILE
    try:
        if not path.is_file() or path.is_symlink():
            return None
        line = path.read_text(errors="ignore").strip()
    except OSError:
        return None
    return line or None


# --------------------------------------------------------------------------------- the fence
@dataclass
class AllowedPorts:
    web: Optional[int] = None
    internal: Optional[tuple[int, int]] = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "AllowedPorts":
        def num(name: str) -> Optional[int]:
            raw = str(env.get(name) or "").strip()
            return int(raw) if raw.isdigit() else None

        start, end = num(INTERNAL_PORT_START_ENV), num(INTERNAL_PORT_END_ENV)
        return cls(web=num(WEB_PORT_ENV),
                   internal=(start, end) if start is not None and end is not None else None)

    def allows(self, port: int) -> Optional[bool]:
        """True/False when this launch is fenced (an internal slice is known), None when not."""
        if self.internal is None:
            return None
        return port == self.web or self.internal[0] <= port <= self.internal[1]

    def words(self) -> str:
        parts = [f"$PORT ({self.web})"] if self.web else ["$PORT"]
        if self.internal:
            parts.append(f"{INTERNAL_PORT_START_ENV}..{INTERNAL_PORT_END_ENV} "
                         f"({self.internal[0]}-{self.internal[1]})")
        else:
            parts.append(f"${INTERNAL_PORT_START_ENV}..${INTERNAL_PORT_END_ENV}")
        return " and ".join(parts)


_LOOPBACK = r"(?:127\.0\.0\.1|localhost|::1|\[::1\]|0\.0\.0\.0)"
_REFUSED_PATTERNS = (
    # Node: "connect ECONNREFUSED 127.0.0.1:4100"
    re.compile(r"ECONNREFUSED\s+" + _LOOPBACK + r":(\d{2,5})"),
    # curl: "Failed to connect to 127.0.0.1 port 4100"
    re.compile(r"[Ff]ailed to connect to " + _LOOPBACK + r" port (\d{2,5})"),
    # Python / Go / psql: "...127.0.0.1:4100 ... Connection refused" / "dial tcp 127.0.0.1:4100: connect: connection refused"
    re.compile(_LOOPBACK + r":(\d{2,5})[^\n]{0,80}?[Cc]onnection refused"),
    re.compile(r"[Cc]onnection refused[^\n]{0,80}?" + _LOOPBACK + r"[:\s,]+(?:port\s+)?(\d{2,5})"),
)


def refused_ports(text: str) -> list[int]:
    """The loopback ports an app's output says it was refused on, in first-seen order."""
    seen: list[int] = []
    for pattern in _REFUSED_PATTERNS:
        for match in pattern.finditer(text or ""):
            port = int(match.group(1))
            if 0 < port < 65536 and port not in seen:
                seen.append(port)
    return seen


def refused_connect_diagnosis(text: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """One sentence for a log that shows a refused loopback connect, or None.

    With the launch's environment the sentence says whether the fence refused it (the port is
    outside the allowed set) or nothing was listening (inside it: the service exited or is not up
    yet). Without it, it states the rule."""
    ports = refused_ports(text)
    if not ports:
        return None
    allowed = AllowedPorts.from_env(env or {})
    outside = [p for p in ports if allowed.allows(p) is False]
    inside = [p for p in ports if allowed.allows(p) is True]
    if outside:
        listed = ", ".join(str(p) for p in outside[:5])
        return (f"port_refused: the app connected to 127.0.0.1:{listed}, outside the ports this "
                f"sandbox allows ({allowed.words()}), and the network fence refused it. Bind "
                f"internal services to a port from ${INTERNAL_PORT_START_ENV} "
                f"(see {DOC_PATH}).")
    if inside:
        listed = ", ".join(str(p) for p in inside[:5])
        return (f"port_refused: a connect to 127.0.0.1:{listed} was refused: that port is allowed, "
                f"but nothing was listening on it (the service exited, or had not started yet).")
    listed = ", ".join(str(p) for p in ports[:5])
    return (f"port_refused: a connect to 127.0.0.1:{listed} was refused. In a BOSS sandbox an app "
            f"may reach only $PORT and ${INTERNAL_PORT_START_ENV}..${INTERNAL_PORT_END_ENV} on "
            f"loopback; any other port is refused (see {DOC_PATH}).")


def with_refused_diagnosis(output: str, env: Optional[Mapping[str, str]] = None) -> str:
    """A failed command's output with BOSS's port_refused sentence appended when the output
    shows a refused loopback connect (the build's own test command, Phase 0b-C): the repair
    round reads the cause, not only the stack trace. Unchanged otherwise."""
    found = refused_connect_diagnosis(output or "", env)
    if not found or found in (output or ""):
        return output
    return f"{output or ''}\n[boss] {found}\n"


# ------------------------------------------------------------------------- Next.js prerender
_PRERENDER_MARKERS = (
    "error occurred prerendering page",
    "export encountered errors on following paths",
    "failed to collect page data for",
)


def prerender_failure(text: str) -> Optional[str]:
    """The sentence for a `next build` that failed prerendering a page (usually: the page fetched
    an API that is not up at build time), or None."""
    lowered = (text or "").lower()
    if not any(m in lowered for m in _PRERENDER_MARKERS):
        return None
    page = re.search(r"prerendering page \"([^\"]+)\"", text or "", re.I)
    where = f" ({page.group(1)})" if page else ""
    return (f"prerender_needs_api: `next build` failed prerendering a page{where}. A page that "
            "reads the API must render at request time (export const dynamic = 'force-dynamic', "
            "or fetch with cache: 'no-store') and show an 'unavailable' state when the API does "
            f"not answer; the API is not running during the build (see {DOC_PATH}).")


# ------------------------------------------------------------------------------------ health
def probe(port: int, path: str, *, timeout: float = 3.0) -> tuple[Optional[int], str]:
    """(HTTP status, '') or (None, why) for GET path on 127.0.0.1:port."""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            conn.request("GET", path or "/")
            resp = conn.getresponse()
            resp.read(4096)
            return int(resp.status), ""
        finally:
            conn.close()
    except ConnectionRefusedError:
        return None, "connection refused (nothing listening)"
    except OSError as exc:
        return None, f"{type(exc).__name__}"
    except http.client.HTTPException as exc:
        return None, f"bad HTTP answer ({type(exc).__name__})"


def probe_url(url: str, path: str, *, timeout: float = 3.0) -> tuple[Optional[int], str]:
    """(HTTP status, '') or (None, why) for GET path on an absolute base URL: a preview served
    from somewhere BOSS reaches over the network (a micro-VM's rootfs preview), not loopback."""
    from urllib.parse import urlsplit

    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None, "no URL to check"
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    base = parts.path.rstrip("/")
    target = f"{base}{path or '/'}" if base else (path or "/")
    try:
        conn = cls(parts.hostname, parts.port, timeout=timeout)
        try:
            conn.request("GET", target)
            resp = conn.getresponse()
            resp.read(4096)
            return int(resp.status), ""
        finally:
            conn.close()
    except ConnectionRefusedError:
        return None, "connection refused (nothing listening)"
    except OSError as exc:
        return None, f"{type(exc).__name__}"
    except http.client.HTTPException as exc:
        return None, f"bad HTTP answer ({type(exc).__name__})"


def _probe_service(svc: Mapping[str, Any], path: str, timeout: float) -> tuple[Optional[int], str]:
    """Where a service is probed: its `url` (a remote preview), else `probe_port` (the host port
    a container publishes it on), else its own `port` on loopback."""
    if svc.get("url"):
        return probe_url(str(svc["url"]), path, timeout=timeout)
    return probe(int(svc.get("probe_port") or svc["port"]), path, timeout=timeout)


def _healthy(svc: Mapping[str, Any], status: int) -> bool:
    """A 2xx; a service marked `answers_ok` (a proxied preview whose front door may ask for a
    sign-in) is up on any answer below 500."""
    if svc.get("answers_ok"):
        return 200 <= status < 500
    return 200 <= status < 300


@dataclass
class ServiceHealth:
    name: str
    port: Optional[int]
    health: Optional[str]
    ready: Optional[str]
    ok: bool = False
    detail: str = ""
    checks: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "port": self.port, "health": self.health, "ready": self.ready,
                "ok": self.ok, "detail": self.detail, "checks": self.checks}


def resolved_services(web_port: Optional[int], web_health: str,
                      declared: Iterable[DeclaredService], env: Mapping[str, str],
                      web_ready: Optional[str] = None) -> list[dict[str, Any]]:
    """What a running preview is checked on: its web server, then every declared service, with
    ports resolved against the launch's environment (stored on the preview row)."""
    out: list[dict[str, Any]] = []
    if web_port:
        out.append({"name": "web", "role": "web", "port": int(web_port),
                    "health": web_health or "/", "ready": web_ready})
    allowed = AllowedPorts.from_env(env)
    for svc in declared:
        port = svc.resolve_port(env)
        out.append({"name": svc.name, "role": "internal", "port": port,
                    "health": svc.health, "ready": svc.ready,
                    "reachable_by_app": allowed.allows(port) if port else None,
                    **({"port_env": svc.port_env} if svc.port_env else {})})
    return out


def check_services(services: Iterable[Mapping[str, Any]], *, log_text: str = "",
                   env: Optional[Mapping[str, str]] = None, timeout: float = 3.0) -> dict[str, Any]:
    """Probe every service's health and ready route. Returns
    {"state": "ok"|"degraded", "checked_at": epoch, "services": [...], "reasons": [...]}."""
    results: list[ServiceHealth] = []
    reasons: list[str] = []
    for svc in services:
        sh = ServiceHealth(name=str(svc.get("name") or "service"), port=svc.get("port"),
                           health=svc.get("health"), ready=svc.get("ready"))
        if not sh.port and not svc.get("url"):
            env_name = svc.get("port_env") or INTERNAL_PORT_START_ENV
            sh.detail = f"its port is not set (${env_name} is empty in this launch)"
        elif svc.get("reachable_by_app") is False:
            sh.detail = (f"port {sh.port} is outside the ports the app may reach; the sandbox "
                         f"refuses the app's connects to it")
        else:
            sh.ok = True
            for kind in ("health", "ready"):
                path = svc.get(kind)
                if not path:
                    continue
                status, why = _probe_service(svc, str(path), timeout)
                sh.checks[kind] = status if status is not None else why
                if status is None or not _healthy(svc, status):
                    sh.ok = False
                    where = sh.port or svc.get("url")
                    sh.detail = (f"GET {path} on {where} answered {status}" if status is not None
                                 else f"GET {path} on {where}: {why}")
                    break
        if not sh.ok:
            reasons.append(f"{sh.name}: {sh.detail}")
        results.append(sh)
    refused = refused_connect_diagnosis(log_text, env) if log_text else None
    if refused and refused not in reasons:
        reasons.append(refused)
    state = "ok" if not reasons else "degraded"
    return {"state": state, "checked_at": int(time.time()),
            "services": [r.as_dict() for r in results], "reasons": reasons[:6]}


def wait_until_healthy(services: list[dict[str, Any]], *, within: float,
                       env: Optional[Mapping[str, str]] = None,
                       log_reader=None, interval: float = 1.0) -> dict[str, Any]:
    """check_services until every service is ok or `within` seconds pass (a service that is
    still starting gets the time; the last report is returned either way)."""
    deadline = time.monotonic() + max(0.0, within)
    while True:
        report = check_services(services, log_text=log_reader() if log_reader else "", env=env)
        if report["state"] == "ok" or time.monotonic() >= deadline:
            return report
        time.sleep(interval)


def contract_environment() -> dict[str, str]:
    """Added to every app launch BOSS makes (preview, serve proof): the contract's version, so an
    app (or its start script) can tell it runs under BOSS and which names to read."""
    return {CONTRACT_ENV: CONTRACT_VERSION}
