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
    def __init__(self, url):
        self.request = type("R", (), {"url": url})()
        self.outcome = None

    def continue_(self):
        self.outcome = "continued"

    def abort(self, reason=None):
        self.outcome = "aborted"


@pytest.mark.parametrize("url,outcome", [
    ("https://example.com/app.js", "continued"),
    ("data:image/png;base64,AAAA", "continued"),
    ("http://169.254.169.254/latest/meta-data/", "aborted"),
    ("http://api:8000/v1/projects", "aborted"),
    ("http://127.0.0.1:8790/mcp", "aborted"),
    ("ws://kg-mcp:8790/", "aborted"),
    ("file:///etc/passwd", "aborted"),
    ("http://unknown.example.org/", "aborted"),
])
def test_the_browser_aborts_every_request_to_a_refused_address(resolver, url, outcome):
    route = _Route(url)
    web_intel._route_guard()(route)
    assert route.outcome == outcome


def test_the_browser_installs_the_guard_on_every_context(monkeypatch):
    calls = {}

    class Ctx:
        def route(self, pattern, handler):
            calls["route"] = pattern

        def new_page(self):
            return "page"

    class Browser:
        def new_context(self, **kw):
            calls["context"] = kw
            return Ctx()

        def close(self):
            pass

    class PW:
        chromium = type("C", (), {"launch": staticmethod(lambda **kw: Browser())})()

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
    assert calls["route"] == "**" and calls["context"].get("service_workers") == "block"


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
