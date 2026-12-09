"""web-intel never fetches inside the network; doc-render never writes outside its directory.

Both became reachable again once mcp-tools accepted BOSS's sign-in (R4-2, BOSS_MCP_TOOLS_TOKEN):
  * web-intel's fetch_page did ``httpx.get(url, follow_redirects=True)`` and Chromium's
    ``page.goto`` with no address check, from a container with direct egress — a prompt-injected
    agent could read cloud metadata (169.254.169.254) or call api:8000, kg-mcp, model-gateway,
    egress, host.docker.internal;
  * doc-render took a filename that already ended in ".pdf" as given, so "../x.pdf" or
    "/abs/x.pdf" wrote onto the shared artifacts volume.
The resolver is faked; no test touches the network.
"""
from __future__ import annotations

import httpx
import pytest

from boss_engine.identity import http as outbound
from tools import mcp_doc_render_server as doc_render
from tools import mcp_web_intel_server as web_intel

PUBLIC = "93.184.215.14"


@pytest.fixture()
def resolver(monkeypatch):
    table: dict[str, list[str]] = {"example.com": [PUBLIC], "www.example.com": [PUBLIC]}

    def resolve(host, port):
        if host not in table:
            raise OSError("no such host")
        return table[host]

    monkeypatch.setattr(outbound, "_resolve", resolve)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    return table


@pytest.fixture()
def wire(monkeypatch):
    """A fake network for httpx: records the URL connected to and the Host/SNI sent."""
    seen: list[dict] = []
    routes: dict[str, httpx.Response] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "host": request.headers.get("host"),
                     "sni": request.extensions.get("sni_hostname")})
        return routes.get(request.headers.get("host", ""), httpx.Response(200, text="<p>hello</p>"))

    monkeypatch.setattr(web_intel, "_HTTP_TRANSPORT", httpx.MockTransport(handler))
    return seen, routes


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "http://[::ffff:169.254.169.254]/",
    "http://127.0.0.1:8000/v1/health",
    "http://[::1]/",
    "http://10.0.0.5/",
    "http://100.64.0.1/",
    "http://[fd00::1]/",
    "http://[fe80::1]/",
    "http://api:8000/v1/projects",
    "http://kg-mcp:8790/mcp",
    "http://model-gateway:8092/",
    "http://host.docker.internal:3000/",
    "file:///etc/passwd",
])
@pytest.mark.parametrize("render", [False, True])
def test_internal_destinations_are_refused(resolver, wire, monkeypatch, url, render):
    monkeypatch.setattr(web_intel, "_with_browser",
                        lambda fn: pytest.fail("the browser must not start for a refused URL"))
    out = web_intel._fetch_page({"url": url, "render": render})
    assert "error" in out
    assert wire[0] == []
    assert "error" in web_intel._study_site({"url": url})


def test_a_name_that_resolves_privately_is_refused(resolver, wire):
    resolver["evil.example.net"] = ["192.168.1.10"]
    resolver["mixed.example.net"] = [PUBLIC, "169.254.169.254"]   # a rebinding answer
    for host in ("evil.example.net", "mixed.example.net"):
        out = web_intel._fetch_page({"url": f"http://{host}/", "render": False})
        assert out["error"].startswith("refused"), out
    assert wire[0] == []


def test_a_redirect_to_a_private_address_is_refused(resolver, wire):
    seen, routes = wire
    routes["example.com"] = httpx.Response(302, headers={"location": "http://169.254.169.254/x"})
    out = web_intel._fetch_page({"url": "http://example.com/", "render": False})
    assert out["error"].startswith("refused"), out
    assert len(seen) == 1                       # the hop to the metadata address never happened


def test_a_public_url_is_fetched_pinned_to_the_checked_address(resolver, wire):
    seen, routes = wire
    routes["example.com"] = httpx.Response(301, headers={"location": "https://www.example.com/a"})
    out = web_intel._fetch_page({"url": "http://example.com/", "render": False})
    assert out.get("status") == 200 and "hello" in out["text"], out
    assert out["final_url"] == "https://www.example.com/a"
    assert seen[0]["url"].startswith(f"http://{PUBLIC}/") and seen[0]["host"] == "example.com"
    assert seen[1]["url"].startswith(f"https://{PUBLIC}/a")
    assert seen[1]["host"] == "www.example.com" and seen[1]["sni"] == "www.example.com"


class _Route:
    def __init__(self, url, method="GET"):
        self.request = type("R", (), {"url": url, "method": method, "post_data_buffer": None,
                                      "headers": {"accept": "*/*", "host": "ignored"}})()
        self.outcome = None
        self.fulfilled = None

    def continue_(self):
        self.outcome = "continued"          # Chromium would connect itself: must never happen

    def fulfill(self, status, headers, body):
        self.outcome = "fulfilled"
        self.fulfilled = {"status": status, "headers": headers, "body": body}

    def abort(self, reason=None):
        self.outcome = "aborted"


@pytest.mark.parametrize("url,outcome", [
    ("https://example.com/app.js", "fulfilled"),
    ("http://169.254.169.254/latest/meta-data/", "aborted"),
    ("http://api:8000/v1/projects", "aborted"),
    ("http://127.0.0.1:8790/mcp", "aborted"),
    ("file:///etc/passwd", "aborted"),
    ("http://unknown.example.org/", "aborted"),
])
def test_every_browser_request_is_served_from_python_or_aborted(resolver, wire, url, outcome):
    route = _Route(url)
    web_intel._route_handler(route)
    assert route.outcome == outcome            # never "continued": Chromium never connects itself


def test_a_redirect_inside_the_browser_is_checked_hop_by_hop(resolver, wire):
    seen, routes = wire
    routes["example.com"] = httpx.Response(302, headers={"location": "http://169.254.169.254/x"})
    route = _Route("http://example.com/")
    web_intel._route_handler(route)
    assert route.outcome == "aborted" and len(seen) == 1


def test_a_rebinding_name_is_refused_in_the_browser(resolver, wire):
    resolver["rebind.example.net"] = [PUBLIC, "10.0.0.7"]
    route = _Route("http://rebind.example.net/")
    web_intel._route_handler(route)
    assert route.outcome == "aborted" and wire[0] == []


def test_a_name_only_the_proxy_resolves_is_refused_unless_allowed(resolver, wire, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    monkeypatch.delenv("BOSS_WEB_INTEL_ALLOW_PROXY_ONLY_NAMES", raising=False)
    out = web_intel._fetch_page({"url": "https://intranet-wiki.example.org/", "render": False})
    assert out["error"].startswith("refused") and "resolve" in out["error"]
    monkeypatch.setenv("BOSS_WEB_INTEL_ALLOW_PROXY_ONLY_NAMES", "1")
    assert web_intel._refused("https://intranet-wiki.example.org/") is None
    # Internal-looking names never go to the proxy, opt-in or not.
    assert web_intel._refused("https://wiki.corp/") is not None


def test_the_browser_is_built_to_never_connect_itself(monkeypatch):
    calls = {}

    class Ctx:
        def route(self, pattern, handler):
            calls["route"] = (pattern, handler)

        def route_web_socket(self, pattern, handler):
            calls["ws"] = (pattern, handler)

        def new_page(self):
            return "page"

    class Browser:
        def new_context(self, **kw):
            calls["context"] = kw
            return Ctx()

        def close(self):
            pass

    def launch(**kw):
        calls["launch"] = kw
        return Browser()

    class PW:
        chromium = type("C", (), {"launch": staticmethod(launch)})()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import sys
    import types

    fake = types.ModuleType("playwright.sync_api")
    fake.sync_playwright = lambda: PW()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    assert web_intel._with_browser(lambda page: page) == "page"
    assert calls["route"] == ("**", web_intel._route_handler)
    assert calls["ws"] == ("**", web_intel._close_web_socket)
    assert calls["context"].get("service_workers") == "block"
    assert f"--proxy-server={web_intel.DEAD_PROXY}" in calls["launch"]["args"]
    assert "--proxy-bypass-list=<-loopback>" in calls["launch"]["args"]


# ---- the real browser ----------------------------------------------------------------------------

class _Listener:
    """A real loopback HTTP/WebSocket listener holding a secret; records every connection."""

    def __init__(self):
        import socket
        import threading

        self.hits = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            try:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                             b"Access-Control-Allow-Origin: *\r\nContent-Length: 13\r\n\r\n"
                             b"INTERNALCREDS")
            finally:
                conn.close()

    def close(self):
        self.sock.close()


def _off_loop(fn, *args):
    """The server calls the browser from a worker thread (run_in_threadpool); Playwright's sync
    API refuses a thread that has an asyncio loop, which a test runner's main thread may."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        return pool.submit(fn, *args).result(timeout=180)


@pytest.fixture()
def chromium():
    def launch():
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()

    try:
        _off_loop(launch)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no Chromium for Playwright here: {type(exc).__name__}: {str(exc)[:120]}")


@pytest.fixture()
def listener():
    held = _Listener()
    yield held
    held.close()


def test_real_chromium_never_reaches_an_internal_listener(chromium, resolver, wire, listener,
                                                          monkeypatch):
    """An allowed page that redirects to an internal address, fetches one, opens a WebSocket to
    one and loads an image from one: no byte of the internal body appears and the listener is
    never connected to."""
    monkeypatch.setattr(web_intel, "NAV_SETTLE_MS", 1500)
    seen, routes = wire
    internal = f"127.0.0.1:{listener.port}"
    page = f"""<html><body><h1>public page</h1><p id=out>start</p>
<img src="http://{internal}/pixel.png">
<script>
const out = document.getElementById('out');
fetch('http://{internal}/secret').then(r => r.text()).then(t => out.textContent += ' F:' + t)
  .catch(() => out.textContent += ' F:blocked');
fetch('http://kg-mcp:8790/mcp').then(r => r.text()).then(t => out.textContent += ' K:' + t)
  .catch(() => out.textContent += ' K:blocked');
const ws = new WebSocket('ws://{internal}/');
ws.onopen = () => out.textContent += ' W:open';
ws.onmessage = (m) => out.textContent += ' W:' + m.data;
ws.onclose = () => out.textContent += ' W:closed';
</script></body></html>"""
    routes["example.com"] = httpx.Response(200, headers={"content-type": "text/html"}, text=page)
    routes["www.example.com"] = httpx.Response(
        302, headers={"location": f"http://{internal}/secret"})

    out = _off_loop(web_intel._fetch_page, {"url": "http://example.com/"})
    assert "error" not in out, out
    assert "public page" in out["text"]
    assert "INTERNALCREDS" not in out["text"]
    assert "F:blocked" in out["text"] and "K:blocked" in out["text"]
    # The WebSocket is Playwright's routed stand-in, closed at once: it never reaches a server.
    assert "W:closed" in out["text"] and "W:INTERNAL" not in out["text"]

    redirected = _off_loop(web_intel._fetch_page, {"url": "http://www.example.com/"})
    assert "INTERNALCREDS" not in str(redirected)
    assert listener.hits == 0, "Chromium connected to an internal listener"


@pytest.mark.parametrize("name", ["../x.pdf", "/abs/x.pdf", "a/../../x.pdf", "..\\..\\x.pdf",
                                  "../../etc/cron.d/x", "report.pdf", None])
def test_doc_render_writes_only_inside_its_directory(name):
    out = doc_render.output_path(name)
    assert out.parent == doc_render.OUT_DIR.resolve()
    assert out.suffix == ".pdf" and "/" not in out.name and ".." not in out.name


def test_doc_render_tool_uses_the_confined_path(monkeypatch, tmp_path):
    monkeypatch.setattr(doc_render, "OUT_DIR", tmp_path.resolve())
    monkeypatch.setattr(doc_render, "render_markdown_pdf", lambda *a, **k: b"%PDF-1.4 fixture")
    monkeypatch.setattr(doc_render, "pdf_page_count", lambda pdf: 1)
    out = doc_render._render_markdown_pdf({"markdown": "# hi", "filename": "../../escape.pdf"})
    assert out["status"] == "rendered"
    assert out["filename"] == "escape.pdf" and (tmp_path / "escape.pdf").exists()
    assert not (tmp_path.parent.parent / "escape.pdf").exists()
