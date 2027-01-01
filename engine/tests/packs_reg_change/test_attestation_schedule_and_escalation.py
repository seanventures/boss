"""Attestation schedules and escalation (Phase 3, feat/p3-attest).

Periods are calendar-aligned and quarterly by default (the overlay sets it, a control may override);
an attestation opens for the period that has just ended and is due `due_days` later. Escalation
fires each level once, in order: the owner on the due date, the owner's manager (or the fallback
role) after `escalation_manager_days`, the compliance lead after `escalation_lead_days`. A level
with nobody to tell falls through to the lead; nothing is dropped.
"""
from __future__ import annotations

from datetime import date

import pytest

from ._support import ADMIN, LEAD, NOW, OWNER1, REVIEWER, at, item_for, seeded
from reg_attest import schedule
from reg_attest.config import AttestationConfig, ConfigRefused, load


# ---- periods and due dates -------------------------------------------------------------------------

@pytest.mark.parametrize("day,cadence,label,start,end", [
    (date(2026, 11, 3), "quarterly", "2026-Q4", date(2026, 10, 1), date(2026, 12, 31)),
    (date(2026, 1, 1), "quarterly", "2026-Q1", date(2026, 1, 1), date(2026, 3, 31)),
    (date(2026, 2, 28), "monthly", "2026-02", date(2026, 2, 1), date(2026, 2, 28)),
    (date(2028, 2, 10), "monthly", "2028-02", date(2028, 2, 1), date(2028, 2, 29)),
    (date(2026, 7, 1), "semiannual", "2026-H2", date(2026, 7, 1), date(2026, 12, 31)),
    (date(2026, 6, 30), "annual", "2026", date(2026, 1, 1), date(2026, 12, 31)),
])
def test_periods_are_calendar_aligned(day, cadence, label, start, end):
    p = schedule.period_of(day, cadence)
    assert (p.label, p.start, p.end) == (label, start, end)


def test_the_attestable_period_is_the_one_that_just_ended_and_due_dates_follow_the_overlay():
    p = schedule.attestable_period(date(2027, 1, 5), "quarterly")
    assert p.label == "2026-Q4"
    assert schedule.due_date(p, AttestationConfig()) == date(2027, 1, 15)
    assert schedule.due_date(p, load({"rules": {"attestation_due_days": 30}})) == date(2027, 1, 30)
    assert schedule.next_period(p).label == "2027-Q1"
    assert schedule.previous_period(schedule.period_of(date(2026, 1, 9), "quarterly")).label == "2025-Q4"


def test_quarterly_is_the_default_and_the_overlay_sets_the_cadence():
    svc = seeded()
    svc.open_due(NOW)
    assert item_for(svc, "ctl-100").period == "2026-Q4"
    assert item_for(svc, "ctl-500").period == "2026-H2", "a control's own cadence wins"
    monthly = seeded({"rules": {"attestation_cadence": "monthly"}})
    monthly.open_due(NOW)
    assert item_for(monthly, "ctl-100").period == "2026-12"
    assert item_for(monthly, "ctl-500").period == "2026-H2"


def test_opening_is_idempotent_and_skips_unowned_controls():
    svc = seeded(owners=False)
    svc.assign_owner("ctl-100", "owner-1", by=ADMIN, now=NOW)
    assert [a.control_id for a in svc.open_due(NOW)] == ["ctl-100"]
    assert svc.open_due(NOW) == []
    assert sorted(svc.unowned_controls()) == ["ctl-200", "ctl-300", "ctl-500"]
    # next quarter opens the next period, the old one stays
    assert [a.period for a in svc.open_due(at(2027, 4, 2))] == ["2027-Q1"]


def test_overlay_values_are_checked_and_frozen_rules_refused():
    with pytest.raises(ConfigRefused, match="cadence"):
        load({"rules": {"attestation_cadence": "weekly"}})
    with pytest.raises(ConfigRefused, match="ordered"):
        load({"rules": {"escalation_manager_days": 20, "escalation_lead_days": 10}})
    with pytest.raises(ConfigRefused, match="four-eyes"):
        load({"rules": {"attestation_self_review": True}})
    with pytest.raises(ConfigRefused, match="compliance lead"):
        load({"rules": {"escalation_lead_enabled": False}})
    with pytest.raises(ConfigRefused, match="whole number"):
        load({"rules": {"attestation_due_days": True}})
    # other streams' keys pass through untouched
    assert load({"rules": {"gap_threshold": 3}, "branding": {"product_name": "X"}}) == AttestationConfig()


# ---- escalation ------------------------------------------------------------------------------------

def _levels(svc, control_id):
    return [(e.level, e.recipients) for e in item_for(svc, control_id).escalations]


def test_escalation_goes_owner_then_manager_then_lead_each_once():
    svc = seeded()
    svc.open_due(NOW)
    assert svc.run_escalations(NOW) == [], "not due yet"
    sent = svc.run_escalations(at(2027, 1, 15))  # the due date
    assert {(n.recipient_id, n.level) for n in sent if n.attestation_id == item_for(svc, "ctl-100").id} \
        == {("owner-1", 1)}
    assert svc.run_escalations(at(2027, 1, 16)) == [], "each level fires once"
    svc.run_escalations(at(2027, 1, 22))  # 7 days overdue
    svc.run_escalations(at(2027, 1, 29))  # 14 days overdue
    assert _levels(svc, "ctl-100") == [(1, ("owner-1",)), (2, ("manager-1",)), (3, ("lead-1",))]
    assert svc.run_escalations(at(2027, 3, 1)) == []
    kinds = [e.action for e in svc.audit.events(object_id=item_for(svc, "ctl-100").id)]
    assert kinds == ["attestation.opened", "attestation.notified", "attestation.escalated",
                     "attestation.escalated"]


def test_a_late_first_run_fires_every_missed_level_in_order():
    svc = seeded()
    svc.open_due(NOW)
    svc.run_escalations(at(2027, 2, 20))
    assert [lvl for lvl, _ in _levels(svc, "ctl-100")] == [1, 2, 3]


def test_no_manager_goes_to_the_fallback_role_and_nobody_falls_through_to_the_lead():
    svc = seeded()
    svc.open_due(NOW)
    svc.run_escalations(at(2027, 1, 23))
    # ctl-500 is semiannual (2026-H2, due 2027-01-15); owner-3 has no manager
    assert _levels(svc, "ctl-500")[1] == (2, ("manager-2",))
    bare = seeded({"roles": {"owner_manager_fallback_role": "nobody_holds_this"}})
    bare.open_due(NOW)
    bare.run_escalations(at(2027, 1, 23))
    assert _levels(bare, "ctl-500")[1] == (2, ("lead-1",))


def test_an_attested_control_stops_escalating_and_pending_review_chases_the_checker():
    svc = seeded()
    svc.open_due(NOW)
    att = item_for(svc, "ctl-100")  # not high risk: no maker-checker by default
    svc.submit(att.id, statement="Reviewed the map.", evidence_links=["ev-100-a"], signer=OWNER1,
               now=at(2027, 1, 10))
    hi = item_for(svc, "ctl-300")  # high risk: maker-checker
    svc.submit(hi.id, statement="Yearly test ran.", evidence_links=["ev-300-a"], signer=OWNER1,
               now=at(2027, 1, 10))
    svc.run_escalations(at(2027, 1, 15))
    assert _levels(svc, "ctl-100") == []
    assert _levels(svc, "ctl-300")[0][1] == ("reviewer-1", "owner-2"), \
        "waiting on review: the checkers hear, not the owner who already signed"
    svc.review(hi.id, checker=REVIEWER, approve=True, note="", now=at(2027, 1, 16))
    svc.run_escalations(at(2027, 2, 20))
    assert len(_levels(svc, "ctl-300")) == 1


def test_the_inbox_shows_what_each_person_must_do():
    svc = seeded()
    svc.open_due(NOW)
    hi = item_for(svc, "ctl-300")
    svc.submit(hi.id, statement="Done.", evidence_links=["ev-300-a"], signer=OWNER1, now=NOW)
    mine = {(r["why"], r["attestation"]["control_id"]) for r in svc.inbox(OWNER1)}
    assert mine == {("attest", "ctl-100")}
    assert {(r["why"], r["attestation"]["control_id"]) for r in svc.inbox(REVIEWER)} == {("review", "ctl-300")}
    svc.run_escalations(at(2027, 1, 30))
    assert {r["why"] for r in svc.inbox(LEAD)} == {"escalated"}
