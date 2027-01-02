"""Connect Claude: paste your token (claude_token_paste), without a database.

The shape verdict says a word, never the value; the cheap auth check maps the provider's answer
to valid / rejected / unverified and sends the token only as the bearer; a refused token is
never stored; a good one goes to `store_long_lived_token` (the vault) with origin
`pasted_setup_token`, and nothing returned carries any part of it. Synthetic tokens only.
"""
from __future__ import annotations

import json
import logging

import pytest

from boss_engine.services import claude_credential as cc
from boss_engine.services import claude_token_paste as paste
from boss_engine.services.setup_checks import HttpAnswer

#: Not real credentials.
TOKEN = "sk-ant-oat01-" + "SyntheticPaste_" * 5
API_KEY = "sk-ant-api03-" + "SyntheticKey_" * 5


def _http(status: int, body=None, seen=None):
    def send(method, url, *, headers, json_body=None, timeout=15.0):
        if seen is not None:
            seen.append({"method": method, "url": url, "headers": dict(headers)})
        return HttpAnswer(status, {}, body)
    return send


@pytest.mark.parametrize("value,verdict", [
    ("", paste.VERDICT_EMPTY), ("   ", paste.VERDICT_EMPTY),
    (TOKEN, paste.VERDICT_OK), (f"  {TOKEN}\n", paste.VERDICT_OK),
    (API_KEY, paste.VERDICT_API_KEY),
    ("sk-ant-oat01-short", paste.VERDICT_NOT_A_TOKEN),
    ("hunter2-my-password", paste.VERDICT_NOT_A_TOKEN),
])
def test_shape_verdict_is_a_word(value, verdict):
    assert paste.shape_verdict(value) == verdict


@pytest.mark.parametrize("value", ["", "hunter2-my-password", API_KEY, "sk-ant-oat01-short"])
def test_a_bad_shape_is_refused_before_any_call_and_never_echoed(value, monkeypatch):
    def never(*_a, **_k):
        raise AssertionError("nothing may be sent or stored for a bad shape")

    monkeypatch.setattr(paste, "store_long_lived_token", never)
    with pytest.raises(paste.PasteRefused) as refused:
        paste.connect(None, None, "p", value, actor="tester", http=never)
    said = json.dumps(refused.value.detail)
    assert set(refused.value.detail) == {"state", "headline", "fix"}
    if value.strip():
        assert value not in said and value[-10:] not in said


def test_the_auth_check_sends_the_token_only_as_the_bearer(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    seen: list = []
    assert paste.auth_check(TOKEN, http=_http(200, {"data": []}, seen))["verdict"] == paste.CHECK_VALID
    (call,) = seen
    assert call["method"] == "GET" and call["url"] == "https://api.anthropic.com/v1/models"
    assert call["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert "oauth" in call["headers"]["anthropic-beta"]
    assert TOKEN not in call["url"]


def test_the_auth_check_follows_the_installs_gateway(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.test/")
    seen: list = []
    paste.auth_check(TOKEN, http=_http(200, {}, seen))
    assert seen[0]["url"] == "https://gateway.example.test/v1/models"


@pytest.mark.parametrize("status,body,verdict", [
    (200, {}, paste.CHECK_VALID),
    (429, {}, paste.CHECK_VALID),
    (401, {"error": {"type": "authentication_error"}}, paste.CHECK_REJECTED),
    (403, {"error": {"type": "permission_error"}}, paste.CHECK_VALID),
    (403, {"error": {"type": "forbidden"}}, paste.CHECK_REJECTED),
    (0, None, paste.CHECK_UNVERIFIED),
    (500, "oops", paste.CHECK_UNVERIFIED),
])
def test_the_auth_check_verdicts(status, body, verdict):
    got = paste.auth_check(TOKEN, http=_http(status, body))
    assert got == {"verdict": verdict, "status": status}


def test_an_expired_or_revoked_token_is_not_stored(monkeypatch):
    stored = []
    monkeypatch.setattr(paste, "store_long_lived_token", lambda *a, **k: stored.append(1))
    with pytest.raises(paste.PasteRefused) as refused:
        paste.connect(None, None, "p", TOKEN, actor="tester",
                      http=_http(401, {"error": {"type": "authentication_error"}}))
    assert stored == []
    assert refused.value.status == 409 and refused.value.detail["state"] == "login_expired"
    assert "paste" in refused.value.detail["fix"].lower()
    assert TOKEN not in json.dumps(refused.value.detail)


@pytest.mark.parametrize("status,check", [(200, paste.CHECK_VALID), (0, paste.CHECK_UNVERIFIED)])
def test_a_good_token_goes_to_the_vault_with_its_origin(monkeypatch, caplog, status, check):
    calls, marked = [], []

    def store(connection, settings, project_id, token, *, actor, valid_days=None, origin=""):
        calls.append({"project": project_id, "token": token, "origin": origin,
                      "valid_days": valid_days})
        return {"ok": True, "origin": origin, "expires_at": None, "backend": "database",
                "ref_key": "subscription/CLAUDE_CODE_OAUTH_TOKEN"}

    monkeypatch.setattr(paste, "store_long_lived_token", store)
    monkeypatch.setattr(paste, "_mark_source",
                        lambda *_a, checked, **_k: marked.append(checked["verdict"]))
    caplog.set_level(logging.DEBUG)
    out = paste.connect(None, None, "p", f" {TOKEN} ", actor="tester", http=_http(status, {}))
    assert calls == [{"project": "p", "token": TOKEN, "origin": cc.ORIGIN_PASTED_TOKEN,
                      "valid_days": None}]
    assert marked == [check]
    assert out["check"] == check and out["expires_at"] is None
    assert TOKEN not in json.dumps(out) and TOKEN not in caplog.text


def test_a_pasted_token_is_never_the_retired_import():
    """It is stored under the same marker as BOSS's own sign-in, so Connect never retires it,
    and its reference's origin is one the long-lived readers accept."""
    assert cc.ORIGIN_PASTED_TOKEN in cc.LONG_LIVED_ORIGINS
    assert cc.ORIGIN_BOSS_SETUP_TOKEN in cc.LONG_LIVED_ORIGINS


# ── the boundary: only validated, rebuilt values go deeper ─────────────────────────────────

def test_normalize_rebuilds_the_token_from_the_allowed_pattern():
    assert paste.normalize_token(f"  {TOKEN}\n") == TOKEN


@pytest.mark.parametrize("value", [
    None, 42, ["x"], {"token": TOKEN}, "",
    TOKEN + "\n" + TOKEN,                      # two lines
    TOKEN + "/../../etc",                       # a path
    TOKEN.replace("_", "%2F", 1),               # an encoded slash
    "sk-ant-oat01-" + "a" * 600,                # over the length bound
    "sk-ant-oat01-" + "é" * 50,                 # outside the character set
])
def test_normalize_refuses_anything_outside_the_pattern(value):
    with pytest.raises(paste.PasteRefused) as refused:
        paste.normalize_token(value)
    assert set(refused.value.detail) == {"state", "headline", "fix"}


class _Rows:
    def __init__(self, ids):
        self.ids, self.asked = ids, []

    def execute(self, _sql, params):
        self.asked.append(params["p"])
        found = params["p"] in self.ids

        class _R:
            def first(self_inner):
                return (params["p"],) if found else None
        return _R()


@pytest.mark.parametrize("value", [None, 7, "", "../etc/passwd", "a b", "p\nq", "x" * 200,
                                   "proj;drop"])
def test_a_project_outside_the_id_shape_is_never_looked_up(value):
    rows = _Rows({"boss-dogfood"})
    assert paste.known_project_id(rows, value) is None
    assert rows.asked == []


def test_only_the_databases_id_is_returned():
    rows = _Rows({"boss-dogfood"})
    assert paste.known_project_id(rows, " boss-dogfood ") == "boss-dogfood"
    assert paste.known_project_id(rows, "no-such-project") is None
