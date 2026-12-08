"""Every provider's key proof goes through ONE real httpx call path (laptop P0, 2026-12-08).

OpenRouter's proof read "No reply from OpenRouter (RuntimeError: request() got an unexpected
keyword argument 'extensions')" and held its money: default_http passed `extensions=` to the
module-level httpx.request(), which takes none, and it applied GitHub's address pin to every
model host. The old test replaced httpx.request with a stand-in that accepted the keyword, so the
real client never ran. Here the REAL httpx client runs end to end; only the wire is a
MockTransport (setup_checks.TRANSPORT). A failure BOSS raises before sending is a BOSS bug that
was provably not sent — never "no reply, billing unknown"."""
from __future__ import annotations

import json
import socket

import httpx
import pytest

from boss_engine.services import setup_checks
from boss_engine.services.connection_spend import describe_outcome, outcome_of
from boss_engine.services.setup_service import PROVIDERS, model_key_details

KEY = "proof-test-not-a-real-key-0123456789"
KEYED = ["openrouter", "openai", "anthropic", "gemini", "xai", "custom"]
CUSTOM_BASE = "https://llm.example.test/v1"


def _details(provider):
    return model_key_details(provider=provider,
                             base_url=CUSTOM_BASE if provider == "custom" else "",
                             model="m-test")


@pytest.fixture()
def wire(monkeypatch):
    """The real client with a recorded wire; DNS must not be consulted for a model host."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"usage": {"prompt_tokens": 3, "completion_tokens": 1}})

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(handler))

    def no_dns(*a, **k):
        raise AssertionError("a model call must not run GitHub's address pin")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    return sent


def test_the_catalogue_names_every_keyed_provider():
    assert {p for p, spec in PROVIDERS.items() if spec.get("kind") == "api_key"
            and p != "typesafe"} <= set(KEYED)


@pytest.mark.parametrize("provider", KEYED)
def test_each_providers_proof_has_the_right_call_shape(provider, wire):
    d = _details(provider)
    api = PROVIDERS[provider]["api"]
    result = setup_checks.complete_once(api=api, endpoint=d["endpoint"], api_key=KEY,
                                        model=d["model"])
    assert result["ok"] is True and result["status"] == 200
    [request] = wire
    assert request.method == "POST"
    assert str(request.url) == d["endpoint"]                       # the name, not a pinned IP
    assert "sni_hostname" not in request.extensions
    if api == "anthropic":
        assert request.headers["x-api-key"] == KEY
        assert request.headers["anthropic-version"]
        assert "authorization" not in request.headers
    else:
        assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["model"] == d["model"] and body["messages"][0]["content"] == "Reply with OK"
    assert (body.get("max_tokens") or body.get("max_completion_tokens")) == 5


@pytest.mark.parametrize("provider", KEYED)
def test_a_client_that_cannot_build_the_request_is_a_boss_bug_not_sent(provider, monkeypatch):
    """The exact laptop failure: a keyword the installed httpx does not take."""
    def broken(self, *a, **k):
        raise TypeError("request() got an unexpected keyword argument 'extensions'")

    monkeypatch.setattr(httpx.Client, "build_request", broken)
    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(
        lambda r: pytest.fail("nothing may be sent")))
    d = _details(provider)
    result = setup_checks.complete_once(api=PROVIDERS[provider]["api"], endpoint=d["endpoint"],
                                        api_key=KEY, model=d["model"])
    assert result["ok"] is False and result["not_sent"] == "boss_bug"
    assert result["state"] == "failed" and result["status"] is None
    assert "TypeError" in result["error"] and KEY not in result["error"]


def test_no_connection_is_proven_not_sent(monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(refuse))
    answer = setup_checks.model_http("POST", "https://api.openai.com/v1/chat/completions",
                                     headers={}, json_body={})
    assert answer.status == 0 and answer.not_sent == "unreachable"


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.WriteError,
                                   httpx.RemoteProtocolError])
def test_a_failure_after_connecting_is_not_claimed_unsent(monkeypatch, error):
    """Bytes may have reached the provider: the hold stays (not not_sent)."""
    def slow(request):
        raise error("failed after connecting", request=request)

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(slow))
    answer = setup_checks.model_http("POST", "https://api.openai.com/v1/chat/completions",
                                     headers={}, json_body={})
    assert answer.status == 0 and answer.not_sent == ""


def test_github_enterprise_pin_runs_through_the_real_client(monkeypatch):
    """The GHES pin (#484) passes sni_hostname as a REAL httpx extension, to the checked IP.
    192.0.2.x (TEST-NET) is not global, so the server is listed as the operator's own private
    GHES — the address rule (github_urls.address_problem) still runs and allows it."""
    from boss_engine.identity import github_urls

    monkeypatch.setenv(github_urls.PRIVATE_SERVERS_ENV, "ghe.example.test")
    assert github_urls.address_problem("ghe.example.test", "192.0.2.10") is None
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", port))])
    sent: list[httpx.Request] = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"login": "gw-bot"})

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(handler))
    answer = setup_checks.default_http("GET", "https://ghe.example.test/api/v3/user",
                                       headers={"Authorization": "token x"})
    assert answer.status == 200, answer.error
    [request] = sent
    assert str(request.url) == "https://192.0.2.10/api/v3/user"
    assert request.headers["host"] == "ghe.example.test"
    assert request.extensions["sni_hostname"] == "ghe.example.test"


@pytest.mark.parametrize("cause,words", [
    ("boss_bug", "A BOSS bug stopped the check before it was sent to OpenRouter"),
    ("unreachable", "BOSS could not reach OpenRouter"),
    ("blocked", "BOSS did not send the check to OpenRouter"),
])
def test_a_not_sent_outcome_never_reads_billing_unknown(cause, words):
    outcome = outcome_of({"ok": None, "error": "TypeError: x", "not_sent": cause},
                         model="openrouter/auto", provider="OpenRouter")
    assert outcome["kind"] == "not_sent"
    assert outcome["summary"].startswith(words)
    assert "nothing was billed and no hold remains" in outcome["summary"]
    assert "cannot tell whether" not in describe_outcome(outcome, "OpenRouter")


def test_one_call_shape_no_module_level_httpx_request():
    import ast
    import inspect

    calls = [n for n in ast.walk(ast.parse(inspect.getsource(setup_checks)))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "httpx"
             and n.func.attr in ("request", "get", "post")]
    assert calls == []
