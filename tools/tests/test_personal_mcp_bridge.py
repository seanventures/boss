from pathlib import Path
import sys
import time

from fastapi.testclient import TestClient
import pytest

from tools.mcp_personal_bridge import create_app

TOKEN = "test-only-bridge-credential-1234567890"
ADAPTER = Path(__file__).parent / "fixtures/personal_mcp_adapter.py"
COMMAND = [sys.executable, str(ADAPTER.resolve())]
HEADERS = {"Authorization": "Bearer " + TOKEN}


def request(client, method="tools/list", params=None, headers=None):
    return client.post("/mcp", headers=HEADERS if headers is None else headers,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


@pytest.fixture
def client():
    with TestClient(create_app(COMMAND, ["read_ticket"], TOKEN),
                    base_url="http://127.0.0.1") as client:
        yield client


@pytest.fixture(autouse=True)
def _the_loopback_server_is_allowed(monkeypatch):
    """These tests run BOSS's MCP client against a server on loopback. The outbound guard refuses
    a private address unless the operator names it (BOSS_OUTBOUND_ALLOW_PRIVATE), so the test
    names it as an install would; the guard's own refusal is engine/tests/test_outbound_guard.py."""
    from boss_engine.services import outbound_guard

    monkeypatch.setattr(outbound_guard, "_allow_entries", lambda: ["127.0.0.1", "localhost"])


def test_requires_bridge_key_and_rejects_browser_origin(client):
    assert request(client, headers={}).status_code == 401
    assert request(client, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert request(client, headers={**HEADERS, "Origin": "https://example.test"}).status_code == 403
    assert request(client, headers={**HEADERS, "Host": "attacker.test"}).status_code == 403


def test_allowlist_filters_and_enforces_calls(client):
    assert [tool["name"] for tool in request(client).json()["result"]["tools"]] == ["read_ticket"]
    denied = request(client, "tools/call", {"name": "delete_ticket"}).json()
    assert denied["error"]["message"] == "Tool not granted"
    assert "result" in request(client, "tools/call", {"name": "read_ticket"}).json()
    assert "error" in request(client, "resources/read").json()


def test_fresh_home_and_no_unrelated_environment(monkeypatch, client):
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-leave-parent")
    import json

    result = request(client, "tools/call", {"name": "read_ticket"}).json()["result"]
    data = json.loads(result["content"][0]["text"])
    assert not data["secret_inherited"]
    assert data["home"] != str(Path.home())
    assert Path(data["home"]).stat().st_mode & 0o777 == 0o700


def test_upstream_error_redacted_and_next_read_recovers(client):
    failed = request(client, "tools/call", {"name": "read_ticket", "arguments": {"fail": True}})
    assert "PRIVATE_ERROR" not in failed.text
    assert failed.json()["error"]["code"] == -32001
    assert "Upstream tool returned an error" in failed.json()["error"]["message"]
    assert "result" in request(client).json()
    assert "result" in request(client, "tools/call", {"name": "read_ticket"}).json()


def test_expired_key_is_refused():
    with TestClient(create_app(COMMAND, ["read_ticket"], TOKEN, ttl=0.01),
                    base_url="http://127.0.0.1") as client:
        time.sleep(0.02)
        assert request(client).status_code == 401


def test_shutdown_removes_private_session_home():
    import json

    with TestClient(create_app(COMMAND, ["read_ticket"], TOKEN),
                    base_url="http://127.0.0.1") as client:
        result = request(client, "tools/call", {"name": "read_ticket"}).json()["result"]
        home = Path(json.loads(result["content"][0]["text"])["home"])
        assert home.exists()
    assert not home.exists()


def test_missing_reviewed_tool_fails_closed():
    with TestClient(create_app(COMMAND, ["missing"], TOKEN),
                    base_url="http://127.0.0.1") as client:
        assert request(client).json()["error"]["code"] == -32001


def test_invalid_adapter_entrypoint_keeps_the_startup_diagnosis():
    with TestClient(create_app([sys.executable, "-m", "missing_adapter_entrypoint"], ["read_ticket"], TOKEN),
                    base_url="http://127.0.0.1") as client:
        failure = request(client).json()["error"]
        assert "adapter initialization failed" in failure["message"]
        assert "launch arguments" in failure["message"]
        assert request(client).json()["error"] == failure


def test_timeout_does_not_retry():
    with TestClient(create_app(COMMAND, ["read_ticket"], TOKEN, timeout=0.1),
                    base_url="http://127.0.0.1") as client:
        assert "result" in request(client).json()
        failed = request(client, "tools/call", {"name": "read_ticket", "arguments": {"slow": True}})
        assert failed.json()["error"]["code"] == -32001
        assert "timed out" in failed.json()["error"]["message"]
        assert "result" in request(client).json()


def test_invalid_and_large_requests(client):
    assert client.post("/mcp", headers=HEADERS, content="bad").status_code == 415
    response = client.post("/mcp", headers={**HEADERS, "Content-Type": "application/json"},
                           content="x" * 65537)
    assert response.status_code == 413
    assert request(client, "tools/call", {"name": []}).json()["error"]["code"] == -32602


def test_boss_client_to_bridge_to_real_stdio_adapter(monkeypatch, client):
    from boss_engine.config import get_settings
    from boss_engine.services import mcp_client

    monkeypatch.setattr("boss_engine.services.outbound_guard.post", lambda url, **kwargs: client.post(
        "/mcp", json=kwargs["json"], headers=kwargs["headers"]))
    mcp_client.forget_sessions()
    caller = mcp_client.MCPClient(get_settings())
    url = "http://127.0.0.1/mcp"
    assert [tool["name"] for tool in caller.list_tools(url, headers=HEADERS)] == ["read_ticket"]
    result = caller.call_tool(url, "read_ticket", {}, headers=HEADERS)
    assert result["ticket"] == "TEST-1"
    with pytest.raises(mcp_client.MCPError):
        caller.call_tool(url, "delete_ticket", {}, headers=HEADERS)


def test_boss_client_over_real_loopback_http():
    import socket
    import threading

    import uvicorn
    from boss_engine.config import get_settings
    from boss_engine.services.mcp_client import MCPClient, forget_sessions

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        create_app(COMMAND, ["read_ticket"], TOKEN), access_log=False, log_level="critical"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        forget_sessions()
        caller = MCPClient(get_settings())
        url = f"http://127.0.0.1:{port}/mcp"
        assert [tool["name"] for tool in caller.list_tools(url, headers=HEADERS)] == ["read_ticket"]
        assert caller.call_tool(url, "read_ticket", {}, headers=HEADERS)["ticket"] == "TEST-1"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
        assert not thread.is_alive()


@pytest.mark.parametrize("changes", [
    {"command": ["relative-command"]}, {"read_tools": []}, {"ttl": 7200}, {"token": "short"},
    {"allowed_hosts": ["host.docker.internal"]},
    {"allowed_hosts": ["*.example.test"], "tls": True},
])
def test_unsafe_configuration_refused(changes):
    config = {"command": COMMAND, "read_tools": ["read_ticket"], "token": TOKEN, **changes}
    with pytest.raises(ValueError):
        create_app(**config)


def test_tls_alias_is_exact_and_still_requires_authentication():
    app = create_app(COMMAND, ["read_ticket"], TOKEN,
                     allowed_hosts=["host.docker.internal"], tls=True)
    with TestClient(app, base_url="https://host.docker.internal") as client:
        assert request(client, headers={}).status_code == 401
        assert "result" in request(client, method="initialize").json()
        assert request(client, headers={**HEADERS, "Host": "other.internal"}).status_code == 403


def test_adapter_uses_installed_roots_and_preserves_scoped_trust(tmp_path, monkeypatch):
    import ssl
    from types import SimpleNamespace
    from tools.mcp_personal_bridge import Adapter

    # The interpreter's own roots file, which a python.org build may not have installed: the test
    # names one so it does not depend on the machine it runs on.
    roots = str(tmp_path / "installed-roots.pem")
    Path(roots).write_text("")
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: SimpleNamespace(openssl_cafile=roots))
    monkeypatch.setenv("SSL_CERT_FILE", "/unrelated/shell-only.pem")
    clean = Adapter(COMMAND, [], str(tmp_path), 10)
    assert clean.environment["REQUESTS_CA_BUNDLE"] == roots
    assert clean.environment["NODE_EXTRA_CA_CERTS"] == roots
    scoped = Adapter(COMMAND, ["SSL_CERT_FILE"], str(tmp_path), 10)
    assert scoped.environment["REQUESTS_CA_BUNDLE"] == "/unrelated/shell-only.pem"
    assert "NODE_EXTRA_CA_CERTS" not in scoped.environment


def test_enterprise_roots_supplement_workstation_roots(tmp_path, monkeypatch):
    import ssl
    import subprocess
    from types import SimpleNamespace
    from tools.mcp_personal_bridge import Adapter

    def root(name):
        cert = tmp_path / (name + ".pem")
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                        "-subj","/CN="+name,"-addext","basicConstraints=critical,CA:TRUE",
                        "-keyout",str(tmp_path / (name+".key")),"-out",str(cert)],
                       capture_output=True, check=True)
        return cert
    public, private = root("workstation-root"), root("enterprise-root")
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: SimpleNamespace(openssl_cafile=str(public)))
    adapter = Adapter(COMMAND, [], str(tmp_path), 10, str(private))
    bundle = Path(adapter.environment["REQUESTS_CA_BUNDLE"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(bundle))
    assert set(context.get_ca_certs(binary_form=True)) == {
        ssl.PEM_cert_to_DER_cert(cert.read_text()) for cert in (public, private)}
    assert "PRIVATE KEY" not in bundle.read_text()


def test_configured_upstream_base_url_reaches_only_the_selected_adapter(monkeypatch):
    from tools.mcp_personal_bridge import Adapter

    captured = []
    original = Adapter.start

    async def start(adapter):
        captured.append(adapter.environment.get("METRICS_BASE_URL"))
        await original(adapter)

    monkeypatch.setattr(Adapter, "start", start)
    url = "https://monitoring.example.test/grafana"
    for endpoint in ({"variable": "METRICS_BASE_URL", "url": url}, None):
        app = create_app(COMMAND, ["read_ticket"], TOKEN, upstream_base_url=endpoint)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert "result" in request(client).json()
    assert captured == [url, None]


@pytest.mark.parametrize("variable,url", [
    ("PATH", "https://metrics.example.test"),
    ("GRAFANA_BASE_URL", "http://metrics.example.test"),
    ("GRAFANA_BASE_URL", "https://name:pass@metrics.example.test"),
    ("GRAFANA_BASE_URL", "https://metrics.example.test/?token=value"),
    ("GRAFANA_BASE_URL", "https://metrics.example.test:invalid/"),
])
def test_invalid_adapter_base_url_fails_at_setup(variable, url):
    with pytest.raises(ValueError):
        create_app(COMMAND, ["read_ticket"], TOKEN, upstream_base_url={"variable": variable, "url": url})


@pytest.mark.parametrize("width", [1, 2])
def test_overlapping_region_reads_have_isolated_transports(width, monkeypatch):
    import asyncio
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from tools.mcp_personal_bridge import Adapter

    entered = threading.Event()
    release = threading.Event()
    original = Adapter.request

    async def observe(self, method, params):
        if method == "tools/call" and params["arguments"].get("region") == "frankfurt":
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        return await original(self, method, params)

    monkeypatch.setattr(Adapter, "request", observe)
    with TestClient(create_app(COMMAND, ["read_ticket"], TOKEN, read_parallelism=width),
                    base_url="http://127.0.0.1") as local, ThreadPoolExecutor(2) as pool:
        def read(region):
            return request(local, "tools/call", {"name": "read_ticket", "arguments": {"region": region}}).json()

        first = pool.submit(read, "frankfurt")
        try:
            assert entered.wait(10)
            second = read("london")
        finally:
            release.set()
        first_home = json.loads(first.result()["result"]["content"][0]["text"])["home"]
        if width == 1:
            assert second["error"]["code"] == -32002
        else:
            assert json.loads(second["result"]["content"][0]["text"])["home"] != first_home
