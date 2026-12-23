"""THE CREDENTIAL IS CHOSEN BY WHAT IT CAN DO FOR THAT REPOSITORY (seanventures/boss, 2026-12-23).

The Setup App's installation token was preferred whenever a mint succeeded. On a public repository
of an account the App is NOT installed on, the mint went to the default installation (another
account), which answered for its own same-named repository: a token that read the public repository
and could neither push nor open a pull request. The org token given for that repository (full write)
was only tried when the mint failed, so the repo check said `cant_write` and builds could not push.

Enforced here:
  * the App is used only when it is installed on the repository's owner AND GitHub minted the token
    for that very repository; otherwise the org token bound to it;
  * the App installed with write is still the App;
  * a write refused 403 for the credential falls back to the next credential that can do it;
  * the repo check reports the BEST credential's real capability and its kind, and with nothing
    that can write it says `cant_write` with the fix.
"""
from __future__ import annotations

import json

import httpx
import pytest

from boss_engine.identity import github_app, github_setup
from boss_engine.identity.github_app import Response

from .test_identity_github_setup import PAT, _connect_app, env  # noqa: F401 — the fixture

ORG = "github_pat_SEANVENTURESORGTOKEN00000000000000"


def _mints(env):
    return [json.loads(b) for m, u, _, b in env.hub.calls if u.endswith("/access_tokens")]


def test_a_public_repo_the_app_is_not_installed_on_uses_the_org_token(env):
    _connect_app(env)                                     # installed on acme only
    with env.db() as c:
        github_setup.store_org_token(token=ORG, repos=["seanventures/boss"], org_id="org_boss",
                                     db=c, by=env.alice, check=False)
        before = len(_mints(env))
        found = github_setup.control_plane_credential(c, "seanventures", "boss")
        assert found is not None and found[0] == github_setup.CREDENTIAL_ORG_TOKEN
        assert str(found[1]) == ORG
        assert str(github_setup.control_plane_token(c, "seanventures", "boss")) == ORG
    # No installation token was minted for a repository of an account the App is not on.
    assert len(_mints(env)) == before


def test_a_token_minted_for_another_accounts_same_named_repo_is_refused(env, monkeypatch):
    _connect_app(env)
    real = env.hub.__call__

    def wrong_repo(method, url, headers, body):
        if method == "POST" and url.endswith("/access_tokens"):
            answer = real(method, url, headers, body)
            data = json.loads(answer.body)
            data["repositories"] = [{"full_name": "paramg/web"}]      # not the one asked for
            return Response(201, json.dumps(data).encode())
        return real(method, url, headers, body)

    monkeypatch.setattr(github_app, "TRANSPORT", wrong_repo)
    github_setup.forget_reusable_tokens()
    with env.db() as c:
        github_setup.store_org_token(token=PAT, repos=["acme/web"], org_id="org_boss", db=c,
                                     by=env.alice, check=False)
        found = github_setup.control_plane_credential(c, "acme", "web")
    assert found is not None and found[0] == github_setup.CREDENTIAL_ORG_TOKEN
    # The wrong-repository token is never handed out, and the sweep revokes it.
    github_setup.sweep_control_plane_tokens(everything=True)
    assert env.hub.issued[-1] in env.hub.deleted


def test_the_app_installed_with_write_is_the_app(env):
    _connect_app(env)
    github_setup.forget_reusable_tokens()
    with env.db() as c:
        github_setup.store_org_token(token=PAT, repos=["acme/web"], org_id="org_boss", db=c,
                                     by=env.alice, check=False)
        found = github_setup.control_plane_credential(c, "acme", "web")
    assert found is not None and found[0] == github_setup.CREDENTIAL_APP
    assert str(found[1]) == env.hub.issued[-1]
    assert _mints(env)[-1]["permissions"]["contents"] == "write"


def _fake_probe(results):
    def probe(token, full_name, *, api_base="", http=None):
        ok = results.get(str(token), "no_access")
        at = "2026-12-23T00:00:00Z"
        read = {"ok": ok != "no_access", "state": "working" if ok != "no_access" else "no_access", "at": at}
        write = {"ok": ok == "working", "state": "working" if ok == "working" else "cant_write", "at": at}
        prs = {"ok": ok == "working", "state": "working" if ok == "working" else "cant_open_prs", "at": at}
        return {"state": ok if ok in ("working", "no_access") else "cant_write",
                "checks": {"read": read, "write": write, "pull_requests": prs},
                "default_branch": "main"}
    return probe


def test_the_repo_check_reports_the_best_credential_and_names_its_kind(env, monkeypatch):
    from boss_engine.multirepo import registry
    from boss_engine.services import setup_checks

    _connect_app(env)
    github_setup.forget_reusable_tokens()
    with env.db() as c:
        github_setup.store_org_token(token=PAT, repos=["acme/web"], org_id="org_boss", db=c,
                                     by=env.alice, check=False)
        app_tok = str(github_setup.control_plane_token(c, "acme", "web"))
        # The App reads, cannot write; the org token can do everything.
        monkeypatch.setattr(setup_checks, "probe_repository",
                            _fake_probe({app_tok: "read_only", PAT: "working"}))
        found = registry.default_prober(c, None, "org_boss", "", "acme/web")
    assert found["state"] == "working"
    assert found["credential"] == "org_token"
    assert found["credentials_tried"] == ["app", "org_token"]
    assert PAT not in json.dumps(found) and app_tok not in json.dumps(found)


def test_no_credential_that_can_write_says_cant_write_with_the_fix(env, monkeypatch):
    from boss_engine.multirepo import registry
    from boss_engine.services import setup_checks

    _connect_app(env)
    github_setup.forget_reusable_tokens()
    with env.db() as c:
        github_setup.store_org_token(token=PAT, repos=["acme/web"], org_id="org_boss", db=c,
                                     by=env.alice, check=False)
        monkeypatch.setattr(setup_checks, "probe_repository",
                            _fake_probe({PAT: "read_only",
                                         str(github_setup.control_plane_token(c, "acme", "web")): "read_only"}))
        found = registry.default_prober(c, None, "org_boss", "", "acme/web")
    assert found["state"] == "cant_write"
    assert found["checks"]["write"]["state"] == "cant_write"
    assert "Read and write" in found["hint"] and "acme/web" in found["hint"]
    assert PAT not in json.dumps(found)


# ── a write refused for the credential falls back to the next one (no database) ─────────────────

class _Settings:
    github_token = ""
    target_github_owner = "seanventures"
    target_github_repo = "boss"
    github_app_private_key = None


def test_a_write_refused_403_for_the_app_is_retried_with_the_org_token(monkeypatch):
    from boss_engine.identity import github_urls
    from boss_engine.services import github_adapter, github_app_adapter

    base = github_urls.api_base()
    monkeypatch.setattr(github_app_adapter, "repo_token",
                        lambda *a, **k: github_urls.tag("ghs_APPTOKEN", base))
    monkeypatch.setattr(github_app_adapter, "repo_token_after_denial",
                        lambda settings, owner, repo, denied, **k:
                        github_urls.tag("github_pat_ORG", base) if str(denied) == "ghs_APPTOKEN" else None)
    sent: list[tuple[str, str]] = []

    def request(method, url, headers=None, json=None, timeout=None):
        token = str(headers["Authorization"]).split(" ", 1)[1]
        sent.append((method, token))
        req = httpx.Request(method, url)
        if token == "ghs_APPTOKEN" and method != "GET":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"}, request=req)
        return httpx.Response(201, json={"number": 7}, request=req)

    monkeypatch.setattr(github_adapter.httpx, "request", request)
    adapter = github_adapter.GitHubAdapter(_Settings(), api_base_url=github_urls.api_base())
    out = adapter._request("POST", "/repos/seanventures/boss/pulls", {"title": "t"})
    assert out == {"number": 7}
    assert sent == [("POST", "ghs_APPTOKEN"), ("POST", "github_pat_ORG")]
    # A read is never swapped, and a refusal with nothing else held stands.
    monkeypatch.setattr(github_app_adapter, "repo_token_after_denial", lambda *a, **k: None)
    adapter = github_adapter.GitHubAdapter(_Settings(), api_base_url=github_urls.api_base())
    with pytest.raises(httpx.HTTPStatusError):
        adapter._request("POST", "/repos/seanventures/boss/pulls", {"title": "t"})
