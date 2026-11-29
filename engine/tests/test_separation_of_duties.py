# ruff: noqa: F811 — pytest fixtures imported from test_workflow_capability_runner
"""Separation of duties (BOSSAPP-1527, threat model R8): the person who asked for a change of
production, code or money never also approves it — for EVERY such card kind, through the one
place every approval passes (decisions.transition). The single-person exception is for a solo
install (development or production tier) while it has exactly one active person, and is recorded
and stamped on the card; so is a break-glass.
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.services import autonomy_gate, decision_actions
from boss_engine.services import separation_of_duties as sod
from boss_engine.services.decisions import DecisionService, InvalidDecisionTransitionError

from .test_workflow_capability_runner import eng, project  # noqa: F401

ALICE, BOB = "alice_sod", "bob_sod"


def _member(c, project_id, member_id):
    c.execute(text(
        "INSERT INTO project_members (id, project_id, member_id, display_name, member_type, "
        "role_keys, permissions) VALUES (:i, :p, :m, :n, 'human', CAST(:r AS JSONB), "
        "CAST(:perm AS JSONB)) ON CONFLICT (project_id, member_id) DO NOTHING"),
        {"i": f"pm_{uuid.uuid4().hex[:10]}", "p": project_id, "m": member_id,
         "n": member_id.split("_")[0].title(), "r": json.dumps(["ceo", "cao"]),
         "perm": json.dumps(["decision_resolve"])})


@pytest.fixture()
def team(eng, project):
    """Two people: separation of duties binds, and no single-person exception applies."""
    with eng.begin() as c:
        _member(c, project, ALICE)
        _member(c, project, BOB)
    yield project
    with eng.begin() as c:
        for table in ("break_glass_grants", "code_task_runs", "project_members", "events"):
            c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": project})


def _own_org(c):
    """A project in an org of its own: who else is in the org decides the single-person rule."""
    suffix = uuid.uuid4().hex[:10]
    org, workspace, project_id = f"org_sod_{suffix}", f"ws_sod_{suffix}", f"p_sod_{suffix}"
    c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'sod test org')"), {"o": org})
    c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'sod')"),
              {"w": workspace, "o": org})
    c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, :w, 'sod', :p)"),
              {"p": project_id, "w": workspace})
    return org, workspace, project_id


def _drop_org(c, org, workspace, projects):
    for project_id in projects:
        for table in ("break_glass_grants", "project_members", "events", "decisions",
                      "deployment_targets"):
            c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": project_id})
        c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": project_id})
    c.execute(text("DELETE FROM workspaces WHERE id = :w"), {"w": workspace})
    c.execute(text("DELETE FROM orgs WHERE id = :o"), {"o": org})


@pytest.fixture()
def solo(eng):
    """The only person in their org."""
    with eng.begin() as c:
        org, workspace, project_id = _own_org(c)
        _member(c, project_id, ALICE)
    yield project_id
    with eng.begin() as c:
        _drop_org(c, org, workspace, [project_id])


def test_a_person_alone_in_one_project_of_a_team_org_is_not_a_single_person_install(eng):
    """#415 review: the count is the ORG's people, never one project's — a requester alone in a
    new project (or after removing a co-member) of a two-person org is refused."""
    with eng.begin() as c:
        org, workspace, team_project = _own_org(c)
        _member(c, team_project, ALICE)
        _member(c, team_project, BOB)
        alone = f"p_sod_alone_{uuid.uuid4().hex[:8]}"
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES "
                       "(:p, :w, 'alone', :p)"), {"p": alone, "w": workspace})
        _member(c, alone, ALICE)
        try:
            row = _decision(c, alone, {"action": "deploy_stack", "requested_by": ALICE})
            assert sod.active_people(c, alone) == 2
            refused = sod.refusal(c, row, [ALICE], actor=ALICE)
            assert refused and "Separation of duties" in refused
        finally:
            _drop_org(c, org, workspace, [alone, team_project])


def _decision(c, project_id, rec, *, tier=1):
    """A pending card written directly (no autonomy routing): only who answers it matters here."""
    decision_id = f"dec_{uuid.uuid4().hex[:12]}"
    c.execute(text(
        "INSERT INTO decisions (id, project_id, question, recommendation, risk_tier, status, "
        "default_action) VALUES (:i, :p, :q, CAST(:r AS JSONB), :t, 'pending', 'hold')"),
        {"i": decision_id, "p": project_id, "q": f"q {decision_id}", "r": json.dumps(rec),
         "t": tier})
    return dict(c.execute(text("SELECT * FROM decisions WHERE id = :i"),
                          {"i": decision_id}).mappings().one())


def _rec_for(key):
    if key.startswith("gate:"):
        return {"capability": key.split(":", 1)[1], "workflow_run_id": None}
    if key in sod.GUARDED_KINDS:
        return {"kind": key}
    return {"action": key}


GUARDED_KEYS = (sorted(sod.GUARDED) + [f"gate:{g}" for g in sorted(sod.GUARDED_GATES)]
                + sorted(sod.GUARDED_KINDS))


def test_separation_of_duties_covers_every_decision_kind():
    """EVERY card kind BOSS raises is placed: guarded (changes production, code or money) or not
    guarded with its reason. A new kind in autonomy_gate or decision_actions fails here until it
    is placed — the list cannot silently fall behind."""
    every_action = set(autonomy_gate.ACTIONS) | set(decision_actions.KNOWN_ACTIONS)
    placed = set(sod.GUARDED) | set(sod.NOT_GUARDED)
    assert sorted(every_action - placed) == []
    assert sorted(set(autonomy_gate.GATES) - set(sod.GUARDED_GATES) - set(sod.NOT_GUARDED)) == []
    assert sorted(set(autonomy_gate.KINDS) - set(sod.GUARDED_KINDS) - set(sod.NOT_GUARDED)) == []
    assert sorted(set(autonomy_gate.PREFIXES) - set(sod.NOT_GUARDED)) == []
    assert not set(sod.GUARDED) & set(sod.NOT_GUARDED)
    assert not set(sod.GUARDED_GATES) & set(sod.NOT_GUARDED)
    # Deploys, self-fixes, plans and spend: the ticket's own examples are guarded.
    for key, category in {"deploy_stack": "production", "deploy_host": "production",
                          "config_deploy": "production", "self_fix.install": "production",
                          "resume_code_task": "code", "review_plan_draft": "code",
                          "review_pull_request": "code", "budget.override": "money"}.items():
        assert sod.GUARDED[key] == category
    assert all(reason.strip() for reason in sod.NOT_GUARDED.values())


@pytest.mark.parametrize("key", GUARDED_KEYS)
def test_the_requester_never_approves_their_own_change(eng, team, key):
    """THE MATRIX: for every guarded kind the requester's approval is refused, and another
    person's is not."""
    with eng.begin() as c:
        row = _decision(c, team, {**_rec_for(key), "requested_by": ALICE})
        refused = sod.refusal(c, row, [ALICE], actor=ALICE)
        allowed = sod.refusal(c, row, [BOB], actor=BOB)
    assert refused and "Separation of duties" in refused and "Alice" in refused
    assert allowed is None


@pytest.mark.parametrize("key", sorted(k for k in sod.NOT_GUARDED if not k.endswith("_")))
def test_a_card_that_changes_nothing_is_answered_by_whoever_asked(eng, team, key):
    with eng.begin() as c:
        row = _decision(c, team, {"action": key, "requested_by": ALICE})
        assert sod.refusal(c, row, [ALICE], actor=ALICE) is None


@pytest.mark.parametrize("action", ["deploy_host", "budget.override", "self_fix.install",
                                    "resume_code_task", "review_plan_draft"])
def test_transition_refuses_the_requesters_approval_before_anything_is_recorded(eng, team, action):
    """Wired into decisions.transition: the approve is refused in words and the card stays
    pending with no approver."""
    service = DecisionService(get_settings())
    with eng.begin() as c:
        row = _decision(c, team, {"action": action, "requested_by": ALICE})
    with pytest.raises(InvalidDecisionTransitionError, match="Separation of duties"):
        with eng.begin() as c:
            service.transition(c, row["id"], action="approve", actor=ALICE, note=None)
    with eng.begin() as c:
        after = c.execute(text("SELECT status, approved_by FROM decisions WHERE id = :d"),
                          {"d": row["id"]}).mappings().one()
    assert after["status"] == "pending" and after["approved_by"] is None


def test_the_requester_is_read_from_the_build_the_card_belongs_to(eng, team):
    """No `requested_by` on the card: the person who started its build is the requester."""
    run_id = f"crun_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, finalize_ctx) VALUES "
            "(:i, :p, 'a change', CAST(:f AS JSONB))"),
            {"i": run_id, "p": team, "f": json.dumps({"origin": {"actor": ALICE}})})
        row = _decision(c, team, {"action": "review_pull_request", "run_id": run_id})
        assert sod.requesters(c, row) == [ALICE]
        assert sod.refusal(c, row, [ALICE], actor=ALICE)
        assert sod.refusal(c, row, [BOB], actor=BOB) is None


def test_an_agent_asking_is_no_conflict(eng, team):
    """Agents never approve, so a card an agent raised is answered by any person."""
    with eng.begin() as c:
        row = _decision(c, team, {"action": "deploy_stack", "requested_by": "agent:deployer"})
        assert sod.requesters(c, row) == []
        assert sod.refusal(c, row, [ALICE], actor=ALICE) is None


def _waived(c, decision_id):
    event = c.execute(text("SELECT data FROM events WHERE entity_id = :d AND event_type = :e"),
                      {"d": decision_id, "e": sod.WAIVED_EVENT}).scalar()
    stamp = c.execute(text("SELECT recommendation->'separation_waived' FROM decisions "
                           "WHERE id = :d"), {"d": decision_id}).scalar()
    return (event if isinstance(event, dict) else json.loads(event)), stamp


def _prod_target(c, project_id):
    target = f"dt_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, "
        "target_kind, target_ref, created_by, status, tier) VALUES (:i, :p, :a, 'o/r', "
        "'production', 'ssh_host', 'deploy@203.0.113.9:22', 'test', 'active', 'prod')"),
        {"i": target, "p": project_id, "a": f"app_{target}"})
    return target


def test_the_only_person_may_approve_their_own_change_and_it_is_recorded(eng, solo):
    with eng.begin() as c:
        row = _decision(c, solo, {"action": "review_pull_request", "requested_by": ALICE})
        assert sod.refusal(c, row, [ALICE], actor=ALICE) is None
        data, stamp = _waived(c, row["id"])
    assert data["reason"] == sod.SINGLE_PERSON and data["requester"] == ALICE
    assert data["active_people"] == 1 and data["category"] == "code"
    assert stamp["reason"] == sod.SINGLE_PERSON and stamp["by"] == ALICE


@pytest.mark.parametrize("tier", ["dev", "prod"])
def test_a_single_person_install_self_approves_a_production_deploy_logged(eng, solo, monkeypatch,
                                                                          tier):
    """Operator decision (#407): "Solo can self-approve, logged" — on a development OR production
    install, production deploys and releases included; the card then says so."""
    monkeypatch.setenv("BOSS_INSTALL_TIER", tier)
    with eng.begin() as c:
        target = _prod_target(c, solo)
        deploy = _decision(c, solo, {"action": "deploy_stack", "target_id": target,
                                     "requested_by": ALICE})
        release = _decision(c, solo, {"action": "promote_agent_deployment",
                                      "requested_by": ALICE})
        assert sod.refusal(c, deploy, [ALICE], actor=ALICE) is None
        assert sod.refusal(c, release, [ALICE], actor=ALICE) is None
        data, stamp = _waived(c, deploy["id"])
        card = sod.card_rule({"recommendation": c.execute(text(
            "SELECT recommendation FROM decisions WHERE id = :d"), {"d": deploy["id"]}).scalar()})
        c.execute(text("DELETE FROM decisions WHERE project_id = :p"), {"p": solo})
        c.execute(text("DELETE FROM deployment_targets WHERE id = :i"), {"i": target})
    assert data["reason"] == sod.SINGLE_PERSON and data["production_card"] is True
    assert data["install"].startswith("production" if tier == "prod" else "not production")
    assert stamp["requester"] == ALICE
    assert "the only person on this install (logged)" in card["waived_words"]


def test_a_production_deploy_on_a_production_install_with_two_people_is_refused(eng, team,
                                                                               monkeypatch):
    monkeypatch.setenv("BOSS_INSTALL_TIER", "prod")
    with eng.begin() as c:
        target = _prod_target(c, team)
        row = _decision(c, team, {"action": "deploy_stack", "target_id": target,
                                  "requested_by": ALICE})
        refused = sod.refusal(c, row, [ALICE], actor=ALICE)
        allowed = sod.refusal(c, row, [BOB], actor=BOB)
        waived = c.execute(text("SELECT count(*) FROM events WHERE entity_id = :d AND "
                                "event_type = :e"), {"d": row["id"], "e": sod.WAIVED_EVENT}).scalar()
        c.execute(text("DELETE FROM decisions WHERE project_id = :p"), {"p": team})
        c.execute(text("DELETE FROM deployment_targets WHERE id = :i"), {"i": target})
    assert refused and "Ask another of the 2 people" in refused
    assert allowed is None and waived == 0


def _grant(c, project_id, member, permissions, *, minutes=30):
    c.execute(text(
        "INSERT INTO break_glass_grants (id, project_id, target_member_id, requested_by, reason, "
        "granted_permissions, expires_at) VALUES (:i, :p, :m, :b, 'incident', CAST(:g AS JSONB), "
        "now() + make_interval(mins => :mins))"),
        {"i": f"bg_{uuid.uuid4().hex[:10]}", "p": project_id, "m": member, "b": BOB,
         "g": json.dumps(permissions), "mins": minutes})


def test_a_break_glass_lets_the_requester_approve_audited_and_it_expires(eng, team):
    with eng.begin() as c:
        row = _decision(c, team, {"action": "deploy_stack", "requested_by": ALICE})
        _grant(c, team, ALICE, ["*"])
        assert sod.refusal(c, row, [ALICE], actor=ALICE), "a wildcard never opens it"
        _grant(c, team, ALICE, [sod.BREAK_GLASS_PERMISSION], minutes=-1)
        assert sod.refusal(c, row, [ALICE], actor=ALICE), "an expired grant never opens it"
        _grant(c, team, ALICE, [sod.BREAK_GLASS_PERMISSION])
        assert sod.refusal(c, row, [ALICE], actor=ALICE) is None
        event = c.execute(text("SELECT data FROM events WHERE entity_id = :d AND event_type = :e"),
                          {"d": row["id"], "e": sod.WAIVED_EVENT}).scalar()
    data = event if isinstance(event, dict) else json.loads(event)
    assert data["reason"] == "break_glass" and data["break_glass_grant_id"].startswith("bg_")


def test_the_card_shows_the_rule():
    assert sod.card_rule({"recommendation": {"action": "deploy_stack"}})["category"] == "production"
    assert "someone other than the person who asked" in sod.card_rule(
        {"recommendation": {"capability": "merge"}})["rule"]
    assert sod.card_rule({"recommendation": {"action": "decide"}}) is None
