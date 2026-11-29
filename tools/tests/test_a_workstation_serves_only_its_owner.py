"""A workstation companion serves ONE BOSS person (review of #409).

The companion holds its OS account's upstream session behind one grant. Before, any BOSS OAuth
state its owner approved got a code: a link another person sent read with the owner's session,
and the last consent also silently revoked the owner's own token. Now the companion is bound to
the person BOSS names in login_hint at the first consent, refuses any other (or an unnamed) asker
before a consent page exists, and shows who is asking."""
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

import tools.tests.test_shared_mcp_workstation as base
from tools.mcp_host_authorization import digest
from tools.mcp_workstation import applications
from tools.tests.test_mcp_host_authorization import CALLBACK, CHALLENGE, VERIFIER

ORIGIN = "https://localhost:8796"
ISSUER = "https://localhost:8791"


def test_another_persons_sign_in_is_refused_and_the_owners_grant_survives(tmp_path):
    profile = tmp_path / "wiki.json"
    profile.write_text(json.dumps({"command": [sys.executable, str(Path(base.__file__).parent.joinpath(
        "fixtures/personal_mcp_adapter.py").resolve())], "read_tools": ["read_ticket"]}))
    apps = applications({"callback": CALLBACK, "pair_port": 8796,
                         "connectors": {"wiki": {"profile": str(profile), "issuer": ISSUER}}}, tmp_path)
    (tmp_path / "pairing-request.json").write_text(json.dumps({"expires": time.time() + 300,
                                                               "digest": digest("c0de-c0de-c0de")}))
    (tmp_path / "pairing-request.json").chmod(0o600)
    with TestClient(apps[8796], base_url=ORIGIN) as browser, TestClient(apps[8791], base_url=ISSUER) as resource:
        key = browser.post("/pair/claim", json={"code": "c0de-c0de-c0de", "connectors": ["wiki"]},
                           headers={"Origin": ORIGIN}).json()["browserKey"]

        def authorize(state, who):
            params = {"client_id": "boss-host-companion", "redirect_uri": CALLBACK, "resource": ISSUER + "/mcp",
                      "response_type": "code", "code_challenge_method": "S256", "code_challenge": CHALLENGE,
                      "state": state, **({"login_hint": who} if who else {})}
            return browser.get("/connect/wiki/authorize", params=params)

        def approve(state, who):
            page = authorize(state, who)
            assert "Requested by BOSS user" in page.text and who in page.text
            nonce = re.search(r'name="request" value="([^"]+)"', page.text)[1]
            r = browser.post("/connect/wiki/consent", data={"request": nonce, "decision": "allow", "paired_session": key},
                             headers={"Origin": ORIGIN}, follow_redirects=False)
            code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
            return resource.post("/token", data={"grant_type": "authorization_code", "client_id": "boss-host-companion",
                                 "code": code, "code_verifier": VERIFIER, "resource": ISSUER + "/mcp",
                                 "redirect_uri": CALLBACK}).json()["access_token"]

        # The reviewer's scenario: a state with no person named is refused outright.
        assert authorize("state-minted-for-nobody-01", None).status_code == 403
        owner = approve("state-minted-for-owner-001", "owner@example.test")
        # The owner clicks a link another person sent: refused before any consent page or code.
        refused = authorize("state-minted-for-other-002", "other@example.test")
        assert refused.status_code == 403 and "request" not in refused.text
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_ticket"}}
        # ...and the owner's own grant still reads.
        assert "result" in resource.post("/mcp", json=call, headers={"Authorization": "Bearer " + owner}).json()


def test_a_configured_owner_is_bound_before_any_consent(tmp_path):
    # Review of #420: with boss_user set, the first asker does not get to become the owner.
    profile = tmp_path / "wiki.json"
    profile.write_text(json.dumps({"command": [sys.executable, str(Path(base.__file__).parent.joinpath(
        "fixtures/personal_mcp_adapter.py").resolve())], "read_tools": ["read_ticket"]}))
    apps = applications({"callback": CALLBACK, "pair_port": 8796, "boss_user": "Owner@example.test",
                         "connectors": {"wiki": {"profile": str(profile), "issuer": ISSUER}}}, tmp_path)
    with TestClient(apps[8796], base_url=ORIGIN) as browser:
        params = {"client_id": "boss-host-companion", "redirect_uri": CALLBACK, "resource": ISSUER + "/mcp",
                  "response_type": "code", "code_challenge_method": "S256", "code_challenge": CHALLENGE,
                  "state": "state-minted-for-other-003"}
        assert browser.get("/connect/wiki/authorize", params={**params, "login_hint": "other@example.test"}).status_code == 403
        page = browser.get("/connect/wiki/authorize", params={**params, "login_hint": "owner@example.test"})
        assert page.status_code == 200 and "owner@example.test" in page.text
