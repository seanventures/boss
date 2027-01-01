"""Exceptions: the owner attests that a control did NOT operate as designed (Phase 3, feat/p3-attest;
the behaviour ported from the duplicate stream PR #686). An exception never satisfies the period,
the compliance lead hears at once, it keeps escalating, and only someone else holding the checker
or lead role closes it, with the evidence of the fix. Each step is audited."""
from __future__ import annotations

import pytest

from ._support import LEAD, NOW, OWNER1, OWNER3, REVIEWER, at, item_for, seeded
from reg_attest import report
from reg_attest.attestation import Actor, AttestationRefused


def _raised():
    svc = seeded()
    svc.open_due(NOW)
    att = item_for(svc, "ctl-500")
    svc.submit(att.id, statement="Retention job failed for two weeks in November.",
               evidence_links=[], signer=OWNER3, now=NOW, outcome="exception")
    return svc, att.id


def test_an_exception_needs_no_evidence_and_tells_the_lead_at_once():
    svc, aid = _raised()
    item = svc.get(aid)
    assert item.status == "exception" and item.exception_raised_by == "owner-3"
    assert [(n.recipient_id, n.attestation_id) for n in svc.notifier.sent] == [("lead-1", aid)]
    assert [e.action for e in svc.audit.events(object_id=aid)][-2:] == [
        "attestation.submitted", "attestation.exception_raised"]


def test_an_exception_is_not_attested_in_the_report_and_keeps_escalating():
    svc, aid = _raised()
    rep = report.build_report(svc.register, svc, now=NOW)
    row = next(r for r in rep["rows"] if r["obligation"]["id"] == "obl-005")
    assert row["status"] == "exception"
    assert rep["completeness"]["controls_with_open_exception"] == ["ctl-500"]
    svc.run_escalations(at(2027, 1, 30))
    assert [e.level for e in svc.get(aid).escalations] == [1, 2, 3]


def test_only_someone_else_with_the_role_closes_it_with_evidence():
    svc, aid = _raised()
    with pytest.raises(AttestationRefused) as e:
        svc.close_exception(aid, closer=Actor("owner-3", frozenset({"compliance_reviewer"})),
                            note="fixed", evidence_links=["ev-500-a"], now=NOW)
    assert e.value.code == "self_closure"
    with pytest.raises(AttestationRefused) as e:
        svc.close_exception(aid, closer=OWNER1, note="fixed", evidence_links=["ev-500-a"], now=NOW)
    assert e.value.code == "not_checker"
    with pytest.raises(AttestationRefused) as e:
        svc.close_exception(aid, closer=REVIEWER, note="fixed", evidence_links=[], now=NOW)
    assert e.value.code == "needs_evidence"
    assert [r["why"] for r in svc.inbox(LEAD)] == ["close_exception"]
    done = svc.close_exception(aid, closer=LEAD, note="Job re-run; backlog retained.",
                               evidence_links=["boss://builds/crun_synthetic0002"], now=at(2027, 1, 9))
    assert done.status == "attested" and done.exception_closed_by == "lead-1"
    assert done.outcome == "exception", "the history keeps that the period had an exception"
    with pytest.raises(AttestationRefused) as e:
        svc.close_exception(aid, closer=REVIEWER, note="again", evidence_links=["ev-500-a"], now=NOW)
    assert e.value.code == "not_an_exception"
    rep = report.build_report(svc.register, svc, now=at(2027, 1, 9))
    ctl = next(c for r in rep["rows"] for c in r["controls"] if c["control"]["id"] == "ctl-500")
    assert ctl["status"] == "attested" and ctl["attestation_history"][0]["exception_closed_by"] == "lead-1"


def test_an_unknown_outcome_is_refused():
    svc = seeded()
    svc.open_due(NOW)
    with pytest.raises(AttestationRefused) as e:
        svc.submit(item_for(svc, "ctl-100").id, statement="x", evidence_links=["ev-100-a"],
                   signer=OWNER1, now=NOW, outcome="partially")
    assert e.value.code == "bad_outcome"
