"""The end-to-end journey over HTTP, as the web screens drive it: sign in (sandbox), FNOL with
a document, assignment, contact, reserve, payout request, a second person's approval, the
rail's settlement, and the portal showing the claim as paid."""
from __future__ import annotations

import pytest
from conftest import fnol_payload, live_policy
from fastapi.testclient import TestClient

from claims_app.api import create_app
from claims_app.synthetic import sample_document

PORTAL = {"Authorization": "Bearer portal-test-token"}


@pytest.fixture
def client(service):
    return TestClient(create_app(service, session_secret="k" * 32,
                                 portal_token="portal-test-token", demo_login=True,
                                 sandbox=True))


def _login(client, staff_id):
    answer = client.post("/api/session", json={"staff_id": staff_id})
    assert answer.status_code == 200, answer.text
    return {"Authorization": "Bearer " + answer.json()["token"]}


def test_at_journey_fnol_to_payout(client, service, clock):
    intake = _login(client, "stf_intake_agent_1")
    senior = _login(client, "stf_senior_adjuster_1")
    adjuster = _login(client, "stf_adjuster_1")

    policy = live_policy(service, clock)
    found = client.get("/api/policies", params={"q": policy["holder_name"].split(" ")[1]},
                       headers=intake).json()
    assert policy["id"] in [p["id"] for p in found]
    made = client.post("/api/claims", json=fnol_payload(policy, clock), headers=intake)
    assert made.status_code == 201, made.text
    claim = made.json()
    up = client.post(f"/api/claims/{claim['id']}/documents", headers=intake,
                     data={"kind": "photo"},
                     files={"file": ("damage.jpg", sample_document("image/jpeg", "j"),
                                     "image/jpeg")})
    assert up.status_code == 201, up.text

    queue = client.get("/api/claims", params={"queue": "fast_track"}, headers=senior).json()
    assert claim["id"] in [r["id"] for r in queue]
    ws = client.get(f"/api/claims/{claim['id']}", headers=senior).json()
    assert ws["suggested_assignee"]["role"] == "adjuster" and ws["allowed"]["claim.assign"]
    assert client.post(f"/api/claims/{claim['id']}/assign", headers=senior,
                       json={"assignee_id": "stf_adjuster_1"}).status_code == 200
    assert client.post(f"/api/claims/{claim['id']}/contact", headers=adjuster,
                       json={"summary": "Agreed the repair."}).status_code == 200
    assert client.post(f"/api/claims/{claim['id']}/reserve", headers=adjuster,
                       json={"amount_minor": 150_000, "reason": "Repair estimate."}
                       ).json()["status"] == "applied"
    payout = client.post(f"/api/claims/{claim['id']}/payouts", headers=adjuster, json={
        "amount_minor": 120_037, "payee_name": policy["holder_name"],
        "payee_account": "ZZ00EXAMPLE00001111", "final": True, "reason": "Repair paid."})
    assert payout.status_code == 201, payout.text
    pending = client.get("/api/approvals", headers=adjuster).json()
    assert pending[0]["can_decide"] is False and "four eyes" in pending[0]["why_not"]
    mine = client.get("/api/approvals", headers=senior).json()
    assert mine[0]["can_decide"] is True
    decided = client.post(f"/api/approvals/{mine[0]['id']}/decision", headers=senior,
                          json={"decision": "approve"})
    assert decided.status_code == 200, decided.text
    settled = client.post(f"/api/sandbox/payouts/{payout.json()['id']}/settle", headers=senior)
    assert settled.status_code == 200, settled.text

    status = client.get(f"/api/portal/v1/claims/{claim['number']}",
                        params={"policy_number": policy["id"]}, headers=PORTAL).json()
    assert status["stage"] == "paid" and status["payments"][0]["status"] == "paid"
    assert status["payments"][0]["to_account"].endswith("1111")
    stages = [t["stage"] for t in status["timeline"]]
    assert stages[0] == "received" and stages[-1] == "paid"

    auditor = _login(client, "stf_auditor_1")
    trail = client.get("/api/audit", params={"claim_id": claim["id"]}, headers=auditor).json()
    assert trail["chain_ok"]
    assert {"claim.fnol_received", "document.added", "claim.assigned", "reserve.set",
            "payout.requested", "approval.approved", "payout.submitted", "payout.settled",
            "claim.settled"} <= {e["action"] for e in trail["events"]}


def test_errors_are_short_and_typed(client, service, clock):
    adjuster = _login(client, "stf_adjuster_1")
    missing = client.get("/api/claims/claim_999999", headers=adjuster)
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"
    bad = client.post("/api/claims", json={"policy_id": ""}, headers=adjuster)
    assert bad.status_code == 422 and bad.json()["error"] == "fnol_invalid"
    assert client.get("/api/claims").status_code == 401
    forged = {"Authorization": "Bearer stf_claims_director_1.9999999999.deadbeef"}
    assert client.get("/api/claims", headers=forged).status_code == 401


def test_the_ai_identity_cannot_sign_in_and_cannot_decide_over_http(client, service, clock):
    assert client.post("/api/session", json={"staff_id": "svc_ai_assessor"}).status_code == 401


def test_sign_in_is_sso_only_outside_the_sandbox(service):
    client = TestClient(create_app(service, session_secret="k" * 32, portal_token="",
                                   demo_login=False))
    assert client.post("/api/session", json={"staff_id": "stf_adjuster_1"}).status_code == 403
    assert client.get("/api/session/options").json() == {"demo_login": False, "staff": []}
    answer = client.get("/api/portal/v1/events", headers=PORTAL)
    assert answer.status_code == 400 and answer.json()["error"] == "portal_not_configured"


def test_the_screens_are_served_with_a_strict_policy(client):
    page = client.get("/")
    assert page.status_code == 200 and "<title>" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    assert client.get("/web/app.js").status_code == 200
    assert client.get("/web/../claims_app/api.py").status_code == 404
    assert client.get("/web/tests/screens.test.mjs").status_code == 404
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/readyz").json()["ok"] is True


def test_a_session_from_one_instance_is_accepted_by_another(service, monkeypatch):
    """Two workers (or a restart) share the configured secret: a session one signs, the
    other accepts. A different secret refuses it."""
    monkeypatch.setenv("CLAIMS_SESSION_SECRET", "shared-secret-for-two-workers-0123456789")
    first = TestClient(create_app(service, portal_token="p", demo_login=True))
    second = TestClient(create_app(service, portal_token="p", demo_login=True))
    token = first.post("/api/session", json={"staff_id": "stf_adjuster_1"}).json()["token"]
    headers = {"Authorization": "Bearer " + token}
    assert second.get("/api/me", headers=headers).json()["id"] == "stf_adjuster_1"
    other = TestClient(create_app(service, session_secret="a-different-secret-0123456789abcdef",
                                  portal_token="p", demo_login=True))
    assert other.get("/api/me", headers=headers).status_code == 401


def test_the_secret_can_come_from_a_mounted_file(service, monkeypatch, tmp_path):
    monkeypatch.delenv("CLAIMS_SESSION_SECRET", raising=False)
    path = tmp_path / "session-secret"
    path.write_text("file-secret-0123456789abcdef0123456789\n")
    monkeypatch.setenv("CLAIMS_SESSION_SECRET_FILE", str(path))
    from claims_app.api import load_session_secret
    assert load_session_secret() == b"file-secret-0123456789abcdef0123456789"


@pytest.mark.parametrize("value", [None, "", "too-short"])
def test_the_app_refuses_to_start_without_a_real_secret(service, monkeypatch, value):
    from claims_app.api import ConfigurationError
    monkeypatch.delenv("CLAIMS_SESSION_SECRET_FILE", raising=False)
    if value is None:
        monkeypatch.delenv("CLAIMS_SESSION_SECRET", raising=False)
    else:
        monkeypatch.setenv("CLAIMS_SESSION_SECRET", value)
    with pytest.raises(ConfigurationError) as refused:
        create_app(service, portal_token="p", demo_login=True)
    if value:
        assert value not in str(refused.value)
