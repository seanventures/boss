"""The signer, maker-checker and the audit trail (Phase 3, feat/p3-attest).

Only the assigned owner signs; a statement and the overlay's minimum evidence are required, and
evidence is an evidence id of the control, an https:// link or a boss:// reference. The signature
digest covers the statement, the evidence, the control, the period, the signer and the time. The
checker is never the signer. Every action, refusals too, is one event in a hash chain that breaks
on any change.
"""
from __future__ import annotations

import dataclasses

import pytest

from ._support import ADMIN, NOW, OWNER1, OWNER2, REVIEWER, at, item_for, seeded
from reg_attest.attestation import Actor, AttestationRefused, payload_digest
from reg_attest.audit import AuditLog, EVENTS, verify_events


def _open(overlay=None):
    svc = seeded(overlay)
    svc.open_due(NOW)
    return svc


def _refused(code, fn, *a, **kw):
    with pytest.raises(AttestationRefused) as info:
        fn(*a, **kw)
    assert info.value.code == code, info.value.message
    return info.value


def test_only_the_owner_signs_and_the_digest_covers_what_was_signed():
    svc = _open()
    att = item_for(svc, "ctl-100")
    _refused("not_owner", svc.submit, att.id, statement="x", evidence_links=["ev-100-a"],
             signer=OWNER2, now=NOW)
    done = svc.submit(att.id, statement="  Reviewed the Q4 map.  ",
                      evidence_links=["ev-100-a", "https://evidence.example/q4", "ev-100-a"],
                      signer=OWNER1, now=NOW)
    assert done.status == "attested" and done.signer_id == "owner-1"
    assert done.statement == "Reviewed the Q4 map."
    assert done.evidence_links == ("ev-100-a", "https://evidence.example/q4"), "deduplicated, in order"
    assert done.payload_sha256 == payload_digest(
        control_id="ctl-100", period="2026-Q4", statement="Reviewed the Q4 map.",
        evidence_links=list(done.evidence_links), signer_id="owner-1", signed_at=NOW.isoformat())
    other = payload_digest(control_id="ctl-100", period="2026-Q4", statement="Reviewed the Q4 map!",
                           evidence_links=list(done.evidence_links), signer_id="owner-1",
                           signed_at=NOW.isoformat())
    assert other != done.payload_sha256
    _refused("not_open", svc.submit, att.id, statement="again", evidence_links=["ev-100-a"],
             signer=OWNER1, now=NOW)


@pytest.mark.parametrize("links,code", [
    ([], "needs_evidence"),
    (["javascript:alert(1)"], "bad_evidence_link"),
    (["http://plain.example/x"], "bad_evidence_link"),
    (["file:///etc/passwd"], "bad_evidence_link"),
    (["ev-300-a"], "bad_evidence_link"),  # another control's evidence id
])
def test_evidence_is_required_and_must_be_a_safe_reference(links, code):
    svc = _open()
    att = item_for(svc, "ctl-100")
    _refused(code, svc.submit, att.id, statement="ok", evidence_links=links, signer=OWNER1, now=NOW)


def test_a_statement_is_always_required_and_min_evidence_follows_the_overlay():
    svc = _open({"rules": {"attestation_min_evidence": 0}})
    att = item_for(svc, "ctl-100")
    _refused("no_statement", svc.submit, att.id, statement="   ", evidence_links=[], signer=OWNER1,
             now=NOW)
    assert svc.submit(att.id, statement="Nothing changed.", evidence_links=[], signer=OWNER1,
                      now=NOW).status == "attested"


def test_maker_checker_follows_the_overlay_scope():
    by_default = _open()
    assert not item_for(by_default, "ctl-100").maker_checker
    assert item_for(by_default, "ctl-200").maker_checker, "high-risk controls get four eyes"
    everything = _open({"rules": {"attestation_maker_checker": "all"}})
    assert all(a.maker_checker for a in everything.all())
    nothing = _open({"rules": {"attestation_maker_checker": "none"}})
    assert not any(a.maker_checker for a in nothing.all())


def test_the_checker_is_never_the_signer_and_holds_the_role():
    svc = _open()
    att = item_for(svc, "ctl-200")  # owner-2 owns it AND holds the reviewer role
    svc.submit(att.id, statement="Tolerances approved.", evidence_links=["ev-200-a"], signer=OWNER2,
               now=NOW)
    _refused("four_eyes", svc.review, att.id, checker=OWNER2, approve=True, note="", now=NOW)
    _refused("not_checker", svc.review, att.id, checker=OWNER1, approve=True, note="", now=NOW)
    _refused("needs_reason", svc.review, att.id, checker=REVIEWER, approve=False, note="", now=NOW)
    back = svc.review(att.id, checker=REVIEWER, approve=False, note="Attach the minutes' annex.",
                      now=at(2027, 1, 6))
    assert back.status == "returned" and back.checker_id == "reviewer-1"
    again = svc.submit(att.id, statement="Tolerances approved; annex attached.",
                       evidence_links=["ev-200-a", "boss://evidence/annex-1"], signer=OWNER2,
                       now=at(2027, 1, 7))
    assert again.status == "pending_review" and again.checker_id is None
    ok = svc.review(att.id, checker=REVIEWER, approve=True, note="", now=at(2027, 1, 8))
    assert ok.status == "attested"
    assert (ok.signer_id, ok.checker_id) == ("owner-2", "reviewer-1")


def test_only_admin_or_lead_assigns_owners_and_an_open_attestation_follows_the_new_owner():
    svc = _open()
    _refused("not_allowed", svc.assign_owner, "ctl-100", "owner-2", by=OWNER1, now=NOW)
    _refused("unknown_control", svc.assign_owner, "ctl-999", "owner-2", by=ADMIN, now=NOW)
    svc.assign_owner("ctl-100", "owner-2", by=ADMIN, now=NOW)
    assert item_for(svc, "ctl-100").owner_id == "owner-2"


def test_every_action_is_audited_in_one_chain_refusals_included():
    svc = _open()
    att = item_for(svc, "ctl-200")
    with pytest.raises(AttestationRefused):
        svc.submit(att.id, statement="x", evidence_links=["ev-200-a"], signer=OWNER1, now=NOW)
    svc.submit(att.id, statement="ok", evidence_links=["ev-200-a"], signer=OWNER2, now=NOW)
    svc.review(att.id, checker=REVIEWER, approve=True, note="", now=NOW)
    trail = svc.audit.events(object_id=att.id)
    assert [e.action for e in trail] == ["attestation.opened", "attestation.refused",
                                         "attestation.submitted", "attestation.approved"]
    assert trail[1].details["code"] == "not_owner" and trail[1].actor_id == "owner-1"
    assert trail[2].actor_id == "owner-2" and trail[3].actor_id == "reviewer-1"
    assert trail[3].details["payload_sha256"] == trail[2].details["payload_sha256"]
    assert all(e.action in EVENTS for e in svc.audit.events())
    assert verify_events(svc.audit.as_dicts())["ok"]


def test_the_chain_breaks_on_any_change_drop_or_reorder():
    svc = _open()
    events = svc.audit.as_dicts()
    assert len(events) >= 6 and verify_events(events)["ok"]
    changed = [dict(e) for e in events]
    changed[2]["details"] = dict(changed[2]["details"], owner_id="someone-else")
    assert not verify_events(changed)["ok"]
    assert not verify_events(events[:2] + events[3:])["ok"]
    assert not verify_events([events[1], events[0]] + events[2:])["ok"]
    rehashed = [dict(e) for e in events]
    rehashed[0]["actor_id"] = "intruder"
    assert "hash does not re-compute" in verify_events(rehashed)["errors"][0]


def test_the_log_refuses_unknown_actions_and_anonymous_actors():
    log = AuditLog()
    with pytest.raises(ValueError):
        log.emit("attestation.deleted", actor_id="a", object_type="x", object_id="1", at=NOW)
    with pytest.raises(ValueError):
        log.emit("attestation.opened", actor_id="", object_type="x", object_id="1", at=NOW)


def test_an_actor_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Actor("a").id = "b"  # type: ignore[misc]
