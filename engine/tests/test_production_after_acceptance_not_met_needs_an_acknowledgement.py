"""PRODUCTION AFTER ACCEPTANCE "NOT MET" (PR #439 review, video 2 round 3 live proof).

The corrected tenant file's Acceptance check came back "not met" (1 partial, 1 unjudged) and
the "Production — <run>" card asked nothing about it; a person approved production unaware.
Every approval card a run raises after its Acceptance step carries the verdict
(acceptance_notice): "Accepted" or "Not accepted · N gaps" — the run report's own verdict
(video 2 run 8: one verdict source) — with the run whose report says which. A
not-met card is approved only with the person's acknowledgement (forced, with their words);
a met card, or one with the acknowledgement, approves as before.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.services import acceptance_notice as an
from boss_engine.services import decision_actions
from boss_engine.services.core import create_blocking_decision
from boss_engine.services.decisions import DecisionService, InvalidDecisionTransitionError

from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures by name


def test_the_card_fact_says_met_or_not_met_with_gaps():
    met = an.notice("met", {"met": 7}, workflow_run_id="wfr_x")
    assert met["words"] == "Accepted" and not met["needs_ack"] and met["gaps"] == 0
    gaps = an.notice("not_met", {"met": 5, "partial": 1, "unjudged": 1},
                     workflow_run_id="wfr_x", check_id="acc_1")
    assert gaps["words"] == "Not accepted · 2 gaps" and gaps["needs_ack"]
    assert gaps["workflow_run_id"] == "wfr_x" and gaps["check_id"] == "acc_1"
    assert an.notice("not_run", {}, workflow_run_id="w")["needs_ack"] is False


def test_approval_needs_the_acknowledgement_only_when_not_met():
    rec = {an.KEY: an.notice("not_met", {"missing": 1, "partial": 1}, workflow_run_id="w")}
    with pytest.raises(an.AcceptanceNotMetRefused):
        an.refuse_approval(rec, force=False, note=None)
    with pytest.raises(an.AcceptanceNotMetRefused):
        an.refuse_approval(rec, force=True, note="  ")
    an.refuse_approval(rec, force=True, note="Gaps are the stand-in gateway's; ship it.")
    an.refuse_approval({an.KEY: an.notice("met", {}, workflow_run_id="w")}, force=False,
                       note=None)
    an.refuse_approval({}, force=False, note=None)


def test_the_cards_approve_asks_for_the_persons_words():
    rec = {an.KEY: an.notice("not_met", {"partial": 1, "unjudged": 1}, workflow_run_id="w"),
           "capability": "promote_config", "workflow_run_id": "w"}
    offers = decision_actions.allowed_actions({"recommendation": rec, "status": "pending",
                                               "reason_code": "workflow_gate"})
    approve = next(a for a in offers if a["action"] == "approve")
    assert approve.get("needs") == "note" and "Not accepted · 2 gaps" in approve["effect"]


def _ceo(c, pid):
    c.execute(text(
        "INSERT INTO project_members (id, project_id, member_id, display_name, member_type, "
        "role_keys, permissions) VALUES (:i, :p, 'ceo', 'ceo', 'human', '[\"ceo\"]'::jsonb, "
        "'[\"decision_resolve\"]'::jsonb) ON CONFLICT DO NOTHING"),
        {"i": f"pm_{pid}_ceo", "p": pid})


def _check(c, pid, run_id, verdict, counts):
    import json

    c.execute(text(
        "INSERT INTO acceptance_checks (id, project_id, lineage_root_run_id, workflow_run_id, "
        "verdict, counts) VALUES (:i, :p, :r, :w, :v, CAST(:c AS JSONB))"),
        {"i": f"acc_{uuid.uuid4().hex[:10]}", "p": pid, "r": "crun_x", "w": run_id,
         "v": verdict, "c": json.dumps(counts)})


@pytest.fixture
def member(eng, project):  # noqa: F811
    with eng.begin() as c:
        _ceo(c, project)
    yield project
    with eng.begin() as c:
        c.execute(text("DELETE FROM project_members WHERE project_id = :p"), {"p": project})


def test_the_runs_latest_check_is_read_and_enforced_on_approve(eng, member):  # noqa: F811
    project = member
    run_id = f"wfr_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        _check(c, project, run_id, "not_met", {"met": 5, "partial": 1, "unjudged": 1})
        notice = an.for_run(c, run_id)
        assert notice["words"] == "Not accepted · 2 gaps" and notice["needs_ack"]
        assert an.for_run(c, "wfr_none") is None
        card = create_blocking_decision(
            c, project, None, f"Production — onboarding {run_id}",
            {"capability": "promote_config", an.KEY: notice},
            {}, "workflow_gate")
    svc = DecisionService(get_settings())
    with pytest.raises(InvalidDecisionTransitionError, match="Acceptance check is not met"):
        with eng.begin() as c:
            svc.transition(c, card, action="approve", actor="ceo", note=None)
    with eng.begin() as c:
        svc.transition(c, card, action="approve", actor="ceo", force=True,
                       note="Read both gaps: the stand-in gateway, a misquote. Ship it.")
        status = c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                           {"d": card}).scalar()
        acked = c.execute(text("SELECT count(*) FROM events WHERE entity_id = :d AND "
                               "event_type = 'decision.acceptance_gaps_acknowledged'"),
                          {"d": card}).scalar()
    assert status != "pending" and acked == 1


def test_a_met_runs_card_approves_as_before(eng, member):  # noqa: F811
    project = member
    run_id = f"wfr_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        _check(c, project, run_id, "met", {"met": 7})
        notice = an.for_run(c, run_id)
        card = create_blocking_decision(
            c, project, None, f"Production — onboarding {run_id}",
            {"capability": "promote_config", an.KEY: notice},
            {}, "workflow_gate")
    with eng.begin() as c:
        DecisionService(get_settings()).transition(c, card, action="approve", actor="ceo",
                                                   note=None)


def test_every_later_gate_and_the_config_deploy_card_carry_it():
    import inspect

    from boss_engine.services import config_deploy, workflow_capability_runner as runner

    assert "_acceptance_notice.for_run(connection, run[\"id\"])" in inspect.getsource(
        runner._open_gate)
    assert "_acceptance_notice.for_run(connection, workflow_run_id" in inspect.getsource(
        config_deploy)


def test_the_card_counts_the_open_findings_its_words_say():
    """Video 2: "I've read the 0 gaps" beside "Not accepted · 1 open finding"."""
    row = {"status": "open", "kind": "acceptance_gap", "severity": "major"}
    got = an.notice("met", {"met": 11}, workflow_run_id="w",
                    items=[{"id": f"AC-{i}", "status": "met"} for i in range(11)], open_rows=[row])
    assert got["needs_ack"] is True
    assert "1 open finding" in got["words"]
    assert got["open"] == 1 and got["gaps"] == 0 and got["findings"] == 1
    assert got["must_haves"] == {"met": 11, "total": 11}
    gaps = an.notice("not_met", {"met": 5, "partial": 1, "unjudged": 1}, workflow_run_id="w")
    assert gaps["open"] == 2 and gaps["must_haves"] == {"met": 5, "total": 7}
