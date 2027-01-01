"""The investigator's routes over HTTP: screen, disposition, graph, draft, edit, accept, and the
refusals as status codes."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from _case_investigator_support import quiet_ledger, scripted_model, world
from case_investigator.api import make_router

INV = {"X-Case-Actor": "investigator-1", "X-Case-Roles": "investigator"}
AGENT = {"X-Case-Actor": "sar_narrator", "X-Case-Actor-Kind": "agent",
         "X-Case-Roles": "investigator"}


@pytest.fixture()
def client(monkeypatch):
    quiet_ledger(monkeypatch)
    facts, case, inv, audit = world(model=scripted_model())
    app = FastAPI()
    app.include_router(make_router(inv), prefix="/v1/packs/case-mgmt")
    return TestClient(app), case, audit


def test_the_investigation_flow_over_http(client):
    http, case, audit = client
    base = f"/v1/packs/case-mgmt/cases/{case.case_id}"
    screened = http.post(f"{base}/screenings", json={"include_linked": False}, headers=INV)
    assert screened.status_code == 200
    hit = screened.json()["hits"][0]
    r = http.post(f"/v1/packs/case-mgmt/screening-hits/{hit['hit_id']}/disposition",
                  json={"disposition": "true_match", "reason": "domestic PEP"}, headers=INV)
    assert r.status_code == 200 and r.json()["disposition"] == "true_match"
    assert http.get(f"{base}/screenings", headers=INV).json()["hits"][0]["disposition"] \
        == "true_match"

    g = http.get(f"{base}/graph", params={"depth": 2, "max_nodes": 40}, headers=INV)
    assert g.status_code == 200 and g.json()["depth"] == 2 and len(g.json()["nodes"]) <= 40
    assert http.get(f"{base}/graph", params={"depth": 9}, headers=INV).status_code == 422

    d = http.post(f"{base}/narrative/draft", headers=INV)
    assert d.status_code == 200 and d.json()["status"] == "drafted"
    n = d.json()["narrative"]
    e = http.put(f"{base}/narrative", headers=INV, json={
        "based_on": n["version"],
        "sentences": [{"text": s["text"], "refs": s["refs"]} for s in n["sentences"]][:2]})
    assert e.status_code == 200
    v = e.json()["narrative"]["version"]
    a = http.post(f"{base}/narrative/accept", json={"version": v}, headers=INV)
    assert a.status_code == 200 and a.json()["narrative"]["status"] == "accepted"
    view = http.get(f"{base}/narrative", headers=INV).json()
    assert view["attachable"] is True and view["editors"] == ["user:investigator-1"]
    assert [x for x in audit.actions() if x != "auth.denied"][-1] == "narrative.accepted"


def test_refusals_are_status_codes(client):
    http, case, audit = client
    base = f"/v1/packs/case-mgmt/cases/{case.case_id}"
    d = http.post(f"{base}/narrative/draft", headers=INV).json()["narrative"]
    r = http.post(f"{base}/narrative/accept", json={"version": d["version"]}, headers=AGENT)
    assert r.status_code == 403 and r.json()["code"] == "forbidden"
    assert audit.events[-1]["action"] == "auth.denied"
    assert http.get(f"{base}/narrative").status_code == 404           # no identity
    assert http.post(f"{base}/screenings", json={}).status_code == 403
    stale = http.put(f"{base}/narrative", headers=INV,
                     json={"based_on": 7, "sentences": [{"text": "x", "refs": []}]})
    assert stale.status_code == 409 and stale.json()["current"] == d["version"]
    assert http.get("/v1/packs/case-mgmt/cases/CASE-NONE/graph", headers=INV).status_code == 404
