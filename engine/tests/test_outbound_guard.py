"""Security audit C-03: one SSRF guard for outbound calls to configured URLs.

The MCP client called whatever URL a server row held — the cloud metadata service, BOSS's own
API on loopback, the database's host. Now every MCP request (and each secret-store call) passes
services/outbound_guard.check_url first:

* cloud metadata is never reachable, whatever any allowlist says;
* loopback / private / link-local is reachable only when an operator allowed it
  (BOSS_OUTBOUND_ALLOW_PRIVATE, the MCP URL allowlist, BOSS's own built-in servers) — so the
  operator's `http://host.docker.internal:8001/mcp` keeps working once listed;
* redirects are re-checked hop by hop.
"""
from __future__ import annotations

import urllib.request

import httpx
import pytest

from boss_engine.services import outbound_guard as og


@pytest.fixture(autouse=True)
def _strict(monkeypatch):
    """The suite's conftest allows loopback test servers; these tests are the guard's own."""
    monkeypatch.setattr(og, "TEST_LOOPBACK_ALLOWED", False)
    monkeypatch.delenv("BOSS_MCP_URL_ALLOWLIST", raising=False)
    _allow(monkeypatch, "")


def _allow(monkeypatch, value: str) -> None:
    from boss_engine.config import get_settings

    monkeypatch.setattr(get_settings(), "outbound_allow_private", value)


def _resolves(monkeypatch, table: dict[str, list[str]]) -> None:
    def fake(host: str, port: int) -> list[str]:
        if host in table:
            return table[host]
        raise OSError("no such host")

    monkeypatch.setattr(og, "_resolve", fake)


BLOCKED = [
    "http://127.0.0.1:8000/v1/projects",
    "http://localhost:8000/",
    "http://[::1]/",
    "http://10.0.0.5/",
    "http://192.168.1.10/",
    "http://172.16.0.1/",
    "http://100.64.0.1/",            # CGNAT
    "http://169.254.10.10/",         # link-local
    "http://[fe80::1]/",
    "http://[fd12::1]/",             # ULA
    "http://[::ffff:127.0.0.1]/",    # IPv4-mapped loopback
    "http://0.0.0.0/",
]

METADATA = [
    "http://169.254.169.254/latest/meta-data/",
    "http://[fd00:ec2::254]/",
    "http://100.100.100.200/",
    "http://168.63.129.16/",
    "http://[::ffff:169.254.169.254]/",
    "http://[64:ff9b::a9fe:a9fe]/",     # NAT64 spelling of 169.254.169.254
    "http://metadata.google.internal/computeMetadata/v1/",
]


@pytest.mark.parametrize("url", BLOCKED)
def test_internal_addresses_are_refused_by_default(monkeypatch, url):
    _resolves(monkeypatch, {"localhost": ["127.0.0.1"]})
    with pytest.raises(og.OutboundBlocked):
        og.check_url(url)


@pytest.mark.parametrize("url", METADATA)
def test_cloud_metadata_is_never_reachable_whatever_is_allowed(monkeypatch, url):
    _allow(monkeypatch, "*")
    with pytest.raises(og.OutboundBlocked, match="metadata"):
        og.check_url(url, allow=lambda _u: True)


def test_a_name_that_resolves_to_metadata_is_refused(monkeypatch):
    _resolves(monkeypatch, {"innocent.example.com": ["169.254.169.254"]})
    _allow(monkeypatch, "innocent.example.com")
    with pytest.raises(og.OutboundBlocked, match="metadata"):
        og.check_url("https://innocent.example.com/")


def test_a_public_name_passes_and_a_mixed_answer_does_not(monkeypatch):
    _resolves(monkeypatch, {"api.example.com": ["93.184.216.34"],
                            "rebind.example.com": ["93.184.216.34", "10.0.0.1"]})
    assert og.check_url("https://api.example.com/x") == ["93.184.216.34"]
    with pytest.raises(og.OutboundBlocked):
        og.check_url("https://rebind.example.com/x")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://x/", "ftp://x/", "http://u:p@example.com/"])
def test_only_plain_http_urls(url):
    with pytest.raises(og.OutboundBlocked):
        og.check_url(url)


def test_an_unresolvable_public_name_is_left_to_fail_on_its_own(monkeypatch):
    _resolves(monkeypatch, {})
    assert og.check_url("https://nowhere.example.com/") == []


def test_an_internal_name_only_the_proxy_could_resolve_is_refused(monkeypatch):
    _resolves(monkeypatch, {})
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with pytest.raises(og.OutboundBlocked, match="internal name"):
        og.check_url("https://jira.corp.internal/")


def test_the_operator_allowlist_lets_a_named_private_host_through(monkeypatch):
    _resolves(monkeypatch, {"host.docker.internal": ["192.168.65.254"]})
    _allow(monkeypatch, "host.docker.internal:8001")
    assert og.check_url("http://host.docker.internal:8001/mcp") == ["192.168.65.254"]
    with pytest.raises(og.OutboundBlocked):
        og.check_url("http://host.docker.internal:5432/")      # another port: not listed
    _allow(monkeypatch, "10.0.0.0/8")
    assert og.check_url("http://10.1.2.3:8080/") == ["10.1.2.3"]


# ── MCP: the client asks the guard before every request ───────────────────────────────────


class _Settings:
    pass


def _client(**kw):
    from boss_engine.services.mcp_client import MCPClient

    return MCPClient(_Settings(), **kw)  # type: ignore[arg-type]


def _no_network(monkeypatch) -> list:
    sent: list = []

    def post(url, **_kw):
        sent.append(url)
        raise AssertionError("the guard should have refused before any request")

    monkeypatch.setattr(og, "post", post)
    monkeypatch.setattr(httpx, "post", post)
    return sent


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8000/mcp",
                                 "http://10.0.0.7:9000/mcp"])
def test_the_mcp_client_refuses_an_internal_server_before_sending(monkeypatch, url):
    from boss_engine.services.mcp_client import MCPCallFailed

    sent = _no_network(monkeypatch)
    with pytest.raises(MCPCallFailed) as refused:
        _client().list_tools(url)
    assert sent == []
    assert refused.value.retryable is False


def test_the_operators_host_docker_internal_server_works_once_listed(monkeypatch):
    """The operator's own sample: http://host.docker.internal:8001/mcp."""
    from boss_engine.services.mcp_client import MCPCallFailed

    _resolves(monkeypatch, {"host.docker.internal": ["192.168.65.254"]})
    url = "http://host.docker.internal:8001/mcp"
    _no_network(monkeypatch)
    with pytest.raises(MCPCallFailed):
        _client().list_tools(url)
    # Allowed three ways: the org's MCP URL allowlist, BOSS_MCP_URL_ALLOWLIST, BOSS_OUTBOUND_ALLOW_PRIVATE.
    client = _client(allow_patterns=["http://host.docker.internal:8001"])
    client._guard(url)
    monkeypatch.setenv("BOSS_MCP_URL_ALLOWLIST", "host.docker.internal:8001")
    _client()._guard(url)
    monkeypatch.delenv("BOSS_MCP_URL_ALLOWLIST")
    _allow(monkeypatch, "host.docker.internal")
    _client()._guard(url)


def test_a_listed_pattern_never_reaches_metadata(monkeypatch):
    from boss_engine.services.mcp_client import MCPCallFailed

    with pytest.raises(MCPCallFailed, match="metadata"):
        _client(allow_patterns=["http://169.254.169.254"])._guard("http://169.254.169.254/mcp")


def test_boss_own_built_in_servers_pass(monkeypatch):
    _resolves(monkeypatch, {"mcp-tools": ["172.18.0.5"], "kg-mcp": ["172.18.0.6"]})
    _client()._guard("http://mcp-tools:8770/mcp")
    _client()._guard("http://kg-mcp:8790/mcp")


def test_a_stdio_server_is_bridged_by_boss_and_not_judged_as_a_url():
    _client()._guard("stdio://project/template")


def test_the_mcp_client_calls_the_guard_on_every_transport():
    """Each place the client opens a connection asks the guard first (POST, the SSE probe, the
    SSE stream and its message endpoint)."""
    import inspect

    from boss_engine.services import mcp_client

    src = inspect.getsource(mcp_client.MCPClient)
    for method in ("_post", "_speaks_sse", "_sse_call"):
        body = inspect.getsource(getattr(mcp_client.MCPClient, method))
        assert "self._guard(" in body, method
    assert "self._guard(endpoint)" in src


# ── redirects ──────────────────────────────────────────────────────────────────────────────


def test_httpx_redirects_are_rechecked(monkeypatch):
    _resolves(monkeypatch, {"public.example.com": ["93.184.216.34"]})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example.com":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/"})
        return httpx.Response(200, text="secret")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True,
                      event_hooks=og.httpx_hooks()) as c:
        with pytest.raises(og.OutboundBlocked):
            c.get("https://public.example.com/")


def test_urllib_redirects_are_rechecked():
    handler = og.GuardedRedirectHandler()
    req = urllib.request.Request("https://public.example.com/")
    with pytest.raises(og.OutboundBlocked):
        handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:5432/")


# ── secret stores: the operator's address, but never metadata ─────────────────────────────


def test_a_secret_store_never_calls_metadata(monkeypatch):
    from boss_engine.services.secret_backends import SecretStoreUnreachable, VaultKvBackend

    def no_urlopen(*_a, **_k):
        raise AssertionError("the guard should have refused first")

    monkeypatch.setattr(urllib.request, "urlopen", no_urlopen)
    with pytest.raises(SecretStoreUnreachable, match="metadata"):
        VaultKvBackend("http://169.254.169.254", "t").get("k")


def test_a_secret_store_redirect_is_checked_too(monkeypatch):
    """The store's first URL is the operator's; a redirect it answers with is judged afresh."""
    from boss_engine.services.secret_backends import SecretStoreUnreachable, VaultKvBackend

    _resolves(monkeypatch, {"vault.example.com": ["93.184.216.34"]})

    def opener(request, timeout, handlers):
        redirect = next(h for h in handlers if isinstance(h, og.GuardedRedirectHandler))
        redirect.redirect_request(request, None, 307, "Temporary Redirect", {},
                                  "http://169.254.169.254/latest/meta-data/")
        raise AssertionError("the redirect should have been refused")

    monkeypatch.setattr(og, "_open_url", opener)
    with pytest.raises(SecretStoreUnreachable, match="metadata"):
        VaultKvBackend("https://vault.example.com", "t").get("k")


@pytest.mark.parametrize("url,kind", [
    ("http://host.docker.internal:8001/mcp", "private"),
    ("http://10.1.2.3/", "private"),
    ("http://169.254.169.254/", "metadata"),
    ("https://public.example.com/", "public"),
    ("https://nowhere.example.com/", "unknown"),
    ("http://printer.local/", "private"),          # does not resolve, internal-looking
])
def test_what_kind_of_destination_a_url_is(monkeypatch, url, kind):
    _resolves(monkeypatch, {"host.docker.internal": ["192.168.65.254"],
                            "public.example.com": ["93.184.216.34"]})
    assert og.destination_kind(url) == kind


def test_an_allowed_private_destination_is_scheme_host_and_port():
    assert og.origin_of("http://host.docker.internal:8001/mcp") == "http://host.docker.internal:8001"
    assert og.origin_of("https://Grafana.LAN/mcp") == "https://grafana.lan:443"
