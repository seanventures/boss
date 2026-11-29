"""A production deploy raises its approval card on the stack and host paths, whatever the
environment's policy says (BOSSAPP-1528, threat model R9).

Before: an admin set `requires_approval=false` on an environment and a stack or host deploy to a
production target there shipped with nobody asked (logged, untested). Now the policy never answers
for a target that resolves to production — by its environment name or by its tier — and the API
refuses to set such a policy. Staging keeps its light lane (test_a_deploy_asks_once_or_as_its_
policy_says).
"""
from __future__ import annotations

from sqlalchemy import text

from apps.api.tests.test_a_host_deploys_only_through_an_approved_changeset import (  # noqa: F401
    HOME, hosted,
)
from apps.api.tests.test_a_stack_deploys_only_through_an_approved_changeset import (  # noqa: F401
    _plan as _plan_stack, stack,
)


def _staging_policy_off(client):
    r = client.put("/v1/deployment-environment-policies/staging/approval",
                   json={"project_id": HOME, "actor": "ceo", "requires_approval": False,
                         "note": "staging ships without asking"})
    assert r.status_code == 200, r.text


def _legacy_production_policy_off(engine):
    """A production row an admin set before this rule (the API refuses it now)."""
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO deployment_environment_policies (id, project_id, environment, "
            "requires_approval, status, created_by, metadata) VALUES (:i, :p, 'production', "
            "false, 'active', 'ceo', '{}'::jsonb) ON CONFLICT (project_id, environment) DO "
            "UPDATE SET requires_approval = false, status = 'active'"),
            {"i": f"deppol_{HOME}_production", "p": HOME})


def _clear(engine):
    with engine.begin() as c:
        c.execute(text("DELETE FROM deployment_environment_policies WHERE project_id = :p"),
                  {"p": HOME})


def _cards_for_run(engine, run_id):
    with engine.begin() as c:
        return c.execute(text("SELECT count(*) FROM decisions WHERE recommendation->>"
                              "'deployment_run_id' = :r"), {"r": run_id}).scalar()


def test_the_api_refuses_a_production_policy_that_skips_the_card(client, engine):
    try:
        for path in ("/v1/deployment-environment-policies/production/approval",
                     "/v1/deployment-environment-policies/live/approval"):
            r = client.put(path, json={"project_id": HOME, "actor": "ceo",
                                       "requires_approval": False})
            assert r.status_code == 422, r.text
            assert "always asks a person" in r.json()["detail"]
        full = client.post("/v1/deployment-environment-policies", json={
            "project_id": HOME, "actor": "ceo", "environment": "production",
            "runtime_mode": "production_allowed", "requires_approval": False})
        assert full.status_code == 422, full.text
        got = client.get("/v1/deployment-environment-policies/production/approval",
                         params={"project_id": HOME}).json()
        assert got["requires_approval"] is True
    finally:
        _clear(engine)


def test_a_host_deploy_to_a_production_tier_target_under_a_staging_policy_asks(
        client, engine, hosted):  # noqa: F811
    """The policy is per environment NAME; the target's tier says production, and wins. An old
    production row that skips the card is there too, and is inert."""
    _staging_policy_off(client)
    _legacy_production_policy_off(engine)
    with engine.begin() as c:
        c.execute(text("UPDATE deployment_targets SET tier = 'prod' WHERE id = :i"),
                  {"i": hosted["target_id"]})
    try:
        r = client.post("/v1/delivery/deploy", json={"target_id": hosted["target_id"],
                                                      "actor": "ceo", "ref": "main"})
        assert r.status_code == 200, r.text
        plan = r.json()
        assert plan["next_action"] == "approve_decision" and plan["decision_id"]
        assert _cards_for_run(engine, plan["deployment_run_id"]) == 1
        with engine.begin() as c:
            run = c.execute(text("SELECT status, decision_id FROM deployment_runs WHERE id = :i"),
                            {"i": plan["deployment_run_id"]}).mappings().one()
            skipped = c.execute(text("SELECT count(*) FROM events WHERE event_type = "
                                     "'deployment.approved_without_asking' AND entity_id = :i"),
                                {"i": plan["deployment_run_id"]}).scalar()
        assert run["status"] == "awaiting_approval" and run["decision_id"] == plan["decision_id"]
        assert skipped == 0
        assert hosted["host"].commands == []
    finally:
        _clear(engine)


def test_a_stack_deploy_to_a_production_tier_target_raises_its_card(client, engine, stack):  # noqa: F811
    _staging_policy_off(client)
    _legacy_production_policy_off(engine)
    with engine.begin() as c:
        c.execute(text("UPDATE deployment_targets SET tier = 'prod' WHERE id = :i"),
                  {"i": stack["target"]["id"]})
    try:
        deployment = _plan_stack(client, stack)
        assert deployment["status"] == "awaiting_approval"
        assert deployment["decision_id"]
        with engine.begin() as c:
            decision = c.execute(text("SELECT status, recommendation->>'action' AS action FROM "
                                      "decisions WHERE id = :d"),
                                 {"d": deployment["decision_id"]}).mappings().one()
            skipped = c.execute(text("SELECT count(*) FROM events WHERE event_type = "
                                     "'deployment.approved_without_asking' AND entity_id = :i"),
                                {"i": deployment["id"]}).scalar()
        assert decision["status"] == "pending" and decision["action"] == "deploy_stack"
        assert skipped == 0
        assert stack["host"].writes() == []
    finally:
        _clear(engine)


def test_a_stack_deploy_to_staging_still_ships_under_its_policy(client, engine, stack):  # noqa: F811
    """The light lane is unchanged: a staging target under a staging policy asks nobody."""
    _staging_policy_off(client)
    try:
        r = client.post("/v1/deployments/stack/plan", json={
            "project_id": HOME, "target_id": stack["target"]["id"], "ref": "main", "actor": "ceo"})
        assert r.status_code == 200, r.text
        deployment = r.json()["deployment"]
        with engine.begin() as c:
            said = c.execute(text("SELECT data FROM events WHERE event_type = "
                                  "'deployment.approved_without_asking' AND entity_id = :i"),
                             {"i": deployment["id"]}).scalar_one()
        assert said["source"] == "policy"
    finally:
        _clear(engine)
