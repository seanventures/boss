"""Serve the reviewed workstation adapters with a single browser pairing origin."""
import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager, nullcontext
import hmac
import json
import os
from pathlib import Path
import re
import plistlib
import subprocess
import sys
import tempfile
import secrets
import signal
import shutil
import ssl
import socket
import stat
import time
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import mcp_companion_ui as ui
from .mcp_grant_store import GrantStore
from .mcp_host_authorization import HostAuthorization, digest
from .mcp_personal_bridge import configure_upstream_trust, create_app
from scripts.install.mcp_pair import state_dir
from scripts.install.mcp_sync import apply_runtimes, write_snapshot


class Pairing:
    def __init__(self, directory, names, binding=None, user=""):
        # The workstation's person as configured (boss_user): bound from the start, never TOFU.
        self.configured_user = user or ""
        self.store = GrantStore(directory / "paired-browser.json", binding) if binding else None
        self.code_file = directory / "pairing-request.json"
        self.names = tuple(names)
        self.browser_digest = ""
        self.expires = 0
        self.selected = set()
        # THE ONE BOSS PERSON this workstation serves: bound at the first approved consent, and
        # every later consent must be asked for by the same person (login_hint from BOSS).
        self.user = ""

    def claim(self, code, selected):
        if not selected or not isinstance(selected, list) or not all(isinstance(n, str) and n in self.names for n in selected):
            raise ValueError("Choose at least one configured connector.")
        # No await between reading and consuming: exactly one request on this event loop wins.
        try:
            fd = os.open(self.code_file, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as source:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError("Pairing code file must be private.")
                challenge = json.loads(source.read(512))
            if (challenge["expires"] <= time.time() or not isinstance(code, str) or
                    not hmac.compare_digest(digest(code), challenge["digest"])):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("Generate a fresh code with boss mcp pair --copy and paste it here.") from None
        self.code_file.unlink()
        key = secrets.token_urlsafe(32)
        self.browser_digest = digest(key)
        self.selected = set(selected)
        self.expires = time.time() + 8 * 3600
        self.save()
        return key

    def save(self):
        if self.store:
            self.store.save({"browser": self.browser_digest, "selected": sorted(self.selected),
                             "expires": self.expires, "user": self.user})

    def bind_check(self, user):
        if not isinstance(user, str) or not user or len(user) > 320:
            raise ValueError("BOSS did not say which person is asking. Start the sign-in from BOSS.")
        bound = self.configured_user or self.user
        if bound and not hmac.compare_digest(bound.lower().encode(), user.lower().encode()):
            raise ValueError("This workstation serves another BOSS person. Only they can connect it.")

    def bind(self, user):
        """Refuse a consent asked for by anyone but the bound person; bind the first one."""
        self.bind_check(user)
        if not self.user and not self.configured_user:
            self.user = user
            self.save()

    def valid(self, key):
        return (isinstance(key, str) and bool(key) and self.expires > time.time() and
                hmac.compare_digest(self.browser_digest, digest(key)))

    def allowed(self, key, name):
        return self.valid(key) and name in self.selected


def browser_app(origin, pairing, resources):
    @asynccontextmanager
    async def lifespan(app):
        with pairing.store.session() if pairing.store else nullcontext():
            if pairing.store:
                state = pairing.store.load()
                pairing.browser_digest = state.get("browser", "")
                pairing.selected = set(state.get("selected", []))
                pairing.expires = state.get("expires", 0)
                pairing.user = state.get("user", "")
            yield

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
    host = urlsplit(origin).netloc
    @app.middleware("http")
    async def boundary(request: Request, call_next):
        if request.headers.get("host") != host or (request.method == "POST" and request.headers.get("origin") != origin):
            return Response(status_code=403)
        path = request.url.path
        if path.startswith("/connect/") and not re.fullmatch(r"/connect/[a-zA-Z0-9_.-]+/(authorize|consent)", path):
            return Response(status_code=404)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return response

    @app.get("/")
    async def home():
        return HTMLResponse(ui.page("Pair your workstation", ui.pair_form(pairing.names) +
            "<p>After pairing, open a connector in BOSS and choose Use my own account to authorize its reads.</p>", paired=True))

    @app.get("/companion.css")
    async def stylesheet():
        return Response(ui.CSS, media_type="text/css")

    @app.get("/companion.js")
    async def script():
        return Response(ui.JS, media_type="text/javascript")

    @app.post("/pair/{operation}")
    async def pair(operation: str, request: Request):
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return Response(status_code=415)
        try:
            raw = bytearray()
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > 8192:
                        return Response(status_code=413)
            data = json.loads(raw)
            if not isinstance(data, dict):
                return Response(status_code=400)
        except (ValueError, TimeoutError):
            return Response(status_code=400)
        if operation == "claim":
            try:
                return {"browserKey": pairing.claim(data.get("code"), data.get("connectors"))}
            except ValueError as err:
                return JSONResponse({"error": str(err)}, status_code=403)
        active = pairing.valid(data.get("browserKey"))
        if operation == "status":
            return {"connectors": sorted(pairing.selected) if active else []}
        if operation == "forget":
            if active:
                if pairing.store:
                    pairing.store.save({})
                pairing.expires = 0
                pairing.user = ""  # Unpairing also releases the person this workstation served.
            return {"forgotten": True}
        return Response(status_code=404)

    for name, resource in resources.items():
        app.mount("/connect/" + name, resource)
    return app


def adapter_profile(entry):
    if ("adapter" in entry) == ("profile" in entry):
        raise ValueError("Choose an inline adapter or an external profile for each connector")
    if "profile" in entry:
        return json.loads(Path(entry["profile"]).expanduser().read_text())
    profile = dict(entry["adapter"])
    argv = profile.get("command")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("An inline adapter needs an executable and reviewed arguments")
    executable = shutil.which(argv[0])
    if not executable or not Path(executable).is_absolute():
        raise ValueError(f"Install the adapter executable on PATH: {argv[0]}")
    profile["command"] = [executable, *argv[1:]]
    return profile


def check_setup(config, directory, *, check_hosts=True):
    # Exercise the same validation as the service, without issuing grants or starting adapters.
    applications(config, directory)
    listener = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    listener.load_cert_chain(config["tls_cert"], config["tls_key"])
    errors = []
    for name, entry in config["connectors"].items():
        profile = adapter_profile(entry)
        if not os.access(profile["command"][0], os.X_OK):
            raise ValueError(f"{name}: adapter executable is unavailable")
        with tempfile.TemporaryDirectory() as home:
            env = {k: os.environ[k] for k in profile.get("env_names", ()) if k in os.environ}
            configure_upstream_trust(env, home, profile.get("upstream_extra_ca_file", config.get("upstream_extra_ca_file")))
            hosts = entry.get("tls_check_hosts", [])
            if not isinstance(hosts, list):
                raise ValueError(f"{name}: tls_check_hosts must be a list of DNS names")
            trust = ssl.create_default_context(cafile=env.get("REQUESTS_CA_BUNDLE"))
            verified = 0
            for host in hosts:
                if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
                    raise ValueError(f"{name}: expected a DNS name in tls_check_hosts")
                if not check_hosts:
                    continue
                try:
                    with socket.create_connection((host, 443), timeout=8) as conn:
                        with trust.wrap_socket(conn, server_hostname=host):
                            verified += 1
                except OSError as error:
                    errors.append(f"{name}: TLS check for {host} failed: {error}")
            print(f"{name}: adapter found" + (f", {verified}/{len(hosts)} upstream TLS checks passed" if check_hosts and hosts else ""))
    if errors:
        raise ValueError("\n".join(errors))


def applications(config, directory):
    port = config["pair_port"]
    origin = f"https://localhost:{port}"
    adapters = config["connectors"]
    if not adapters or len(adapters) > 64 or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", n) for n in adapters):
        raise ValueError("Configure named workstation connectors.")
    owner = config.get("boss_user", "")
    if owner and (not isinstance(owner, str) or len(owner) > 320 or not re.fullmatch(r"[^\s<>\"']+", owner)):
        raise ValueError("boss_user must be your BOSS sign-in email")
    pairing = Pairing(directory, adapters, digest(json.dumps([origin, config["callback"], adapters, owner], sort_keys=True)),
                      user=owner)
    resources = {}
    apps = {}
    for name, entry in adapters.items():
        issuer = entry["issuer"]
        address = urlsplit(issuer)
        if not address.port or address.port == port or address.port in apps:
            raise ValueError("Each MCP resource needs a distinct loopback listener.")
        profile = adapter_profile(entry)
        if "upstream_extra_ca_file" in config:
            profile.setdefault("upstream_extra_ca_file", config["upstream_extra_ca_file"])
        token = secrets.token_urlsafe(48)
        auth = HostAuthorization(issuer, origin, config["callback"], token, profile["read_tools"],
                                 profile.get("ttl", 1800), profile.pop("renewal_hours", config.get("renewal_hours", 8)),
                                 pairing=pairing, connector=name, write_tools=profile.get("write_tools", ()),
                                 provider_label=entry.get("provider_label", config.get("provider_label", "Your provider")),
                                 provider_sign_in_url=entry.get("provider_sign_in_url", config.get("provider_sign_in_url")))
        auth.persist_in(directory / (name + ".grant.json"), profile)
        # A capacity limit grants no tools and does not invalidate existing personal grants.
        parallelism = config.get("connector_read_parallelism", {}).get(name, 1)
        app = create_app(token=token, tls=True, authorization=auth,
                         **{**profile, "read_parallelism": parallelism})
        # Old registrations may have cached the browser-facing authorization URL.
        # Only its GET authorize entry can redirect to the new shared origin.
        legacy_host = f"localhost:{address.port}"
        @app.middleware("http")
        async def legacy(request: Request, call_next, *, expected=legacy_host, destination=origin+auth.browser_path):
            if request.headers.get("host") == expected and request.url.path == "/authorize" and request.method == "GET":
                from fastapi.responses import RedirectResponse
                return RedirectResponse(destination + "/authorize?" + request.url.query, 303,
                                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
            return await call_next(request)
        resources[name] = app
        apps[address.port] = app
    apps[port] = browser_app(origin, pairing, resources)
    return apps


def publish(config):
    destination = config.get("publish")
    if destination is None:
        return
    project, source = destination["project"], destination["source"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", project) or source not in {"codex", "claude", "other"}:
        raise ValueError("Invalid workstation inventory destination.")
    if destination.get("inventory") and source != "other":
        raise ValueError("A standalone workstation inventory uses the other source")
    folder = Path(destination["install"]) / ".boss/mcp-runtimes" / f"{project}--{source}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, entry in config["connectors"].items():
        profile = adapter_profile(entry)
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as f:
            try:
                json.dump({"url": entry["issuer"] + "/mcp", "read_tools": profile["read_tools"],
                           **({"write_tools": profile["write_tools"]} if profile.get("write_tools") else {})}, f)
                f.flush()
                os.replace(f.name, folder / (name + ".json"))
            finally:
                Path(f.name).unlink(missing_ok=True)
    # Where this workstation's companion page is, for the console's "Open companion".
    companion = f"https://localhost:{config['pair_port']}/" if config.get("pair_port") else None
    owner = config.get("boss_user") or None
    if companion:
        # The page, and WHOSE workstation this is: BOSS records that person as the owner of every
        # endpoint published here (Inventory.owner), not whoever presses Sync.
        (folder.parent / f"{project}--companion.json").write_text(json.dumps({"url": companion, "owner": owner}))
    if destination.get("inventory"):
        rows = [{"name": name, "kind": "stdio"} for name in config["connectors"]]
        apply_runtimes(rows, folder.parent / (folder.name + ".json"))
        write_snapshot(Path(destination["install"]), project, source, json.dumps({
            "project_id": project, "source": source, "entries": rows,
            **({"companion_url": companion} if companion else {}), **({"owner": owner} if owner else {})}))



async def serve(config, directory):
    apps = applications(config, directory)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    with ExitStack() as stack:
        servers, sockets = [], []
        for port, app in apps.items():
            sock = stack.enter_context(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen()
            cfg = uvicorn.Config(app, ssl_certfile=config["tls_cert"], ssl_keyfile=config["tls_key"],
                                 access_log=False, log_level="warning", proxy_headers=False,
                                 limit_concurrency=24, timeout_graceful_shutdown=10)
            server = uvicorn.Server(cfg)
            server.capture_signals = nullcontext
            server.install_signal_handlers = lambda: None
            servers.append(server)
            sockets.append(sock)
        publish(config)
        tasks = [asyncio.create_task(server.serve(sockets=[sock])) for server, sock in zip(servers, sockets)]
        waiter = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait([waiter, *tasks], return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
            for server in servers:
                server.should_exit = True
            await asyncio.gather(*tasks)


def install_service(config_path, config):
    if sys.platform != "darwin":
        raise ValueError("On Linux, run boss mcp companion --config FILE under your user service manager.")
    label = "org.boss.workstation-companion"
    domain = f"gui/{os.getuid()}"
    root = Path(__file__).resolve().parents[1]
    target = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    target.parent.mkdir(parents=True, exist_ok=True)
    spec = {"Label": label, "ProgramArguments": [sys.executable, "-m", "tools.mcp_workstation",
            "--config", str(config_path.resolve())], "WorkingDirectory": str(root), "RunAtLoad": True,
            "KeepAlive": True, "ThrottleInterval": 10, "EnvironmentVariables": {
                k: os.environ[k] for k in ("PATH", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE") if k in os.environ}}
    # A rerun after editing a manifest, profile or listener certificate must reload the service.
    spec["EnvironmentVariables"]["BOSS_MCP_PROFILE_REVISION"] = digest(json.dumps([
        config, [adapter_profile(entry) for entry in config["connectors"].values()],
        digest(Path(config["tls_cert"]).read_text())
    ], sort_keys=True))
    if target.exists() and plistlib.loads(target.read_bytes()) == spec:
        if subprocess.run(["launchctl","print",domain+"/"+label],capture_output=True).returncode == 0:
            return
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        try:
            plistlib.dump(spec, f)
            f.flush()
            os.replace(f.name, target)
        finally:
            Path(f.name).unlink(missing_ok=True)
    subprocess.run(["launchctl", "bootout", domain+"/"+label], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(target)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Verify adapter installation, TLS files and configured upstream hosts")
    mode.add_argument("--install", action="store_true", help="Install a macOS user LaunchAgent")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    directory = state_dir()
    for field in ("tls_cert", "tls_key"):
        config[field] = str(Path(config[field]).expanduser())
    if args.check:
        check_setup(config, directory)
    elif args.install:
        check_setup(config, directory, check_hosts=False)
        install_service(args.config, config)
    else:
        asyncio.run(serve(config, directory))


if __name__ == "__main__":
    main()
