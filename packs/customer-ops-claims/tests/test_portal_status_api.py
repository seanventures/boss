"""The claim-status API the shared customer portal (feat/p4-portal) reads: contract
claim-status/v1 (contracts/claim-status.v1.json). Customer-safe by construction."""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
from conftest import fnol_payload, live_policy
from fastapi.testclient import TestClient

from claims_app.api import create_app

CONTRACT = json.loads((Path(__file__).resolve().parents[1] / "contracts" /
                       "claim-status.v1.json").read_text())
PORTAL = {"Authorization": "Bearer portal-test-token"}
#: words that must never reach a customer, whatever the claim's state
INTERNAL = ("FR-", "fraud", "siu", "SIU", "reserve", "approval", "ai_assess", "flag",
            "stf_", "ZZ00EXAMPLE")


@pytest.fixture
def client(service):
    return TestClient(create_app(service, session_secret="s" * 32,
                                 portal_token="portal-test-token", demo_login=True))


def _referred_claim(service, people, clock):
    from datetime import timedelta
    from claims_app.triage import parse_ts
    policy = live_policy(service, clock)
    early = (parse_ts(policy["start_at"]) + timedelta(days=3)).date().isoformat()
    claim = service.submit_fnol(people["intake"], fnol_payload(policy, clock,
                                                               loss={"date": early}))
    service.assign(people["senior"], claim["id"], people["adjuster"]["id"])
    service.record_contact(people["adjuster"], claim["id"], "Called.")
    service.set_reserve(people["adjuster"], claim["id"], 150_000, "Estimate.")
    service.refer_siu(people["adjuster"], claim["id"], "Early loss to check.")
    return service.store.get("claim", claim["id"])


def test_at_portal_status(client, service, people, clock):
    claim = _referred_claim(service, people, clock)
    answer = client.get(f"/api/portal/v1/claims/{claim['number']}",
                        params={"policy_number": claim["policy_id"]}, headers=PORTAL)
    assert answer.status_code == 200
    body = answer.json()
    assert body["contract"] == "claim-status/v1" and body["stage"] == "in_review"
    assert body["adjuster_first_name"] == people["adjuster"]["name"].split(" ")[0]
    text = json.dumps(body)
    for word in INTERNAL:
        assert word not in text, word
    jsonschema.validate(body, CONTRACT)


def test_a_wrong_policy_number_answers_like_a_missing_claim(client, service, people, clock):
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock),
                                                               clock))
    wrong = client.get(f"/api/portal/v1/claims/{claim['number']}",
                       params={"policy_number": "pol_00000000"}, headers=PORTAL)
    missing = client.get("/api/portal/v1/claims/CLM-2024-999999",
                         params={"policy_number": claim["policy_id"]}, headers=PORTAL)
    assert wrong.status_code == missing.status_code == 404
    assert wrong.json() == missing.json()


def test_the_portal_needs_its_credential(client, service, people, clock):
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock),
                                                               clock))
    for headers in ({}, {"Authorization": "Bearer nope"}):
        answer = client.get(f"/api/portal/v1/claims/{claim['number']}",
                            params={"policy_number": claim["policy_id"]}, headers=headers)
        assert answer.status_code == 401
    # and a staff session is no portal credential, nor the other way round
    assert client.get("/api/claims", headers=PORTAL).status_code == 401


def test_documents_requested_show_then_clear(client, service, people, clock):
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock),
                                                               clock))
    service.assign(people["senior"], claim["id"], people["adjuster"]["id"])
    service.request_documents(people["adjuster"], claim["id"], ["repair_estimate"],
                              "Please send the garage's estimate.")
    params = {"policy_number": claim["policy_id"]}
    body = client.get(f"/api/portal/v1/claims/{claim['number']}", params=params,
                      headers=PORTAL).json()
    assert body["stage"] == "awaiting_documents"
    assert body["documents_requested"] == ["repair_estimate"]
    from claims_app.synthetic import sample_document
    up = client.post(f"/api/portal/v1/claims/{claim['number']}/documents", headers=PORTAL,
                     data={"policy_number": claim["policy_id"], "kind": "repair_estimate"},
                     files={"file": ("estimate.pdf", sample_document("application/pdf", "e"),
                                     "application/pdf")})
    assert up.status_code == 201, up.text
    assert up.json()["stage"] == "in_review" and up.json()["documents_requested"] == []
    jsonschema.validate(up.json(), CONTRACT)
    events = client.get("/api/portal/v1/events", headers=PORTAL).json()["events"]
    kinds = [e["event"] for e in events if e["claim_id"] == claim["id"]]
    assert kinds == ["claim.received", "claim.assigned", "claim.documents_requested",
                     "claim.documents_received"]
    after = events[-1]["seq"]
    assert client.get("/api/portal/v1/events", params={"after": after},
                      headers=PORTAL).json()["events"] == []


def test_a_customer_reports_through_the_portal(client, service, clock):
    policy = live_policy(service, clock)
    payload = fnol_payload(policy, clock)
    answer = client.post("/api/portal/v1/fnol", json=payload, headers=PORTAL)
    assert answer.status_code == 201, answer.text
    body = answer.json()
    assert body["stage"] == "received" and body["policy_number"] == policy["id"]
    stored = service.store.list("claim", number=body["claim_number"])[0]
    assert stored["channel"] == "portal"
    listing = client.get(f"/api/portal/v1/policies/{policy['id']}/claims", headers=PORTAL)
    assert [c["claim_number"] for c in listing.json()["claims"]] == [body["claim_number"]]


def test_every_stage_is_in_the_contract(client):
    from claims_app.portal import STAGES
    assert sorted(STAGES) == sorted(CONTRACT["properties"]["stage"]["enum"])
    stages = client.get("/api/portal/v1/stages", headers=PORTAL).json()["stages"]
    assert {s["stage"] for s in stages} == set(STAGES)
