"""Outbound webhooks and every user-supplied URL go through the ONE SSRF guard, pinned (#592).

Security review pack (PENTEST_CHECKLIST section 4): outbound webhook delivery checked only the
scheme and posted with plain ``httpx.post``, so a webhook endpoint could point at the cloud
metadata service, BOSS's own API on loopback or the database. And the shared guard
(services/outbound_guard.check_url) judged a name's addresses, then httpx resolved the name
AGAIN at connect time: a DNS-rebinding name answered public to the check and private to the
connect.

Now ``outbound_guard.PinnedTransport`` judges every request (the first and each redirect) and
dials the very address it judged; outbound webhooks, MCP servers, A2A agents, Agent Protocol
servers and the LLM gateway test send through it. The last test keeps it that way: a module that
calls a user-supplied URL may not call httpx directly.
"""
from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from boss_engine.services import outbound_guard as og
from boss_engine.services import webhooks

PUBLIC = "192.0.2.10"       # judged public in these tests by the fake classifier below
PUBLIC_2 = "192.0.2.11"


@pytest.fixture(autouse=True)
def _strict(monkeypatch):
    """The suite's conftest allows loopback test servers; these tests are the guard's own."""
    from boss_engine.config import get_settings

    monkeypatch.setattr(og, "TEST_LOOPBACK_ALLOWED", False)
    monkeypatch.setattr(get_settings(), "outbound_allow_private", "")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY",
                 "all_proxy", "BOSS_UPSTREAM_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # 192.0.2.0/24 is documentation space (not global); treat it as the public internet here so
    # no test needs a real public address.
    real_is_public = og.is_public
    monkeypatch.setattr(og, "is_public",
                        lambda a: a.startswith("192.0.2.") or real_is_public(a))


class _Resolver:
    """A resolver whose answers change call by call (a rebinding name)."""

    def __init__(self, answers: dict[str, list[list[str]]]):
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        seq = self.answers.get(host)
        if not seq:
            raise OSError("no such host")
        return seq.pop(0) if len(seq) > 1 else seq[0]


class _Wire(httpx.BaseTransport):
    """What actually reaches the network: the dialled URL, Host header and TLS name."""

    def __init__(self, replies=None):
        self.sent: list[httpx.Request] = []
        self.replies = list(replies or [])

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        if self.replies:
            status, headers = self.replies.pop(0)
            return httpx.Response(status, headers=headers, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)


@pytest.fixture
def wire(monkeypatch):
    w = _Wire()
    monkeypatch.setattr(og.PinnedTransport, "_transport", lambda self, key, proxy: w)
    return w


def _resolve(monkeypatch, answers):
    r = _Resolver(answers)
    monkeypatch.setattr(og, "_resolve", r)
    return r


# ── pinning ──────────────────────────────────────────────────────────────────────────────────


def test_the_address_checked_is_the_address_dialled_a_rebinding_name_gets_nowhere(monkeypatch,
                                                                                   wire):
    # First answer public (the check), every later answer loopback (a second resolution).
    _resolve(monkeypatch, {"hooks.example.com": [[PUBLIC], ["127.0.0.1"]]})
    resp = og.post("https://hooks.example.com/in", purpose="test", content=b"{}")
    assert resp.status_code == 200
    (sent,) = wire.sent
    assert sent.url.host == PUBLIC                          # dialled the checked address
    assert sent.headers["host"] == "hooks.example.com"      # the server still sees its name
    assert sent.extensions["sni_hostname"] == "hooks.example.com"   # TLS checks the NAME


def test_a_name_that_does_not_resolve_here_is_never_dialled(monkeypatch, wire):
    _resolve(monkeypatch, {})
    with pytest.raises(httpx.ConnectError):
        og.post("https://nowhere.example.com/", purpose="test")
    assert wire.sent == []


def test_a_mixed_public_and_private_answer_gets_nothing(monkeypatch, wire):
    _resolve(monkeypatch, {"mixed.example.com": [[PUBLIC, "10.0.0.5"]]})
    with pytest.raises(og.OutboundBlocked):
        og.post("https://mixed.example.com/", purpose="test")
    assert wire.sent == []


def test_a_dead_checked_address_falls_back_to_the_next_checked_one(monkeypatch):
    _resolve(monkeypatch, {"two.example.com": [[PUBLIC, PUBLIC_2]]})
    dialled: list[str] = []

    class Flaky(httpx.BaseTransport):
        def handle_request(self, request):
            dialled.append(request.url.host)
            if request.url.host == PUBLIC:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(204, request=request)

    monkeypatch.setattr(og.PinnedTransport, "_transport", lambda self, key, proxy: Flaky())
    assert og.post("http://two.example.com/", purpose="test").status_code == 204
    assert dialled == [PUBLIC, PUBLIC_2]


# ── every blocked class, on the pinned path ─────────────────────────────────────────────────


BLOCKED = [
    ("http://169.254.169.254/latest/meta-data/", {}),                 # metadata
    ("http://metadata.google.internal/", {}),                         # metadata name
    ("http://[fd00:ec2::254]/", {}),                                  # metadata over IPv6
    ("http://127.0.0.1:8000/v1/projects", {}),                        # loopback
    ("http://[::1]/", {}),
    ("http://localhost/", {"localhost": [["127.0.0.1"]]}),
    ("http://10.0.0.5:9999/", {}),                                    # RFC 1918
    ("http://192.168.1.10/", {}),
    ("http://172.16.0.1/", {}),
    ("http://100.64.0.1/", {}),                                       # CGNAT
    ("http://169.254.10.10/", {}),                                    # link-local
    ("http://[fe80::1]/", {}),
    ("http://[fd12::1]/", {}),                                        # ULA
    ("http://[::ffff:169.254.169.254]/", {}),                         # IPv4-mapped metadata
    ("http://[::ffff:127.0.0.1]/", {}),                               # IPv4-mapped loopback
    ("http://[64:ff9b::a00:5]/", {}),                                 # NAT64 of 10.0.0.5
    ("http://0.0.0.0/", {}),
    ("http://2130706433/", {"2130706433": [["127.0.0.1"]]}),          # decimal spelling
    ("http://db:5432/", {"db": [["172.18.0.3"]]}),                    # a compose service
    ("http://internal.example.com/", {"internal.example.com": [["10.1.2.3"]]}),
]


@pytest.mark.parametrize("url,answers", BLOCKED)
def test_every_private_link_local_metadata_and_loopback_target_is_refused(monkeypatch, wire,
                                                                          url, answers):
    _resolve(monkeypatch, answers)
    with pytest.raises(og.OutboundBlocked):
        og.post(url, purpose="test")
    with pytest.raises(httpx.HTTPError):                   # callers' httpx handling sees it
        og.post(url, purpose="test")
    assert wire.sent == []


def test_metadata_stays_refused_even_when_an_operator_allows_private(monkeypatch, wire):
    from boss_engine.config import get_settings

    monkeypatch.setattr(get_settings(), "outbound_allow_private", "169.254.0.0/16,10.0.0.0/8")
    _resolve(monkeypatch, {})
    with pytest.raises(og.OutboundBlocked):
        og.post("http://169.254.169.254/latest/meta-data/", purpose="test")
    assert og.post("http://10.0.0.5/", purpose="test").status_code == 200   # the opt-in works
    assert [r.url.host for r in wire.sent] == ["10.0.0.5"]


# ── redirects ────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("location", [
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1:8000/v1/projects",
    "http://10.0.0.5/",
    "http://rebind.example.com/",
])
def test_a_followed_redirect_to_a_blocked_range_is_refused(monkeypatch, location):
    _resolve(monkeypatch, {"hooks.example.com": [[PUBLIC]],
                           "rebind.example.com": [["192.168.0.9"]]})
    wire = _Wire(replies=[(302, {"location": location})])
    monkeypatch.setattr(og.PinnedTransport, "_transport", lambda self, key, proxy: wire)
    with pytest.raises(og.OutboundBlocked):
        og.request("GET", "https://hooks.example.com/", purpose="test", follow_redirects=True)
    assert [r.url.host for r in wire.sent] == [PUBLIC]     # the redirect was never dialled


def test_the_client_ignores_environment_proxy_mounts(monkeypatch, wire):
    """An environment proxy mounted by httpx would bypass the transport (and the pin); the
    proxy decision is made inside the transport instead."""
    monkeypatch.setenv("HTTPS_PROXY", "http://192.0.2.50:3128")
    with og.guarded_client(purpose="test") as client:
        assert client._mounts == {}
        assert isinstance(client._transport, og.PinnedTransport)


# ── outbound webhooks ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("url,answers", BLOCKED)
def test_a_webhook_endpoint_in_a_blocked_range_is_refused_when_saved(monkeypatch, url, answers):
    _resolve(monkeypatch, answers)
    with pytest.raises(ValueError):
        webhooks.WebhookService._validate_url(url)


def test_a_public_webhook_endpoint_is_accepted(monkeypatch):
    _resolve(monkeypatch, {"hooks.example.com": [[PUBLIC]]})
    assert webhooks.WebhookService._validate_url(" https://hooks.example.com/in ") == \
        "https://hooks.example.com/in"


def test_webhook_delivery_is_pinned_and_follows_no_redirect(monkeypatch):
    _resolve(monkeypatch, {"hooks.example.com": [[PUBLIC], ["169.254.169.254"]]})
    wire = _Wire(replies=[(307, {"location": "http://169.254.169.254/"})])
    monkeypatch.setattr(og.PinnedTransport, "_transport", lambda self, key, proxy: wire)
    service = webhooks.WebhookService(settings=None)   # type: ignore[arg-type]
    assert service._post is webhooks._pinned_post
    resp = service._post("https://hooks.example.com/in", content=b"{}",
                         headers={"Content-Type": "application/json"}, timeout=5,
                         follow_redirects=True)      # a caller cannot turn redirects on
    assert resp.status_code == 307                   # recorded as the answer, not followed
    assert [r.url.host for r in wire.sent] == [PUBLIC]


# ── the class: no module that calls a user-supplied URL calls httpx directly ─────────────────

ROOT = Path(__file__).resolve().parents[1] / "boss_engine"

#: Modules whose outbound calls go to a URL a person or an admin typed. Each sends through
#: outbound_guard (post / stream / request / guarded_client). A direct ``httpx.<verb>(…)`` or
#: ``httpx.Client(…)`` is allowed only where the line is a test seam with an injected transport
#: or BOSS's own loopback listener, listed here with its reason.
USER_URL_MODULES = {
    "services/webhooks.py": set(),
    "services/mcp_client.py": set(),
    "services/llm_gateway.py": set(),
    "protocols/a2a_client.py": {"Client"},          # only with an injected test transport
    "protocols/agent_protocol_client.py": {"Client"},   # only with an injected test transport
}
DIRECT = {"get", "post", "put", "patch", "delete", "request", "stream", "Client", "AsyncClient"}


def _direct_httpx_calls(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx"
                and node.func.attr in DIRECT):
            found.append((node.lineno, node.func.attr))
    return found


@pytest.mark.parametrize("module", sorted(USER_URL_MODULES))
def test_user_url_modules_send_only_through_the_pinned_guard(module):
    path = ROOT / module
    allowed = USER_URL_MODULES[module]
    stray = [(line, attr) for line, attr in _direct_httpx_calls(path) if attr not in allowed]
    assert not stray, (
        f"{module} calls httpx directly at {stray}: a user-supplied URL must go through "
        "services/outbound_guard (post / stream / request / guarded_client) so it is judged "
        "and pinned")
    assert "outbound_guard" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("module", ["protocols/a2a_client.py",
                                    "protocols/agent_protocol_client.py"])
def test_a_direct_client_only_ever_carries_an_injected_transport(module):
    tree = ast.parse((ROOT / module).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx"
                and node.func.attr == "Client"):
            names = {k.arg for k in node.keywords}
            assert "transport" in names, f"{module}:{node.lineno} builds an unguarded Client"
