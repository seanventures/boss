from __future__ import annotations

import hashlib
import itertools
import json
import threading
import time
from typing import Any, Optional

import httpx

from ..config import Settings
from . import outbound_proxy

#: MCP REVISIONS BOSS's client speaks (AP-P5, D10: all three for twelve months).
#:   2026-07-28  MODERN: stateless. No initialize, no session; every request carries its version,
#:               client info and capabilities in `_meta` (and the MCP-Protocol-Version, Mcp-Method,
#:               Mcp-Name headers); long-running calls come back as `io.modelcontextprotocol/tasks`
#:               handles; a server that needs input answers `resultType: "input_required"`.
#:   2025-11-25, 2025-06-18, 2024-11-05  LEGACY: an `initialize` handshake and a session.
#: A server's era is probed ONCE per server and credential with `server/discover` (the
#: spec's dual-era probe) and cached; a legacy server answers the probe with an error, a 4xx
#: or nothing it recognises, and BOSS initializes exactly as it always did.
MODERN_PROTOCOL_VERSION = "2026-07-28"
MODERN_PROTOCOL_VERSIONS = (MODERN_PROTOCOL_VERSION,)
LEGACY_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2024-11-05")
#: What BOSS asks for first in a legacy handshake, and what it falls back to last.
PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSIONS[0]
FALLBACK_PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSIONS[-1]

#: The extension BOSS declares on every modern request: long-running tool calls may come back
#: as task handles. BOSS declares NO elicitation, sampling or roots capability (Roots and
#: Sampling are deprecated in 2026-07-28; nothing here answers a person's form), so a
#: conformant server never asks it for them.
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
CLIENT_INFO = {"name": "boss", "version": "1.0.0"}
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
#: JSON-RPC code of UnsupportedProtocolVersionError (2026-07-28).
UNSUPPORTED_PROTOCOL_VERSION = -32022

#: How long a server's session is reused before BOSS initializes again.
SESSION_TTL_SECONDS = 600
#: How long a server's probed era is trusted before BOSS probes again.
ERA_TTL_SECONDS = 3600

#: How long a TCP/TLS connect may take, whatever the read budget (a dead host fails fast).
CONNECT_TIMEOUT_SECONDS = 10.0
#: tools/list pages followed before BOSS stops asking (a server that paginates forever). Kept
#: small: the catalogue is listed while an agent is being offered its tools (ent review #5).
MAX_TOOL_PAGES = 20
#: A task's suggested polling interval is honoured within these bounds (seconds).
MIN_POLL_SECONDS = 0.05
MAX_POLL_SECONDS = 5.0
TASK_TERMINAL = ("completed", "failed", "cancelled")


class MCPError(RuntimeError):
    """The server answered, and the answer was an error — said in its own words. `code` and
    `data` are the JSON-RPC error's, when it had them."""

    def __init__(self, message: str = "", *, code: Optional[int] = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class MCPToolError(MCPError):
    """tools/call ran and the tool reported failure (`isError`), or its task failed."""


class MCPInputRequired(MCPError):
    """A 2026-07-28 server needs input BOSS's client cannot give by itself: an
    `InputRequiredResult` to a tools/call, or a task waiting in `input_required`.

    `input_requests` is the server's InputRequests map (key -> {method, params}); `request_state`
    the opaque state to echo on a retry of the original call; `task_id` the task waiting (None
    when the call itself asked). The caller surfaces it to a person; it is never answered here."""

    def __init__(self, message: str, *, input_requests: Optional[dict] = None,
                 request_state: Optional[str] = None, task_id: Optional[str] = None):
        super().__init__(message)
        self.input_requests = dict(input_requests or {})
        self.request_state = request_state
        self.task_id = task_id


class MCPTimeout(MCPError):
    """tools/call did not answer within the client's call timeout. The server was reached, so
    this is not an unreachable server; the call was cancelled (notifications/cancelled). The
    words keep "timed out": durable_operations reads that as an unknown outcome. NEVER RETRIED
    (`retryable` False on the class, read by skill_runtime): the call may have run. The message
    names no tool or host, so nothing in it can read as a "did not run" mark; `outcome` says
    the same thing structurally."""

    retryable = False
    outcome = "unknown_outcome"

    def __init__(self, tool: str, seconds: float):
        super().__init__(
            f"The tool did not answer within {int(seconds)}s (timed out); BOSS cancelled the "
            "call and does not know whether it ran. The server is reachable: if this tool is "
            "slow by design, raise BOSS_MCP_CALL_TIMEOUT (seconds) on the install, otherwise "
            "check the server's logs.")
        self.tool = tool
        self.seconds = seconds


class MCPCallFailed(MCPError):
    """A call that failed on the way (the network, TLS, the proxy, an HTTP status), said in
    plain words with the next step (:func:`describe_failure`). `retryable` is False when the
    same call would fail the same way (a 4xx, a TLS or name failure), so the skill runtime does
    not spend a second attempt on it."""

    def __init__(self, message: str, *, status: Optional[int] = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _where(url: str) -> tuple[str, str]:
    from urllib.parse import urlsplit

    parts = urlsplit(str(url or ""))
    host = parts.hostname or "the server"
    try:
        port = parts.port
    except ValueError:
        port = None
    return host, (f"{host}:{port}" if port else host)


def describe_failure(error: BaseException, url: str = "") -> str:
    """An MCP failure as an operator or an agent reads it: what happened, in words, and the next
    step. The words keep the marks other code reads (the HTTP status first; "timed out",
    "connection refused", "could not connect"), so nothing that classifies failures changes."""
    if isinstance(error, MCPError):
        return str(error)
    request_url = url
    try:
        request_url = url or str(error.request.url)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    host, hostport = _where(request_url)
    detail = str(error)
    lowered = detail.lower()
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        status = f"{code} {error.response.reason_phrase}".strip()
        if code == 401:
            from .mcp_auth import MCP_TOOLS_TOKEN_ENV, is_bundled_mcp_tools_url, missing_mcp_tools_token

            try:
                sent_auth = bool({"authorization", "x-boss-mcp-token"}
                                 & {k.lower() for k in error.request.headers})
            except Exception:  # noqa: BLE001
                sent_auth = False
            if (not sent_auth and is_bundled_mcp_tools_url(request_url)
                    and missing_mcp_tools_token()):
                # NOT "Token rejected": the install never gave BOSS the token its own built-in
                # servers require (BOSSAPP-1532). Name the variable and the fix.
                from .internal_tokens import missing_message

                return f"{status}: {host} refused BOSS's sign-in. {missing_message(MCP_TOOLS_TOKEN_ENV)}"
            return (f"{status}: {host} refused BOSS's sign-in. Next: check the server's token in "
                    "Skills & MCP (or sign in again if it uses OAuth).")
        if code == 403:
            return (f"{status}: {host} accepted the sign-in but does not allow this. Next: give "
                    "the token the scope or permission this tool needs.")
        if code in (404, 405):
            from urllib.parse import urlsplit

            path = urlsplit(request_url).path or "/"
            return (f"{status}: nothing at {hostport}{path} answers MCP. Next: check the URL; "
                    "servers usually answer at /mcp (Streamable HTTP) or /sse (HTTP+SSE).")
        if code == 407:
            return (f"{status}: the company proxy wants a login. Next: run a local "
                    "authenticating proxy (cntlm, px) and point BOSS_UPSTREAM_PROXY at it "
                    "(docs/community/ENTERPRISE_NETWORK.md).")
        if code == 429:
            return f"{status}: {host} is rate limiting BOSS. Next: try again later."
        if code >= 500:
            # No host or path here: an ambiguous failure's words must not carry anything that
            # reads as a "did not run" mark (durable_operations).
            return f"{status}: the server failed while answering. Next: check its own logs."
        return f"{status}: {host} refused the request."
    from .mcp_stdio_supervisor import StdioUnavailable

    if isinstance(error, StdioUnavailable):
        return detail
    if isinstance(error, httpx.ProxyError):
        return (f"The company proxy would not connect BOSS to {hostport} ({detail}; could not "
                f"connect). Next: if {host} is internal, add it to BOSS_UPSTREAM_NO_PROXY; "
                "otherwise ask IT to allow it through the proxy.")
    if isinstance(error, httpx.ConnectTimeout):
        return (f"{hostport} did not accept a connection in time (could not connect). Next: "
                "check that it is up and that no firewall or egress rule blocks BOSS.")
    if isinstance(error, httpx.ConnectError):
        if "certificate" in lowered or "ssl" in lowered or "tls" in lowered:
            return (f"BOSS does not trust the TLS certificate {host} presented (could not "
                    "connect). Next: behind a TLS-inspecting gateway, or for a server with its "
                    "own CA, set BOSS_EXTRA_CA_FILE to that root CA "
                    "(docs/community/ENTERPRISE_NETWORK.md).")
        if any(mark in lowered for mark in ("nodename", "name or service", "name resolution",
                                            "getaddrinfo", "no address associated")):
            return (f"BOSS cannot resolve the name {host} (could not connect). Next: check the "
                    "spelling; an internal name needs the company DNS, and BOSS_UPSTREAM_NO_PROXY "
                    "if it must not go through the proxy.")
        if "refused" in lowered:
            return (f"Nothing is listening at {hostport} (connection refused). Next: start the "
                    "server; inside BOSS's containers localhost is the container itself, so use "
                    "host.docker.internal or the machine's address.")
        return f"BOSS could not connect to {hostport} ({detail})."
    if isinstance(error, httpx.TimeoutException):
        return "The server did not answer in time (timed out)."
    if isinstance(error, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)):
        return ("The server dropped the connection before it answered (connection reset). "
                "Next: check the server's logs; a proxy that does not pass streams can do this.")
    return f"{type(error).__name__}: {detail}"


def failed_call(error: BaseException, url: str = "") -> BaseException:
    """`error` as the MCPError a caller raises: an MCPError as it is, anything from the way
    (httpx) as MCPCallFailed in words. A timeout is never retried blind (unknown outcome)."""
    if isinstance(error, MCPError) or not isinstance(error, httpx.HTTPError):
        return error  # already words (a refusal, a sign-in to reconnect) or not from the way
    status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
    words = describe_failure(error, url)
    # RETRIED ONLY WHEN THE CALL CERTAINLY DID NOT RUN AND MAY WORK NEXT TIME: nothing was
    # listening or the connect timed out, or the server said 429/503. A 4xx, TLS or name
    # failure fails the same way again; a timeout, a reset or another 5xx may have run.
    transient = (isinstance(error, httpx.ConnectTimeout)
                 or (isinstance(error, httpx.ConnectError) and "connection refused" in words)
                 or status in (429, 503))
    failed = MCPCallFailed(words, status=status, retryable=transient)
    if (isinstance(error, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout,
                           httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError))
            or (status is not None and status >= 500 and status != 503)):
        failed.outcome = "unknown_outcome"  # type: ignore[attr-defined]
    return failed


def _tool_error(result: dict, texts: list[str]) -> MCPToolError:
    """The error a tool reported, keeping a workflow step's `retryable(after=N)` / `fatal(…)`
    (step_attempt, BOSSAPP-1520) — from its structured content or the first words of its text.

    A tool that said either is the STEP's to retry, on the step's policy: `retryable = False`
    stops the skill runtime retrying it on the spot (skill_runtime.invoke), which would defeat
    the wait the tool asked for."""
    from .step_attempt import from_output, from_text

    said = ("\n".join(texts) or "the tool reported an error")[:2000]
    signal = from_output(result.get("structuredContent")) or from_text(said)
    error = MCPToolError(signal.render() if signal is not None and not from_text(said)
                         else said)
    if signal is not None:
        error.retryable = False  # type: ignore[attr-defined]
    return error


def default_call_timeout() -> float:
    """BOSS_MCP_CALL_TIMEOUT (seconds), default 120 — the stdio bridge's own call timeout."""
    import os

    try:
        return max(1.0, float(os.environ.get("BOSS_MCP_CALL_TIMEOUT") or 120))
    except ValueError:
        return 120.0


class MCPTaskPending(MCPError):
    """A task did not reach a terminal status within the client's wait. `task_id` is the durable
    handle: `MCPClient.get_task` / `cancel_task` reach it later."""

    def __init__(self, message: str, *, task_id: str, status: str):
        super().__init__(message)
        self.task_id = task_id
        self.status = status


class _Session:
    __slots__ = ("session_id", "version", "expires")

    def __init__(self, session_id: Optional[str], version: str):
        self.session_id = session_id
        self.version = version
        self.expires = time.monotonic() + SESSION_TTL_SECONDS


class _Era:
    """What a server speaks: modern (stateless, `version`), legacy (initialize), or the
    2024-11-05 HTTP+SSE transport (`sse`: a GET stream that names where to POST)."""
    __slots__ = ("modern", "version", "expires", "sse")

    def __init__(self, modern: bool, version: Optional[str], sse: bool = False):
        self.modern = modern
        self.version = version
        self.sse = sse
        self.expires = time.monotonic() + ERA_TTL_SECONDS


_SESSIONS: dict[str, _Session] = {}
_ERAS: dict[str, _Era] = {}
_LOCK = threading.Lock()
_IDS = itertools.count(1)


def _session_key(url: str, headers: Optional[dict]) -> str:
    """One session per server AND credential: two tokens for one URL are two clients."""
    material = json.dumps(sorted((headers or {}).items()))
    return url + "#" + hashlib.sha256(material.encode()).hexdigest()[:16]


def forget_sessions() -> None:
    """Drop every cached session and probed era (tests; a server re-pointed elsewhere)."""
    with _LOCK:
        _SESSIONS.clear()
        _ERAS.clear()


def _next_id() -> int:
    return next(_IDS)


def _sse_messages(body: str) -> list[Any]:
    """The JSON payloads of an SSE stream's `message` events, in order."""
    out: list[Any] = []
    event, data = "message", []
    for raw in body.splitlines() + [""]:
        line = raw.rstrip("\r")
        if not line:
            if data and event == "message":
                try:
                    out.append(json.loads("\n".join(data)))
                except ValueError:
                    pass
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value or "message"
        elif field == "data":
            data.append(value)
    return out


def _sse_events(lines: Any) -> Any:
    """(event, data) for each event of a live SSE stream, as its lines arrive."""
    event, data = "message", []
    for raw in lines:
        line = str(raw).rstrip("\r")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value or "message"
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


def _message_for(resp: httpx.Response, rid: Any) -> Any:
    """The JSON-RPC message answering `rid` (plain JSON or an SSE stream), or None."""
    kind = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if kind == "text/event-stream":
        messages = _sse_messages(resp.text)
        data = next((m for m in messages if isinstance(m, dict) and m.get("id") == rid), None)
        if data is None:
            data = next((m for m in messages
                         if isinstance(m, dict) and ("result" in m or "error" in m)), None)
        return data
    if not resp.content:
        return {}
    return resp.json()


def allowing(client: Any, patterns: Any) -> Any:
    """Give ``client`` the caller's MCP URL allowlist (the org's patterns) for its SSRF guard, and
    return it. An attribute, not a constructor argument, so a stand-in client still works."""
    try:
        client.allow_patterns = [str(p) for p in (patterns or []) if isinstance(p, str)]
    except (AttributeError, TypeError):
        pass
    return client


class MCPClient:
    """A synchronous MCP client over HTTP: Streamable HTTP, and plain JSON-RPC for older servers.

    WHY IT GREW. It POSTed JSON with `Accept: application/json` only, never sent an
    `Mcp-Session-Id`, could not read an SSE answer and took no auth — so it could not talk to a
    single hosted MCP server (GitHub, Linear, Sentry, Context7, Exa: every one speaks Streamable
    HTTP and most want a bearer header). It now:

    * accepts `application/json` and `text/event-stream`, and reads the first `message` event
      that answers its request id;
    * probes each server once (per credential) with `server/discover` to learn its ERA:
      - modern (2026-07-28): stateless — no initialize, no session; every request carries its
        `_meta` (version, client info, capabilities: the tasks extension only) and the
        MCP-Protocol-Version / Mcp-Method / Mcp-Name headers. A tools/call answered with a TASK
        handle is polled (`tasks/get`, at the server's pollIntervalMs) to its end; one answered
        `input_required` raises MCPInputRequired (BOSS never fills a person's form itself), except
        a bare `requestState`, which is echoed once on a retry as the spec allows;
      - legacy (2025-11-25, 2025-06-18, 2024-11-05): initializes once per server and credential,
        keeps the `Mcp-Session-Id` the server returns and sends it (with `MCP-Protocol-Version`)
        on every later call, for ten minutes; a server that forgot the session (404) is
        initialized again once;
    * takes `headers` (the server's auth, resolved by mcp_registry at call time — never stored
      here beyond the session key's hash).

    A server that answers only plain JSON and has no sessions — BOSS's own tools — still works:
    every one of those steps is optional on the server's side.
    """

    def __init__(self, settings: Settings, timeout: float = 20.0,
                 task_timeout: Optional[float] = None, call_timeout: Optional[float] = None,
                 allow_patterns: Optional[list[str]] = None):
        self.settings = settings
        #: The caller's MCP URL allowlist (the org's patterns, mcp_registry.mcp_allow_patterns):
        #: what may reach a loopback/private server besides BOSS_OUTBOUND_ALLOW_PRIVATE and
        #: BOSS_MCP_URL_ALLOWLIST (outbound_guard, audit C-03).
        self.allow_patterns = list(allow_patterns or [])
        self.timeout = timeout
        #: How long call_tool waits for a task to finish before raising MCPTaskPending.
        self.task_timeout = float(task_timeout if task_timeout is not None else timeout)
        #: How long one tools/call may run before BOSS gives up and cancels it. A tool call is
        #: real work (a query, a build, a crawl), not a handshake: `timeout` stays for connect,
        #: initialize and tools/list.
        self.call_timeout = float(call_timeout if call_timeout is not None
                                  else default_call_timeout())
        #: The tools/call in flight on this thread: its read timeout and JSON-RPC id, so a call
        #: that times out can be cancelled by id.
        self._calling = threading.local()

    # ------------------------------------------------------------------ transport
    def _guard(self, url: str) -> None:
        """THE SSRF GUARD (outbound_guard, audit C-03), before every request to a server. A
        loopback/private/link-local server is reached only when allowed: BOSS's own built-in
        servers, BOSS_OUTBOUND_ALLOW_PRIVATE, or the MCP URL allowlist; cloud metadata never.
        httpx follows no redirect here, so the URL checked is the URL called."""
        from . import outbound_guard
        from .mcp_auth import mcp_destination_allowed

        if url.startswith("stdio://"):
            return     # BOSS's own supervisor bridges it to its loopback listener
        try:
            outbound_guard.check_url(
                url, allow=lambda u: mcp_destination_allowed(u, self.allow_patterns),
                purpose="MCP server")
        except outbound_guard.OutboundRefused as blocked:
            raise MCPCallFailed(str(blocked), retryable=False) from blocked

    def _allowed(self, url: str) -> bool:
        from .mcp_auth import mcp_destination_allowed

        return mcp_destination_allowed(url, self.allow_patterns)

    def _http_post(self, url: str, **kwargs: Any) -> httpx.Response:
        """POST to a server through the pinned guard (outbound_guard.post, #592): the address
        the guard checked is the address dialled, so a DNS-rebinding name cannot switch to a
        private or metadata address between the check and the connect."""
        from . import outbound_guard

        return outbound_guard.post(url, allow=self._allowed, purpose="MCP server", **kwargs)

    def _http_stream(self, method: str, url: str, **kwargs: Any):
        from . import outbound_guard

        return outbound_guard.stream(method, url, allow=self._allowed, purpose="MCP server",
                                     **kwargs)

    def _post(self, url: str, payload: dict, headers: Optional[dict],
              session: Optional[_Session], extra: Optional[dict] = None,
              protocol: Optional[dict] = None) -> httpx.Response:
        # No token passthrough (IDENTITY.md §7.14): an upstream server gets only its OWN stored auth,
        # never a BOSS session, key, run token, DPoP proof or egress credential.
        from boss_engine.identity.tokens import refuse_passthrough

        # BOSS's service token is never added here by URL (R5-2): it travels only in the headers
        # mcp_registry.auth_headers built for a seeded server row (mcp_auth.seeded_row_headers).
        upstream = refuse_passthrough(headers or {})
        self._guard(url)
        bridged = url.startswith("stdio://")
        if bridged:
            # A STDIO SERVER (BOSSAPP-850): the supervisor runs it in a sandboxed container and
            # bridges it to a loopback streamable-HTTP listener. Its own auth becomes the env
            # var its template names, at spawn; the bridge takes only its per-instance token.
            from .mcp_stdio_supervisor import resolve as resolve_stdio

            url, upstream = resolve_stdio(self.settings, url, upstream)
        if extra:
            # PER-CALL METADATA (BOSSAPP-873, mcp_headers_policy.call_headers): on this request
            # only, never part of the session key; refused like any header if it carries a BOSS
            # credential.
            upstream = {**upstream, **refuse_passthrough(extra)}
        sent = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json", **upstream}
        if session is not None:
            if session.session_id:
                sent["Mcp-Session-Id"] = session.session_id
            sent["MCP-Protocol-Version"] = session.version
        if protocol:
            # The modern request headers (MCP-Protocol-Version, Mcp-Method, Mcp-Name): BOSS's
            # own, set last so no stored or per-call header can impersonate them.
            sent.update(protocol)
        # THE PROXY DECISION (outbound_proxy): NO_PROXY read with its CIDR ranges, which httpx
        # ignores, so an internal server on 10.x is not sent to the company proxy.
        read = self._call_slot("timeout") if payload.get("method") == "tools/call" else None
        wait = float(read or self.timeout)
        # A bridged stdio server is BOSS's own loopback listener (resolve_stdio); every other
        # server goes through the pinned guard.
        send = httpx.post if bridged else self._http_post
        return send(url, json=payload, headers=sent,
                    timeout=httpx.Timeout(wait, connect=min(wait, CONNECT_TIMEOUT_SECONDS)),
                    **outbound_proxy.httpx_options(url))

    def _call_slot(self, name: str) -> Any:
        return getattr(self._calling, name, None)

    @staticmethod
    def _answer(resp: httpx.Response, rid: Any) -> Any:
        resp.raise_for_status()
        data = _message_for(resp, rid)
        if data is None:
            raise MCPError("the server's event stream carried no answer to the request")
        if isinstance(data, dict) and data.get("error"):
            error = data["error"]
            if isinstance(error, dict):
                raise MCPError(error.get("message") or "MCP error", code=error.get("code"),
                               data=error.get("data"))
            raise MCPError(str(error) or "MCP error")
        return data.get("result") if isinstance(data, dict) else None

    def _rpc(self, url: str, method: str, params: Optional[dict] = None, rid: Optional[int] = None,
             headers: Optional[dict] = None, session: Optional[_Session] = None,
             extra: Optional[dict] = None) -> Any:
        if rid is None and method == "tools/call":
            rid = self._call_slot("rid")
        rid = _next_id() if rid is None else rid
        resp = self._post(url, {"jsonrpc": "2.0", "id": rid, "method": method,
                                "params": params or {}}, headers, session, extra)
        return self._answer(resp, rid)

    # ------------------------------------------------------------------ era (modern / legacy)
    @staticmethod
    def _meta(version: str) -> dict:
        return {META_VERSION: version, META_CLIENT_INFO: dict(CLIENT_INFO),
                META_CLIENT_CAPABILITIES: {"extensions": {TASKS_EXTENSION: {}}}}

    @staticmethod
    def _protocol_headers(version: str, method: str, params: dict) -> dict:
        out = {"MCP-Protocol-Version": version, "Mcp-Method": method}
        name = params.get("name") if method in ("tools/call", "prompts/get") else (
            params.get("uri") if method == "resources/read" else None)
        if isinstance(name, str) and name and "\n" not in name and "\r" not in name:
            out["Mcp-Name"] = name[:200]
        return out

    def _probe(self, url: str, headers: Optional[dict]) -> tuple[_Era, bool]:
        """(era, cacheable). `server/discover` with modern `_meta`: a DiscoverResult naming a
        version BOSS speaks, or an UnsupportedProtocolVersionError listing one, is a modern
        server; anything else a legacy one. 401/403 are raised (the credential is wrong whatever
        the era); a transport failure is a legacy guess that is not cached."""
        rid = _next_id()
        try:
            resp = self._post(url, {"jsonrpc": "2.0", "id": rid, "method": "server/discover",
                                    "params": {"_meta": self._meta(MODERN_PROTOCOL_VERSION)}},
                              headers, None,
                              protocol=self._protocol_headers(MODERN_PROTOCOL_VERSION,
                                                              "server/discover", {}))
        except httpx.TransportError:
            return _Era(False, None), False
        if resp.status_code in (401, 403):
            resp.raise_for_status()
        if resp.status_code in (400, 404, 405) and self._speaks_sse(url, headers):
            # THE HTTP+SSE TRANSPORT (2024-11-05), the spec's backwards-compatibility probe: a
            # POST to the URL fails with a 4xx and a GET opens a stream whose first event names
            # the message endpoint. Many servers still ship only this (`.../sse` URLs).
            return _Era(False, None, sse=True), True
        try:
            data = _message_for(resp, rid)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return _Era(False, None), True
        result, error = data.get("result"), data.get("error")
        offered: list = []
        if isinstance(result, dict) and isinstance(result.get("supportedVersions"), list):
            offered = result["supportedVersions"]
        elif isinstance(error, dict) and error.get("code") == UNSUPPORTED_PROTOCOL_VERSION:
            supported = (error.get("data") or {}).get("supported") \
                if isinstance(error.get("data"), dict) else None
            offered = supported if isinstance(supported, list) else []
        version = next((v for v in MODERN_PROTOCOL_VERSIONS if v in offered), None)
        return _Era(version is not None, version), True

    def _era(self, url: str, headers: Optional[dict]) -> _Era:
        key = _session_key(url, headers)
        with _LOCK:
            cached = _ERAS.get(key)
            if cached is not None and cached.expires > time.monotonic():
                return cached
        era, cacheable = self._probe(url, headers)
        if cacheable:
            with _LOCK:
                _ERAS[key] = era
        return era

    def _forget_era(self, url: str, headers: Optional[dict], era: _Era) -> None:
        with _LOCK:
            _ERAS[_session_key(url, headers)] = era

    def _modern(self, url: str, version: str, method: str, params: dict,
                headers: Optional[dict], extra: Optional[dict] = None) -> Any:
        params = dict(params or {})
        meta = {**(params.get("_meta") or {}), **self._meta(version)}
        trace = {str(k).lower(): v for k, v in (extra or {}).items()}.get("traceparent")
        if trace:
            meta.setdefault("traceparent", trace)   # SEP-414: trace context rides in _meta
        params["_meta"] = meta
        rid = (self._call_slot("rid") if method == "tools/call" else None) or _next_id()
        resp = self._post(url, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                          headers, None, extra,
                          protocol=self._protocol_headers(version, method, params))
        return self._answer(resp, rid)

    # ------------------------------------------------------------------ session (legacy)
    def _initialize(self, url: str, headers: Optional[dict]) -> Optional[_Session]:
        """Open a session, or None when the server will not initialize at all (older plain
        JSON-RPC servers answer tools/list without it)."""
        last: Optional[Exception] = None
        for version in LEGACY_PROTOCOL_VERSIONS:
            try:
                resp = self._post(url, {
                    "jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {"protocolVersion": version, "capabilities": {},
                               "clientInfo": dict(CLIENT_INFO)},
                }, headers, None)
                result = self._answer(resp, 0) or {}
            except httpx.HTTPStatusError as error:
                if error.response.status_code in (401, 403):
                    raise
                last = error
                continue
            except (MCPError, ValueError) as error:
                last = error
                continue
            agreed = str((result or {}).get("protocolVersion") or version)
            session = _Session(resp.headers.get("mcp-session-id"), agreed)
            try:
                self._post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                           headers, session)
            except httpx.HTTPError:
                pass
            return session
        if isinstance(last, httpx.TransportError):
            raise last
        return None

    def _session(self, url: str, headers: Optional[dict], *, fresh: bool = False
                 ) -> Optional[_Session]:
        key = _session_key(url, headers)
        with _LOCK:
            cached = _SESSIONS.get(key)
            if cached is not None and not fresh and cached.expires > time.monotonic():
                return cached
            _SESSIONS.pop(key, None)
        session = self._initialize(url, headers)
        if session is not None:
            with _LOCK:
                _SESSIONS[key] = session
        return session

    def _legacy(self, url: str, method: str, params: dict, headers: Optional[dict],
                extra: Optional[dict] = None) -> Any:
        session = self._session(url, headers)
        try:
            return self._rpc(url, method, params, headers=headers, session=session, extra=extra)
        except httpx.HTTPStatusError as error:
            # A SESSION THE SERVER NO LONGER KNOWS answers 404 (Streamable HTTP §session
            # management). Initialize again, once.
            if error.response.status_code == 404 and session is not None and session.session_id:
                session = self._session(url, headers, fresh=True)
                return self._rpc(url, method, params, headers=headers, session=session,
                                 extra=extra)
            raise

    def _call(self, url: str, method: str, params: dict, headers: Optional[dict],
              extra: Optional[dict] = None) -> Any:
        era = self._era(url, headers)
        if era.sse:
            return self._sse_call(url, method, params, headers, extra)
        if not era.modern:
            return self._legacy(url, method, params, headers, extra)
        try:
            return self._modern(url, str(era.version), method, params, headers, extra)
        except MCPError as error:
            if error.code != UNSUPPORTED_PROTOCOL_VERSION:
                raise
            # The server dropped the version it advertised: renegotiate from its list, else
            # speak legacy to it from now on.
            supported = (error.data or {}).get("supported") if isinstance(error.data, dict) \
                else None
            version = next((v for v in MODERN_PROTOCOL_VERSIONS
                            if v in (supported or []) and v != era.version), None)
            self._forget_era(url, headers, _Era(version is not None, version))
            if version is not None:
                return self._modern(url, version, method, params, headers, extra)
            return self._legacy(url, method, params, headers, extra)

    # ------------------------------------------------------------------ HTTP+SSE (2024-11-05)
    def _upstream(self, url: str, headers: Optional[dict], extra: Optional[dict] = None
                  ) -> dict:
        from boss_engine.identity.tokens import refuse_passthrough

        upstream = refuse_passthrough(headers or {})
        if extra:
            upstream = {**upstream, **refuse_passthrough(extra)}
        return upstream

    def _speaks_sse(self, url: str, headers: Optional[dict]) -> bool:
        """Whether a GET on `url` opens an SSE stream whose first event is `endpoint`."""
        if url.startswith("stdio://"):
            return False
        self._guard(url)
        sent = {**self._upstream(url, headers), "Accept": "text/event-stream"}
        try:
            with self._http_stream("GET", url, headers=sent,
                                   timeout=httpx.Timeout(min(self.timeout, 10.0)),
                                   **outbound_proxy.httpx_options(url)) as resp:
                if resp.status_code in (401, 403):
                    resp.raise_for_status()
                kind = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if resp.status_code != 200 or kind != "text/event-stream":
                    return False
                for event, _data in _sse_events(resp.iter_lines()):
                    return event == "endpoint"
        except httpx.HTTPStatusError:
            raise
        except (httpx.HTTPError, ValueError):
            return False
        return False

    def _sse_call(self, url: str, method: str, params: dict, headers: Optional[dict],
                  extra: Optional[dict] = None, *, timeout: Optional[float] = None) -> Any:
        """One request over the HTTP+SSE transport: open the stream, read the endpoint, POST
        initialize / initialized / the request there, and read each answer from the stream.
        A session per call: nothing is held open between calls."""
        from urllib.parse import urljoin, urlsplit

        read = float(timeout or (self._call_slot("timeout") if method == "tools/call" else None)
                     or self.timeout)
        upstream = self._upstream(url, headers)
        self._guard(url)
        options = outbound_proxy.httpx_options(url)
        with self._http_stream("GET", url, headers={**upstream, "Accept": "text/event-stream"},
                               timeout=httpx.Timeout(read, connect=min(read, 10.0)),
                               **options) as stream:
            stream.raise_for_status()
            events = _sse_events(stream.iter_lines())
            endpoint = None
            for event, data in events:
                if event == "endpoint":
                    endpoint = urljoin(url, data.strip())
                    break
            if not endpoint:
                raise MCPError("the server's SSE stream never named its message endpoint")
            here, there = urlsplit(url), urlsplit(endpoint)
            if (here.scheme, here.netloc) != (there.scheme, there.netloc):
                # The server's sign-in must not follow a message endpoint to another origin.
                raise MCPError("the server's SSE stream named a message endpoint on another "
                               "host; BOSS sends its sign-in only to the server it registered")
            self._guard(endpoint)

            def post(message: dict, more: Optional[dict] = None) -> None:
                resp = self._http_post(endpoint, json=message,
                                       headers={**upstream, **(more or {}),
                                                "Content-Type": "application/json"},
                                       timeout=min(read, self.timeout), **options)
                resp.raise_for_status()

            def answer(rid: int) -> dict:
                for event, data in events:
                    if event != "message":
                        continue
                    try:
                        message = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(message, dict):
                        continue
                    if message.get("id") == rid and ("result" in message or "error" in message):
                        return message
                    if "method" in message and "id" in message:
                        # A request FROM the server: ping is answered, nothing else is offered.
                        reply = ({"result": {}} if message["method"] == "ping" else
                                 {"error": {"code": -32601, "message":
                                            f"{message['method']} is not supported by BOSS"}})
                        post({"jsonrpc": "2.0", "id": message["id"], **reply})
                raise MCPError("the server closed its SSE stream before it answered")

            init_id = _next_id()
            post({"jsonrpc": "2.0", "id": init_id, "method": "initialize",
                  "params": {"protocolVersion": FALLBACK_PROTOCOL_VERSION, "capabilities": {},
                             "clientInfo": dict(CLIENT_INFO)}})
            initialized = answer(init_id)
            if initialized.get("error"):
                error = initialized["error"] if isinstance(initialized["error"], dict) else {}
                raise MCPError(error.get("message") or "the server refused to initialize",
                               code=error.get("code"))
            post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            rid = (self._call_slot("rid") if method == "tools/call" else None) or _next_id()
            post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, extra)
            try:
                message = answer(rid)
            except (httpx.ReadTimeout, httpx.WriteTimeout):
                if method == "tools/call":
                    self._cancel_quietly(lambda note: post(note), rid)
                raise
        error = message.get("error")
        if error:
            if isinstance(error, dict):
                raise MCPError(error.get("message") or "MCP error", code=error.get("code"),
                               data=error.get("data"))
            raise MCPError(str(error))
        return message.get("result")

    @staticmethod
    def _cancel_quietly(send: Any, rid: Any) -> None:
        """Tell the server BOSS stopped waiting for request `rid` (notifications/cancelled)."""
        try:
            send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                  "params": {"requestId": rid, "reason": "BOSS stopped waiting (timeout)"}})
        except Exception:  # noqa: BLE001 — best effort: the server may be gone
            pass

    def era(self, url: str, headers: Optional[dict] = None) -> dict:
        """What the server speaks, as {"modern": bool, "version": str|None} (probed once)."""
        era = self._era(url, headers)
        return {"modern": era.modern, "version": era.version}

    # ------------------------------------------------------------------ tasks (modern)
    def _modern_only(self, url: str, headers: Optional[dict]) -> str:
        era = self._era(url, headers)
        if not era.modern:
            raise MCPError("tasks are a 2026-07-28 extension; this server speaks an older revision")
        return str(era.version)

    def get_task(self, url: str, task_id: str, headers: Optional[dict] = None) -> dict:
        """tasks/get: the task's current state (DetailedTask)."""
        version = self._modern_only(url, headers)
        return self._modern(url, version, "tasks/get", {"taskId": task_id}, headers) or {}

    def cancel_task(self, url: str, task_id: str, headers: Optional[dict] = None) -> dict:
        """tasks/cancel: cooperative — the task may still end otherwise."""
        version = self._modern_only(url, headers)
        return self._modern(url, version, "tasks/cancel", {"taskId": task_id}, headers) or {}

    def _await_task(self, url: str, task: dict, headers: Optional[dict]) -> dict:
        """Poll a task to a terminal status; its `result` (the tools/call result) when it
        completed. Raises MCPToolError (failed/cancelled), MCPInputRequired, MCPTaskPending."""
        task_id = str(task.get("taskId") or "")
        if not task_id:
            raise MCPError("the server returned a task without a taskId")
        deadline = time.monotonic() + max(0.0, self.task_timeout)
        current = task
        while True:
            status = str(current.get("status") or "working")
            if status == "completed":
                result = current.get("result")
                return result if isinstance(result, dict) else {}
            if status == "failed":
                error = current.get("error") if isinstance(current.get("error"), dict) else {}
                raise MCPToolError(str(error.get("message") or current.get("statusMessage")
                                       or "the task failed")[:2000],
                                   code=error.get("code"), data=error.get("data"))
            if status == "cancelled":
                raise MCPToolError(str(current.get("statusMessage") or "the task was cancelled"))
            if status == "input_required":
                raise MCPInputRequired(
                    str(current.get("statusMessage") or "the task waits for input"),
                    input_requests=current.get("inputRequests")
                    if isinstance(current.get("inputRequests"), dict) else {},
                    task_id=task_id)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MCPTaskPending(f"task {task_id} is still {status}", task_id=task_id,
                                     status=status)
            interval = current.get("pollIntervalMs")
            wait = (float(interval) / 1000.0) if isinstance(interval, (int, float)) else 1.0
            time.sleep(min(max(wait, MIN_POLL_SECONDS), MAX_POLL_SECONDS, remaining))
            current = self.get_task(url, task_id, headers)

    def _resolved(self, url: str, method: str, params: dict, result: Any,
                  headers: Optional[dict], extra: Optional[dict]) -> Any:
        """A modern result made final: a task awaited; an input_required with only a
        requestState retried once; one that asks for input raised."""
        if not isinstance(result, dict):
            return result
        kind = result.get("resultType")
        if kind == "input_required":
            requests = result.get("inputRequests")
            state = result.get("requestState")
            if not requests and isinstance(state, str) and state:
                retried = self._call(url, method, {**params, "requestState": state}, headers,
                                     extra)
                if isinstance(retried, dict) and retried.get("resultType") == "input_required":
                    raise MCPInputRequired(
                        "the server still needs input",
                        input_requests=retried.get("inputRequests")
                        if isinstance(retried.get("inputRequests"), dict) else {},
                        request_state=retried.get("requestState"))
                return self._resolved(url, method, params, retried, headers, extra) \
                    if isinstance(retried, dict) and retried.get("resultType") == "task" \
                    else retried
            raise MCPInputRequired("the server needs input before it can answer",
                                   input_requests=requests if isinstance(requests, dict) else {},
                                   request_state=state if isinstance(state, str) else None)
        if kind == "task":
            return self._await_task(url, result, headers)
        return result

    # ------------------------------------------------------------------ methods
    def list_tools(self, url: str, headers: Optional[dict] = None) -> list[dict]:
        tools: list[dict] = []
        cursor: Optional[str] = None
        seen = set()
        import logging

        log = logging.getLogger(__name__)
        for page in range(MAX_TOOL_PAGES):
            result = self._call(url, "tools/list", {"cursor": cursor} if cursor else {},
                                headers) or {}
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                if not page:
                    raise MCPError("Invalid tool catalog page")
                # A BROKEN LATER PAGE KEEPS WHAT WAS LISTED (ent review #5): the tools already
                # read are real; the server's paging is what failed. Said in the log.
                log.warning("mcp: tools/list page %d from %s is malformed; keeping the %d tools "
                            "listed so far", page + 1, url, len(tools))
                return tools
            tools.extend(t for t in result["tools"] if isinstance(t, dict))
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                log.warning("mcp: tools/list from %s gave an invalid or repeated cursor after "
                            "page %d; keeping the %d tools listed", url, page + 1, len(tools))
                return tools
            seen.add(cursor)
        log.warning("mcp: tools/list from %s still had more after %d pages; keeping the %d "
                    "tools listed", url, MAX_TOOL_PAGES, len(tools))
        return tools

    def call_tool(self, url: str, name: str, args: dict,
                  headers: Optional[dict] = None, call_headers: Optional[dict] = None,
                  meta: Optional[dict] = None) -> Any:
        """``call_headers``: per-call metadata (BOSSAPP-873) sent on this tools/call only.
        ``meta``: the request's `_meta` — a workflow step's attempt (step_attempt.meta())."""
        params: dict[str, Any] = {"name": name, "arguments": args or {}}
        if meta:
            params["_meta"] = dict(meta)
        rid = _next_id()
        self._calling.timeout, self._calling.rid = self.call_timeout, rid
        try:
            result = self._call(url, "tools/call", params, headers, call_headers) or {}
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout):
            # A SLOW TOOL IS NOT A DEAD SERVER. The connection worked; the answer did not come
            # in time. Say so in words (not "ReadTimeout"), and tell the server BOSS stopped
            # waiting so it can stop the work (MCP notifications/cancelled). Raised as an
            # MCPError, so the registry does not record the server as unreachable.
            era = self._era(url, headers)
            if not era.sse:   # the SSE session cancelled on its own stream
                session = None if era.modern else self._session(url, headers)
                self._cancel_quietly(
                    lambda note: self._post(url, note, headers, session), rid)
            raise MCPTimeout(name, self.call_timeout) from None
        finally:
            self._calling.timeout = self._calling.rid = None
        result = self._resolved(url, "tools/call", params, result, headers, call_headers) or {}
        content = result.get("content") if isinstance(result, dict) else None
        texts = [
            c.get("text", "")
            for c in (content or [])
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        if isinstance(result, dict) and result.get("isError"):
            raise _tool_error(result, texts)
        if isinstance(result, dict) and isinstance(result.get("structuredContent"), dict) \
                and not texts:
            return result["structuredContent"]
        text = "\n".join(texts) if texts else json.dumps(result)
        try:
            return json.loads(text)
        except Exception:
            return {"text": text}
