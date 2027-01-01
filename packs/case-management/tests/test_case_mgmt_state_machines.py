"""Acceptance: the state machines, four-eyes and the limits matrix (SPEC §4, §5.3).

AT-05 agents cannot decide · AT-06 FP close with a checker · AT-10 self-approval blocked ·
AT-11 a narrative editor counts as maker · AT-12 tiered limits. Plus the refusal contract:
an invalid move is a 409 that lists the allowed actions.
"""
from __future__ import annotations

import pytest
from case_mgmt_support import AGENT_ID, add_customer, decimal, ingest_one, make_core

from case_mgmt import TransitionRefused
from case_mgmt.statemachine import ALERT_MACHINE, CASE_MACHINE, star_actions

FP = {"reason_code": "FP-EXPLAINED-BUSINESS", "note": "Explained by payroll."}


def _claimed(core, **kw):
    a = ingest_one(core, **kw)
    return core.transition_alert(a.alert_id, "claim", core.actor("analyst-1"))


def _case_pending(core, *, exposure="5000", band_kyc="low", outcome="no_action",
                  reason="NA-NO-CONCERN", raw=10, typ="TYP-KYC-REFRESH"):
    add_customer(core, "CUST-A", kyc=band_kyc)
    a = ingest_one(core, ref="R-case", amount=exposure, raw=raw, typologies=typ)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    a = core.transition_alert(a.alert_id, "promote", inv)
    case_id = a.case_id
    core.transition_case(case_id, "start", inv)
    core.transition_case(case_id, "propose", inv, {"outcome": outcome, "reason_code": reason})
    return case_id


# ---- AT-05 ------------------------------------------------------------------------------------

def test_at05_the_agent_identity_is_refused_every_decision_with_403_and_auth_denied():
    core = make_core()
    add_customer(core, "CUST-A", kyc="medium")
    agent = core.actor(AGENT_ID)
    alert = _claimed(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(alert.alert_id, "close_fp", agent, FP)
    assert e.value.status == 403 and e.value.code == "agent_cannot_decide"
    alert = core.transition_alert(alert.alert_id, "close_fp", core.actor("analyst-1"), FP)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(alert.alert_id, "approve", agent)
    assert e.value.status == 403
    case_id = _case_pending(core, outcome="sar_filed", reason="TP-SAR")
    for action, payload in (("approve", {}), ("mark_ready", {}),
                            ("record_filing", {"external_ref": "X", "filed_at": "2026-12-30"})):
        with pytest.raises(TransitionRefused) as e:
            core.transition_case(case_id, action, agent, payload)
        assert e.value.status == 403, action
    denied = [ev for ev in core.audit_log() if ev["action"] == "auth.denied"]
    assert len(denied) == 5
    assert {ev["actor"] for ev in denied} == {AGENT_ID}
    assert all(ev["actor_kind"] == "agent" for ev in denied)


def test_at05_an_agent_identity_cannot_even_hold_a_case_role():
    core = make_core()
    with pytest.raises(TransitionRefused):
        core.upsert_user("agent:other", kind="agent", roles=("checker",))


def test_every_star_transition_is_a_human_decision():
    assert star_actions(ALERT_MACHINE) == ["approve", "close_fp", "reopen"]
    assert set(star_actions(CASE_MACHINE)) == {"propose", "approve", "mark_ready",
                                               "record_filing", "withdraw", "reopen"}


# ---- AT-06 ------------------------------------------------------------------------------------

def test_at06_a_medium_fp_close_waits_for_a_checker_then_closes():
    core = make_core()
    add_customer(core, "CUST-A", kyc="medium")
    alert = _claimed(core, amount="9000", raw=40, typologies="TYP-STRUCTURING")
    assert alert.risk_band == "medium"
    alert = core.transition_alert(alert.alert_id, "close_fp", core.actor("analyst-1"), FP)
    assert alert.state == "pending_fp_approval"
    alert = core.transition_alert(alert.alert_id, "approve", core.actor("checker-1"))
    assert alert.state == "closed_fp" and alert.close_reason_code == "FP-EXPLAINED-BUSINESS"
    actions = [e["action"] for e in core.audit_log(alert.alert_id)]
    assert actions.index("alert.fp_proposed") < actions.index("alert.fp_approved")
    assert "note.added" in actions


def test_a_low_band_fp_close_needs_no_checker():
    core = make_core()
    add_customer(core, "CUST-A", kyc="low")
    alert = _claimed(core, amount="200", raw=0, typologies="TYP-KYC-REFRESH")
    assert alert.risk_band == "low"
    alert = core.transition_alert(alert.alert_id, "close_fp", core.actor("analyst-1"),
                                  {"reason_code": "FP-CUSTOMER-CONFIRMED", "note": "Confirmed."})
    assert alert.state == "closed_fp"


def test_an_fp_close_needs_a_reason_code_and_a_note():
    core = make_core()
    add_customer(core, "CUST-A")
    alert = _claimed(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(alert.alert_id, "close_fp", core.actor("analyst-1"),
                              {"reason_code": "FP-EXPLAINED-BUSINESS"})
    assert e.value.status == 409 and "note" in e.value.reason
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(alert.alert_id, "close_fp", core.actor("analyst-1"),
                              {"reason_code": "MADE-UP", "note": "x"})
    assert "reason code" in e.value.reason


def test_the_fp_maker_cannot_approve_their_own_close():
    core = make_core()
    core.upsert_user("analyst-9", roles=("analyst", "checker"))
    add_customer(core, "CUST-A", kyc="medium")
    a = ingest_one(core, amount="9000", raw=40, typologies="TYP-STRUCTURING")
    me = core.actor("analyst-9")
    core.transition_alert(a.alert_id, "claim", me)
    core.transition_alert(a.alert_id, "close_fp", me, FP)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(a.alert_id, "approve", me)
    assert e.value.status == 409 and "You are the maker" in e.value.reason


def test_an_invalid_move_is_409_with_the_allowed_actions():
    core = make_core()
    add_customer(core, "CUST-A")
    a = ingest_one(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(a.alert_id, "close_fp", core.actor("analyst-1"), FP)
    assert e.value.status == 409 and e.value.allowed == ["claim"]
    assert e.value.to_dict()["reason"] == "close_fp is not allowed from queued"


def test_only_the_assignee_triages_and_the_queue_owner_can_reassign():
    core = make_core()
    add_customer(core, "CUST-A")
    a = _claimed(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(a.alert_id, "close_fp", core.actor("analyst-2"), FP)
    assert "only the assignee" in e.value.reason
    a = core.transition_alert(a.alert_id, "assign", core.actor("mlro-1"),
                              {"assignee_id": "analyst-2"})
    assert a.assignee_id == "analyst-2"
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(a.alert_id, "assign", core.actor("mlro-1"),
                              {"assignee_id": "qa-1"})
    assert "no role in this queue" in e.value.reason


def test_the_assignee_or_the_queue_owner_releases_and_nobody_else():
    core = make_core()
    add_customer(core, "CUST-A")
    a = _claimed(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(a.alert_id, "release", core.actor("analyst-2"))
    assert e.value.status == 403
    a = core.transition_alert(a.alert_id, "release", core.actor("analyst-1"))
    assert a.state == "queued" and a.assignee_id is None
    a = core.transition_alert(a.alert_id, "claim", core.actor("analyst-2"))
    a = core.transition_alert(a.alert_id, "release", core.actor("mlro-1"))   # queue owner
    assert a.state == "queued"


def test_mlro_reopens_a_closed_fp_alert_with_a_reason():
    core = make_core()
    add_customer(core, "CUST-A", kyc="low")
    a = _claimed(core, amount="200", raw=0, typologies="TYP-KYC-REFRESH")
    a = core.transition_alert(a.alert_id, "close_fp", core.actor("analyst-1"), FP)
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(a.alert_id, "reopen", core.actor("checker-1"), {"reason": "QA"})
    assert e.value.status == 403
    a = core.transition_alert(a.alert_id, "reopen", core.actor("mlro-1"), {"reason": "QA fail"})
    assert a.state == "in_triage" and a.assignee_id is None


# ---- AT-10 / AT-11 ----------------------------------------------------------------------------

def test_at10_the_maker_cannot_approve_even_holding_the_checker_role():
    core = make_core()
    case_id = _case_pending(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_case(case_id, "approve", core.actor("investigator-1"))
    assert e.value.status == 409 and "You are the maker" in e.value.reason
    view = core.case_view(case_id, core.actor("investigator-1"))
    assert "approve" in view["allowed_actions"]     # offered by role; the guard explains why not


def test_at11_a_narrative_editor_counts_as_maker():
    core = make_core()
    case_id = _case_pending(core)
    case = core.case(case_id)
    case.narrative_editor_ids = ["checker-2"]        # the narrative stream records editors
    core.store.put(case)
    with pytest.raises(TransitionRefused) as e:
        core.transition_case(case_id, "approve", core.actor("checker-2"))
    assert e.value.status == 409 and "narrative editor counts as a maker" in e.value.reason
    case = core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert case.state == "closed"


def test_an_admin_never_approves_and_never_holds_a_case_role():
    core = make_core()
    with pytest.raises(TransitionRefused):
        core.upsert_user("admin-2", roles=("admin", "checker"))
    case_id = _case_pending(core)
    with pytest.raises(TransitionRefused) as e:
        core.transition_case(case_id, "approve", core.actor("admin-1"))
    assert e.value.status == 403


# ---- AT-12 ------------------------------------------------------------------------------------

def test_at12_a_high_risk_120k_close_routes_to_the_mlro_tier():
    core = make_core()
    case_id = _case_pending(core, exposure="120000", band_kyc="high", raw=75,
                            typ="TYP-FANOUT")
    case = core.case(case_id)
    assert case.risk_band == "high" and case.exposure_amount == decimal("120000")
    assert case.approval_chain == ["mlro"]
    case = core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert case.state == "pending_approval"
    routed = [e for e in core.audit_log(case_id) if e["action"] == "decision.routed_next_tier"]
    assert routed and routed[-1]["after"]["to"] == "mlro"
    with pytest.raises(TransitionRefused) as e:   # one person never approves two tiers
        core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert "two" in e.value.reason
    case = core.transition_case(case_id, "approve", core.actor("mlro-1"))
    assert case.state == "closed" and case.outcome == "no_action"


def test_a_personal_max_exposure_routes_a_checker_on():
    overlay = {"limits": {"users_max_exposure": {"checker-1": 1000}}}
    core = make_core(overlay)
    case_id = _case_pending(core, exposure="5000")
    case = core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert case.state == "pending_approval" and case.approval_chain == ["mlro"]
    case = core.transition_case(case_id, "approve", core.actor("mlro-1"))
    assert case.state == "closed"


def test_a_sar_recommendation_needs_a_checker_then_the_mlro_and_drafts_a_sar():
    core = make_core()
    case_id = _case_pending(core, outcome="sar_filed", reason="TP-SAR")
    case = core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert case.state == "pending_approval" and case.tiers_satisfied == ["checker"]
    case = core.transition_case(case_id, "approve", core.actor("mlro-1"))
    assert case.state == "sar_drafting" and case.outcome == "sar_filed"
    mlro = core.actor("mlro-1")
    core.transition_case(case_id, "mark_ready", mlro)
    core.transition_case(case_id, "record_filing", mlro,
                         {"external_ref": "TEST-REF-001", "filed_at": "2026-12-30"})
    case = core.transition_case(case_id, "close", mlro)
    assert case.state == "closed" and case.closed_at is not None


def test_return_and_reject_send_the_case_back_and_reject_clears_the_outcome():
    core = make_core()
    case_id = _case_pending(core)
    with pytest.raises(TransitionRefused):
        core.transition_case(case_id, "return", core.actor("checker-1"))
    case = core.transition_case(case_id, "return", core.actor("checker-1"),
                                {"comment": "Attach the KYC file."})
    assert case.state == "investigating" and case.proposed_outcome == "no_action"
    inv = core.actor("investigator-1")
    core.transition_case(case_id, "propose", inv, {"outcome": "no_action",
                                                   "reason_code": "NA-NO-CONCERN"})
    case = core.transition_case(case_id, "reject", core.actor("checker-1"),
                                {"comment": "Not supported."})
    assert case.state == "investigating" and case.proposed_outcome is None


def test_escalate_starts_the_sar_clock_and_moves_to_the_mlro_queue():
    core = make_core()
    add_customer(core, "CUST-A")
    a = ingest_one(core)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    case_id = core.transition_alert(a.alert_id, "promote", inv).case_id
    core.transition_case(case_id, "start", inv)
    with pytest.raises(TransitionRefused):
        core.transition_case(case_id, "escalate", inv)
    case = core.transition_case(case_id, "escalate", inv, {"reason": "Network of mules."})
    assert case.state == "escalated" and case.queue_id == "mlro" and case.detected_at
    with pytest.raises(TransitionRefused):
        core.transition_case(case_id, "start", core.actor("investigator-2"))
    case = core.transition_case(case_id, "start", core.actor("mlro-1"))
    assert case.state == "investigating"


def test_a_guard_added_by_another_stream_refuses_with_its_reason():
    core = make_core()
    core.case_machine.add_guard(
        "propose", lambda case, ctx: "2 screening hits need a disposition")
    add_customer(core, "CUST-A")
    a = ingest_one(core)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    case_id = core.transition_alert(a.alert_id, "promote", inv).case_id
    core.transition_case(case_id, "start", inv)
    with pytest.raises(TransitionRefused) as e:
        core.transition_case(case_id, "propose", inv, {"outcome": "no_action",
                                                       "reason_code": "NA-NO-CONCERN"})
    assert e.value.status == 409 and e.value.reason == "2 screening hits need a disposition"
    # ...and the guard is this core's alone
    other = make_core()
    assert not other.case_machine._extra


def test_legal_hold_keeps_the_state_and_only_mlro_or_admin_sets_it():
    core = make_core()
    case_id = _case_pending(core)
    with pytest.raises(TransitionRefused):
        core.transition_case(case_id, "set_legal_hold", core.actor("checker-1"), {"on": True})
    case = core.transition_case(case_id, "set_legal_hold", core.actor("admin-1"), {"on": True})
    assert case.legal_hold and case.state == "pending_approval"
    case = core.transition_case(case_id, "set_legal_hold", core.actor("mlro-1"), {"on": False})
    assert not case.legal_hold


def test_reopen_a_closed_case_is_the_mlros():
    core = make_core()
    case_id = _case_pending(core)
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    with pytest.raises(TransitionRefused):
        core.transition_case(case_id, "reopen", core.actor("investigator-1"), {"reason": "x"})
    case = core.transition_case(case_id, "reopen", core.actor("mlro-1"),
                                {"reason": "QA finding"})
    assert case.state == "investigating" and case.reopen_count == 1 and case.outcome is None
