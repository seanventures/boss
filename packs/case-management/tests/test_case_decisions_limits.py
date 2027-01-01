"""Approval limits by role, from the overlay (SPEC §5.3, AT-12): the default matrix cell by cell,
routing to the next tier, personal limits (the tightest wins), and the overlay values that are
refused because they would switch a four-eyes rule off (SPEC §9)."""
from __future__ import annotations

from decimal import Decimal

import pytest

from case_decisions_support import (
    CHECKER_1, INVESTIGATOR_1, MLRO_1, MLRO_2, at, case_facts, log, policy, user)

from case_decisions import decisions as d  # noqa: E402
from case_decisions.limits import (LimitsConfigError, LimitsPolicy, chain_tier,  # noqa: E402
                                   validate_limits_overlay)
from case_decisions.model import Band, DecisionKind  # noqa: E402

CC = DecisionKind.CASE_OUTCOME


@pytest.mark.parametrize("band,exposure,outcome,chain", [
    # SPEC §5.3, case close (no action / FP) by exposure row and band
    ("low", 10000, "no_action", ("checker",)), ("critical", 10000, "no_action", ("mlro",)),
    ("medium", 10001, "false_positive", ("checker",)), ("high", 10001, "no_action", ("mlro",)),
    ("high", 250000, "no_action", ("mlro",)), ("low", 250001, "no_action", ("mlro",)),
    # risk rating change, exit relationship; a SAR/STR: a checker reviews, then the MLRO
    ("medium", 1, "risk_rating_changed", ("checker",)), ("high", 1, "risk_rating_changed", ("mlro",)),
    ("low", 1, "exit_relationship", ("mlro",)), ("low", 1, "sar_filed", ("checker", "mlro")),
    ("critical", 1, "str_filed", ("checker", "mlro")),
])
def test_the_default_matrix(band, exposure, outcome, chain):
    got, rule = policy().chain_for(CC, Band(band), exposure=Decimal(exposure), outcome=outcome)
    assert got == chain and rule
    # case-core's ApprovalPolicy protocol answers the same routing
    assert policy().required_chain("case_outcome", band, Decimal(exposure), outcome) == list(chain)


def test_fp_close_checker_need_follows_the_band_map():
    p = policy()
    assert p.chain_for(DecisionKind.FP_CLOSE, Band.LOW)[0] == ()
    assert p.chain_for(DecisionKind.FP_CLOSE, Band.MEDIUM)[0] == ("checker",)
    assert p.chain_for(DecisionKind.FP_CLOSE, Band.CRITICAL)[0] == ("mlro",)
    p2 = policy({"fp_close_requires_checker": {"low": True}})
    assert p2.chain_for(DecisionKind.FP_CLOSE, Band.LOW)[0] == ("checker",)   # an empty cell is lifted
    for kind in (DecisionKind.SAR_FILING, DecisionKind.REOPEN, DecisionKind.SAR_WITHDRAW):
        assert p.chain_for(kind, Band.LOW)[0] == ("mlro",)


def test_at12_a_checker_approval_routes_a_high_120k_close_to_the_mlro():
    sink = log()
    facts = case_facts(risk_band=Band.HIGH, exposure_amount=Decimal("120000"))
    dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="no_action",
                                 reason_code="NO-SUSPICION", at=at(1), policy=policy(), sink=sink)
    assert dec.required_tier == "mlro" and "case_close[1]" in dec.limit_rule
    routed = d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=sink, facts=facts)
    assert routed.state == "proposed" and routed.pending_tier() == "mlro"
    assert sink.events[-1].action == "decision.routed_next_tier"
    assert sink.events[-1].after["next_tier"] == "mlro"
    # the case stays pending: no state change was written by the routed approval
    assert [e.after.get("state") for e in sink.events if e.action == "case.state_changed"] == \
        ["pending_approval"]
    # a second checker cannot finish it: their approval is a review, the MLRO tier is still due
    reviewed = d.approve(routed, approver=user("checker-3", "checker"), at=at(3), policy=policy(),
                         sink=sink, facts=facts)
    assert reviewed.state == "proposed" and reviewed.pending_tier() == "mlro"
    done = d.approve(reviewed, approver=MLRO_1, at=at(4), policy=policy(), sink=sink, facts=facts)
    assert done.state == "approved" and [a.tier for a in done.approvals] == ["checker", "checker", "mlro"]
    assert done.satisfied == ("mlro",)
    assert sink.events[-1].action == "case.state_changed" and sink.events[-1].after["state"] == "closed"


def test_the_mlro_alone_can_approve_an_mlro_tier_decision():
    facts = case_facts(risk_band=Band.HIGH, exposure_amount=Decimal("120000"))
    dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="no_action",
                                 reason_code="R", at=at(1), policy=policy(), sink=log())
    assert d.approve(dec, approver=MLRO_1, at=at(2), policy=policy(), sink=log()).state == "approved"


def test_a_personal_limit_routes_on_and_the_tightest_limit_wins():
    limits = {"users_max_exposure": {"checker-1": {"max_exposure": 50000},
                                     "grp-checkers-junior": 2000}}
    p = policy(limits)
    junior = user("checker-1", "checker", groups=("grp-checkers-junior",))
    assert p.personal_limit(junior) == Decimal(2000)
    facts = case_facts(risk_band=Band.LOW, exposure_amount=Decimal("5000"))
    dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="no_action",
                                 reason_code="R", at=at(1), policy=p, sink=log())
    assert dec.required_tier == "checker"
    routed = d.approve(dec, approver=junior, at=at(2), policy=p, sink=log())
    assert routed.state == "proposed" and routed.approvals[0].within_limit is False
    # an MLRO over their own personal limit also routes on, to a second MLRO
    p2 = policy({"users_max_exposure": {"mlro-1": {"max_exposure": 100}}})
    dec2 = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="exit_relationship",
                                  reason_code="R", at=at(1), policy=p2, sink=log())
    step = d.approve(dec2, approver=MLRO_1, at=at(2), policy=p2, sink=log())
    assert step.state == "proposed"
    assert d.approve(step, approver=MLRO_2, at=at(3), policy=p2, sink=log()).state == "approved"


def test_an_overlay_can_tighten_the_matrix():
    p = policy({"matrix": {"risk_rating_change": {"low": ["mlro"], "medium": ["mlro"],
                                                  "high": ["mlro"], "critical": ["mlro"]}}})
    assert chain_tier(p.chain_for(CC, Band.LOW, outcome="risk_rating_changed")[0]) == "mlro"


RRC_OK = {"low": ["checker"], "medium": ["checker"], "high": ["mlro"], "critical": ["mlro"]}


@pytest.mark.parametrize("limits,fragment", [
    ({"four_eyes": False}, "four-eyes cannot be turned off"),
    ({"allow_self_approval": True}, "never approves their own"),
    ({"admin_can_approve": True}, "an admin cannot approve"),
    ({"agents_can_decide": True}, "agent identities"),
    ({"narrative_editor_can_approve": True}, "counts as a maker"),
    ({"matrix": {"risk_rating_change": {**RRC_OK, "low": []}}}, "only allowed for an alert FP close"),
    ({"matrix": {"risk_rating_change": {**RRC_OK, "low": ["admin"]}}}, "an admin cannot approve"),
    ({"matrix": {"risk_rating_change": {**RRC_OK, "low": ["analyst"]}}}, "cannot approve (checker or mlro)"),
    ({"matrix": {"risk_rating_change": {**RRC_OK, "low": "checker"}}}, "is a list of roles"),
    ({"matrix": {"sar_filing": {**RRC_OK}}}, "always the MLRO's decision"),
    ({"matrix": {"reopen": {b: ["checker"] for b in RRC_OK}}}, "always the MLRO's decision"),
    ({"matrix": {"case_close": [{"max_exposure": 10000, **RRC_OK}]}}, "open-ended"),
    ({"matrix": {"case_close": [{"max_exposure": None, **RRC_OK, "low": []}]}},
     "only allowed for an alert FP"),
    ({"users_max_exposure": {"checker-1": {"max_exposure": -1}}}, "must be a number"),
    ({"surprise": 1}, "unknown key"),
])
def test_overlay_values_that_would_weaken_four_eyes_are_refused(limits, fragment):
    problems = validate_limits_overlay(limits)
    assert any(fragment in p for p in problems), problems
    with pytest.raises(LimitsConfigError):
        LimitsPolicy.from_overlay(limits)


def test_the_pack_defaults_validate():
    assert validate_limits_overlay({}) == []
