"""MCP caller authentication, engine-session permission scoping, and URL allowlisting (BOSSAPP-1532).

Covers three security boundaries:
  1. Caller authentication for bundled ``mcp-tools`` HTTP servers (``tools/mcp_tools_mux.py``
     and individual ``tools/mcp_*.py`` apps): refuses unauthenticated requests (HTTP 401/403)
     and accepts a verified BOSS run token (``boss_mcpgw_...`` or signed EdDSA/DPoP JWT),
     a BOSS service-account / personal API key (``boss_sak_...`` / ``boss_pat_...``), or the
     configured service-to-service bearer secret (``BOSS_MCP_TOOLS_TOKEN``).
  2. Permission, project, and org scoping for engine-only MCP sessions (``boss_engine.mcp.server``):
     ensures an engine-only session only lists and invokes tools permitted by the caller's
     declared permissions, org, and project scope rather than ambient database authority.
  3. Org-level MCP server URL allowlist pattern validation and matching, enforced at both
     registration/update time and call/dispatch time.
"""
from __future__ import annotations

import fnmatch
import hmac
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Mapping, Optional, Sequence
from urllib.parse import urlparse

from ..secret_env import get as _secret_env_get

MCP_TOOLS_TOKEN_ENV = "BOSS_MCP_TOOLS_TOKEN"
MCP_TOOLS_REQUIRE_AUTH_ENV = "BOSS_MCP_TOOLS_REQUIRE_AUTH"
MCP_URL_ALLOWLIST_ENV = "BOSS_MCP_URL_ALLOWLIST"
MCP_ENGINE_REQUIRE_AUTH_ENV = "BOSS_MCP_ENGINE_REQUIRE_AUTH"

_OFF_WORDS = frozenset({"0", "false", "no", "off"})
_ON_WORDS = frozenset({"1", "true", "yes", "on"})


class McpAuthError(PermissionError):
    """Caller authentication or authorization failure on an MCP server."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class VerifiedMcpCaller:
    """Verified identity attached to an authenticated MCP call."""

    kind: str  # service_token | run_token | service_account | user | custom
    principal_id: str
    org_id: Optional[str] = None
    project_id: Optional[str] = None
    project_ids: frozenset[str] = field(default_factory=frozenset)
    permissions: Optional[frozenset[str]] = None
    run_id: Optional[str] = None


def mcp_tools_auth_required() -> bool:
    """Fail-closed by default: mcp-tools servers require caller authentication."""
    raw = (os.environ.get(MCP_TOOLS_REQUIRE_AUTH_ENV) or "").strip().lower()
    return raw not in _OFF_WORDS


def engine_session_auth_required() -> bool:
    raw = (os.environ.get(MCP_ENGINE_REQUIRE_AUTH_ENV) or "").strip().lower()
    return raw in _ON_WORDS


#: Where BOSS presents its service token when the call's Authorization already carries the
#: server's OWN sign-in for the tool (web-intel's search key travels as a bearer).
MCP_TOOLS_TOKEN_HEADER = "X-Boss-Mcp-Token"


def _extract_bearer(headers: Mapping[str, str]) -> Optional[str]:
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    # The dedicated header names the CALLER; Authorization may be a tool's own key passed through
    # (search_web's provider key), so the caller's header is read first when both are present.
    alt = lowered.get(MCP_TOOLS_TOKEN_HEADER.lower(), "").strip()
    if alt:
        return alt
    auth = lowered.get("authorization", "").strip()
    if auth:
        scheme, _, token = auth.partition(" ")
        if scheme.lower() in ("bearer", "dpop") and token.strip():
            return token.strip()
    return None


def _verify_gateway_run_token(token: str) -> Optional[VerifiedMcpCaller]:
    if not token.startswith("boss_mcpgw_"):
        return None
    try:
        from . import mcp_gateway

        status, _reason, grant = mcp_gateway.get().authorise(token)
        if status == 200 and grant is not None:
            return VerifiedMcpCaller(
                kind="run_token",
                principal_id=str(grant.role_key or grant.gateway_id or "run"),
                org_id=grant.org_id,
                project_id=grant.project_id,
                project_ids=frozenset({grant.project_id}) if grant.project_id else frozenset(),
                run_id=grant.run_id,
            )
    except Exception:  # noqa: BLE001 — fail closed on gateway lookup failure
        return None
    return None


def _verify_identity_transport(
    headers: Mapping[str, str],
    *,
    method: str = "POST",
    path: str = "/mcp",
    client_ip: Optional[str] = None,
) -> Optional[VerifiedMcpCaller]:
    try:
        from ..mcp.server import authenticate_transport

        auth_ctx = authenticate_transport(headers, method=method, path=path, client_ip=client_ip)
    except Exception:  # noqa: BLE001 — fail closed
        return None
    if auth_ctx is None:
        return None
    principal = getattr(auth_ctx, "principal", None)
    principal_id = str(getattr(principal, "id", "") or "authenticated")
    org_id = getattr(principal, "org_id", None)
    kind_raw = getattr(principal, "kind", None)
    kind_val = getattr(kind_raw, "value", str(kind_raw or "service_account"))
    perms = extract_caller_permissions(auth_ctx)
    proj_ids = extract_caller_project_ids(auth_ctx)
    return VerifiedMcpCaller(
        kind="service_account" if "service" in kind_val else str(kind_val),
        principal_id=principal_id,
        org_id=str(org_id) if org_id else None,
        project_ids=proj_ids,
        permissions=perms,
    )


def verify_mcp_tools_caller(
    headers: Mapping[str, str],
    *,
    method: str = "POST",
    path: str = "/mcp",
    client_ip: Optional[str] = None,
    verifier: Optional[Callable[[str, Mapping[str, str]], Optional[VerifiedMcpCaller]]] = None,
) -> VerifiedMcpCaller:
    """Verify caller credentials on a bundled ``mcp-tools`` server (BOSSAPP-1532).

    Accepts:
      1. Custom verifier hook (for tests or pluggable auth).
      2. Configured service-to-service bearer secret ``BOSS_MCP_TOOLS_TOKEN`` (constant-time).
      3. Active MCP gateway run token (``boss_mcpgw_<hex>``).
      4. BOSS service-account / personal API key or EdDSA/DPoP run token verified via
         ``boss_engine.identity.authn``.

    Refuses missing credentials with HTTP 401 and invalid/revoked credentials with HTTP 403.
    """
    token = _extract_bearer(headers)
    if not token:
        raise McpAuthError(
            401,
            "unauthenticated",
            "MCP caller authentication required: present a Bearer run token, service-account key, "
            "or BOSS_MCP_TOOLS_TOKEN.",
        )

    if verifier is not None:
        custom = verifier(token, headers)
        if custom is not None:
            return custom

    configured = (os.environ.get(MCP_TOOLS_TOKEN_ENV) or "").strip()
    if configured and hmac.compare_digest(token.encode("utf-8"), configured.encode("utf-8")):
        return VerifiedMcpCaller(
            kind="service_token",
            principal_id="svc:mcp-tools",
            permissions=frozenset({"*"}),
        )

    run_caller = _verify_gateway_run_token(token)
    if run_caller is not None:
        return run_caller

    identity_caller = _verify_identity_transport(
        headers, method=method, path=path, client_ip=client_ip
    )
    if identity_caller is not None:
        return identity_caller

    raise McpAuthError(
        403,
        "invalid_credentials",
        "MCP caller credentials were rejected.",
    )


#: The provenance sources only BOSS's own seed writes (mcp_registry: register/ensure with
#: ``_seed``; any other caller's claim of them is rewritten on the way in).
SEEDED_SOURCES = frozenset({"builtin", "builtin_edited"})


def _provenance(server: Mapping[str, Any]) -> dict[str, Any]:
    raw = server.get("provenance") if isinstance(server, Mapping) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            raw = {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def is_seeded_row(server: Mapping[str, Any]) -> bool:
    """Is this MCP server ROW one BOSS itself seeded, still at the address it seeded? A built-in
    a person re-pointed ("builtin_edited" at another URL) is theirs now; one whose only edit was
    the Reviewed tick keeps its seeded address and stays first-party."""
    prov = _provenance(server)
    source = str(prov.get("source") or "")
    url = str((server or {}).get("url") or "").strip()
    if source == "builtin":
        return True
    return source == "builtin_edited" and url == str(prov.get("seeded_url") or "").strip()


def seeded_row_headers(
    server: Mapping[str, Any],
    headers: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """THE ONE PLACE BOSS's service token is attached to an outgoing MCP request (R5-2).

    Bound to the ROW, not the URL: only a server row BOSS seeded (``is_seeded_row``) at one of
    mcp-tools' own listeners (``is_bundled_mcp_tools_url``) gets ``BOSS_MCP_TOOLS_TOKEN``. A URL a
    person typed — Test connection, a probe before saving, a registration — has no seeded row and
    never carries it. mcp_registry.auth_headers and call_tool_unattended are the callers.

    ALWAYS IN X-Boss-Mcp-Token, NEVER IN Authorization (#514 re-review). Authorization belongs to
    the tool's own key: web-intel reads its search provider's key from the bearer, so BOSS's token
    in Authorization went to Exa as an API key on every install with no search key set."""
    out = {k: v for k, v in (headers or {}).items() if k.lower() != MCP_TOOLS_TOKEN_HEADER.lower()}
    if not is_seeded_row(server) or not is_bundled_mcp_tools_url(str(server.get("url") or "")):
        return out
    token = (os.environ.get(MCP_TOOLS_TOKEN_ENV) or "").strip()
    if token:
        out[MCP_TOOLS_TOKEN_HEADER] = token
    return out


#: Every internal service-to-service token a process may hold (internal_tokens.INTERNAL_TOKENS and
#: the name kg-mcp reads its own under). None of them is ever a tool's key.
_INTERNAL_TOKEN_ENVS = (MCP_TOOLS_TOKEN_ENV, "BOSS_KG_MCP_HTTP_TOKEN", "BOSS_MCP_HTTP_TOKEN")


def is_internal_service_token(value: Optional[str]) -> bool:
    """Is ``value`` one of BOSS's internal service tokens (constant-time)? A tool server that reads
    a provider key from its request treats such a value as NO key: BOSS's own sign-in is never
    forwarded to an outside host, whatever header it arrived in."""
    presented = str(value or "").strip()
    if not presented:
        return False
    if presented.lower().startswith("bearer "):
        presented = presented[7:].strip()
    found = False
    for env in _INTERNAL_TOKEN_ENVS:
        known = _secret_env_get(env)
        if known and hmac.compare_digest(presented.encode("utf-8"), known.encode("utf-8")):
            found = True
    return found


def _bundled_hosts() -> frozenset[str]:
    # BOSS_MCP_TOOLS_HOST names the host for a BOSS run outside compose (bootstrap.MCP_TOOLS_HOST);
    # the built-in servers are registered at that host, so it is first-party too.
    configured = (os.environ.get("BOSS_MCP_TOOLS_HOST") or "").strip().lower()
    hosts = {"mcp-tools", "127.0.0.1", "localhost", "::1"}
    if configured:
        hosts.add(configured)
    return frozenset(hosts)


def bundled_mcp_tools_ports() -> frozenset[int]:
    """Every port the mcp-tools service listens on (tools/mcp_tools_mux.SERVERS): the four
    built-ins (BOSS_MCP_TOOLS_PORTS) and the AML / DQ samples (BOSS_MCP_AML_PORT / _DQ_PORT)."""
    from ..bootstrap import mcp_tools_ports

    ports = set(mcp_tools_ports())
    for env, default in (("BOSS_MCP_AML_PORT", 8773), ("BOSS_MCP_DQ_PORT", 8774)):
        try:
            ports.add(int((os.environ.get(env) or "").strip() or default))
        except ValueError:
            ports.add(default)
    return frozenset(ports)


def _host_port(url: str) -> tuple[str, Optional[int]]:
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or ({"http": 80, "https": 443}.get(parsed.scheme or ""))
    except ValueError:
        port = None
    return host, port


def is_bundled_mcp_tools_url(url: str) -> bool:
    """Is this URL one of BOSS's own bundled mcp-tools servers (which take BOSS_MCP_TOOLS_TOKEN)?
    Host AND port: the token never goes to another listener on the same host (a user's own server
    at 127.0.0.1:<other port>)."""
    host, port = _host_port(url)
    return bool(host) and host in _bundled_hosts() and port in bundled_mcp_tools_ports()


#: Compose services that are BOSS's own internals, never a person's MCP server.
INTERNAL_MCP_HOSTS = frozenset({"mcp-tools", "kg-mcp"})


def internal_host_problem_in_body(body: Mapping[str, Any], *_request: Any) -> Optional[str]:
    """The internal-host refusal for a request body's ``url`` (the API's before-step-up check on
    every route that contacts or saves a person-supplied MCP URL)."""
    url = body.get("url") if isinstance(body, Mapping) else None
    return internal_mcp_host_problem(str(url)) if isinstance(url, str) and url.strip() else None


def internal_mcp_host_problem(url: str) -> Optional[str]:
    """Why a person may not register (or re-point) an MCP server at ``url``, or None. BOSS's own
    tool hosts (mcp-tools, kg-mcp, BOSS_MCP_TOOLS_HOST) and the loopback listeners of mcp-tools'
    ports are first-party: BOSS presents its service token there, so a server a person points
    at them would be handed BOSS's sign-in. The built-ins are seeded by BOSS itself."""
    host, port = _host_port(url)
    if not host:
        return None
    configured = (os.environ.get("BOSS_MCP_TOOLS_HOST") or "").strip().lower()
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if host in INTERNAL_MCP_HOSTS or (configured and host == configured) or (
            loopback and port in bundled_mcp_tools_ports()):
        return (f"{host}{f':{port}' if port else ''} is one of BOSS's own built-in tool servers; "
                "it cannot be added as your own MCP server. Use the built-in server already in "
                "Skills & MCP, or point this at your server's own address.")
    return None


def missing_mcp_tools_token() -> bool:
    """mcp-tools requires a caller credential and this process has no BOSS_MCP_TOOLS_TOKEN to
    present: every call BOSS itself makes to a built-in server is refused (HTTP 401)."""
    return mcp_tools_auth_required() and not (os.environ.get(MCP_TOOLS_TOKEN_ENV) or "").strip()


class McpToolsAuthMiddleware:
    """ASGI middleware enforcing caller authentication on bundled ``mcp-tools`` FastAPI apps."""

    def __init__(
        self,
        app: Any,
        *,
        verifier: Optional[Callable[[str, Mapping[str, str]], Optional[VerifiedMcpCaller]]] = None,
    ) -> None:
        self.app = app
        self._verifier = verifier
        self._boss_mcp_auth_wrapped = True

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        # Health probes return liveness without exposing tools or invoking handlers.
        if method == "GET" and path in ("/health", "/healthz"):
            await self.app(scope, receive, send)
            return
        if not mcp_tools_auth_required():
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers") or []
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in raw_headers
        }
        client = scope.get("client")
        client_ip = str(client[0]) if client else None
        try:
            caller = verify_mcp_tools_caller(
                headers,
                method=method,
                path=path,
                client_ip=client_ip,
                verifier=self._verifier,
            )
        except McpAuthError as exc:
            body = json.dumps({"error": exc.code, "detail": exc.detail}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": exc.status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return

        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["mcp_caller"] = caller
        await self.app(scope, receive, send)


def install_mcp_tools_auth(
    app: Any,
    *,
    verifier: Optional[Callable[[str, Mapping[str, str]], Optional[VerifiedMcpCaller]]] = None,
) -> Any:
    """Install caller-auth middleware on a FastAPI/Starlette app (idempotent)."""
    if getattr(app, "_boss_mcp_auth_installed", False):
        return app
    app.add_middleware(McpToolsAuthMiddleware, verifier=verifier)
    app._boss_mcp_auth_installed = True
    return app


def wrap_mcp_tools_app(
    app: Any,
    *,
    verifier: Optional[Callable[[str, Mapping[str, str]], Optional[VerifiedMcpCaller]]] = None,
) -> Any:
    """Wrap any ASGI app with caller-auth middleware (idempotent)."""
    if getattr(app, "_boss_mcp_auth_wrapped", False) or getattr(app, "_boss_mcp_auth_installed", False):
        return app
    return McpToolsAuthMiddleware(app, verifier=verifier)


# ── Engine-only MCP session scoping ──────────────────────────────────────────────────────────


def extract_caller_permissions(auth: Any) -> Optional[frozenset[str]]:
    """Extract the caller's declared permission set from an AuthContext / VerifiedMcpCaller."""
    if auth is None:
        return None
    for attr in ("effective_permissions", "permissions", "scopes"):
        val = getattr(auth, attr, None)
        if val is not None:
            if isinstance(val, str):
                items = [p.strip() for p in val.split() if p.strip()]
                return frozenset(items)
            if isinstance(val, (set, frozenset, list, tuple)):
                return frozenset(str(p).strip() for p in val if str(p).strip())
    principal = getattr(auth, "principal", None)
    if principal is not None:
        for attr in ("permissions", "scopes"):
            val = getattr(principal, attr, None)
            if val is not None and isinstance(val, (set, frozenset, list, tuple)):
                return frozenset(str(p).strip() for p in val if str(p).strip())
    return None


def extract_caller_org_id(auth: Any) -> Optional[str]:
    if auth is None:
        return None
    org_id = getattr(auth, "org_id", None)
    if org_id:
        return str(org_id)
    principal = getattr(auth, "principal", None)
    if principal is not None and getattr(principal, "org_id", None):
        return str(principal.org_id)
    return None


def extract_caller_project_ids(auth: Any) -> frozenset[str]:
    if auth is None:
        return frozenset()
    out: set[str] = set()
    for obj in (auth, getattr(auth, "principal", None)):
        if obj is None:
            continue
        single = getattr(obj, "project_id", None)
        if single:
            out.add(str(single))
        many = getattr(obj, "project_ids", None)
        if many and isinstance(many, (set, frozenset, list, tuple)):
            out.update(str(p) for p in many if p)
    return frozenset(out)


def permission_granted(required: str, granted: Collection[str]) -> bool:
    """True when ``required`` (e.g. ``code_task:create``) is covered by ``granted``."""
    req = str(required or "").strip()
    if not req:
        return False
    for perm in granted:
        p = str(perm or "").strip()
        if not p:
            continue
        if p == "*" or p == req:
            return True
        if p.endswith(":*") and req.startswith(p[:-1]):
            return True
        if "*" in p and fnmatch.fnmatchcase(req, p):
            return True
    return False


def check_engine_session_scope(
    auth: Any,
    *,
    required_permission: Optional[str],
    project_id: str,
    org_id: Optional[str] = None,
    allowed_permissions: Optional[Collection[str]] = None,
    require_caller_scope: bool = False,
) -> Optional[str]:
    """Return None if the caller is permitted to execute this tool in this session, else an error."""
    caller_org = extract_caller_org_id(auth)
    if org_id and caller_org and caller_org != org_id:
        return (
            f"caller organisation {caller_org!r} is not permitted to access session "
            f"organisation {org_id!r}"
        )

    caller_projects = extract_caller_project_ids(auth)
    if caller_projects and project_id and project_id not in caller_projects:
        return (
            f"caller is not permitted to access project {project_id!r}"
        )

    # Effective permission ceiling = intersection of session allowed_permissions and caller's own permissions.
    caller_perms = extract_caller_permissions(auth)
    session_perms = (
        frozenset(str(p).strip() for p in allowed_permissions if str(p).strip())
        if allowed_permissions is not None
        else None
    )

    if require_caller_scope and auth is None and session_perms is None:
        return (
            "engine-only MCP session requires a verified caller identity or explicit "
            "allowed_permissions scope"
        )

    if required_permission:
        if session_perms is not None and not permission_granted(required_permission, session_perms):
            return (
                f"permission denied: caller session does not hold {required_permission!r}"
            )
        if caller_perms is not None and not permission_granted(required_permission, caller_perms):
            return (
                f"permission denied: caller does not hold {required_permission!r}"
            )
    return None


# ── Org-level MCP server URL allowlist ───────────────────────────────────────────────────────


def normalize_allowlist_patterns(patterns: Optional[Sequence[str]]) -> list[str]:
    """Validate and canonicalise org-level MCP URL allowlist patterns."""
    if patterns is None:
        return []
    if isinstance(patterns, str):
        raw_items: Sequence[Any] = [p.strip() for p in patterns.split(",") if p.strip()]
    elif isinstance(patterns, (list, tuple, set, frozenset)):
        raw_items = list(patterns)
    else:
        raise ValueError("MCP URL allowlist patterns must be a list of URL/host patterns.")

    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError("Each MCP URL allowlist pattern must be a string.")
        clean = item.strip()
        if not clean or any(ch in clean for ch in (" ", "\t", "\r", "\n")):
            raise ValueError(f"Invalid MCP URL allowlist pattern: {item!r}.")
        if "://" in clean:
            parsed = urlparse(clean)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError(
                    f"MCP URL allowlist pattern {item!r} must use http:// or https:// with a host."
                )
            host_part = (parsed.hostname or "").lower().rstrip(".")
            if not host_part:
                raise ValueError(f"MCP URL allowlist pattern {item!r} has no host.")
            port_suffix = f":{parsed.port}" if parsed.port else ""
            path = parsed.path or ""
            normalized = f"{parsed.scheme.lower()}://{host_part}{port_suffix}{path}"
        else:
            # Bare host, wildcard host (*.example.com), or host:port
            lowered = clean.lower().rstrip("/")
            if "/" in lowered or "@" in lowered:
                raise ValueError(
                    f"Bare host allowlist pattern {item!r} cannot contain paths or credentials; "
                    "include https:// or http:// for URL prefix patterns."
                )
            normalized = lowered
        if normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


def env_url_allowlist() -> list[str]:
    raw = (os.environ.get(MCP_URL_ALLOWLIST_ENV) or "").strip()
    if not raw:
        return []
    return normalize_allowlist_patterns(raw)


def mcp_destination_allowed(url: str, patterns: Sequence[str] = ()) -> bool:
    """May an MCP call reach ``url`` although it is a loopback/private/link-local address
    (outbound_guard, audit C-03)? Yes for BOSS's own built-in tool servers, and for a URL the
    operator listed explicitly: ``BOSS_MCP_URL_ALLOWLIST`` or the org's MCP URL allowlist
    (``patterns``, mcp_registry.mcp_allow_patterns). E.g. ``http://host.docker.internal:8001``.
    ``BOSS_OUTBOUND_ALLOW_PRIVATE`` is read by the guard itself. Cloud metadata is never
    reachable whatever this says."""
    if internal_mcp_host_problem(url) is not None:
        return True
    listed = [*env_url_allowlist(), *[str(p) for p in patterns if isinstance(p, str)]]
    return bool(listed) and url_matches_allowlist(url, listed)


def _host_pattern_matches(host: str, pattern_host: str) -> bool:
    host = host.lower().rstrip(".")
    pattern_host = pattern_host.lower().rstrip(".")
    if pattern_host.startswith("*."):
        suffix = pattern_host[1:]  # ".example.com"
        return host.endswith(suffix) and host != pattern_host[2:]
    return host == pattern_host


def _effective_port(scheme: str, port: Optional[int]) -> int:
    if port is not None:
        return int(port)
    return 443 if scheme == "https" else 80


def url_matches_allowlist(url: str, patterns: Sequence[str]) -> bool:
    """True when ``url`` matches at least one pattern in ``patterns``."""
    parsed = urlparse(str(url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return False
    try:
        url_port = _effective_port(scheme, parsed.port)
    except ValueError:
        return False
    url_path = parsed.path or "/"

    for raw_pattern in patterns:
        pat = str(raw_pattern or "").strip()
        if not pat:
            continue
        if "://" in pat:
            pp = urlparse(pat)
            p_scheme = (pp.scheme or "").lower()
            p_host = (pp.hostname or "").lower().rstrip(".")
            if not p_host or scheme != p_scheme:
                continue
            try:
                p_port = pp.port
            except ValueError:
                continue
            if p_port is not None and url_port != int(p_port):
                continue
            if p_port is None and parsed.port is not None and url_port != _effective_port(p_scheme, None):
                continue
            if not _host_pattern_matches(host, p_host):
                continue
            p_path = pp.path or ""
            if not p_path or p_path == "/":
                return True
            norm_p = p_path.rstrip("/")
            if url_path == norm_p or url_path.startswith(norm_p + "/"):
                return True
        else:
            # Bare host / *.domain / host:port
            lowered = pat.lower().rstrip(".")
            p_host = lowered
            p_port: Optional[int] = None
            if lowered.count(":") == 1:
                h_part, _, port_part = lowered.partition(":")
                if port_part.isdigit():
                    p_host = h_part
                    p_port = int(port_part)
            # Bare host patterns default to https unless the host is an explicit local/internal name
            # or a port was specified on a local service (prevent accidental http downgrade on public domains).
            if p_port is not None:
                if url_port != p_port:
                    continue
            elif scheme != "https":
                continue
            if _host_pattern_matches(host, p_host):
                return True
    return False
