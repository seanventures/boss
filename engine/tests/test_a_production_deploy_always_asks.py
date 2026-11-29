# ruff: noqa: F811 — pytest fixtures imported from test_workflow_capability_runner
"""A production deploy never skips its approval card through an environment policy (BOSSAPP-1528,
threat model R9). The one door is a break-glass grant: separately permissioned, expiring, audited.

The stack and host deploy paths are tested end to end through the API in
apps/api/tests/test_a_production_deploy_always_asks_on_every_path.py; this file pins the one
answer they read (deploy_policy.pre_approval) and the writers that refuse the policy.
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import deploy_policy, resource_plane
from boss_engine.services.deploy_policy import (BREAK_GLASS_PERMISSION, ProductionAlwaysAsks,
                                                pre_approval, record_pre_approval,
                                                set_approval_policy, step_answer)

from .test_workflow_capability_runner import eng, project  # noqa: F401

PERSON = "dana_r9"


@pytest.fixture()
def world(eng, project):
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO project_members (id, project_id, member_id, display_name, member_type) "
            "VALUES (:i, :p, :m, 'Dana', 'human')"),
            {"i": f"pm_{uuid.uuid4().hex[:10]}", "p": project, "m": PERSON})
    yield project
    with eng.begin() as c:
        for table in ("break_glass_grants", "deployment_environment_policies", "project_members",
                      "events"):
            c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": project})


def _target(c, project_id, environment, tier=None):
    target_id = f"dt_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, target_kind, "
        "target_ref, created_by, status, tier) VALUES (:i, :p, :a, 'o/r', :e, 'ssh_host', "
        "'deploy@203.0.113.40:22', 'test', 'active', :t)"),
        {"i": target_id, "p": project_id, "a": f"app_{target_id}", "e": environment, "t": tier})
    return target_id


def _policy_off(c, project_id, environment):
    """A row as an admin set it before this rule (the writers refuse it now)."""
    c.execute(text(
        "INSERT INTO deployment_environment_policies (id, project_id, environment, "
        "requires_approval, status, created_by, metadata) VALUES (:i, :p, :e, false, 'active', "
        "'usr_admin', '{}'::jsonb) ON CONFLICT (project_id, environment) DO UPDATE "
        "SET requires_approval = false, status = 'active'"),
        {"i": f"deppol_{project_id}_{environment}", "p": project_id, "e": environment})


def _grant(c, project_id, member, permissions, minutes=30):
    grant_id = f"bg_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO break_glass_grants (id, project_id, target_member_id, requested_by, reason, "
        "granted_permissions, expires_at) VALUES (:i, :p, :m, 'usr_admin', 'prod is down', "
        "CAST(:g AS JSONB), now() + make_interval(mins => :mins))"),
        {"i": grant_id, "p": project_id, "m": member, "g": json.dumps(permissions),
         "mins": minutes})
    return grant_id


def test_a_production_policy_that_skips_the_card_is_refused_by_both_writers(eng, world):
    with eng.begin() as c:
        for environment in ("production", "prod", "live"):
            with pytest.raises(ProductionAlwaysAsks, match="always asks a person"):
                set_approval_policy(c, project_id=world, environment=environment,
                                    requires_approval=False, actor="usr_admin")
        with pytest.raises(ProductionAlwaysAsks):
            resource_plane.ResourcePlaneService.__new__(
                resource_plane.ResourcePlaneService).upsert_deployment_environment_policy(
                c, project_id=world, environment="production", runtime_mode="production_allowed",
                actor="usr_admin", requires_approval=False)
        # Asking is always allowed, and staging (light lane) may still skip the card.
        set_approval_policy(c, project_id=world, environment="production",
                            requires_approval=True, actor="usr_admin")
        staging = set_approval_policy(c, project_id=world, environment="staging",
                                      requires_approval=False, actor="usr_admin")
        assert staging["requires_approval"] is False


def test_an_old_production_policy_row_never_answers_for_a_deploy(eng, world):
    with eng.begin() as c:
        _policy_off(c, world, "production")
        prod_target = _target(c, world, "production")
        assert pre_approval(c, world, "production") is None
        assert pre_approval(c, world, "production", target_id=prod_target, actor=PERSON) is None
        # A target whose TIER is production asks too, even under an environment name whose
        # policy ships without asking (the target's tier wins).
        _policy_off(c, world, "staging")
        tiered = _target(c, world, "staging", tier="prod")
        assert pre_approval(c, world, "staging", target_id=tiered) is None
        # ...while a staging target under the same policy still ships without asking.
        staged = _target(c, world, "staging")
        assert pre_approval(c, world, "staging", target_id=staged)["source"] == "policy"
        c.execute(text("DELETE FROM deployment_targets WHERE project_id = :p"), {"p": world})


def test_a_deploy_step_never_says_production_ships_automatically(eng, world):
    step = {"id": "deploy", "binding": {"capability": "deploy",
                                        "inputs": {"environment": "production"}},
            "approval": {"follows_policy": True}}
    with eng.begin() as c:
        _policy_off(c, world, "production")
        said = step_answer(c, world, step)
    assert said["who"] == "you" and said["says"] == deploy_policy.PERSON_SAYS


def test_break_glass_is_the_one_door_and_it_is_audited_and_expires(eng, world):
    with eng.begin() as c:
        prod_target = _target(c, world, "production")
        _grant(c, world, PERSON, ["*"])
        assert pre_approval(c, world, "production", target_id=prod_target, actor=PERSON) is None, \
            "a wildcard grant never opens production"
        _grant(c, world, PERSON, [BREAK_GLASS_PERMISSION], minutes=-1)
        assert pre_approval(c, world, "production", target_id=prod_target, actor=PERSON) is None, \
            "an expired grant never opens production"
        grant = _grant(c, world, "agent:deployer", [BREAK_GLASS_PERMISSION])
        assert pre_approval(c, world, "production", target_id=prod_target,
                            actor="agent:deployer") is None, "an agent never holds break-glass"
        grant = _grant(c, world, PERSON, [BREAK_GLASS_PERMISSION])
        found = pre_approval(c, world, "production", target_id=prod_target, actor=PERSON)
        assert found["source"] == "break_glass" and found["approved_by"] == f"break_glass:{grant}"
        # A step that promised a person is never answered by break-glass either.
        assert pre_approval(c, world, "production", target_id=prod_target, actor=PERSON,
                            person_required=True) is None
        record_pre_approval(c, world, found, entity_type="deployment_run", entity_id="deprun_x",
                            actor=PERSON)
        said = c.execute(text("SELECT data FROM events WHERE project_id = :p AND event_type = "
                              "'deployment.approved_without_asking'"), {"p": world}).scalar_one()
        used = c.execute(text("SELECT actor, data FROM events WHERE project_id = :p AND "
                              "event_type = 'break_glass.used'"), {"p": world}).mappings().one()
        expired = c.execute(text("SELECT count(*) FROM break_glass_grants WHERE project_id = :p "
                                 "AND status = 'expired'"), {"p": world}).scalar()
        c.execute(text("DELETE FROM deployment_targets WHERE project_id = :p"), {"p": world})
    assert said["source"] == "break_glass" and said["break_glass_grant_id"] == grant
    assert said["break_glass_expires_at"] and said["verdict"]["prod"] is True
    assert used["actor"] == PERSON and used["data"]["permission"] == BREAK_GLASS_PERMISSION
    assert expired == 1
