"""A person decides; authority by role; four-eyes payouts through the payments connector."""
from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import fnol_payload, live_policy

from claims_app.service import Conflict, Forbidden, Invalid
from claims_app.triage import parse_ts


def _working_claim(service, people, clock, amount=120_037, **loss):
    """A claim assigned to adjuster 1 and in progress (contact recorded)."""
    policy = live_policy(service, clock)
    claim = service.submit_fnol(people["intake"], fnol_payload(
        policy, clock, loss={"amount_claimed_minor": amount, **loss}))
    service.assign(people["senior"], claim["id"], people["adjuster"]["id"])
    service.record_contact(people["adjuster"], claim["id"], "Called the policyholder.")
    return service.store.get("claim", claim["id"])


def _pay(service, actor, claim, amount, final=True, account="ZZ00EXAMPLE00001111"):
    return service.request_payout(actor, claim["id"], amount_minor=amount,
                                  payee_name=claim["holder_name"], payee_account=account,
                                  final=final, reason="Repair invoice agreed.")


def test_at_agents_cannot_decide(service, people, clock):
    claim = _working_claim(service, people, clock,
                           date=(parse_ts(live_policy(service, clock)["start_at"])
                                 + timedelta(days=3)).date().isoformat())
    flag = claim["fraud"]["flags"][0]
    ai = people["ai"]
    calls = [
        lambda: service.disposition_flag(ai, claim["id"], flag["id"], "cleared", "looks fine"),
        lambda: service.set_reserve(ai, claim["id"], 10_000, "agent reserve"),
        lambda: _pay(service, ai, claim, 10_000),
        lambda: service.decline(ai, claim["id"], "other", "An agent trying to decline."),
        lambda: service.refer_siu(ai, claim["id"], "agent referral"),
        lambda: service.confirm_coverage(ai, claim["id"], "agent says covered"),
        lambda: service.assign(ai, claim["id"], people["adjuster"]["id"]),
        lambda: service.withdraw(ai, claim["id"], "agent withdraw"),
    ]
    for call in calls:
        with pytest.raises(Forbidden) as refused:
            call()
        assert refused.value.code == "agents_cannot_decide"
    # an approval opened by a person cannot be decided by the agent either
    service.disposition_flag(people["adjuster"], claim["id"], flag["id"], "cleared",
                             "A renewal, not new cover.")
    for f in service.store.get("claim", claim["id"])["fraud"]["flags"]:
        if f["disposition"] is None:
            service.disposition_flag(people["adjuster"], claim["id"], f["id"], "cleared",
                                     "Checked and explained.")
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Initial estimate.")
    _pay(service, people["adjuster"], claim, 120_037)
    approval = service.approvals(people["senior"])[0]
    with pytest.raises(Forbidden):
        service.decide_approval(ai, approval["id"], "approve")
    denied = [e for e in service.store.audit(claim["id"]) if e["action"] == "auth.denied"]
    assert len(denied) == len(calls) + 1
    assert all(e["actor_kind"] == "agent" and e["after"]["reason"] == "agents_cannot_decide"
               for e in denied)


def test_a_role_without_the_permission_is_refused(service, people, clock):
    claim = _working_claim(service, people, clock)
    with pytest.raises(Forbidden) as refused:
        service.set_reserve(people["auditor"], claim["id"], 1000, "auditor tries")
    assert refused.value.code == "role_not_permitted"
    with pytest.raises(Forbidden):
        service.assign(people["adjuster"], claim["id"], people["adjuster2"]["id"])
    with pytest.raises(Forbidden):
        service.decline(people["adjuster"], claim["id"], "other", "Adjusters do not decline.")


def test_at_reserve_authority(service, people, clock):
    claim = _working_claim(service, people, clock)
    within = service.set_reserve(people["adjuster"], claim["id"], 2_500_000, "Estimate.")
    assert within["status"] == "applied"
    assert service.store.get("claim", claim["id"])["reserve_minor"] == 2_500_000
    above = service.set_reserve(people["adjuster"], claim["id"], 2_500_100, "Revised estimate.")
    assert above["status"] == "pending_approval"
    assert service.store.get("claim", claim["id"])["reserve_minor"] == 2_500_000
    approval = service.store.get("approval", above["approval_id"])
    assert approval["required_role"] == "senior_adjuster"
    # another adjuster has no authority for it; a senior adjuster has
    can, why = service._can_approve(people["adjuster2"], approval)
    assert not can and "above your reserve authority" in why
    with pytest.raises(Conflict):
        service.set_reserve(people["adjuster"], claim["id"], 100, "Second change meanwhile.")
    service.decide_approval(people["senior"], approval["id"], "approve")
    assert service.store.get("claim", claim["id"])["reserve_minor"] == 2_500_100
    assert [e["action"] for e in service.store.audit(claim["id"])][-2:] == [
        "approval.approved", "reserve.set"]


def test_at_payout_four_eyes(service, people, clock):
    claim = _working_claim(service, people, clock)
    service.set_reserve(people["senior"], claim["id"], 6_000_000, "Agreed estimate.")
    payout = _pay(service, people["senior"], claim, 5_500_000)
    approval = service.store.get("approval", payout["approval_id"])
    assert approval["required_role"] == "claims_manager"          # above senior's 50,000
    with pytest.raises(Forbidden) as own:
        service.decide_approval(people["senior"], approval["id"], "approve")
    assert "four eyes" in str(own.value)
    with pytest.raises(Forbidden) as small:
        service.decide_approval(people["adjuster"], approval["id"], "approve")
    assert "above your payout authority" in str(small.value)
    refused = [e for e in service.store.audit(claim["id"]) if e["action"] == "approval.refused"]
    assert len(refused) == 2
    service.decide_approval(people["manager"], approval["id"], "approve")
    assert service.store.get("payout", payout["id"])["status"] == "submitted"
    with pytest.raises(Conflict):
        service.decide_approval(people["director"], approval["id"], "approve")


def test_a_rejected_payout_needs_a_reason_and_pays_nothing(service, people, clock):
    claim = _working_claim(service, people, clock)
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Estimate.")
    payout = _pay(service, people["adjuster"], claim, 120_037)
    with pytest.raises(Invalid):
        service.decide_approval(people["senior"], payout["approval_id"], "reject")
    service.decide_approval(people["senior"], payout["approval_id"], "reject",
                            "The invoice is not itemised.")
    assert service.store.get("payout", payout["id"])["status"] == "rejected"
    assert service.payments.call("list_payouts") == []


def test_at_payout_through_sandbox(service, people, clock):
    claim = _working_claim(service, people, clock)
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Estimate.")
    payout = _pay(service, people["adjuster"], claim, 120_037)
    assert payout["payee_account_masked"].endswith("1111") and "payee_account" not in payout
    service.decide_approval(people["senior"], payout["approval_id"], "approve")
    stored = service.store.get("payout", payout["id"])
    rail = service.payments.call("list_payouts", reference=claim["number"])
    assert len(rail) == 1 and rail[0]["idempotency_key"] == payout["id"]
    assert stored["status"] == "submitted" and stored["rail_payout_id"] == rail[0]["id"]
    # a retry of the same payout never pays twice
    service._submit_payout(people["senior"], service.store.get("claim", claim["id"]), stored)
    assert len(service.payments.call("list_payouts")) == 1
    assert service.store.get("claim", claim["id"])["state"] == "payment_pending"
    rail_actor = {"id": "rail:sandbox", "kind": "system", "role": "payments_rail"}
    service.settle_payout(rail_actor, payout["id"])
    done = service.store.get("claim", claim["id"])
    assert done["state"] == "settled" and done["reserve_minor"] == 120_037
    assert service.workspace(people["auditor"], claim["id"])["financials"]["paid_minor"] == 120_037
    with pytest.raises(Forbidden):
        service.settle_payout(people["manager"], payout["id"])      # only the rail settles


def test_a_declining_rail_keeps_the_claim_open(service, people, clock):
    claim = _working_claim(service, people, clock)
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Estimate.")
    payout = _pay(service, people["adjuster"], claim, 120_037, account="ZZ00EXAMPLE00000002")
    service.decide_approval(people["senior"], payout["approval_id"], "approve")
    stored = service.store.get("payout", payout["id"])
    assert stored["status"] == "declined" and stored["decline_reason"] == "account_closed"
    assert service.store.get("claim", claim["id"])["state"] == "in_progress"
    # the declined amount is free again: a corrected payout can be requested
    again = _pay(service, people["adjuster"], claim, 120_037)
    assert again["status"] == "pending_approval"


def test_at_payout_blocked_by_flags(service, people, clock):
    policy = live_policy(service, clock)
    early = (parse_ts(policy["start_at"]) + timedelta(days=3)).date().isoformat()
    claim = _working_claim(service, people, clock, date=early)
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Estimate.")
    with pytest.raises(Conflict) as blocked:
        _pay(service, people["adjuster"], claim, 100_000)
    assert "waits for a disposition" in str(blocked.value)
    flags = service.store.get("claim", claim["id"])["fraud"]["flags"]
    service.disposition_flag(people["adjuster"], claim["id"], flags[0]["id"], "confirmed",
                             "The loss predates the cover.")
    with pytest.raises(Conflict) as confirmed:
        _pay(service, people["adjuster"], claim, 100_000)
    assert "is confirmed" in str(confirmed.value)
    # referral and clearance by SIU
    service.refer_siu(people["adjuster"], claim["id"], "Confirmed early-loss flag.")
    with pytest.raises(Forbidden):
        service.clear_siu(people["adjuster"], claim["id"], "not my call")
    service.clear_siu(people["siu"], claim["id"], "Cover began on a renewal; no fraud.")
    service.disposition_flag(people["siu"], claim["id"], flags[0]["id"], "cleared",
                             "SIU found the cover continuous.")
    for f in service.store.get("claim", claim["id"])["fraud"]["flags"][1:]:
        service.disposition_flag(people["adjuster"], claim["id"], f["id"], "cleared", "Fine.")
    assert _pay(service, people["adjuster"], claim, 100_000)["status"] == "pending_approval"


def test_a_payout_never_exceeds_the_outstanding_reserve(service, people, clock):
    claim = _working_claim(service, people, clock)
    with pytest.raises(Invalid) as none:
        _pay(service, people["adjuster"], claim, 1)
    assert none.value.code == "above_reserve"
    service.set_reserve(people["adjuster"], claim["id"], 100_000, "Estimate.")
    _pay(service, people["adjuster"], claim, 60_000, final=False)
    with pytest.raises(Invalid):
        _pay(service, people["adjuster"], claim, 50_000)
    with pytest.raises(Invalid) as below:
        service.set_reserve(people["adjuster"], claim["id"], 10_000, "Lower it.")
    assert below.value.code == "below_committed"


def test_coverage_must_be_confirmed_before_paying_a_claim_that_is_not_clean(service, people,
                                                                            clock):
    from claims_app.coverage import COVERED_CAUSES
    policy = live_policy(service, clock)
    other = next(c for cs in COVERED_CAUSES.values() for c in cs
                 if c not in COVERED_CAUSES[policy["product"]])
    claim = _working_claim(service, people, clock, cause=other)
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Estimate.")
    with pytest.raises(Conflict) as blocked:
        _pay(service, people["adjuster"], claim, 100_000)
    assert "coverage is not confirmed" in str(blocked.value)
    with pytest.raises(Forbidden):
        service.confirm_coverage(people["adjuster"], claim["id"], "I think it is covered")
    service.confirm_coverage(people["senior"], claim["id"], "Endorsement extends the cover.")
    assert _pay(service, people["adjuster"], claim, 100_000)["status"] == "pending_approval"


def test_a_decline_records_the_reason_and_releases_the_reserve(service, people, clock):
    claim = _working_claim(service, people, clock)
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Estimate.")
    with pytest.raises(Invalid):
        service.decline(people["senior"], claim["id"], "because", "A reason code we lack.")
    done = service.decline(people["senior"], claim["id"], "excluded_cause",
                           "Wear and tear is excluded by the policy wording.")
    assert done["state"] == "declined" and done["reserve_minor"] == 0
    assert done["decision"]["reason_code"] == "excluded_cause"
    with pytest.raises(Conflict):
        service.set_reserve(people["adjuster"], claim["id"], 1, "Reopen by reserve.")
