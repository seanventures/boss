import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from tools.mcp_host_authorization import digest
from tools.mcp_workstation import applications
from tools.tests.test_mcp_host_authorization import CALLBACK, CHALLENGE, VERIFIER

ORIGIN = "https://localhost:8796"


def test_pair_once_consent_and_read_two_independent_resources(tmp_path):
    profiles = {}
    for name, port in (("wiki", 8791), ("tickets", 8792)):
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps({"command": [sys.executable, str(Path(__file__).parent.joinpath(
            "fixtures/personal_mcp_adapter.py").resolve())], "read_tools": ["read_ticket"]}))
        profiles[name] = {"profile": str(path), "issuer": f"https://localhost:{port}"}
    apps = applications({"callback": CALLBACK, "pair_port": 8796, "connectors": profiles}, tmp_path)
    keyfile = tmp_path / "pairing-request.json"
    def issue_code():
        keyfile.write_text(json.dumps({"expires": time.time()+300, "digest": digest("test-only-pair-code")}))
        keyfile.chmod(0o600)
    def claim(names):
        return browser.post("/pair/claim", json={"code":"test-only-pair-code","connectors":names}, headers={"Origin":ORIGIN})
    with TestClient(apps[8796], base_url=ORIGIN) as browser:
        assert browser.get("/").status_code == 200
        assert browser.get("/connect/wiki/token").status_code == 404
        assert browser.post("/pair/claim", json={}, headers={"Origin":"https://other.example"}).status_code == 403
        issue_code()
        selected = claim(["wiki"]).json()["browserKey"]
        assert claim(["wiki"]).status_code == 403
        def grant(name, browser_key):
            issuer = profiles[name]["issuer"]
            params = {"client_id":"boss-host-companion","redirect_uri":CALLBACK,"resource":issuer+"/mcp",
                      "response_type":"code","code_challenge_method":"S256","code_challenge":CHALLENGE,
                      "state":"state-from-boss-1234","login_hint":"owner@example.test"}
            page = browser.get("/connect/"+name+"/authorize", params=params)
            import re
            nonce = re.search(r'name="request" value="([^"]+)"',page.text)[1]
            return browser.post("/connect/"+name+"/consent", data={"request":nonce,"decision":"allow",
                                "paired_session":browser_key}, headers={"Origin":ORIGIN}, follow_redirects=False)
        assert grant("tickets",selected).status_code == 403
        issue_code()
        shared = claim(["wiki","tickets"]).json()["browserKey"]
        assert grant("wiki",selected).status_code == 403
        tokens = {}
        for name, resource in profiles.items():
            uri = resource["issuer"]
            with TestClient(apps[urlsplit(uri).port],base_url=uri) as client:
                metadata = client.get("/.well-known/oauth-authorization-server").json()
                assert metadata["authorization_endpoint"] == ORIGIN+"/connect/"+name+"/authorize"
                response = grant(name,shared)
                assert response.status_code == 303, response.text
                code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
                result = client.post("/token",data={"grant_type":"authorization_code","client_id":"boss-host-companion",
                    "code":code,"code_verifier":VERIFIER,"resource":uri+"/mcp","redirect_uri":CALLBACK})
                tokens[name] = result.json()["access_token"]
                call = {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"read_ticket"}}
                assert "result" in client.post("/mcp",json=call,headers={"Authorization":"Bearer "+tokens[name]}).json()
                if name == "tickets":
                    assert client.post("/mcp",json=call,headers={"Authorization":"Bearer "+tokens["wiki"]}).status_code == 401
        assert browser.post("/pair/forget",json={"browserKey":shared},headers={"Origin":ORIGIN}).status_code == 200
        assert grant("tickets",shared).status_code == 403


def test_pair_command_copies_once_without_printing_the_code(tmp_path, monkeypatch, capsys):
    from scripts.install import mcp_pair
    from tools.mcp_workstation import Pairing

    copied = []
    monkeypatch.setattr(mcp_pair, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["pair", "--copy"])
    monkeypatch.setattr(mcp_pair.shutil, "which", lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None)
    monkeypatch.setattr(mcp_pair.subprocess, "run", lambda cmd, *, input, check: copied.append(input.decode()))
    mcp_pair.main()
    code, = copied
    assert code not in capsys.readouterr().out
    challenge = tmp_path / "pairing-request.json"
    assert code not in challenge.read_text()
    assert challenge.stat().st_mode & 0o077 == 0
    pairing = Pairing(tmp_path, ["wiki"])
    assert pairing.allowed(pairing.claim(code, ["wiki"]), "wiki")
    assert not challenge.exists()


def test_browser_pairing_survives_restart_and_forgetting_survives_another_restart(tmp_path):
    profile = tmp_path / "wiki.json"
    profile.write_text(json.dumps({"command": [sys.executable], "read_tools": ["read"]}))
    config = {"callback": CALLBACK, "pair_port": 8796, "connectors": {
        "wiki": {"profile": str(profile), "issuer": "https://localhost:8791"}}}
    def browser():
        return TestClient(applications(config, tmp_path)[8796], base_url=ORIGIN)
    origin = {"Origin": ORIGIN}
    request = tmp_path / "pairing-request.json"
    request.write_text(json.dumps({"expires": time.time()+300, "digest": digest("local-test-code")}))
    request.chmod(0o600)
    with browser() as client:
        key = client.post("/pair/claim", json={"code":"local-test-code","connectors":["wiki"]},
                          headers=origin).json()["browserKey"]
    with browser() as client:
        assert client.post("/pair/status", json={"browserKey":key}, headers=origin).json()["connectors"] == ["wiki"]
        assert client.post("/pair/forget", json={"browserKey":key}, headers=origin).status_code == 200
    with browser() as client:
        assert client.post("/pair/status", json={"browserKey":key}, headers=origin).json()["connectors"] == []


def test_portable_manifest_publishes_only_reviewed_inventory(tmp_path):
    from tools.mcp_workstation import publish
    config = {"connectors":{"tickets":{"issuer":"https://localhost:8791","adapter":{
        "command":["echo","local-only-argument"],"read_tools":["search"],
        "state_file_env":"TICKETS_STATE_PATH"}}},
        "publish":{"source":"other","inventory":True,"project":"trial","install":str(tmp_path)}}
    publish(config)
    data = (tmp_path/".boss/mcp-inventory/trial--other.json").read_text()
    assert "local-only-argument" not in data and "STATE_PATH" not in data
    assert json.loads(data)["entries"] == [{"name":"tickets", "kind":"stdio", "url":"https://localhost:8791/mcp",
                                           "auth":"oauth", "runtime_tools":["search"]}]
