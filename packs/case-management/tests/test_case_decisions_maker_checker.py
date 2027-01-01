"""Maker-checker invariants of the Case Management pack (SPEC §4.2, §5.3; AT-05, AT-06, AT-10,
AT-11, AT-13, AT-14). The four-eyes rules are code, not configuration: each one is tried here by
the person it must stop, and an exhaustive sweep over every actor/order proves no approved decision
ever has its maker, a narrative editor, an admin or an agent among its approvers."""
from __future__ import annotations

import itertools
from dataclasses import replace
from decimal import Decimal

import pytest

from case_decisions_support import (
    ADMIN_1, AGENT, ANALYST_1, CHECKER_1, CHECKER_2, INVESTIGATOR_1, MLRO_1, MLRO_2, TENANT,
    at, case_facts, log, policy, user)

from case_decisions import decisions as d  # noqa: E402  (path set by the support module)
from case_decisions.audit import verify_chain  # noqa: E402
from case_decisions.model import Band, ScreeningHit  # noqa: E402


def _propose(facts=None, *, outcome="no_action", maker=INVESTIGATOR_1, sink=None, limits=None):
    facts = facts or case_facts()
    return d.propose_case_outcome(facts, maker=maker, outcome=outcome,
                                  reason_code="NO-SUSPICION", at=at(1), policy=policy(limits),
                                  sink=sink or log())


def _low_case(**kw):
    return case_facts(risk_band=Band.LOW, exposure_amount=Decimal("5000"), **kw)


# ---- the four rules, each tried by the person it stops ------------------------------------------

def test_at10_the_maker_cannot_approve_even_holding_the_checker_role():
    sink = log()
    dec = _propose(_low_case(), sink=sink)
    enabled, why = d.can_approve(dec, INVESTIGATOR_1)
    assert (enabled, why) == (False, "You are the maker")
    with pytest.raises(d.FourEyesViolation) as err:
        d.approve(dec, approver=INVESTIGATOR_1, at=at(2), policy=policy(), sink=sink)
    assert err.value.status == 409 and err.value.code == "maker_cannot_approve"
    # nor return or reject it (a maker does not check their own work in any verdict)
    for fn in (d.return_decision, d.reject):
        with pytest.raises(d.FourEyesViolation):
            fn(dec, approver=INVESTIGATOR_1, at=at(2), comment="x", sink=sink)


def test_at11_a_narrative_editor_counts_as_a_maker():
    facts = _low_case()
    facts = replace(facts, narrative=replace(facts.narrative,
                                             editors=frozenset({"investigator-1", "checker-2"})))
    sink = log()
    dec = _propose(facts, sink=sink)
    assert "checker-2" in dec.makers
    with pytest.raises(d.FourEyesViolation) as err:
        d.approve(dec, approver=CHECKER_2, at=at(2), policy=policy(), sink=sink, facts=facts)
    assert err.value.code == "narrative_editor_is_maker"
    assert d.can_approve(dec, CHECKER_2, facts=facts)[0] is False


def test_an_edit_after_the_proposal_still_makes_the_editor_a_maker():
    facts = _low_case()
    dec = _propose(facts)
    edited = replace(facts, narrative=replace(facts.narrative,
                                              editors=facts.narrative.editors | {"checker-1"}))
    with pytest.raises(d.DecisionError):
        d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=log(), facts=edited)


def test_one_person_cannot_approve_two_tiers():
    both = user("checker-mlro-1", "checker", "mlro")
    sink = log()
    dec = _propose(sink=sink)                      # high band, 48,000: needs the MLRO tier
    assert dec.required_tier == "mlro"
    # an MLRO who is over their personal limit routes on, and may not take the next tier too
    limits = {"users_max_exposure": {"checker-mlro-1": {"max_exposure": 1000}}}
    routed = d.approve(dec, approver=both, at=at(2), policy=policy(limits), sink=sink)
    assert routed.state == "proposed"
    with pytest.raises(d.FourEyesViolation) as err:
        d.approve(routed, approver=both, at=at(3), policy=policy(), sink=sink)
    assert err.value.code == "one_tier_per_person"


def test_an_admin_never_approves_and_the_refusal_is_audited():
    sink = log()
    dec = _propose(_low_case(), sink=sink)
    with pytest.raises(d.Forbidden) as err:
        d.approve(dec, approver=ADMIN_1, at=at(2), policy=policy(), sink=sink)
    assert err.value.status == 403 and err.value.code == "admin_cannot_approve"
    denied = [e for e in sink.events if e.action == "auth.denied"]
    assert denied and denied[-1].actor == "admin-1"


def test_at05_an_agent_identity_is_refused_on_every_decision_transition():
    sink = log()
    facts = _low_case()
    calls = {
        "propose": lambda: d.propose_case_outcome(facts, maker=AGENT, outcome="no_action",
                                                  reason_code="R", at=at(1), policy=policy(),
                                                  sink=sink),
        "close_fp": lambda: d.propose_fp_close(alert_id="ALR-000200", tenant_id=TENANT,
                                               band=Band.LOW, exposure=Decimal(10),
                                               reason_code="FP-X", note="n", maker=AGENT,
                                               at=at(1), policy=policy(), sink=sink),
        "escalate": lambda: d.escalate(facts, actor=AGENT, reason="r", at=at(1), sink=sink),
    }
    dec = _propose(facts, sink=sink)
    calls["approve"] = lambda: d.approve(dec, approver=AGENT, at=at(2), policy=policy(), sink=sink)
    calls["return"] = lambda: d.return_decision(dec, approver=AGENT, at=at(2), comment="c",
                                                sink=sink)
    calls["reject"] = lambda: d.reject(dec, approver=AGENT, at=at(2), comment="c", sink=sink)
    for name, call in calls.items():
        before = len(sink.events)
        with pytest.raises(d.Forbidden) as err:
            call()
        assert err.value.status == 403 and err.value.code == "agent_cannot_decide", name
        new = sink.events[before:]
        assert [e.action for e in new] == ["auth.denied"], name
        assert new[0].actor == AGENT.id and new[0].actor_kind == "agent"
        assert new[0].after["attempted"] in (name, "close_fp", "propose")
    assert d.can_approve(dec, AGENT) == (False, "Agents cannot approve")


def test_a_person_without_an_approver_role_cannot_approve():
    with pytest.raises(d.Forbidden) as err:
        d.approve(_propose(_low_case()), approver=ANALYST_1, at=at(2), policy=policy(), sink=log())
    assert err.value.code == "not_an_approver"


# ---- the decision record: final is final, and what the checker saw is pinned ---------------------

def test_a_final_decision_never_changes_and_a_new_proposal_is_a_new_decision():
    sink = log()
    dec = _propose(_low_case(), sink=sink)
    done = d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=sink)
    assert done.state == "approved" and done.next_state == "closed"
    assert dec.state == "proposed" and dec.approvals == ()          # the original is untouched
    for call in (lambda: d.approve(done, approver=CHECKER_2, at=at(3), policy=policy(), sink=sink),
                 lambda: d.reject(done, approver=CHECKER_2, at=at(3), comment="c", sink=sink)):
        with pytest.raises(d.DecisionError) as err:
            call()
        assert err.value.code == "decision_final"
    again = _propose(_low_case(), sink=sink)
    assert again.decision_id != dec.decision_id


def test_an_approval_against_a_changed_case_is_refused():
    facts = _low_case()
    dec = _propose(facts)
    moved = replace(facts, exposure_amount=Decimal("9000"))
    with pytest.raises(d.GuardFailed) as err:
        d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=log(), facts=moved)
    assert err.value.code == "stale_decision"
    assert d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=log(),
                     facts=facts).state == "approved"


def test_return_and_reject_need_a_comment_and_send_the_case_back():
    sink = log()
    dec = _propose(_low_case(), sink=sink)
    with pytest.raises(d.GuardFailed):
        d.return_decision(dec, approver=CHECKER_1, at=at(2), comment="  ", sink=sink)
    back = d.return_decision(dec, approver=CHECKER_1, at=at(2), comment="add the KYC memo",
                             sink=sink)
    assert (back.state, back.next_state) == ("returned", "investigating")
    rejected = d.reject(_propose(_low_case(), sink=sink), approver=CHECKER_1, at=at(3),
                        comment="wrong outcome", sink=sink)
    assert rejected.state == "rejected"
    ev = [e for e in sink.events if e.action == "decision.rejected"][-1]
    assert ev.after["outcome_cleared"] is True and ev.reason == "wrong outcome"


# ---- the proposal guards (AT-13, AT-14) -------------------------------------------------------------

def test_at13_undispositioned_hits_block_the_proposal():
    facts = case_facts(screening_hits=(ScreeningHit("H1", "pep", 85), ScreeningHit("H2", "adverse_media", 81)))
    with pytest.raises(d.GuardFailed) as err:
        _propose(facts)
    assert str(err.value) == "2 screening hits need a disposition"


def test_at14_a_sanctions_true_match_leaves_only_escalate_sar_or_exit():
    facts = case_facts(screening_hits=(ScreeningHit("H7", "sanctions", 96, "true_match", "confirmed",
                                                    "investigator-1", "CP-0007"),))
    for outcome in ("no_action", "false_positive"):
        with pytest.raises(d.GuardFailed) as err:
            _propose(facts, outcome=outcome)
        assert err.value.code == "sanctions_true_match"
        assert set(err.value.allowed) == {"escalate", "sar_filed", "str_filed", "exit_relationship"}
    assert _propose(facts, outcome="sar_filed").required_tier == "mlro"
    assert d.escalate(facts, actor=INVESTIGATOR_1, reason="sanctions match", at=at(1),
                      sink=log()) == "escalated"


@pytest.mark.parametrize("change,code", [
    ({"state": "open"}, "invalid_state"),
    ({"narrative": None}, "narrative_required"),
    ({"checklist": {"evidence_attached": True}}, "checklist_incomplete"),
])
def test_other_proposal_guards(change, code):
    with pytest.raises(d.GuardFailed) as err:
        _propose(case_facts(**change))
    assert err.value.code == code


def test_an_unreviewed_ai_draft_or_unsupported_sentences_block_the_proposal():
    facts = case_facts()
    draft = replace(facts.narrative, editors=frozenset(), accepted_by=None)
    with pytest.raises(d.GuardFailed) as err:
        _propose(replace(facts, narrative=draft))
    assert err.value.code == "narrative_not_reviewed"
    accepted = replace(draft, accepted_by="investigator-1")
    assert _propose(replace(facts, narrative=accepted)).state == "proposed"
    with pytest.raises(d.GuardFailed) as err:
        _propose(replace(facts, narrative=replace(accepted, unsupported_sentences=1)))
    assert err.value.code == "narrative_unsupported"


# ---- alert FP close (AT-06, J2) ----------------------------------------------------------------------

def _fp(band, maker=ANALYST_1, sink=None):
    return d.propose_fp_close(alert_id="ALR-000124", tenant_id=TENANT, band=band,
                              exposure=Decimal("900"), reason_code="FP-EXPLAINED-BUSINESS",
                              note="Payroll run, documented.", maker=maker, at=at(1),
                              policy=policy(), sink=sink or log())


def test_at06_a_medium_fp_close_waits_for_a_checker_then_closes():
    sink = log()
    dec = _fp(Band.MEDIUM, sink=sink)
    assert dec.state == "proposed" and dec.required_tier == "checker"
    done = d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=sink)
    assert (done.state, done.next_state) == ("approved", "closed_fp")
    actions = [e.action for e in sink.events]
    assert actions == ["alert.fp_proposed", "decision.approved", "alert.fp_approved"]
    assert verify_chain(sink.events) is None


def test_j2_a_low_fp_close_needs_no_checker_but_is_still_audited():
    sink = log()
    dec = _fp(Band.LOW, sink=sink)
    assert (dec.state, dec.next_state, dec.required_tier) == ("approved", "closed_fp", "none")
    assert [e.action for e in sink.events] == ["alert.closed"]


def test_a_critical_fp_close_needs_an_investigator_maker_and_the_mlro():
    with pytest.raises(d.Forbidden):
        _fp(Band.CRITICAL, maker=ANALYST_1)
    dec = _fp(Band.CRITICAL, maker=user("investigator-2", "investigator"))
    assert dec.required_tier == "mlro"
    routed = d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=log())
    assert routed.state == "proposed"
    assert d.approve(routed, approver=MLRO_1, at=at(3), policy=policy(), sink=log()).state == "approved"


# ---- the exhaustive sweep: no order of approvers breaks four-eyes ----------------------------------

def test_no_sequence_of_approvers_ever_lets_a_maker_admin_or_agent_approve():
    facts = replace(case_facts(), narrative=replace(case_facts().narrative,
                                                    editors=frozenset({"investigator-1", "checker-2"})))
    both = user("checker-mlro-1", "checker", "mlro")
    people = [INVESTIGATOR_1, CHECKER_1, CHECKER_2, MLRO_1, MLRO_2, ADMIN_1, AGENT, both, ANALYST_1]
    limit_sets = [None, {"users_max_exposure": {"checker-1": {"max_exposure": 1000}}},
                  {"users_max_exposure": {"mlro-1": {"max_exposure": 1000}}}]
    approved = 0
    for limits, (band, exposure) in itertools.product(
            limit_sets, [(Band.LOW, Decimal(5000)), (Band.HIGH, Decimal(120000)),
                         (Band.CRITICAL, Decimal(900000))]):
        f = replace(facts, risk_band=band, exposure_amount=exposure)
        for order in itertools.permutations(people, 3):
            dec = d.propose_case_outcome(f, maker=INVESTIGATOR_1, outcome="no_action",
                                         reason_code="R", at=at(1), policy=policy(limits),
                                         sink=log())
            for who in order:
                try:
                    dec = d.approve(dec, approver=who, at=at(2), policy=policy(limits),
                                    sink=log(), facts=f)
                except d.DecisionError:
                    continue
                if dec.is_final:
                    break
            if dec.state != "approved":
                continue
            approved += 1
            ids = [a.approver_id for a in dec.approvals]
            assert len(ids) == len(set(ids))
            assert not set(ids) & (dec.makers | {"admin-1", AGENT.id})
            final = dec.approvals[-1]
            assert final.within_limit
            assert {"checker": 1, "mlro": 2}[final.tier] >= {"checker": 1, "mlro": 2}[dec.required_tier]
    assert approved > 100   # the sweep really reached approvals
