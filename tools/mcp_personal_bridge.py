"""Opt-in, single-person, loopback MCP bridge for a reviewed local adapter."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager, nullcontext
import hmac
import json
import os
from pathlib import Path
import secrets
import ssl
import re
import tempfile
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

if __package__:
    from .mcp_provider_credential import ProviderCredential, ProviderSignInRequired
else:
    from mcp_provider_credential import ProviderCredential, ProviderSignInRequired

VERSION = "2025-06-18"
MAX_REQUEST = 65536
MAX_RESPONSE = 1048576
PROVIDER_REFRESH_POLL_SECONDS = 15


class AdapterUnavailable(Exception):
    pass


def configure_upstream_trust(environment, home, extra_ca_file=None):
    """Supply the workstation OpenSSL CA file to adapters using different HTTP clients."""
    # A profile can deliberately forward a restricted bundle. Keep its trust policy.
    explicit = environment.get("REQUESTS_CA_BUNDLE") or environment.get("SSL_CERT_FILE")
    if extra_ca_file is not None and (not isinstance(extra_ca_file, str) or not Path(extra_ca_file).is_absolute()):
        raise ValueError("upstream_extra_ca_file must be an absolute PEM file path")
    if explicit and extra_ca_file is None:
        environment.setdefault("SSL_CERT_FILE", explicit)
        environment.setdefault("REQUESTS_CA_BUNDLE", explicit)
        return

    # Use the interpreter's installed roots, independent of unrelated shell overrides.
    installed = ssl.get_default_verify_paths().openssl_cafile
    if not installed or not Path(installed).is_file():
        if extra_ca_file is not None:
            raise ValueError("A workstation CA bundle is required to add enterprise roots")
        return  # This platform's clients use their native trust defaults.
    bundle = installed
    if extra_ca_file is not None:
        # Export only trusted certificates. A PEM file may contain other material.
        trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        trust.load_verify_locations(cafile=installed)
        trust.load_verify_locations(cafile=extra_ca_file)
        bundle = str(Path(home) / "upstream-ca.pem")
        with open(bundle, "x", encoding="ascii") as output:
            for cert in trust.get_ca_certs(binary_form=True):
                output.write(ssl.DER_cert_to_PEM_cert(cert))
    environment.update(SSL_CERT_FILE=bundle, REQUESTS_CA_BUNDLE=bundle)
    environment.setdefault("NODE_EXTRA_CA_CERTS", bundle)


class Adapter:
    def __init__(self, command: list[str], env_names: list[str], home: str, timeout: float, upstream_extra_ca_file=None):
        self.command = command
        self.environment = {name: os.environ[name] for name in env_names if name in os.environ}
        self.environment.update({"HOME": home, "XDG_CONFIG_HOME": home,
                                 "XDG_CACHE_HOME": home, "TMPDIR": home})
        configure_upstream_trust(self.environment, home, upstream_extra_ca_file)
        self.home = home
        self.timeout = timeout
        self.process = None
        self.sequence = 0

    async def start(self):
        self.process = await asyncio.create_subprocess_exec(
            *self.command, env=self.environment, cwd=self.home,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=MAX_RESPONSE,
            start_new_session=True,
        )
        result = await self.request("initialize", {
            "protocolVersion": VERSION, "capabilities": {},
            "clientInfo": {"name": "boss-personal-bridge", "version": "0.1"},
        })
        if result.get("protocolVersion") != VERSION:
            raise AdapterUnavailable
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def send(self, body):
        self.process.stdin.write((json.dumps(body) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params):
        self.sequence += 1
        request_id = self.sequence

        async def exchange():
            await self.send({"jsonrpc": "2.0", "id": request_id,
                             "method": method, "params": params})
            for _ in range(100):
                raw = await self.process.stdout.readline()
                if not raw or len(raw) > MAX_RESPONSE:
                    raise AdapterUnavailable
                reply = json.loads(raw)
                if not isinstance(reply, dict):
                    raise AdapterUnavailable
                if "method" in reply and "id" in reply:
                    await self.send({"jsonrpc": "2.0", "id": reply["id"], "error": {
                        "code": -32601, "message": "Client requests are not supported"}})
                elif reply.get("id") == request_id:
                    if "error" in reply or not isinstance(reply.get("result"), dict):
                        raise AdapterUnavailable
                    return reply["result"]
            raise AdapterUnavailable

        return await asyncio.wait_for(exchange(), self.timeout)

    async def close(self):
        if self.process is not None:
            import signal

            process, self.process = self.process, None
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


def create_app(command: list[str], read_tools: list[str], token: str, *,
               env_names: list[str] = (), ttl: float = 1800, timeout: float = 120,
               allowed_hosts: list[str] = (), tls: bool = False, authorization=None, credential_provider=None,
               upstream_extra_ca_file=None, state_file_env=None, upstream_base_url=None,
               write_tools=(), full_catalog=False, read_parallelism=1):
    if not command or not all(isinstance(arg, str) and arg for arg in command):
        raise ValueError("An operator-reviewed command is required")
    if not Path(command[0]).is_absolute():
        raise ValueError("Use an absolute executable path")
    if not read_tools or not all(isinstance(name, str) and name for name in read_tools):
        raise ValueError("Explicit reviewed read tools are required")
    if len(token) < 32 or not 0 < ttl <= 3600 or not 0 < timeout <= 180:
        raise ValueError("Invalid key or time bounds")
    if allowed_hosts and (not tls or not all(
            isinstance(host, str) and re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", host)
            for host in allowed_hosts)):
        raise ValueError("Host aliases require TLS and exact lowercase host names")
    hosts = {"127.0.0.1", "localhost", *allowed_hosts}
    if authorization is not None:
        if not tls or urlsplit(authorization.issuer).hostname not in hosts:
            raise ValueError("Companion authorization requires TLS and an explicitly allowed issuer host")
    if upstream_base_url is not None:
        if not isinstance(upstream_base_url, dict) or set(upstream_base_url) != {"variable", "url"}:
            raise ValueError("An upstream base URL needs a variable and an HTTPS URL")
        variable, url = upstream_base_url["variable"], upstream_base_url["url"]
        if not isinstance(variable, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*_BASE_URL", variable):
            raise ValueError("An adapter URL variable must end in _BASE_URL")
        if not isinstance(url, str) or any(c.isspace() or not c.isprintable() for c in url):
            raise ValueError("Invalid upstream base URL")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or "?" in url or "#" in url or "\\" in url):
            raise ValueError("Use an HTTPS upstream base URL without credentials, query or fragment")
        _ = parsed.port  # Reject malformed ports at setup.
    deadline = time.monotonic() + ttl
    if (not isinstance(write_tools, (list, tuple)) or type(full_catalog) is not bool
            or not all(isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", n) for n in write_tools)
            or set(read_tools).intersection(write_tools)):
        raise ValueError("Review distinct read and write tool names.")
    if write_tools and (authorization is None or set(write_tools) != set(authorization.write_tools)):
        raise ValueError("Write tools require matching personal OAuth consent.")
    allowed = frozenset(read_tools) | frozenset(write_tools)
    if type(read_parallelism) is not int or read_parallelism not in (1, 2):
        raise ValueError("Set read_parallelism to one or two")
    if read_parallelism > 1 and (write_tools or state_file_env):
        raise ValueError("Parallel reads require a read-only adapter without shared session files")
    lanes = [{"lock": asyncio.Lock(), "adapter": None, "tools": None, "generation": 0}
             for _ in range(read_parallelism)]

    provider_generation = 0
    generation_lock = asyncio.Lock()
    provider = ProviderCredential(**credential_provider) if credential_provider is not None else None
    if provider and authorization is None:
        raise ValueError("A workstation credential provider requires personal OAuth")

    if state_file_env is not None and (not isinstance(state_file_env, str)
            or not re.fullmatch(r"[A-Z][A-Z0-9_]*_STATE_PATH", state_file_env)
            or not authorization or not authorization.store):
        raise ValueError("A private workstation grant store and an adapter _STATE_PATH variable are required")

    async def renew_upstream():
        while True:
            await asyncio.sleep(PROVIDER_REFRESH_POLL_SECONDS)
            if (any(lane.get("provider_generation") == authorization.generation for lane in lanes) and
                    authorization.renewal_active()):
                try:
                    await provider.current()
                except ProviderSignInRequired:
                    pass  # An expired upstream session is surfaced on the next read.

    @asynccontextmanager
    async def lifespan(app):
        with ExitStack() as sessions:
            sessions.enter_context(authorization.session() if authorization else nullcontext())
            for state in lanes:
                home = sessions.enter_context(tempfile.TemporaryDirectory(prefix="boss-personal-mcp-"))
                os.chmod(home, 0o700)
                adapter = Adapter(command, env_names, home, timeout, upstream_extra_ca_file)
                state["adapter"] = adapter
                if upstream_base_url:
                    adapter.environment[variable] = url
                if state_file_env:
                    store = authorization.store
                    adapter.environment[state_file_env] = str(store.path.with_suffix("." + store.binding + ".state"))
            renewal = asyncio.create_task(renew_upstream()) if provider else None
            try:
                yield
            finally:
                if renewal:
                    renewal.cancel()
                    await asyncio.gather(renewal, return_exceptions=True)
                await asyncio.gather(*(lane["adapter"].close() for lane in lanes))

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    if authorization is not None:
        authorization.attach(app)

    def error(request_id, code, message):
        return JSONResponse({"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": code, "message": message}},
                            headers={"Cache-Control": "no-store"})

    @app.post("/mcp")
    async def invoke(request: Request):
        nonlocal provider_generation
        host = request.headers.get("host", "").split(":", 1)[0]
        if host not in hosts or "origin" in request.headers:
            return Response(status_code=403)
        supplied = request.headers.get("authorization", "")
        authenticated = (supplied.startswith("Bearer ") and authorization.valid(supplied[7:])
                         if authorization is not None else
                         hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()))
        if (authorization is None and time.monotonic() >= deadline) or not authenticated:
            challenge = (f'Bearer resource_metadata="{authorization.issuer}/.well-known/oauth-protected-resource"'
                         if authorization is not None else "Bearer")
            return Response(status_code=401, headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"})
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            return Response(status_code=415)
        raw = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > MAX_REQUEST:
                        return Response(status_code=413)
            body = json.loads(raw)
        except (ValueError, TimeoutError):
            return error(None, -32700, "Invalid request")
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
            return error(None, -32600, "Invalid request")
        request_id = body.get("id")
        if not isinstance(request_id, (str, int, type(None))):
            return error(None, -32600, "Invalid request id")
        method = body.get("method")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return error(request_id, -32602, "Invalid parameters")
        if method == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": VERSION, "capabilities": {"tools": {}},
                "serverInfo": {"name": "boss-personal-bridge", "version": "0.1"}}})
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method not in {"tools/list", "tools/call"}:
            return error(request_id, -32601, "Method not supported")
        if method == "tools/call" and (not isinstance(params.get("name"), str)
                                       or params["name"] not in allowed):
            return error(request_id, -32602, "Tool not granted")
        if method == "tools/call" and not isinstance(params.get("arguments", {}), dict):
            return error(request_id, -32602, "Invalid tool arguments")
        state = next((lane for lane in lanes if not lane["lock"].locked()), None)
        if state is None:
            return error(request_id, -32002, "Personal bridge busy; no request was queued")
        async with state["lock"]:
            if authorization is not None and state["generation"] != authorization.generation:
                await state["adapter"].close()
                if provider:
                    async with generation_lock:
                        if provider_generation != authorization.generation:
                            await provider.clear()
                            provider_generation = authorization.generation
                    state["adapter"].environment.pop(provider.env_name, None)
                state.update(tools=None, generation=authorization.generation)
            stage = "adapter initialization"
            try:
                adapter = state["adapter"]
                if provider and method == "tools/call":
                    state["provider_generation"] = authorization.generation
                    try:
                        upstream_token = await provider.current()
                    except ProviderSignInRequired:
                        return error(request_id, -32001, "Workstation credential provider could not renew access. Check upstream sign-in and provider connectivity, then retry.")
                    if adapter.environment.get(provider.env_name) != upstream_token:
                        await adapter.close()
                        adapter.environment[provider.env_name] = upstream_token
                        state["tools"] = None
                if state["tools"] is None:
                    await adapter.start()
                    stage = "adapter tool discovery"
                    catalog = {}
                    cursors = set()
                    page_args = {}
                    for _ in range(128):
                        listing = await adapter.request("tools/list", page_args)
                        if not isinstance(listing.get("tools"), list):
                            raise AdapterUnavailable
                        for tool in listing["tools"]:
                            name = tool["name"]
                            if not isinstance(name, str) or not name or name in catalog:
                                raise AdapterUnavailable
                            catalog[name] = tool
                        cursor = listing.get("nextCursor")
                        if cursor is None:
                            break
                        if not isinstance(cursor, str) or not cursor or cursor in cursors:
                            raise AdapterUnavailable
                        cursors.add(cursor)
                        page_args = {"cursor": cursor}
                    else:
                        raise AdapterUnavailable
                    if not allowed.issubset(catalog):
                        raise AdapterUnavailable
                    state["tools"] = [
                        {**tool, "x-boss-access": "write" if name in write_tools else
                         "read" if name in allowed else "catalog"}
                        for name, tool in catalog.items() if full_catalog or name in allowed]
                if method == "tools/list":
                    cursor = params.get("cursor", "0")
                    if not isinstance(cursor, str) or not re.fullmatch(r"0|[1-9][0-9]{0,6}", cursor):
                        return error(request_id, -32602, "Invalid catalog cursor")
                    offset = int(cursor)
                    listing = state["tools"]
                    if offset and offset >= len(listing):
                        return error(request_id, -32602, "Invalid catalog cursor")
                    result = {"tools": listing[offset:offset + 25]}
                    if offset + 25 < len(listing):
                        result["nextCursor"] = str(offset + 25)
                else:
                    if authorization and not authorization.valid(supplied[7:]):
                        return Response(status_code=401)
                    stage = "upstream tool call"
                    result = await adapter.request("tools/call", {
                        "name": params["name"], "arguments": params.get("arguments", {})})
                    if result.get("isError"):
                        # The provider completed the request. Its response may contain
                        # sensitive content, so return a bounded diagnosis, not the payload.
                        return error(request_id, -32001, "Upstream tool returned an error. Check the provider account, tool inputs and access, then retry.")
                response = JSONResponse({"jsonrpc": "2.0", "id": request_id,
                                         "result": result}, headers={"Cache-Control": "no-store"})
                stage = "response size check"
                if len(response.body) > MAX_RESPONSE:
                    raise AdapterUnavailable
                return response
            except Exception as exc:
                outcome = "timed out" if isinstance(exc, TimeoutError) else "failed"
                advice = {
                    "adapter initialization": "Check the configured adapter executable and launch arguments.",
                    "adapter tool discovery": "Check that the adapter advertises the configured read tools.",
                    "upstream tool call": "Check upstream sign-in, tool inputs and access.",
                    "response size check": "Request a smaller result.",
                }[stage]
                # Reset a broken transport. A later independent request can start a
                # fresh adapter under the existing grant. Never replay the failed call.
                await state["adapter"].close()
                state["tools"] = None
                return error(request_id, -32001, f"Personal companion: {stage} {outcome}. {advice}")

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish-runtime", nargs=4, metavar=("BOSS_INSTALL", "PROJECT", "SOURCE", "NAME"),
                        help="Advertise this personal OAuth endpoint to the linked workstation inventory")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--reuse-approval-key", action="store_true")
    parser.add_argument("--port", type=int, default=8789)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--oauth-issuer")
    parser.add_argument("--oauth-browser-origin")
    parser.add_argument("--oauth-redirect-uri")
    options = parser.parse_args()
    token = secrets.token_urlsafe(32)
    try:
        parent = options.key_file.parent
        parent_stat = parent.stat()
        if parent.is_symlink() or parent_stat.st_uid != os.getuid() or parent_stat.st_mode & 0o077:
            raise ValueError("The approval/key file directory must be private to its owner")
        if options.reuse_approval_key:
            import stat

            if not options.oauth_issuer:
                raise ValueError("Only OAuth approval keys may be reused")
            descriptor = os.open(options.key_file, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError("Approval key must be an owner-only regular file")
                token = source.read(4097).strip()
                if not 32 <= len(token) <= 4096:
                    raise ValueError("Invalid approval key")
        config = json.loads(options.config.read_text())
        if bool(options.tls_cert) != bool(options.tls_key) or {"tls", "authorization", "token"} & config.keys():
            raise ValueError("Configure both TLS files through the launcher")
        authorization = None
        oauth_options = (options.oauth_issuer, options.oauth_browser_origin, options.oauth_redirect_uri)
        if any(oauth_options):
            from tools.mcp_host_authorization import HostAuthorization

            if not all(oauth_options):
                raise ValueError("All companion authorization URLs are required")
            authorization = HostAuthorization(*oauth_options, token, config["read_tools"], config.get("ttl", 1800),
                                              config.pop("renewal_hours", 8), write_tools=config.get("write_tools", ()))
            authorization.persist_in(options.key_file.with_suffix(".grant.json"), config)
        app = create_app(token=token, tls=bool(options.tls_cert), authorization=authorization, **config)
        if not options.reuse_approval_key:
            descriptor = os.open(options.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as output:
                output.write(token)
    except (KeyError, ValueError, TypeError, OSError):
        parser.exit(2, "Invalid bridge configuration or key file already exists/unavailable.\n")
    listener = None
    try:
        if options.publish_runtime:
            import socket

            install, project, source, name = options.publish_runtime
            if (authorization is None or source not in {"codex", "claude", "other"}
                    or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", v) for v in (project, name))):
                parser.error("Publishing requires personal OAuth and valid inventory identifiers")
            # Reserve the address before publishing so a port collision cannot advertise another service.
            listener = socket.socket()
            listener.bind(("127.0.0.1", options.port))
            listener.listen()
            from urllib.parse import urlsplit
            if urlsplit(authorization.issuer).port != listener.getsockname()[1]:
                parser.error("The advertised issuer must use the listener port")
            folder = Path(install) / ".boss/mcp-runtimes" / f"{project}--{source}"
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as descriptor:
                try:
                    json.dump({"url": authorization.resource, "read_tools": config["read_tools"],
                               **({"write_tools": config["write_tools"]} if config.get("write_tools") else {})}, descriptor)
                    descriptor.flush()
                    os.replace(descriptor.name, folder / (name + ".json"))
                finally:
                    Path(descriptor.name).unlink(missing_ok=True)
        uvicorn.run(app, host="127.0.0.1", port=options.port, fd=listener.fileno() if listener else None, access_log=False,
                    proxy_headers=False, log_level="critical", limit_concurrency=8,
                    ssl_certfile=str(options.tls_cert) if options.tls_cert else None,
                    ssl_keyfile=str(options.tls_key) if options.tls_key else None)
    finally:
        if listener is not None:
            listener.close()
        if not options.reuse_approval_key:
            options.key_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
