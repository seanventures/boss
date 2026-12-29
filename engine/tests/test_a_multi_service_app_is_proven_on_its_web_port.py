"""G25: a multi-service app is proven, and previewed, on its WEB service's port, never its API's.

The Marquee Retail builds (2026-12) and the complex-app e2e tier: a monorepo whose root
boss.preview.command migrates, starts its Node API on the contract's loopback slice
($BOSS_SANDBOX_LOOPBACK_PORT_START) and then runs `next build && next start -p $PORT`. The API
logs "listening on http://127.0.0.1:24050" within a second; the storefront binds $PORT only after
`next build`. Discovery took the first logged port that answered its health route, so:

* the build's serve proof failed "the app is listening on 24050, expected $PORT (43891)";
* the preview recorded the API's port, and `/` answered 404 `{"error":"not_found"}`.

The rule (one shared function, `_discover_working_port`, via `launch_internal_ports`): the ports of
declared internal services (boss.preview.services) and the contract's loopback slice are never the
web port; the root page check asks the web service; and every declared service is held to its own
health route before the proof passes.

These tests use the complex-app fixture's own boss.preview.services and boss.preview.health, with
a stand-in for Next.js (a slow web server) so they run in seconds.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from boss_engine.services import app_runtime_contract as contract
from boss_engine.services import preview_service as ps

FIXTURE = (Path(__file__).resolve().parents[2] / "tests" / "e2e" / "fixtures" / "complex-retail"
           / "store")

# The API: binds the slice port at once, logs it, answers /healthz and /readyz, 404s at `/`.
API = '''\
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HEALTHY = not os.path.exists("api.unhealthy")   # the app's env is filtered: a file
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/healthz", "/readyz"):
            code = 200 if HEALTHY else 503
        else:
            code = 404
        body = json.dumps({"path": self.path}).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
port = int(sys.argv[1])
srv = ThreadingHTTPServer(("127.0.0.1", port), H)
print(f"[api] listening on http://127.0.0.1:{port}", flush=True)
srv.serve_forever()
'''

# The storefront: `next build` takes a while, then it serves `/` and /healthz on $PORT.
WEB = '''\
import os, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
time.sleep(0.5 if os.path.exists("web.fast") else 3)
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<html><body>Lumen Desk Lamp</body></html>"
        self.send_response(200 if self.path in ("/", "/healthz") else 404)
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), H)
print(f"ready on http://0.0.0.0:{os.environ['PORT']}", flush=True)
srv.serve_forever()
'''

COMMAND = ('API_PORT="${BOSS_SANDBOX_LOOPBACK_PORT_START:-4100}" && '
           '(python3 api.py "$API_PORT" &) && exec python3 web.py\n')


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir()
    for name in (contract.SERVICES_FILE, "boss.preview.health"):
        shutil.copy(FIXTURE / name, root / name)
    (root / "api.py").write_text(API)
    (root / "web.py").write_text(WEB)
    (root / "boss.preview.command").write_text(COMMAND)
    return root


def test_the_fixture_declares_its_api_as_an_internal_service():
    services, refused = contract.read_services(FIXTURE)
    assert refused is None
    assert [(s.name, s.port_env, s.health, s.ready) for s in services] == [
        ("api", contract.INTERNAL_PORT_START_ENV, "/healthz", "/readyz")]


def test_the_internal_ports_are_the_slice_and_the_declared_services_never_port(tmp_path):
    root = _store(tmp_path)
    env = {contract.INTERNAL_PORT_START_ENV: "24050", contract.INTERNAL_PORT_END_ENV: "24059",
           "PORT": "43891"}
    ports = ps.launch_internal_ports(root, root, env)
    assert 24050 in ports and 24059 in ports and 43891 not in ports
    # $PORT is kept even when a runner hands out a web port inside the slice.
    assert 24052 not in ps.launch_internal_ports(root, root, {**env, "PORT": "24052"})


def test_discovery_never_takes_the_apis_logged_port_for_the_web_port(tmp_path, monkeypatch):
    """The preview's own call (no assigned_first): the API's logged port answers /healthz
    first and used to be returned at once."""
    import subprocess

    root = _store(tmp_path)
    slice_env = {contract.INTERNAL_PORT_START_ENV: str(ps._free_port())}
    slice_env[contract.INTERNAL_PORT_END_ENV] = slice_env[contract.INTERNAL_PORT_START_ENV]
    log = str(tmp_path / "preview.log")
    proc, port_hint = ps.launch_app(root, ["sh", "-c", COMMAND], log, extra_env=slice_env)
    try:
        internal = ps.launch_internal_ports(root, root, {**slice_env, "PORT": str(port_hint)})
        port = ps._discover_working_port(log, port_hint, timeout=30, proc=proc,
                                         health_path="/healthz", internal_ports=internal)
        assert port == port_hint
        assert ps.probe_route(port, "/") == 200
    finally:
        ps._kill(proc.pid)
        subprocess.run(["pkill", "-f", str(root / "api.py")], check=False)


def test_the_serve_proof_waits_for_the_web_service_on_port(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "WRONG_PORT_GRACE_SECONDS", 0.5)
    root = _store(tmp_path)
    record = ps.prove_app_serves(root, ["boss.preview.command", "api.py", "web.py"],
                                 known_service=True, timeout=30)
    assert record["ok"] is True and record["proven"] is True, record
    assert not record.get("wrong_port"), record
    api = [s for s in record["services"]["services"] if s["name"] == "api"]
    assert api and api[0]["ok"] is True, record["services"]


def test_a_declared_service_that_is_not_healthy_fails_the_proof(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_PREVIEW_SERVICES_WAIT", "2")
    root = _store(tmp_path)
    (root / "api.unhealthy").write_text("")
    (root / "web.fast").write_text("")
    record = ps.prove_app_serves(root, ["boss.preview.command", "api.py", "web.py"],
                                 known_service=True, timeout=30)
    assert record["ok"] is False and record["proven"] is False, record
    assert "api:" in record["error"] and "503" in record["error"], record["error"]


def test_every_launcher_hands_discovery_the_internal_ports():
    """One rule for the proof, the preview and its respawn: every call of the shared discovery
    passes internal_ports, so none of them can take an API's port for the web port again."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(ps))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "_discover_working_port"]
    assert len(calls) >= 5
    missing = [n.lineno for n in calls if "internal_ports" not in {k.arg for k in n.keywords}]
    assert not missing, f"_discover_working_port called without internal_ports at {missing}"
