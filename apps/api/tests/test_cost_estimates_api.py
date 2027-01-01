"""G10 — POST /v1/estimates and GET /v1/estimates/variance over the mounted API.

The estimate prices described work per pipeline stage from the project's cost ledger (the static
pricing table before there is any), carries the budget judgement (warn threshold / hard stop),
and — once a run that stored one settles — the variance is queryable.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from apps.api.app.db import begin
from boss_engine.services.core import make_id

PID = "boss-dogfood"
DOLLAR = 1_000_000


def _build(c, stage_usd: dict[str, float], *, status: str = "completed",
           finalize_ctx: dict | None = None) -> str:
    rid = make_id("crun")
    c.execute(text(
        "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, state, "
        "finalize_ctx) VALUES (:i, :p, :s, 'done', 'past build', '{}'::jsonb, '{}'::jsonb, "
        "CAST(:fc AS JSONB))"),
        {"i": rid, "p": PID, "s": status, "fc": json.dumps(finalize_ctx or {})})
    for stage, usd in stage_usd.items():
        c.execute(text(
            "INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, cost_usd_micros) "
            "VALUES (:i, :p, :r, :st, :c)"),
            {"i": make_id("llm"), "p": PID, "r": rid, "st": stage, "c": int(usd * DOLLAR)})
    return rid


def test_an_estimate_with_no_history_prices_from_the_static_table(client, engine):
    r = client.post("/v1/estimates", json={"project_id": PID, "title": "Add exports",
                                           "instructions": "CSV export of the report."})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basis"] == "pricing_table"
    assert 0 < body["low_usd_micros"] < body["expected_usd_micros"] < body["high_usd_micros"]
    assert set(body["stages"]) == {"plan", "build", "review", "acceptance", "deploy"}
    assert body["budget"] == {"warning": None, "refusal": None}


def test_an_estimate_with_history_prices_from_the_ledger(client, engine):
    with begin(engine) as c:
        for usd in (1.0, 2.0, 3.0):
            _build(c, {"plan": usd * 0.2, "implement": usd * 0.6, "review_code": usd * 0.2})
    r = client.post("/v1/estimates", json={"project_id": PID, "title": "More of the same"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basis"] == "history" and body["runs"] == 3
    assert body["expected_usd_micros"] == 2 * DOLLAR
    assert body["low_usd_micros"] <= body["expected_usd_micros"] <= body["high_usd_micros"]
    assert body["stages"]["build"]["expected_usd_micros"] > body["stages"]["plan"]["expected_usd_micros"]


def test_the_estimate_carries_the_budget_judgement(client, engine):
    """A hard-stop scoped budget the expected cost would pass answers as a refusal; the create
    door refuses the same work with the same words (engine test), so the person is told first."""
    from boss_engine.services import scoped_budgets as sb

    with begin(engine) as c:
        for usd in (2.0, 2.0, 2.0):
            _build(c, {"implement": usd})     # $6 spent, expected $2
        org = sb._org_of_project(c, PID)      # noqa: SLF001 — the module's own resolver
        sb.reset_for_tests()
        policy = sb.set_policy(c, org_id=org, scope_type="project", scope_id=PID,
                               cap_usd_micros=7 * DOLLAR, hard_stop=True, actor="ceo")
    try:
        r = client.post("/v1/estimates", json={"project_id": PID, "title": "Too dear"})
        assert r.status_code == 200, r.text
        refusal = r.json()["budget"]["refusal"]
        assert refusal and refusal["kind"] == "scoped_hard_stop"
        assert "Refused" in refusal["message"]
    finally:
        # scoped_budget_policies is not in clean_tables' wipe list: remove what this test set,
        # so no later test's spend trips a leftover hard stop.
        with begin(engine) as c:
            sb.remove_policy(c, org, policy["id"])
        sb.reset_for_tests()


def test_variance_is_queryable_once_the_run_settled(client, engine):
    est = {"basis": "history", "low_usd_micros": DOLLAR, "expected_usd_micros": 2 * DOLLAR,
           "high_usd_micros": 4 * DOLLAR}
    with begin(engine) as c:
        rid = _build(c, {"implement": 3.0}, status="completed",
                     finalize_ctx={"cost_estimate": est})
        c.execute(text(
            "INSERT INTO cost_receipts (id, project_id, category, skill_or_model_id, "
            "estimated_usd_micros, actual_usd_micros, status) "
            "VALUES (:i, :p, 'code_task', :k, :a, :a, 'settled')"),
            {"i": f"crcpt_{uuid.uuid4().hex[:8]}", "p": PID, "k": f"code_task:{rid}",
             "a": 3 * DOLLAR})
    r = client.get("/v1/estimates/variance", params={"project_id": PID, "run_id": rid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"]["runs"] == 1
    row = body["runs"][0]
    assert row["actual_usd_micros"] == 3 * DOLLAR
    assert row["settled_usd_micros"] == 3 * DOLLAR
    assert row["variance_usd_micros"] == DOLLAR and row["within_range"] is True


def test_an_estimate_without_a_project_is_refused(client):
    r = client.post("/v1/estimates", json={"title": "no project"})
    assert r.status_code in (403, 422)
