"""Regulatory change → controls over HTTP (Phase 3, docs/packs/REG-CHANGE.md): a synthetic rule
change posted as a register returns its gap list; the same inputs return the same analysis; the
gap list reads back by obligation; a result that is not a gap, or a gap whose repository is not
registered, is refused with a reason; and the chain asks which obligation, gap or build.

The Control Assessor's engine is a stand-in (assessor.scripted_reply); the real build of a gap
runs in engine/tests/reg_change/test_phase3_exit_a_rule_change_is_remediated_through_a_build.py.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

from boss_engine.services.reg_change import assessor as assessor_mod
from boss_engine.services.reg_change import synthetic


class _Judge:
    engine = "stand-in"

    def run_role(self, prompt, cwd, *, read_only=False, max_turns=None):
        return {"summary": assessor_mod.scripted_reply(prompt), "usage": {"model": "stand-in"},
                "cost_usd_micros": 0}


class _Governor:
    estimate_usd_micros = 0

    def reserve(self):
        return object()

    def settle(self, held, usage):
        return 0

    def fail(self, held, error):
        pass


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.setattr(assessor_mod, "_role_agent", lambda *_a, **_k: (_Judge(), "stand-in"))
    monkeypatch.setattr(assessor_mod, "_governor", lambda *_a, **_k: _Governor())


def _project(engine) -> str:
    tag = uuid4().hex[:10]
    org, ws, project = f"org_reg_{tag}", f"ws_reg_{tag}", f"reg-{tag}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                  {"w": ws, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:p, :w, :p, :p)"), {"p": project, "w": ws})
    return project


def _analyse(client, project, register=None):
    return client.post("/v1/reg-change/analyses", json={
        "project_id": project, "register": register or synthetic.register(),
        "from_version": "2026.1", "to_version": "2026.2"})


def test_a_rule_change_returns_its_gap_list_once(client, engine, judge):
    project = _project(engine)
    made = _analyse(client, project)
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["reused"] is False
    assert body["summary"]["gaps"] == 3 and body["summary"]["satisfied"] == 1
    assert {(g["obligation_id"], g["outcome"]) for g in body["gaps"]} == {
        ("SPR-2.3", "impacted"), ("SPR-4.2", "impacted"), ("SPR-5.1", "missing")}
    again = _analyse(client, project).json()
    assert again["reused"] is True and again["id"] == body["id"]
    assert again["gap_list_digest"] == body["gap_list_digest"]

    listed = client.get("/v1/reg-change/analyses", params={"project_id": project}).json()
    assert [a["id"] for a in listed["items"]] == [body["id"]]
    one = client.get(f"/v1/reg-change/analyses/{body['id']}", params={"project_id": project})
    assert one.status_code == 200 and len(one.json()["results"]) == 5
    by_ob = client.get("/v1/reg-change/gaps", params={"project_id": project,
                                                      "obligation_id": "SPR-4.2"}).json()
    [payments] = by_ob["items"]
    assert payments["risk_tier"] == 3 and payments["status"] == "open"
    assert any(e["type"] == "quote" and e["verified"] for e in payments["evidence"])

    with engine.begin() as c:
        events = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND "
                                "event_type = 'reg_change.gap_list_computed'"),
                           {"p": project}).scalar()
    assert events == 1

    chain = client.get("/v1/reg-change/chain", params={"project_id": project,
                                                      "obligation_id": "SPR-2.3"}).json()
    [link] = chain["links"]
    assert link["obligation"]["id"] == "SPR-2.3" and link["gap"]["outcome"] == "impacted"
    assert link.get("task") is None and link["evidence"] == []


def test_only_a_gap_on_a_registered_repository_is_built(client, engine, judge):
    project = _project(engine)
    results = _analyse(client, project).json()["results"]
    satisfied = next(r for r in results if r["outcome"] == "satisfied")
    refused = client.post(f"/v1/reg-change/gaps/{satisfied['id']}/remediate",
                          json={"project_id": project})
    assert refused.status_code == 422 and "not a gap" in refused.json()["error"]
    gap = next(r for r in results if r["obligation_id"] == "SPR-2.3")
    refused = client.post(f"/v1/reg-change/gaps/{gap['id']}/remediate",
                          json={"project_id": project})
    assert refused.status_code == 422
    assert "example-bank/ledger-service" in refused.json()["error"]
    odd = client.post(f"/v1/reg-change/gaps/{gap['id']}/remediate",
                      json={"project_id": project, "repository": "example-bank/ledger-service",
                            "profile": "turbo\nFAKE log line"})
    assert odd.status_code == 422 and "profile" in odd.json()["error"]
    forged = client.post(f"/v1/reg-change/gaps/{gap['id']}/remediate",
                         json={"project_id": project, "test_commands": ["npm test\nINFO forged"]})
    assert forged.status_code == 422 and "control character" in forged.json()["error"]
    nowhere = client.post(f"/v1/reg-change/gaps/{gap['id']}/remediate",
                          json={"project_id": "no-such-project"})
    assert nowhere.status_code in (403, 404)
    unknown = client.post("/v1/reg-change/gaps/rgap_nope/remediate", json={"project_id": project})
    assert unknown.status_code == 422


def test_a_malformed_register_and_an_unnamed_chain_are_refused(client, engine, judge):
    project = _project(engine)
    bad = synthetic.register()
    bad["versions"][0]["obligations"][0]["severity"] = "urgent"
    refused = _analyse(client, project, bad)
    assert refused.status_code == 422 and "severity" in refused.json()["error"]
    same = client.post("/v1/reg-change/analyses", json={
        "project_id": project, "register": synthetic.register(),
        "from_version": "2026.2", "to_version": "2026.2"})
    assert same.status_code == 422
    assert client.get("/v1/reg-change/chain",
                      params={"project_id": project}).status_code == 422
    synced = client.post("/v1/reg-change/evidence/sync", json={"project_id": project})
    assert synced.status_code == 200 and synced.json()["recorded"] == []
