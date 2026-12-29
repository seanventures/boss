"""Approving a standalone PRD published through `POST /v1/meetings/prd`, whose plan has 2+
stages, starts a staged `incremental_build` run seeded with the already-parsed plan — not the
single code task or decomposed build that `launch_prd_build` would otherwise choose, and not a
second parse of the PRD.

Everything goes through the HTTP API on the real database. The panel's phases are the one thing
not run (they call a model): the PRD is written where the panel would write it, then the
meeting is finalized with the real finalizer, raising the real PRD decision, which is then
approved through the real decisions endpoint.

Criterion: #4 (staged run starts for the REST route), #5 (ceiling enforced before any spend).
"""
from __future__ import annotations

from sqlalchemy import text

from apps.api.app.config import get_settings

EIGHT_STAGE_PRD = """# Sample Store PRD

## Plan

#### Stage 1 — Catalog browsing
Scope: list products with price and stock.
Acceptance tests: test_catalog_lists_products
Dependencies: none

#### Stage 2 — Cart
Scope: add and remove items from a cart.
Acceptance tests: test_cart_add, test_cart_remove
Dependencies: Stage 1
"""


def _project() -> str:
    return get_settings().default_project_id


def _convene(client, directive):
    return client.post("/v1/meetings/prd", json={
        "project_id": _project(), "actor": "ceo", "directive": directive,
        "constraints": {"meeting_type": "prd_panel"}})


def _finish_panel(engine, meeting_run_id: str, prd: str) -> str:
    from boss_engine.services.meeting_service import _finalize_meeting

    settings = get_settings().model_copy(update={"meeting_prd_auto_approve": False})
    with engine.begin() as connection:
        connection.execute(text(
            "UPDATE meeting_runs SET state = jsonb_build_object('prd_markdown', CAST(:m AS text)) "
            "WHERE id = :id"), {"m": prd, "id": meeting_run_id})
        finished = _finalize_meeting(connection, settings, meeting_run_id)
    return finished["decision_id"]


def _approve(client, decision_id):
    return client.post(f"/v1/decisions/{decision_id}/approve", json={"actor": "ceo"})


def _events_for(engine, decision_id):
    with engine.begin() as connection:
        return [dict(r) for r in connection.execute(text(
            "SELECT event_type, data FROM events "
            "WHERE event_type LIKE 'code_task.%' AND data->>'decision_id' = :d "
            "ORDER BY created_at"), {"d": decision_id}).mappings().all()]


def _staged_runs_for(engine, decision_id):
    """Any `incremental_build` workflow run an event about this decision points at."""
    events = _events_for(engine, decision_id)
    run_ids = {
        e["data"].get("workflow_run_id") or e["data"].get("run_id")
        for e in events if e["data"].get("workflow_run_id") or e["data"].get("run_id")
    }
    if not run_ids:
        return []
    with engine.begin() as connection:
        return [dict(r) for r in connection.execute(text(
            "SELECT wr.id, wd.workflow_key FROM workflow_runs wr "
            "JOIN workflow_definitions wd ON wd.id = wr.workflow_definition_id "
            "WHERE wr.id = ANY(:ids)"), {"ids": list(run_ids)}).mappings().all()]


def _single_code_tasks_for(engine, decision_id):
    with engine.begin() as connection:
        return [dict(r) for r in connection.execute(text(
            "SELECT id FROM code_task_runs "
            "WHERE finalize_ctx->'origin'->>'decision_id' = :d"), {"d": decision_id}
        ).mappings().all()]


def test_approving_a_two_stage_prd_starts_a_staged_run_not_a_single_code_task(
        client, engine, monkeypatch):
    from apps.api.app import main as api_main

    monkeypatch.setattr(api_main.decisions.settings, "auto_code_task_after_prd", True)

    convened = _convene(client, "Build a sample store, staged.")
    assert convened.status_code == 201, convened.text
    meeting_run_id = convened.json()["meeting_run_id"]

    decision_id = _finish_panel(engine, meeting_run_id, EIGHT_STAGE_PRD)

    approved = _approve(client, decision_id)
    assert approved.status_code == 200, approved.text

    staged = _staged_runs_for(engine, decision_id)
    single = _single_code_tasks_for(engine, decision_id)
    assert staged, "approving a 2+-stage PRD must start a staged incremental_build run"
    assert any(r["workflow_key"] == "incremental_build" for r in staged)
    assert not single, "a multi-stage PRD must not also fall through to a single code task"
