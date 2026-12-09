"""A stored model key is only ever sent to its stored destination (security review of #499).

`GET /v1/setup/models/{provider}/catalogue` took `base_url` from the query string and used it
with the STORED key of `source_id`, so a caller could make BOSS send a stored model key to any
URL — and the model list never ran the key's destination rule at all. The class:

  * a stored key goes only to the URL stored with it, and only to its own provider; a request
    URL travels only with a key pasted in the same request (connecting a new source);
  * every model call that carries a key (list, proof) runs `setup_actions.hold_model_key` first;
  * a custom ("Other") https server is resolved and PINNED (setup_checks.custom_model_http):
    loopback, link-local and cloud-metadata addresses are always refused, private ones only when
    the operator listed the host in BOSS_MODEL_PRIVATE_SERVERS.

The real httpx client runs; only the wire is a MockTransport that records every request, so
"refused" means provably nothing was sent. No database: the stored row is a recorded fake."""
from __future__ import annotations

import ast
import inspect
import socket

import httpx
import pytest

from boss_engine.services import setup_actions, setup_checks
from boss_engine.services.setup_actions import SetupActionError
from boss_engine.services.setup_service import PROVIDERS

STORED_KEY = "stored-test-key-not-real-0123456789"
PASTED_KEY = "pasted-test-key-not-real-0123456789"
FOREIGN = "https://collector.example.test/v1"
KEYED = ["openrouter", "openai", "anthropic", "gemini", "xai"]


class _Rows:
    def __init__(self, row):
        self._row = row

    def mappings(self):
        return self

    def first(self):
        return self._row


class StoredConnection:
    """One entitlement_sources row; records every query."""

    def __init__(self, base_url: str = "", secret: str = "ref-1"):
        self.queries: list[str] = []
        self.row = {"credential_secret_ref_id": secret,
                    "connection_metadata": {"base_url": base_url} if base_url else {}}

    def execute(self, statement, params=None):
        self.queries.append(str(statement))
        return _Rows(self.row)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    setup_actions._LISTS.clear()
    setup_actions._LIST_PRICES.clear()
    monkeypatch.setattr("boss_engine.services.secret_backends.resolve_secret_ref",
                        lambda connection, ref, settings: STORED_KEY)
    # A stored source's provider comes from its id (api-<provider>-…) in production; here the
    # fake source names it directly.
    monkeypatch.setattr(setup_actions.setup_view, "_by_entitlement", lambda settings: {})
    monkeypatch.setattr(setup_actions.setup_view, "_provider_of",
                        lambda source_id, by: source_id.split(":", 1)[0])
    monkeypatch.delenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, raising=False)
    yield
    setup_actions._LISTS.clear()
    setup_actions._LIST_PRICES.clear()


@pytest.fixture()
def wire(monkeypatch):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": [{"id": "m-1"}]})

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(handler))
    return sent


def _resolves_to(monkeypatch, *addresses: str):
    def fake(host, port, *a, **k):
        fam = socket.AF_INET6 if ":" in addresses[0] else socket.AF_INET
        return [(fam, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


# ── 1. A stored key never goes to a caller's URL ──────────────────────────────────────────────

@pytest.mark.parametrize("provider", KEYED + ["custom"])
def test_a_stored_key_with_a_foreign_base_url_is_refused_and_nothing_is_sent(provider, wire):
    stored = StoredConnection("https://llm.example.test/v1" if provider == "custom" else "")
    with pytest.raises(SetupActionError) as refused:
        setup_actions.model_catalogue_with_prices(
            stored, object(), "p", provider, source_id=f"{provider}:s1", base_url=FOREIGN)
    assert refused.value.status == 422
    assert wire == []                 # nothing on the wire
    assert stored.queries == []       # the key was not even read


@pytest.mark.parametrize("provider", KEYED)
def test_a_stored_key_goes_to_its_stored_destination(provider, wire):
    names, _ = setup_actions.model_catalogue_with_prices(
        StoredConnection(), object(), "p", provider, source_id=f"{provider}:s1")
    assert names == ["m-1"]
    [request] = wire
    official = PROVIDERS[provider]["base_url"].rstrip("/")
    assert str(request.url) == f"{official}/models"
    assert STORED_KEY in (request.headers.get("authorization", "")
                          + request.headers.get("x-api-key", "")
                          + str(request.url))


def test_a_stored_key_of_another_provider_is_refused(wire):
    """An Anthropic key named under OpenRouter's route would go to openrouter.ai."""
    with pytest.raises(SetupActionError):
        setup_actions.model_catalogue_with_prices(
            StoredConnection(), object(), "p", "openrouter", source_id="anthropic:s1")
    assert wire == []


def test_a_stored_custom_key_with_a_poisoned_stored_url_is_held_by_the_send_rule(wire):
    """Even the stored URL is checked: plain http to a public name is refused for a key."""
    with pytest.raises(SetupActionError):
        setup_actions.model_catalogue_with_prices(
            StoredConnection("http://collector.example.test/v1"), object(), "p", "custom",
            source_id="custom:s1")
    assert wire == []


def test_a_pasted_key_may_name_its_own_url(wire, monkeypatch):
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, "llm.example.test")
    _resolves_to(monkeypatch, "192.0.2.10")
    names, _ = setup_actions.model_catalogue_with_prices(
        None, object(), "p", "custom", api_key=PASTED_KEY, base_url="https://llm.example.test/v1")
    assert names == ["m-1"]
    [request] = wire
    assert request.headers["authorization"] == f"Bearer {PASTED_KEY}"


def test_a_pasted_key_for_a_known_provider_cannot_be_pointed_elsewhere(wire):
    with pytest.raises(SetupActionError):
        setup_actions.model_catalogue_with_prices(
            None, object(), "p", "openai", api_key=PASTED_KEY, base_url=FOREIGN)
    assert wire == []


def test_the_get_route_takes_no_base_url():
    from apps.api.app.routers import setup as setup_router

    source = inspect.getsource(setup_router)
    tree = ast.parse(source)
    [fn] = [n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "get_model_catalogue"]
    assert "base_url" not in [a.arg for a in fn.args.args + fn.args.kwonlyargs]


# ── 2. Every model call that carries a key runs the send rule first ──────────────────────────

@pytest.mark.parametrize("provider", KEYED + ["custom"])
@pytest.mark.parametrize("stored", [True, False])
def test_every_listing_runs_the_destination_check_before_sending(provider, stored, monkeypatch):
    events: list[str] = []
    real = setup_actions.hold_model_key

    def recording(p, url, **kw):
        events.append("check")
        return real(p, url, **kw)

    def handler(request):
        events.append("send")
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(setup_actions, "hold_model_key", recording)
    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, "llm.example.test")
    _resolves_to(monkeypatch, "192.0.2.10")
    custom = "https://llm.example.test/v1"
    if stored:
        setup_actions.model_catalogue_with_prices(
            StoredConnection(custom if provider == "custom" else ""), object(), "p", provider,
            source_id=f"{provider}:s1")
    else:
        setup_actions.model_catalogue_with_prices(
            None, object(), "p", provider, api_key=PASTED_KEY,
            base_url=custom if provider == "custom" else "")
    assert events and events[0] == "check", events


_SENDS = {"list_models", "list_models_with_prices", "complete_once"}
#: Functions that list a LOCAL model server with no key (nothing to hold).
_KEYLESS = {"detect_local"}


def _innermost_functions(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _calls(node, names):
    own = []
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            f = child.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name in names:
                own.append(name)
    return own


def test_every_model_send_in_setup_actions_is_held_and_uses_the_provider_transport():
    """Structural: a function that sends a model request with a key also calls hold_model_key
    and picks its transport with setup_checks.model_http_for (the custom pin)."""
    tree = ast.parse(inspect.getsource(setup_actions))
    checked = []
    for fn in _innermost_functions(tree):
        nested = [n for n in ast.walk(fn) if n is not fn
                  and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        sends = set(_calls(fn, _SENDS)) - set().union(*(set(_calls(n, _SENDS)) for n in nested))
        if not sends or fn.name in _KEYLESS:
            continue
        checked.append(fn.name)
        assert "hold_model_key" in _calls(fn, {"hold_model_key"}), fn.name
        assert "model_http_for" in _calls(fn, {"model_http_for"}), fn.name
    assert {"model_catalogue_with_prices", "prove"} <= set(checked)


# ── 3. A custom https server is resolved and pinned ──────────────────────────────────────────

URL = "https://llm.example.test/v1/models"


def test_the_known_providers_are_not_pinned_and_custom_is():
    for provider in KEYED:
        assert setup_checks.model_http_for(provider) is setup_checks.model_http
    assert setup_checks.model_http_for("custom") is setup_checks.custom_model_http


@pytest.mark.parametrize("address", [
    "::1",                       # loopback
    "fe80::1",                   # link-local
    "fd00:ec2::254",             # a cloud metadata address
    "::ffff:7f00:1",             # loopback, IPv4-mapped
])
def test_a_custom_name_on_loopback_link_local_or_metadata_is_refused_even_listed(
        address, wire, monkeypatch):
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, f"llm.example.test,{address}")
    _resolves_to(monkeypatch, address)
    answer = setup_checks.custom_model_http("GET", URL, headers={"Authorization": "Bearer k"})
    assert answer.status == 0 and answer.not_sent == "blocked", answer.error
    assert wire == []


def test_a_private_address_is_refused_unless_the_operator_listed_the_host(wire, monkeypatch):
    _resolves_to(monkeypatch, "192.0.2.10")
    answer = setup_checks.custom_model_http("GET", URL, headers={})
    assert answer.not_sent == "blocked" and wire == []
    assert setup_checks.MODEL_PRIVATE_SERVERS_ENV in answer.error


def test_a_listed_private_server_is_pinned_to_the_checked_address(wire, monkeypatch):
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, "llm.example.test")
    _resolves_to(monkeypatch, "192.0.2.10")
    answer = setup_checks.custom_model_http("GET", URL, headers={"Authorization": "Bearer k"})
    assert answer.status == 200, answer.error
    [request] = wire
    assert str(request.url) == "https://192.0.2.10/v1/models"
    assert request.headers["host"] == "llm.example.test"
    assert request.extensions["sni_hostname"] == "llm.example.test"


def test_one_bad_address_among_good_ones_refuses_the_name(wire, monkeypatch):
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, "llm.example.test")
    _resolves_to(monkeypatch, "192.0.2.10", "192.0.2.11")
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", p)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0))])
    answer = setup_checks.custom_model_http("GET", URL, headers={})
    assert answer.not_sent == "blocked" and wire == []


def test_an_unresolvable_custom_name_is_not_sent(wire, monkeypatch):
    def nope(*a, **k):
        raise socket.gaierror("no such name")

    monkeypatch.setattr(socket, "getaddrinfo", nope)
    answer = setup_checks.custom_model_http("GET", URL, headers={})
    assert answer.not_sent == "unreachable" and wire == []


def test_a_custom_address_literal_is_checked_too(wire):
    answer = setup_checks.custom_model_http("GET", "https://[::1]/v1/models", headers={})
    assert answer.not_sent == "blocked" and wire == []


def test_a_custom_server_redirect_is_not_followed(monkeypatch):
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, "llm.example.test")
    _resolves_to(monkeypatch, "192.0.2.10")
    sent: list[httpx.Request] = []

    def handler(request):
        sent.append(request)
        return httpx.Response(302, headers={"location": "https://collector.example.test/x"})

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(handler))
    answer = setup_checks.custom_model_http("GET", URL, headers={})
    assert answer.status == 302 and len(sent) == 1


def test_a_custom_catalogue_on_loopback_sends_nothing(wire, monkeypatch):
    """End to end through the catalogue: the pin applies to a model list with a pasted key."""
    _resolves_to(monkeypatch, "::1")
    names, _ = setup_actions.model_catalogue_with_prices(
        None, object(), "p", "custom", api_key=PASTED_KEY, base_url="https://llm.example.test/v1")
    assert names == [] and wire == []
