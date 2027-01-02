"""Connect Claude: paste your token, over HTTP on a real Postgres (claude_token_paste).

A student handed a `claude setup-token` token pastes it in Setup › Models. These checks:

  * the token is stored in the vault only: the database keeps a secret reference whose
    metadata says where it came from, never the value or any part of it;
  * no response and no log line carries any part of it (a scrub test);
  * Setup, `connected_basics` and workflow readiness flip to "a model is connected";
  * an expired or revoked token is refused before anything is stored, and a stored token a
    real call refused reads "Expired or revoked. Paste a new one.";
  * across two instances: a second engine and fresh process caches read what the first wrote,
    and `claude` is given it as CLAUDE_CODE_OAUTH_TOKEN exactly as the sign-in's token is;
  * Remove forgets it.

Synthetic tokens only; the provider is a stub.
"""
from __future__ import annotations

import json
import logging

import pytest
from sqlalchemy import create_engine, text

from apps.api.tests.setup_helpers import AUTH, PROJECT, as_ceo, fakes
from boss_engine.services.setup_checks import HttpAnswer

#: Not real credentials.
GOOD = "sk-ant-oat01-" + "SyntheticGood_" * 5
REVOKED = "sk-ant-oat01-" + "SyntheticGone_" * 5
#: A 32-byte test key: the database store's key lives outside the database, as the installer
#: writes it, so a Claude token may be stored there.
KMS = "dGVzdC1rZXktdGhhdC1pcy0zMi1ieXRlcy1sb25nISE="


def _provider(seen: list):
    def http(method, url, *, headers, json_body=None, timeout=15.0):
        seen.append(url)
        bearer = headers.get("authorization", "")
        if bearer == f"Bearer {GOOD}":
            return HttpAnswer(200, {}, {"data": [{"id": "claude-sonnet"}]})
        return HttpAnswer(401, {}, {"error": {"type": "authentication_error"}})
    return http


@pytest.fixture()
def pasted(monkeypatch, caplog):
    from boss_engine.services import setup_checks

    as_ceo(monkeypatch)
    fakes(monkeypatch)
    monkeypatch.setenv("BOSS_KMS_MASTER_KEY", KMS)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    seen: list = []
    monkeypatch.setattr(setup_checks, "model_http", _provider(seen))
    caplog.set_level(logging.DEBUG)
    return seen


def _post(client, token: str):
    return client.post("/v1/setup/claude-token", headers=AUTH,
                       json={"project_id": PROJECT, "token": token})


def _view(client) -> dict:
    got = client.get("/v1/setup", params={"project_id": PROJECT}, headers=AUTH)
    assert got.status_code == 200, got.text
    return got.json()


def _scrubbed(token: str, *texts: str) -> None:
    for said in texts:
        for part in (token, token[13:33], token[-12:]):
            assert part not in said


def test_a_pasted_token_is_stored_in_the_vault_and_connects_the_model(client, engine, pasted,
                                                                      caplog):
    from boss_engine.services import workflow_readiness
    from apps.api.app import main as api_main

    answer = _post(client, GOOD)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["claude_token"]["state"] == "working"
    assert body["claude_token"]["origin"] == "pasted_setup_token"
    assert body["claude_token"]["label"] == "Connect Claude: paste your token"
    # A pasted token's expiry is not known; nothing pretends otherwise.
    assert body["claude_token"]["expires_at"] is None
    assert pasted == ["https://api.anthropic.com/v1/models"]

    row = next(m for m in body["models"] if m["source_id"] == "anthropic_claude_code")
    assert row["pill"]["tone"] == "green", row

    # THE VAULT ONLY: a reference and its metadata, never the value.
    with engine.connect() as c:
        refs = c.execute(text(
            "SELECT * FROM secret_refs WHERE ref_key LIKE '%CLAUDE_CODE_OAUTH_TOKEN%' "
            "AND status = 'active'")).mappings().all()
        events = c.execute(text(
            "SELECT data::text FROM events WHERE event_type LIKE 'entitlement.%'")).scalars().all()
    assert refs, "no secret reference was written"
    meta = refs[0]["metadata"] if isinstance(refs[0]["metadata"], dict) else json.loads(refs[0]["metadata"])
    assert meta["origin"] == "pasted_setup_token"
    _scrubbed(GOOD, json.dumps([{k: str(v) for k, v in r.items()} for r in refs], default=str),
              *events)

    # READINESS: a model is connected, so a workflow can start.
    with engine.begin() as c:
        ok, said = workflow_readiness.check(c, api_main.settings, PROJECT, "model")
    assert ok, said

    _scrubbed(GOOD, answer.text, json.dumps(_view(client)), caplog.text)


def test_an_expired_or_revoked_token_is_refused_and_nothing_is_stored(client, engine, pasted,
                                                                      caplog):
    answer = _post(client, REVOKED)
    assert answer.status_code == 409, answer.text
    detail = answer.json()["detail"]
    assert detail["state"] == "login_expired"
    assert "paste" in detail["fix"].lower()
    with engine.connect() as c:
        held = c.execute(text(
            "SELECT count(*) FROM secret_refs WHERE ref_key LIKE '%CLAUDE_CODE_OAUTH_TOKEN%' "
            "AND status = 'active'")).scalar()
    assert held == 0
    assert _view(client)["claude_token"]["state"] == "absent"
    _scrubbed(REVOKED, answer.text, caplog.text)


@pytest.mark.parametrize("value", ["", "not-a-token", "sk-ant-api03-" + "SyntheticKey_" * 5])
def test_a_wrong_paste_is_a_pill_and_never_echoed(client, pasted, value):
    answer = _post(client, value)
    assert answer.status_code == 422, answer.text
    assert set(answer.json()["detail"]) == {"state", "headline", "fix"}
    if value:
        assert value not in answer.text
    assert pasted == []


def test_a_stored_token_a_real_call_refused_says_paste_a_new_one(client, engine, pasted):
    assert _post(client, GOOD).status_code == 200
    with engine.begin() as c:
        c.execute(text(
            "UPDATE entitlement_sources SET observed_capacity = COALESCE(observed_capacity, "
            "'{}'::jsonb) || '{\"credential_state\": \"rejected\"}'::jsonb "
            "WHERE source_id = 'anthropic_claude_code'"))
    token = _view(client)["claude_token"]
    assert token["state"] == "expired"
    assert token["fix"] == "Expired or revoked. Paste a new one."
    # Replacing it with a good one clears the refusal.
    assert _post(client, GOOD).json()["claude_token"]["state"] == "working"


def test_a_second_instance_reads_what_the_first_wrote(client, engine, pasted, database_url):
    """Nothing lives in the writer's memory: a fresh engine, fresh settings and empty caches
    find the reference, the state, and the value `claude` is given."""
    from boss_engine.config import Settings
    from boss_engine.services import claude_credential, claude_token_paste, setup_view

    assert _post(client, GOOD).status_code == 200
    setup_view.forget_cached()
    other = create_engine(database_url, future=True)
    try:
        with other.begin() as c:
            state = claude_token_paste.status(c, PROJECT)
            cred = claude_credential.resolve_claude_credential(
                Settings(), connection=c, project_id=PROJECT)
        assert state["state"] == "working" and state["origin"] == "pasted_setup_token"
        assert cred.kind == claude_credential.KIND_SUBSCRIPTION
        env = cred.apply({"ANTHROPIC_API_KEY": "sk-should-go"})
        # Exactly the way the sign-in's token reaches `claude`.
        assert env == {"CLAUDE_CODE_OAUTH_TOKEN": GOOD}
        assert GOOD not in repr(cred)
    finally:
        other.dispose()


def test_remove_forgets_it(client, engine, pasted):
    assert _post(client, GOOD).status_code == 200
    gone = client.delete("/v1/setup/claude-token", headers=AUTH, params={"project_id": PROJECT})
    assert gone.status_code == 200, gone.text
    assert gone.json()["claude_token"]["state"] == "absent"
    with engine.connect() as c:
        held = c.execute(text(
            "SELECT count(*) FROM secret_refs WHERE ref_key LIKE '%CLAUDE_CODE_OAUTH_TOKEN%' "
            "AND status = 'active'")).scalar()
    assert held == 0


def test_an_unknown_project_is_refused_before_anything_is_stored(client, pasted):
    answer = client.post("/v1/setup/claude-token", headers=AUTH,
                         json={"project_id": "no-such-project", "token": GOOD})
    assert answer.status_code in (403, 404), answer.text
    assert pasted == [] and GOOD not in answer.text
