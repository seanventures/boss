"""A workflow BOSS designed, approved or rejected through the HTTP API (BOSSAPP-1572, T9).

Under enforced identity (the product default), with real principals and bindings
(identity_fixtures.IdentityWorld): the request's own principal is who approves — the bodies take
no actor — and it needs workflow:publish at the project; an agent, or a person acting through an
agent's run, is refused; a double approve publishes once; an edit that drops a gate is refused
with its problems; a rejection keeps its reason.
"""
from __future__ import annotations

import copy
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import workflow_guardrails as guard

STEPS = [
    {"id": "research", "kind": "capability", "next": ["report"],
     "binding": {"capability": "research", "inputs": {}}},
    {"id": "report", "kind": "capability", "next": ["release_approval"],
     "binding": {"capability": "report", "inputs": {}}},
    {"id": "release_approval", "kind": "capability", "next": [],
     "binding": {"capability": "release_approval", "inputs": {}}},
]


def _spec():
    return guard.mark({"entry_step": "research", "steps": copy.deepcopy(STEPS)},
                      origin="designed", risk=[])


@pytest.fixture()
def world(engine):
    return IdentityWorld.create(engine)


@pytest.fixture()
def draft(engine, world):
    """A design draft waiting for a person in project A, as T8's finalize leaves one: a `draft`
    definition hidden from the library, its draft row, the design and minutes artifacts."""
    from boss_engine.config import get_settings
    from boss_engine.services import workflows
    from boss_engine.services.core import create_artifact

    pid = world.project_a
    with engine.begin() as conn:
        definition = workflows.create_definition(
            conn, project_id=pid, workflow_key=f"boss_draft_{uuid.uuid4().hex[:16]}",
            name=f"Vendor ETL {uuid.uuid4().hex[:4]}", description="Ingest and reconcile.",
            actor="boss", namespace=workflows.PRODUCT_NAMESPACE, made_by_boss=True,
            status="draft")
        minutes = create_artifact(conn, get_settings(), pid, None, "meeting_minutes", "Minutes", {
            "participants": ["PM", "Architect"],
            "round1_perspectives": {"pm": "Research first.", "chief_architect": "Then report."},
            "round2_debate": {"pm": "Agreed.", "chief_architect": "Agreed."},
            "synthesis": "Research, report, a person releases."})
        design = create_artifact(conn, get_settings(), pid, None, "workflow_design", "Design", {
            "steps_rationale": [{"step_id": "research", "proposed_by": "pm", "why": "know"},
                                {"step_id": "report", "proposed_by": "chief_architect",
                                 "why": "tell"},
                                {"step_id": "release_approval", "proposed_by": "pm",
                                 "why": "a person releases"}],
            "diff_vs_nearest": {"added": ["research"], "removed": [], "reordered": []},
            "dissent": [], "missing_grants": []})
        draft_id = f"wdd_{uuid.uuid4().hex[:12]}"
        conn.execute(text("""
            INSERT INTO workflow_design_drafts (id, project_id, workflow_definition_id, origin,
                status, name, spec, brief, brief_hash, fit, nearest_standard, minutes_artifact_id,
                design_artifact_id, prompt_version, fallback_workflow, created_by)
            VALUES (:i, :p, :d, 'designed', 'pending', :n, CAST(:s AS JSONB), :b, 'bh',
                    CAST(:fit AS JSONB), 'minor_feature', :m, :a, 'pv1', 'minor_feature', 'boss')
        """), {"i": draft_id, "p": pid, "d": definition["id"], "n": definition["name"],
               "s": json.dumps(_spec()), "b": "Nightly vendor ETL with reconciliation",
               "fit": json.dumps([{"key": "minor_feature", "score": 41,
                                   "because": "no ingest step", "missing": ["ingest"]}]),
               "m": minutes, "a": design})
    return {"id": draft_id, "definition_id": definition["id"], "project_id": pid}


def _owner(world):
    person = world.person("owner")
    world.bind(person, "owner")
    return person


def _client():
    return TestClient(app)


def test_list_and_read_a_draft(world, draft):
    owner = _owner(world)
    with world.acting_as(world.ctx(owner)):
        listed = _client().get("/v1/workflow-designs", params={"project_id": draft["project_id"]})
        shown = _client().get(f"/v1/workflow-designs/{draft['id']}",
                              params={"project_id": draft["project_id"]})
    assert listed.status_code == 200, listed.text
    assert [d["id"] for d in listed.json()["items"]] == [draft["id"]]
    assert shown.status_code == 200, shown.text
    body = shown.json()
    assert [s["id"] for s in body["step_list"]] == ["research", "report", "release_approval"]
    assert body["step_list"][0]["proposed_by"] == "pm"
    assert body["fit"][0]["because"] == "no ingest step" and body["fit"][0]["words"]
    assert body["meeting"]["transcript"]["synthesis"].startswith("Research")


def test_a_person_approves_once_as_themselves(world, draft, engine):
    owner = _owner(world)
    with world.acting_as(world.ctx(owner)):
        # An actor in the body is refused outright, never trusted.
        claimed = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                                 json={"project_id": draft["project_id"], "actor": "ceo"})
        assert claimed.status_code == 422, claimed.text
        first = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                               json={"project_id": draft["project_id"]})
        second = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                                json={"project_id": draft["project_id"]})
    assert first.status_code == 200, first.text
    assert first.json()["draft"]["status"] == "approved"
    assert first.json()["draft"]["decided_by"] == owner.id
    assert second.status_code == 200 and second.json()["already"] is True
    with engine.connect() as conn:
        versions = conn.execute(text("SELECT count(*) FROM workflow_versions "
                                     "WHERE workflow_definition_id = :d"),
                                {"d": draft["definition_id"]}).scalar()
        prov = conn.execute(text("SELECT approved_by, edited FROM workflow_version_provenance "
                                 "WHERE draft_id = :i"), {"i": draft["id"]}).mappings().all()
    assert versions == 1 and [dict(p) for p in prov] == [{"approved_by": owner.id,
                                                          "edited": False}]


def test_an_agent_and_a_viewer_cannot_approve(world, draft):
    _owner(world)
    viewer = world.person("viewer")
    world.bind(viewer, "viewer")
    agent = world.agent("pm", ceiling=("workflow:publish", "decision:approve"))
    world.bind(agent, "operator")
    for ctx in (world.ctx(viewer), world.key_ctx(agent, ("workflow:publish",))):
        with world.acting_as(ctx):
            refused = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                                     json={"project_id": draft["project_id"]})
        assert refused.status_code in (403, 409), refused.text
    # A person acting through an agent's run is not a person approving.
    person = world.person("someone")
    world.bind(person, "operator")
    run = world.run_ctx(person, (agent,), grant_permissions=("workflow:publish",),
                        token_scope=("workflow:publish",), project_id=draft["project_id"])
    with world.acting_as(run):
        refused = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                                 json={"project_id": draft["project_id"]})
    assert refused.status_code in (403, 409), refused.text


def test_an_edit_that_drops_a_gate_is_refused_and_one_that_adds_is_recorded(world, draft,
                                                                            engine):
    owner = _owner(world)
    dropped = {"entry_step": "research", "steps": copy.deepcopy(STEPS[:2])}
    dropped["steps"][1]["next"] = []
    added = {"entry_step": "research", "steps": copy.deepcopy(STEPS)}
    added["steps"][1]["next"] = ["document"]
    added["steps"].insert(2, {"id": "document", "kind": "capability",
                              "next": ["release_approval"],
                              "binding": {"capability": "document", "inputs": {}}})
    with world.acting_as(world.ctx(owner)):
        refused = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                                 json={"project_id": draft["project_id"], "spec": dropped})
        assert refused.status_code == 422, refused.text
        assert any("release_approval gate" in p["detail"] for p in refused.json()["problems"])
        approved = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                                  json={"project_id": draft["project_id"], "spec": added})
    assert approved.status_code == 200, approved.text
    with engine.connect() as conn:
        prov = conn.execute(text("SELECT edited, edit_diff FROM workflow_version_provenance "
                                 "WHERE draft_id = :i"), {"i": draft["id"]}).mappings().one()
    assert prov["edited"] is True and prov["edit_diff"]["added"] == ["document"]
    assert prov["edit_diff"]["edited_by"] == owner.id


def test_a_rejection_keeps_its_reason(world, draft, engine):
    owner = _owner(world)
    with world.acting_as(world.ctx(owner)):
        empty = _client().post(f"/v1/workflow-designs/{draft['id']}/reject",
                               json={"project_id": draft["project_id"], "reason": ""})
        assert empty.status_code == 422
        rejected = _client().post(f"/v1/workflow-designs/{draft['id']}/reject",
                                  json={"project_id": draft["project_id"],
                                        "reason": "A standard would do."})
        again = _client().post(f"/v1/workflow-designs/{draft['id']}/approve",
                               json={"project_id": draft["project_id"]})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["draft"]["reject_reason"] == "A standard would do."
    assert again.status_code == 409
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM workflow_versions "
                                 "WHERE workflow_definition_id = :d"),
                            {"d": draft["definition_id"]}).scalar() == 0
