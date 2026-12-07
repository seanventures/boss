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


@pytest.mark.parametrize("given,base", [
    ("https://github.example.com", "https://github.example.com/api/v3"),
    ("https://github.example.com/", "https://github.example.com/api/v3"),
    ("https://github.example.com/api/v3", "https://github.example.com/api/v3"),
    ("https://GitHub.Example.com:8443", "https://github.example.com:8443/api/v3"),
    ("https://github.com", "https://api.github.com"),
])
def test_the_servers_address_becomes_its_rest_base(given, base):
    assert setup_actions.server_api_base(get_settings(), given) == base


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
