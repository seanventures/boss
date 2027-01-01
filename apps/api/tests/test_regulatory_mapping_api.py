"""Control library and mappings over HTTP (/v1/regulatory/...), Phase 3 mapping stream.

Breaks covered: a write without step-up confirmation; a decision recorded without the verified
actor; a proposal that leaks into a trace before a person confirms it; an import that half-applies.
"""
from __future__ import annotations

import json

from apps.api.app.db import begin
from boss_engine.services.knowledge.code_index import index_files
from boss_engine.services.knowledge.store import PostgresKnowledgeStore
from boss_engine.services.regulatory.mapping import synthetic

PROJECT_ID = "boss-dogfood"
ACTOR = "ceo"
Q = {"project_id": PROJECT_ID, "actor": ACTOR}
W = {"project_id": PROJECT_ID, "actor": ACTOR, "step_up": "confirmed"}


def _import(client):
    return client.post("/v1/regulatory/controls/import", json={
        **W, "format": "json", "content": json.dumps({"controls": synthetic.CONTROLS})})


def test_a_write_needs_step_up_and_a_bad_import_writes_nothing(client):
    refused = client.post("/v1/regulatory/controls/import", json={
        "project_id": PROJECT_ID, "actor": ACTOR, "format": "json", "content": "[]"})
    assert refused.status_code == 403
    bad = client.post("/v1/regulatory/controls/import", json={
        **W, "format": "json", "content": json.dumps([{**synthetic.CONTROLS[0], "type": "maybe"}])})
    assert bad.status_code == 422 and "type" in bad.json()["detail"]
    assert client.get("/v1/regulatory/controls", params=Q).json()["count"] == 0


def test_the_library_round_trip(client):
    assert _import(client).json()["count"] == 30
    listed = client.get("/v1/regulatory/controls", params={**Q, "domain": "access"}).json()
    assert [c["control_id"] for c in listed["items"]][:2] == ["ACC-01", "ACC-02"]
    one = client.get("/v1/regulatory/controls/ACC-01", params=Q).json()
    assert one["owner_role"] == "security_lead" and one["type"] == "preventive"
    changed = client.patch("/v1/regulatory/controls/ACC-01", json={**W, "frequency": "daily"})
    assert changed.status_code == 200 and changed.json()["frequency"] == "daily"
    assert client.patch("/v1/regulatory/controls/ACC-01", json={**W, "type": "nope"}).status_code == 422
    exported = client.get("/v1/regulatory/controls/export", params={**Q, "format": "csv"}).json()
    assert exported["count"] == 30 and exported["content"].startswith("control_id,title")
    assert client.get("/v1/regulatory/controls/NOPE", params=Q).status_code == 404
    gone = client.delete("/v1/regulatory/controls/ACC-02", params={**Q, "step_up": "confirmed"})
    assert gone.status_code == 200
    assert client.get("/v1/regulatory/controls/ACC-02", params=Q).status_code == 404


def test_propose_confirm_and_trace_both_ways(client, engine):
    _import(client)
    with begin(engine) as connection:
        index_files(connection, PostgresKnowledgeStore(), project_id=PROJECT_ID, files=synthetic.CODE_FILES)
    obligation = {k: v for k, v in synthetic.OBLIGATIONS[2].items() if k != "expect_controls"}
    run = client.post("/v1/regulatory/mappings/propose", json={**W, "obligations": [obligation], "code": True})
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["written"]["obligation_control"] >= 1 and body["written"]["control_code"] >= 1
    top = client.get("/v1/regulatory/mappings", params={**Q, "status": "proposed", "type": "obligation_control",
                                                        "obligation_id": obligation["id"]}).json()["items"][0]
    assert top["control_id"] == "ACC-06"
    trace_path = f"/v1/regulatory/trace/obligations/{obligation['id']}"
    assert client.get(trace_path, params=Q).json()["controls"] == []          # a proposal is not a trace

    assert client.post(f"/v1/regulatory/mappings/{top['mapping_id']}/confirm",
                       json={"project_id": PROJECT_ID, "actor": ACTOR}).status_code == 403
    done = client.post(f"/v1/regulatory/mappings/{top['mapping_id']}/confirm",
                       json={**W, "note": "ok", "actor_role": "compliance_officer"})
    assert done.status_code == 200 and done.json()["confirmed_by"] == ACTOR
    assert client.post(f"/v1/regulatory/mappings/{top['mapping_id']}/confirm", json=W).status_code == 422

    code = client.get("/v1/regulatory/mappings", params={**Q, "status": "proposed", "control_id": "ACC-06",
                                                         "type": "control_code"}).json()["items"][0]
    client.post(f"/v1/regulatory/mappings/{code['mapping_id']}/confirm", json=W)
    forward = client.get(trace_path, params=Q).json()
    assert forward["covered"] and forward["controls"][0]["code"][0]["key"] == code["code_key"]
    backward = client.get("/v1/regulatory/trace/code", params={**Q, "key": code["code_key"]}).json()
    assert backward["controls"][0]["control_id"] == "ACC-06"
    assert backward["controls"][0]["obligations"][0]["obligation_id"] == obligation["id"]
    assert client.get("/v1/regulatory/trace/code", params={**Q, "key": "symbol:none"}).status_code == 404
    rejected = client.post(f"/v1/regulatory/mappings/{code['mapping_id']}/reject", json={**W, "note": "revoked"})
    assert rejected.json()["status"] == "rejected"
    assert client.get("/v1/regulatory/trace/code", params={**Q, "key": code["code_key"]}).json()["controls"] == []
