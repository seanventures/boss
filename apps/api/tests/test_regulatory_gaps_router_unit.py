"""/v1/regulatory/gaps over a minimal FastAPI app: no Postgres, no model (audit is stubbed)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routers import regulatory_gaps as rg

P = {"project_id": "prj_t"}


@pytest.fixture
def client(monkeypatch):
    rg._stores.clear()
    audited = []
    monkeypatch.setattr(rg, "_audit", lambda *a: audited.append(a))
    n = {"i": 0}

    def starter(project_id):
        def start(req):
            n["i"] += 1
            return {"build_id": f"bld_{n['i']}", "task_id": f"tsk_{n['i']}", "_tier": req["risk_tier"]}
        return start
    monkeypatch.setattr(rg, "_starter", starter)
    app = FastAPI()
    app.include_router(rg.router)
    with TestClient(app) as c:
        c.audited = audited
        yield c
    rg._stores.clear()


def _analyze(c):
    r = c.post("/v1/regulatory/gaps/analyze", json={**P, "use_synthetic": True})
    assert r.status_code == 200, r.text
    return r.json()


def test_analyze_list_get(client):
    body = _analyze(client)
    assert body["summary"]["total"] == 3
    listed = client.get("/v1/regulatory/gaps", params={**P, "kind": "STALE"}).json()
    assert len(listed["items"]) == 1
    gid = listed["items"][0]["id"]
    assert client.get(f"/v1/regulatory/gaps/{gid}", params=P).json()["chain"]["build_id"] is None
    assert client.get("/v1/regulatory/gaps/gap_nope", params=P).status_code == 404
    assert client.get("/v1/regulatory/gaps", params={"project_id": "other"}).json()["items"] == []


def test_remediate_then_outcome(client):
    gid = next(g["id"] for g in _analyze(client)["items"] if g["kind"] == "IMPACTED")
    r = client.post(f"/v1/regulatory/gaps/{gid}/remediate", json={**P, "change_kind": "code"})
    assert r.status_code == 201 and r.json()["risk_tier"] == 2
    assert client.post(f"/v1/regulatory/gaps/{gid}/remediate", json=P).json()["build_id"] == r.json()["build_id"]
    o = client.post("/v1/regulatory/gaps/outcome", json={
        **P, "build_id": r.json()["build_id"], "status": "completed", "pr_url": "https://example.test/pr/2",
        "evidence": [{"ref": "run-2"}]})
    assert o.status_code == 200
    got = client.get(f"/v1/regulatory/gaps/{gid}", params=P).json()
    assert got["status"] == "resolved" and got["chain"]["pr_url"] == "https://example.test/pr/2"
    events = [a[1] for a in client.audited]
    assert "regulatory.gap.remediation_requested" in events and "regulatory.gap.build_outcome" in events


def test_errors(client):
    assert client.post("/v1/regulatory/gaps/gap_nope/remediate", json=P).status_code == 404
    gid = _analyze(client)["items"][0]["id"]
    assert client.post(f"/v1/regulatory/gaps/{gid}/remediate", json={**P, "change_kind": "x"}).status_code == 422
    assert client.post("/v1/regulatory/gaps/outcome", json={**P, "build_id": "b", "status": "completed"}).status_code == 404
