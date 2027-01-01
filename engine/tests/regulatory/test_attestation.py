"""Attestation: periods, due/overdue, escalation, exception closure (no network, no model)."""
from datetime import date, datetime, timezone

import pytest

from boss_engine.services.regulatory.attest import (
    AttestationError, EscalationPolicy, Outcome, SelfClosureRefused, period_for, periods_between,
)
from boss_engine.services.regulatory.attest.schedule import due_at
from boss_engine.services.regulatory.attest.synthetic import build_service


def at(y, m, d):
    return datetime(y, m, d, tzinfo=timezone.utc)


@pytest.mark.parametrize("freq,on,key,end", [
    ("daily", date(2027, 3, 5), "2027-03-05", date(2027, 3, 5)),
    ("weekly", date(2027, 1, 1), "2026-W53", date(2027, 1, 3)),
    ("monthly", date(2027, 2, 10), "2027-02", date(2027, 2, 28)),
    ("quarterly", date(2027, 5, 1), "2027-Q2", date(2027, 6, 30)),
    ("semiannual", date(2027, 8, 1), "2027-H2", date(2027, 12, 31)),
    ("annual", date(2027, 8, 1), "2027", date(2027, 12, 31)),
])
def test_periods(freq, on, key, end):
    p = period_for(freq, on)
    assert (p.key, p.end) == (key, end) and p.start <= on <= p.end
    assert due_at(p, 10) == date.fromordinal(end.toordinal() + 10)


def test_periods_between_is_contiguous():
    ps = periods_between("monthly", date(2026, 11, 15), date(2027, 2, 2))
    assert [p.key for p in ps] == ["2026-11", "2026-12", "2027-01", "2027-02"]


def test_unknown_frequency_refused():
    with pytest.raises(ValueError):
        period_for("hourly", date(2027, 1, 1))


def test_policy_levels_and_validation():
    pol = EscalationPolicy(owner_days=1, manager_days=7, head_days=14)
    assert [pol.level_for(d) for d in (0, 1, 6, 7, 13, 14, 30)] == [None, 0, 0, 1, 1, 2, 2]
    with pytest.raises(ValueError):
        EscalationPolicy(owner_days=5, manager_days=3, head_days=9)


def test_due_and_overdue_detection():
    svc, _, _ = build_service(at(2027, 1, 1))
    items = {(i.control_id, i.period): i for i in svc.due_items()}
    # Q4 2026 ended 2026-12-31, due 2027-01-10: pending on Jan 1
    assert items[("CTL-001", "2026-Q4")].status == "pending"
    # October 2026 monthly ended Oct 31, due Nov 10: overdue 52 days
    assert items[("CTL-002", "2026-10")].status == "overdue"
    assert items[("CTL-002", "2026-10")].days_overdue == 52
    assert all(i.status == "overdue" for i in svc.overdue())
    assert ("CTL-003", "2026") not in items or items[("CTL-003", "2026")].status == "pending"


def test_attesting_clears_the_period_and_is_audited():
    svc, store, ports = build_service(at(2027, 1, 1))
    svc.attest(control_id="CTL-002", period="2026-10", attester="owner.beta",
               statement="Operated as designed", outcome="attested", evidence_refs=["ev-1"])
    assert ("CTL-002", "2026-10") not in {(i.control_id, i.period) for i in svc.due_items()}
    assert ports.events[-1]["event_type"] == "regulatory.attestation.recorded"
    assert "statement" not in str(ports.events[-1]["details"])
    with pytest.raises(AttestationError) as e:
        svc.attest(control_id="CTL-002", period="2026-10", attester="owner.beta",
                   statement="again", outcome="attested", evidence_refs=["ev-1"])
    assert e.value.code == "duplicate"


@pytest.mark.parametrize("kw,code", [
    ({"statement": "  "}, "statement_required"),
    ({"evidence_refs": []}, "evidence_required"),
    ({"control_id": "CTL-999"}, "unknown_control"),
])
def test_refused_attestations(kw, code):
    svc, _, _ = build_service()
    args = dict(control_id="CTL-002", period="2026-10", attester="owner.beta", statement="ok",
                outcome="attested", evidence_refs=["ev-1"])
    args.update(kw)
    with pytest.raises(AttestationError) as e:
        svc.attest(**args)
    assert e.value.code == code


def test_exception_opens_task_and_notice_and_stays_open_until_closed_by_someone_else():
    svc, store, ports = build_service(at(2027, 1, 1))
    exc = svc.attest(control_id="CTL-002", period="2026-10", attester="owner.beta",
                     statement="Tuning lapsed", outcome=Outcome.EXCEPTION)
    assert ports.tasks and ports.tasks[0]["assignee"] == "owner.beta"
    assert ports.messages[-1]["recipient"] == "role:compliance-head"
    # an open exception does not satisfy the period
    assert ("CTL-002", "2026-10") in {(i.control_id, i.period) for i in svc.overdue()}
    with pytest.raises(SelfClosureRefused):
        svc.attest(control_id="CTL-002", period="2026-10", attester="owner.beta",
                   statement="fixed", outcome="attested", evidence_refs=["ev-2"], closes=exc.id)
    closure = svc.attest(control_id="CTL-002", period="2026-10", attester="reviewer.delta",
                         statement="Verified fix", outcome="attested", evidence_refs=["ev-2"],
                         closes=exc.id)
    assert closure.closes == exc.id
    assert ports.events[-1]["event_type"] == "regulatory.attestation.exception_closed"
    assert ("CTL-002", "2026-10") not in {(i.control_id, i.period) for i in svc.overdue()}
    with pytest.raises(AttestationError) as e:
        svc.attest(control_id="CTL-002", period="2026-10", attester="reviewer.echo",
                   statement="again", outcome="attested", evidence_refs=["x"], closes=exc.id)
    assert e.value.code == "already_closed"


def test_escalation_owner_then_manager_then_head_once():
    svc, _, ports = build_service(at(2027, 1, 1))
    # CTL-002 Oct 2026: due Nov 10; on Nov 12 it is 2 days overdue -> owner only
    svc.clock = lambda: at(2026, 11, 12)
    svc.first_period_start = date(2026, 10, 1)
    fired = [e for e in svc.sweep() if e.control_id == "CTL-002"]
    assert [(e.level, e.recipient) for e in fired] == [(0, "owner.beta")]
    # 8 days overdue -> manager role added, owner not repeated
    fired = [e for e in svc.sweep(at(2026, 11, 18)) if e.control_id == "CTL-002"]
    assert [(e.level, e.recipient) for e in fired] == [(1, "role:risk-manager")]
    # 15 days -> head role, with a task; a re-sweep is silent
    fired = [e for e in svc.sweep(at(2026, 11, 25)) if e.control_id == "CTL-002"]
    assert [(e.level, e.recipient) for e in fired] == [(2, "role:compliance-head")]
    assert svc.sweep(at(2026, 11, 25)) == []
    assert any(t["assignee"] == "role:compliance-head" for t in ports.tasks)
    kinds = {ev["event_type"] for ev in ports.events}
    assert "regulatory.attestation.escalated" in kinds


def test_a_late_first_sweep_still_tells_every_level():
    svc, _, ports = build_service(at(2027, 1, 1))
    fired = [e for e in svc.sweep() if e.control_id == "CTL-002" and e.period == "2026-10"]
    assert sorted(e.level for e in fired) == [0, 1, 2]


def test_attesting_stops_escalation():
    svc, _, ports = build_service(at(2027, 1, 1))
    svc.attest(control_id="CTL-002", period="2026-10", attester="owner.beta", statement="ok",
               outcome="attested", evidence_refs=["e"])
    assert not [e for e in svc.sweep() if (e.control_id, e.period) == ("CTL-002", "2026-10")]
