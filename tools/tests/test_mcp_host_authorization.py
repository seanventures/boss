from pathlib import Path
import base64
import hashlib
import re
import sys
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pytest

from tools.mcp_host_authorization import HostAuthorization
from tools.mcp_personal_bridge import create_app


ORIGIN = "https://localhost:8789"
CALLBACK = "http://localhost:3000/v1/mcp/oauth/callback"
APPROVAL = "local-operator-code-not-an-enterprise-token"
VERIFIER = "a" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
COMMAND = [sys.executable, str(Path(__file__).parent.joinpath("fixtures/personal_mcp_adapter.py").resolve())]


@pytest.fixture
def companion():
    authorization = HostAuthorization(ORIGIN, ORIGIN, CALLBACK, APPROVAL, ["read_ticket"], 1800)
    app = create_app(COMMAND, ["read_ticket"], APPROVAL, tls=True, authorization=authorization)
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, authorization


def begin(client, **changes):
    params = {"client_id": "boss-host-companion", "redirect_uri": CALLBACK,
              "resource": ORIGIN + "/mcp", "response_type": "code", "scope": "tools:read",
              "code_challenge_method": "S256", "code_challenge": CHALLENGE, "state": "state-from-boss-1234"}
    return client.get("/authorize", params={**params, **changes})


def consent(client, page, **changes):
    nonce = re.search(r'name="request" value="([^"]+)"', page.text)[1]
    return client.post("/consent", data={"request": nonce, "approval_code": APPROVAL,
                       "decision": "allow", **changes}, headers={"Origin": ORIGIN}, follow_redirects=False)


def exchange(client, response, **changes):
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
    return client.post("/token", data={"client_id": "boss-host-companion", "redirect_uri": CALLBACK,
                       "resource": ORIGIN + "/mcp", "grant_type": "authorization_code",
                       "code": code, "code_verifier": VERIFIER, **changes})


def call(client, token, name="read_ticket"):
    return client.post("/mcp", headers={"Authorization": "Bearer " + token}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}})


@pytest.fixture(autouse=True)
def _the_loopback_server_is_allowed(monkeypatch):
    """These tests run BOSS's MCP client against a server on loopback. The outbound guard refuses
    a private address unless the operator names it (BOSS_OUTBOUND_ALLOW_PRIVATE), so the test
    names it as an install would; the guard's own refusal is engine/tests/test_outbound_guard.py."""
    from boss_engine.services import outbound_guard

    monkeypatch.setattr(outbound_guard, "_allow_entries", lambda: ["127.0.0.1", "localhost"])


def test_consent_allows_only_configured_callback_navigation(companion):
    client, authorization = companion
    page = begin(client)
    policy = page.headers["content-security-policy"]
    assert f"form-action 'self' {CALLBACK};" in policy
    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy
    response = consent(client, page)
    assert response.status_code == 303
    assert response.headers["location"].startswith(CALLBACK + "?")
    assert consent(client, page).status_code == 403


def test_full_consent_pkce_tool_call_and_revoke(companion):
    client, authorization = companion
    assert call(client, APPROVAL).status_code == 401
    assert client.get("/.well-known/oauth-protected-resource").json()["resource"] == ORIGIN + "/mcp"
    page = begin(client)
    assert APPROVAL not in page.text
    response = consent(client, page)
    assert "state=state-from-boss-1234" in response.headers["location"]
    token = exchange(client, response).json()["access_token"]
    assert exchange(client, response).json()["error"] == "invalid_grant"
    assert authorization.valid(token)
    assert "result" in call(client, token).json()
    assert "error" in call(client, token, "delete_ticket").json()
    assert token not in repr(authorization.tokens)
    assert client.post("/revoke", data={"client_id": authorization.client_id, "token": token}).status_code == 200
    assert call(client, token).status_code == 401


def test_registration_only_accepts_configured_boss(companion):
    client, _ = companion
    body = {"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
            "response_types": ["code"], "grant_types": ["authorization_code", "refresh_token"]}
    assert client.post("/register", json=body).json()["client_id"] == "boss-host-companion"
    body["redirect_uris"] = ["https://attacker.example/callback"]
    assert client.post("/register", json=body).status_code == 400


def test_rotation_binding_replay_and_absolute_expiry(companion):
    client, authorization = companion
    first = exchange(client, consent(client, begin(client))).json()
    body = {"grant_type": "refresh_token", "resource": ORIGIN + "/mcp",
            "client_id": authorization.client_id, "refresh_token": first["refresh_token"]}
    assert client.post("/token", data={**body, "resource": "elsewhere"}).status_code == 400
    second = client.post("/token", data=body).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert "result" in call(client, second["access_token"]).json()
    assert client.post("/token", data=body).json()["error"] == "invalid_grant"
    assert call(client, second["access_token"]).status_code == 401
    assert client.post("/token", data={**body, "refresh_token": second["refresh_token"]}).status_code == 400
    third = exchange(client, consent(client, begin(client))).json()
    authorization.grant_until = 0
    assert client.post("/token", data={**body, "refresh_token": third["refresh_token"]}).status_code == 400


def test_boss_oauth_discovery_and_registration(companion, monkeypatch):
    from types import SimpleNamespace
    from boss_engine.services import mcp_oauth

    client, _ = companion

    def fetch(method, url, **kwargs):
        response = client.request(method, url, headers=kwargs.get("headers"), content=kwargs.get("data"))
        return SimpleNamespace(status=response.status_code, headers=response.headers,
                               body=response.content, json=response.json)

    monkeypatch.setattr(mcp_oauth, "guard_url", lambda url, **kwargs: url)
    monkeypatch.setattr(mcp_oauth, "_fetch", fetch)
    metadata = mcp_oauth.discover(ORIGIN + "/mcp")
    assert metadata["resource"] == ORIGIN + "/mcp"
    assert metadata["authorization_endpoint"] == ORIGIN + "/authorize"
    registration = mcp_oauth.register_client(metadata, CALLBACK)
    assert registration["client_id"] == "boss-host-companion"
    assert registration["client_secret"] is None


@pytest.mark.parametrize("changes", [
    {"redirect_uri": "https://attacker.example/callback"}, {"resource": "https://other.example/mcp"},
    {"code_challenge_method": "plain"}, {"scope": "tools:write"}, {"client_id": "other-client"},
])
def test_authorization_rejects_wrong_bindings(companion, changes):
    assert begin(companion[0], **changes).status_code == 400


@pytest.mark.parametrize("changes", [
    {"code_verifier": "b" * 43}, {"resource": "https://other.example/mcp"},
    {"redirect_uri": "https://other.example/callback"}, {"client_id": "other"},
])
def test_exchange_rejects_wrong_bindings(companion, changes):
    client, _ = companion
    response = consent(client, begin(client))
    assert exchange(client, response, **changes).json()["error"] == "invalid_grant"
    assert exchange(client, response).status_code == 400


def test_consent_requires_operator_code_cookie_and_origin(companion):
    client, _ = companion
    assert consent(client, begin(client), approval_code="wrong").status_code == 403
    page = begin(client)
    client.cookies.clear()
    assert consent(client, page).status_code == 403
    assert client.post("/consent", data={}, headers={"Origin": "https://attacker.example"}).status_code == 403


def test_deny_has_no_code_or_token(companion):
    client, authorization = companion
    response = consent(client, begin(client), decision="deny")
    assert "error=access_denied" in response.headers["location"]
    assert not authorization.codes and not authorization.tokens


def test_new_grant_revokes_previous_and_expiry_denies(companion):
    client, authorization = companion
    first = exchange(client, consent(client, begin(client))).json()["access_token"]
    second = exchange(client, consent(client, begin(client))).json()["access_token"]
    assert not authorization.valid(first) and authorization.valid(second)
    for token_hash in authorization.tokens:
        authorization.tokens[token_hash] = 0
    assert not authorization.valid(second)
    assert call(client, second).status_code == 401


def test_reconnect_after_service_uptime_and_token_expiry(monkeypatch):
    from tools import mcp_host_authorization, mcp_personal_bridge
    from types import SimpleNamespace

    clock = SimpleNamespace(monotonic=lambda: 1000)
    monkeypatch.setattr(mcp_host_authorization, "time", clock)
    monkeypatch.setattr(mcp_personal_bridge, "time", clock)
    authorization = HostAuthorization(ORIGIN, ORIGIN, CALLBACK, APPROVAL, ["read_ticket"], 1800)
    app = create_app(COMMAND, ["read_ticket"], APPROVAL, tls=True, authorization=authorization)
    with TestClient(app, base_url=ORIGIN) as client:
        old_token = exchange(client, consent(client, begin(client))).json()["access_token"]
        clock.monotonic = lambda: 10000
        assert call(client, old_token).status_code == 401
        assert client.get("/.well-known/oauth-authorization-server").status_code == 200
        assert client.get("/.well-known/oauth-protected-resource").status_code == 200
        body = {"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none", "response_types": ["code"]}
        assert client.post("/register", json=body).status_code == 201
        response = exchange(client, consent(client, begin(client)))
        assert response.json()["expires_in"] <= 1800
        token = response.json()["access_token"]
        assert "result" in call(client, token).json()
        assert call(client, old_token).status_code == 401
        client.post("/revoke", data={"client_id": authorization.client_id, "token": token})
        assert call(client, token).status_code == 401
        assert begin(client).status_code == 200


def test_unknown_host_frames_and_large_forms(companion):
    client, _ = companion
    assert begin(client).headers["x-frame-options"] == "DENY"
    assert client.get("/authorize", headers={"Host": "attacker.example"}).status_code == 403
    assert client.post("/token", data={"code": "x" * 9000}).status_code == 400


def test_existing_consent_recovers_failed_adapter_and_can_be_replaced(companion, monkeypatch):
    from tools.mcp_personal_bridge import Adapter, AdapterUnavailable

    client, _ = companion
    original = Adapter.request
    failed = False

    async def request(self, method, params):
        nonlocal failed
        if method == "tools/call" and not failed:
            failed = True
            raise AdapterUnavailable
        return await original(self, method, params)

    monkeypatch.setattr(Adapter, "request", request)
    first = exchange(client, consent(client, begin(client))).json()["access_token"]
    assert "error" in call(client, first).json()
    assert "result" in call(client, first).json()
    second = exchange(client, consent(client, begin(client))).json()["access_token"]
    assert "result" in call(client, second).json()
    assert call(client, first).status_code == 401


def test_approval_lockout_has_bounded_cooldown(companion):
    client, authorization = companion
    for _ in range(5):
        assert consent(client, begin(client), approval_code="wrong").status_code == 403
    assert begin(client).status_code == 429
    authorization.locked_until = 1
    assert begin(client).status_code == 200
    assert authorization.failed_approvals == 0


@pytest.mark.parametrize("unsafe", [False, True])
def test_restart_preserves_only_private_regular_approval_key(tmp_path, monkeypatch, unsafe):
    import json
    import uvicorn
    from tools.mcp_personal_bridge import main

    tmp_path.chmod(0o700)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"command": COMMAND, "read_tools": ["read_ticket"]}))
    key = tmp_path / "approval.key"
    key.write_text(APPROVAL)
    key.chmod(0o600)
    selected = key
    if unsafe:
        selected = tmp_path / "symlink.key"
        selected.symlink_to(key)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(sys, "argv", ["bridge", "--config", str(config), "--key-file", str(selected),
                        "--reuse-approval-key", "--tls-cert", "cert.pem", "--tls-key", "key.pem",
                        "--oauth-issuer", ORIGIN, "--oauth-browser-origin", ORIGIN,
                        "--oauth-redirect-uri", CALLBACK])
    if unsafe:
        with pytest.raises(SystemExit):
            main()
        assert not calls
    else:
        main()
        assert len(calls) == 1
    assert key.read_text() == APPROVAL


def test_consent_page_preserves_origin_without_cross_origin_referrer(companion):
    client, _ = companion
    page = begin(client)
    assert page.headers["referrer-policy"] == "same-origin"
    response = consent(client, page)
    assert response.status_code == 303
    assert response.headers["referrer-policy"] == "no-referrer"
    denied = client.post("/consent", data={}, headers={"Origin": "null"})
    assert denied.status_code == 403
    assert "origin verification failed" in denied.json()["error_description"]


def test_two_consent_tabs_have_independent_cookies(companion):
    client, _ = companion
    first, second = begin(client), begin(client)
    assert first.headers["set-cookie"].split("=", 1)[0] != second.headers["set-cookie"].split("=", 1)[0]
    assert consent(client, first).status_code == 303
    assert consent(client, second).status_code == 303


def test_expired_consent_explains_how_to_restart(companion):
    client, authorization = companion
    page = begin(client)
    for pending in authorization.pending.values():
        pending["expires"] = 0
    response = consent(client, page)
    assert response.status_code == 403
    assert "expired or was already used" in response.json()["error_description"]


def test_bounded_pending_requests_and_approval_attempts(companion):
    client, authorization = companion
    for _ in range(5):
        assert consent(client, begin(client), approval_code="wrong").status_code == 403
    assert begin(client).status_code == 429
    authorization.failed_approvals = 0
    for _ in range(16):
        assert begin(client).status_code == 200
    assert begin(client).status_code == 429


@pytest.mark.parametrize("origin, browser, callback", [
    ("http://localhost:8789", ORIGIN, CALLBACK),
    (ORIGIN, "https://remote.example", CALLBACK),
    (ORIGIN, ORIGIN, "http://remote.example/v1/mcp/oauth/callback"),
    (ORIGIN, ORIGIN, CALLBACK + "?next=other"),
])
def test_unsafe_configuration_rejected(origin, browser, callback):
    with pytest.raises(ValueError):
        HostAuthorization(origin, browser, callback, APPROVAL, ["read_ticket"], 1800)

def test_durable_grant_rotation_replay_and_profile_change(tmp_path):
    def client_for(profile="wiki"):
        auth = HostAuthorization(ORIGIN, ORIGIN, CALLBACK, APPROVAL, ["read_ticket"], 1800)
        auth.persist_in(tmp_path / "wiki.grant.json", profile)
        return TestClient(create_app(COMMAND, ["read_ticket"], APPROVAL, tls=True,
                                     authorization=auth), base_url=ORIGIN)

    with client_for() as client:
        issued = exchange(client, consent(client, begin(client))).json()
    state = tmp_path / "wiki.grant.json"
    assert state.stat().st_mode & 0o777 == 0o600
    assert all(issued[k] not in state.read_text() for k in ("access_token", "refresh_token"))
    refresh = {"grant_type": "refresh_token", "client_id": "boss-host-companion",
               "resource": ORIGIN + "/mcp", "refresh_token": issued["refresh_token"]}
    with client_for() as client:
        assert "result" in call(client, issued["access_token"]).json()
        rotated = client.post("/token", data=refresh).json()
        assert rotated["refresh_token"] != issued["refresh_token"]
    with client_for() as client:
        assert client.post("/token", data=refresh).json()["error"] == "invalid_grant"
    with client_for() as client:
        assert call(client, rotated["access_token"]).status_code == 401
        fresh = exchange(client, consent(client, begin(client))).json()
    with client_for("different-adapter") as client:
        assert call(client, fresh["access_token"]).status_code == 401
        assert client.post("/token", data={**refresh, "refresh_token": fresh["refresh_token"]}).status_code == 400


def test_provider_renewal_for_reads_keeps_boss_grant(tmp_path, monkeypatch):
    import time
    from tools import mcp_personal_bridge

    monkeypatch.setattr(mcp_personal_bridge, "PROVIDER_REFRESH_POLL_SECONDS", .05)
    counter = tmp_path / "acquisitions"
    helper = [sys.executable, "-c", (
        "import json, pathlib, sys; p = pathlib.Path(sys.argv[1]); "
        "n = int(p.read_text()) + 1 if p.exists() else 1; p.write_text(str(n)); "
        "print(json.dumps(dict(access_token='test-value-' + str(n), expires_in=2)))"), str(counter)]
    authorization = HostAuthorization(ORIGIN, ORIGIN, CALLBACK, APPROVAL, ["read_ticket"], 1800)
    app = create_app(COMMAND, ["read_ticket"], APPROVAL, tls=True, authorization=authorization,
                     credential_provider={"command": helper, "env_name": "TEST_TOKEN"})
    with TestClient(app, base_url=ORIGIN) as client:
        token = exchange(client, consent(client, begin(client))).json()["access_token"]
        assert not counter.exists()
        assert "result" in call(client, token).json()
        deadline = time.monotonic() + 5
        while counter.read_text() == "1" and time.monotonic() < deadline:
            time.sleep(.05)
        assert int(counter.read_text()) >= 2
        assert "result" in call(client, token).json()
        assert client.post("/revoke", data={"client_id": authorization.client_id, "token": token}).status_code == 200
        assert call(client, token).status_code == 401


def test_adapter_state_file_is_private_to_one_resource_and_stable_after_restart(tmp_path):
    from tools import mcp_personal_bridge as bridge
    from unittest.mock import patch
    commands = []
    class RecordingAdapter(bridge.Adapter):
        async def start(self):
            commands.append(self.environment["DEMO_STATE_PATH"])
            await super().start()

    with patch.object(bridge, "Adapter", RecordingAdapter):
        for name in ("one", "one", "two"):
            auth = HostAuthorization(ORIGIN, ORIGIN, CALLBACK, APPROVAL, ["read_ticket"], 1800)
            auth.persist_in(tmp_path / (name + ".grant.json"), {"command": COMMAND})
            app = create_app(COMMAND, ["read_ticket"], APPROVAL, tls=True, authorization=auth,
                             state_file_env="DEMO_STATE_PATH")
            with TestClient(app, base_url=ORIGIN) as client:
                token = exchange(client, consent(client, begin(client))).json()["access_token"]
                assert "result" in call(client, token).json()
    assert commands[0] == commands[1] and commands[1] != commands[2]
    assert all(Path(name).parent == tmp_path for name in commands)


def test_full_catalog_and_personal_jira_update_round_trip():
    from boss_engine.config import get_settings
    from boss_engine.services import mcp_client, mcp_registry

    writes = ["jira_update_issue"]
    auth = HostAuthorization(ORIGIN, ORIGIN, CALLBACK, APPROVAL, ["read_ticket"], 1800,
                             write_tools=writes)
    app = create_app([*COMMAND, "--paged"], ["read_ticket"], APPROVAL, tls=True,
                     authorization=auth, write_tools=writes, full_catalog=True)
    with TestClient(app, base_url=ORIGIN) as client, pytest.MonkeyPatch.context() as patch:
        assert begin(client).status_code == 400
        consent_page = begin(client, scope="tools:read tools:write")
        assert "jira_update_issue" in consent_page.text
        token = exchange(client, consent(client, consent_page)).json()["access_token"]
        headers = {"Authorization": "Bearer " + token}
        patch.setattr("boss_engine.services.outbound_guard.post", lambda url, **kwargs: client.post(
            "/mcp", json=kwargs["json"], headers=kwargs["headers"]))
        caller = mcp_client.MCPClient(get_settings())
        catalog = caller.list_tools(ORIGIN + "/mcp", headers)
        server = {"tools": mcp_registry._tool_summary(catalog), "risk_tier": 0,
                  "tool_policy": {"jira_update_issue": "allow"}}
        assert {t["name"] for t in catalog} == {"read_ticket", "delete_ticket", "confluence_search", *writes}
        assert mcp_registry.tool_policy(server, "delete_ticket") == "off"
        assert mcp_registry.tool_policy(server, "jira_update_issue") == "ask"
        result = caller.call_tool(ORIGIN + "/mcp", "jira_update_issue", {"summary": "Updated"}, headers)
        assert result["summary"] == "Updated"
        assert caller.call_tool(ORIGIN + "/mcp", "read_ticket", {}, headers)["summary"] == "Updated"
        with pytest.raises(mcp_client.MCPError):
            caller.call_tool(ORIGIN + "/mcp", "delete_ticket", {}, headers)


def test_second_consent_only_replaces_grant_after_successful_exchange(companion):
    client, authorization = companion
    original = exchange(client, consent(client, begin(client))).json()
    pending = consent(client, begin(client))
    assert authorization.valid(original["access_token"])
    rotated = client.post("/token", data={"grant_type": "refresh_token", "resource": ORIGIN + "/mcp",
                          "client_id": authorization.client_id, "refresh_token": original["refresh_token"]})
    assert rotated.status_code == 200
    replacement = exchange(client, pending).json()
    assert authorization.valid(replacement["access_token"])
    assert not authorization.valid(rotated.json()["access_token"])
