"""A TOKEN PASTED FOR GITHUB ENTERPRISE SERVER IS CHECKED THERE AND STAYS THERE (BOSSAPP-1593).

Setup › GitHub › Paste an access token had no server field: a design partner on GitHub Enterprise
Server had to set BOSS_GITHUB_API_URL in .env or call the API. Now the console sends the
server's https address (`server_url`); the token is checked against that server's REST base
(`https://h/api/v3`), the new connection keeps it, and Replace token keeps a connection on its
own server. Only an https origin is taken: the token is sent there.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.services import setup_actions
from boss_engine.services.setup_checks import HttpAnswer

from ._multirepo_support import make_engine, make_world

#: Where each test host resolves (no DNS in a test).
ADDRESSES = {"github.example.com": "93.184.215.14", "ghes.corp.example": "10.20.30.40",
             "metadata.example": "169.254.169.254", "loop.example": "127.0.0.1",
             "v6loop.example": "::1"}


@pytest.fixture(autouse=True)
def _resolver(monkeypatch):
    import socket

    def getaddrinfo(host, port, *a, **k):
        try:
            ip = ADDRESSES.get(host) or str(__import__("ipaddress").ip_address(host))
        except ValueError:
            raise socket.gaierror("no such host") from None
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.delenv(setup_actions.PRIVATE_SERVERS_ENV, raising=False)


@pytest.mark.parametrize("given,base", [
    ("https://github.example.com", "https://github.example.com/api/v3"),
    ("https://github.example.com/", "https://github.example.com/api/v3"),
    ("https://github.example.com/api/v3", "https://github.example.com/api/v3"),
    ("https://GitHub.Example.com:8443", "https://github.example.com:8443/api/v3"),
    ("https://github.com", "https://api.github.com"),
])
def test_the_servers_address_becomes_its_rest_base(given, base):
    assert setup_actions.server_api_base(get_settings(), given) == base


def test_a_private_server_needs_the_operators_word_and_loopback_or_metadata_never(monkeypatch):
    for host in ("metadata.example", "loop.example", "v6loop.example", "169.254.169.254",
                 "127.0.0.1"):
        with pytest.raises(setup_actions.SetupActionError) as refused:
            setup_actions.server_api_base(get_settings(), f"https://{host}")
        assert refused.value.detail["state"] == "bad_server_url", host
    with pytest.raises(setup_actions.SetupActionError) as refused:
        setup_actions.server_api_base(get_settings(), "https://ghes.corp.example")
    assert refused.value.detail["state"] == "private_server"
    assert setup_actions.PRIVATE_SERVERS_ENV in refused.value.detail["fix"]
    with pytest.raises(setup_actions.SetupActionError):
        setup_actions.server_api_base(get_settings(), "https://nowhere.invalid")
    # THE OPERATOR'S WORD: an on-premises GHES on a private address works once listed.
    monkeypatch.setenv(setup_actions.PRIVATE_SERVERS_ENV, "ghes.corp.example")
    assert setup_actions.server_api_base(get_settings(), "https://ghes.corp.example") == \
        "https://ghes.corp.example/api/v3"
    # …and loopback or metadata stay refused even when listed.
    monkeypatch.setenv(setup_actions.PRIVATE_SERVERS_ENV, "metadata.example,loop.example")
    for host in ("metadata.example", "loop.example"):
        with pytest.raises(setup_actions.SetupActionError):
            setup_actions.server_api_base(get_settings(), f"https://{host}")


@pytest.mark.parametrize("given", ["http://github.example.com", "https://user:pw@github.example.com",
                                   "https://github.example.com/some/path", "github.example.com",
                                   "https://github.example.com/?x=1", "ftp://github.example.com"])
def test_anything_but_an_https_origin_is_refused(given):
    with pytest.raises(setup_actions.SetupActionError) as refused:
        setup_actions.server_api_base(get_settings(), given)
    assert refused.value.status == 422 and refused.value.detail["state"] == "bad_server_url"


def _fake_http(seen: list[str]):
    def http(method, url, *, headers=None, json_body=None, timeout=15.0):
        seen.append(url)
        if url.endswith("/user"):
            return HttpAnswer(status=200, headers={}, body={"login": "gw-bot"})
        if "/user/repos" in url:
            return HttpAnswer(status=200, headers={}, body=[])
        return HttpAnswer(status=404, headers={}, body={})
    return http


def test_the_token_is_checked_on_the_server_and_the_connection_keeps_it():
    engine = make_engine()
    world = make_world(engine)
    pid = world["projects"][0]
    seen: list[str] = []
    with engine.begin() as conn:
        out = setup_actions.repository_token(
            conn, get_settings(), pid, "a-ghes-token", accept_database_fallback=True, actor="test",
            http=_fake_http(seen), server_url="https://github.example.com")
    assert seen and all(u.startswith("https://github.example.com/api/v3/") for u in seen)
    with engine.begin() as conn:
        base = conn.execute(text("SELECT api_base_url FROM github_connections WHERE id = :i"),
                            {"i": out["connection_id"]}).scalar()
    assert base == "https://github.example.com/api/v3"
    # REPLACE TOKEN keeps the connection on its own server, with no address given again.
    seen.clear()
    with engine.begin() as conn:
        setup_actions.repository_token(
            conn, get_settings(), pid, "a-new-ghes-token", connection_id=out["connection_id"],
            accept_database_fallback=True, actor="test", http=_fake_http(seen))
    assert seen and all(u.startswith("https://github.example.com/api/v3/") for u in seen)
    # …and never to ANOTHER server: that is a new connection, not a replaced token.
    with engine.begin() as conn:
        with pytest.raises(setup_actions.SetupActionError) as refused:
            setup_actions.repository_token(
                conn, get_settings(), pid, "a-third-token", connection_id=out["connection_id"],
                accept_database_fallback=True, actor="test", http=_fake_http(seen),
                server_url="https://github.com")
    assert refused.value.status == 409 and refused.value.detail["state"] == "different_server"
