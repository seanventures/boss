"""A PERSON DECIDES THE PARTNER'S FINDINGS (Demo video 2: both approvers approved the production
card, one acknowledging an open "[in the partner's file ... a person decides]" MAJOR with a note,
and the production bar still refused and the run deadlettered).

The production bar honours that decision for EXACTLY the findings the approver acknowledged, with
a reason, on an approved production-tier card (quality_bar.record_acknowledgement /
acknowledged_findings). It still refuses: a finding nobody acknowledged (one that appeared after
the approval), an acknowledgement without a reason, a card that is not approved (the second of two
people has not approved), a lower-tier card, and anything that is not a "person decides" finding.
"""
from __future__ import annotations

import json
import os

import pytest

from boss_engine.services import quality_bar as qb
from boss_engine.services.remediation_review import PARTNERS_LINE

TARGET = "config/tenants/lumen-pay.yaml"
PARTNER = f"FINDING: MAJOR {TARGET}:26 — {PARTNERS_LINE} wildcard origin kept from the partner"
LATER = f"FINDING: MAJOR {TARGET}:30 — {PARTNERS_LINE} the partner's retry header is unbounded"
FIX_MAJOR = f"FINDING: MAJOR {TARGET}:12 — the fix renamed the tenant key"
ALL_SEATS = ["code_review_passed", "security_clean", "consistent", "acceptance_met"]


def test_only_partner_line_findings_are_a_person_decides():
    needs = qb.production_needs(
        {"review_summary": "VERDICT: SURVIVED\n" + "\n".join((PARTNER, FIX_MAJOR))}, [], ALL_SEATS)
    assert len(needs) == 2
    assert qb.person_decides(needs) == [n for n in needs if "26" in n]
    assert qb.person_decides(["Gate 'security_clean' (Security) failed."]) == []


# ── on the database ─────────────────────────────────────────────────────────────────────────────

pytestmark_db = pytest.mark.skipif(not os.environ.get("BOSS_TEST_DATABASE_URL"),
                                   reason="needs the bench database (BOSS_TEST_DATABASE_URL)")

if os.environ.get("BOSS_TEST_DATABASE_URL"):
    from .test_the_pipeline_runs_end_to_end import FIXTURE, pipeline  # noqa: F401


def _review(pipeline, run_id, *lines):
    with pipeline.engine.begin() as c:
        c.execute(pipeline.text(
            "UPDATE quality_gates SET evidence = jsonb_set(evidence, '{review_summary}', "
            "to_jsonb(CAST(:s AS TEXT))) WHERE code_task_run_id = :r"),
            {"s": "VERDICT: SURVIVED\n" + "\n".join(lines), "r": run_id})


def _card(pipeline, run_id, *, tier=3):
    did = f"dec_ack{os.urandom(4).hex()}"
    with pipeline.engine.begin() as c:
        c.execute(pipeline.text(
            "INSERT INTO decisions (id, project_id, question, recommendation, risk_tier) "
            "VALUES (:d, :p, 'Production — config', CAST(:r AS jsonb), :t)"),
            {"d": did, "p": pipeline.project, "t": tier,
             "r": json.dumps({"build": {"code_task_run_id": run_id}})})
        return did, dict(c.execute(pipeline.text("SELECT * FROM decisions WHERE id = :d"),
                                   {"d": did}).mappings().one())


def _approve(pipeline, did, by):
    with pipeline.engine.begin() as c:
        c.execute(pipeline.text("UPDATE decisions SET status = 'approved', approved_by = :a "
                                "WHERE id = :d"), {"a": by, "d": did})


def _refusal(pipeline, run_id):
    with pipeline.engine.begin() as c:
        return qb.production_refusal(c, code_task_run_id=run_id)


@pytestmark_db
def test_the_production_bar_honours_a_person_decides_acknowledgement(pipeline):
    run_id, repo = pipeline.build(tag="qb-ack")
    assert pipeline.run(run_id, repo) is None
    assert pipeline.result(run_id)["run"]["status"] == "completed"
    _review(pipeline, run_id, PARTNER)
    said = _refusal(pipeline, run_id)
    assert said and "a person decides" in said and ":26" in said

    # NO REASON: nothing is recorded; ticking the acknowledgement without one is refused.
    did, row = _card(pipeline, run_id)
    with pipeline.engine.begin() as c:
        assert qb.record_acknowledgement(c, row, actor="ana", principal_id=None,
                                         note="Approved from the console.", acknowledge=None) is None
        with pytest.raises(ValueError, match="needs your reason"):
            qb.record_acknowledgement(c, row, actor="ana", principal_id=None, note="  ",
                                      acknowledge=True)
        # acknowledge=False never acknowledges, whatever the note says
        assert qb.record_acknowledgement(c, row, actor="ana", principal_id=None,
                                         note="fine by me", acknowledge=False) is None
    _approve(pipeline, did, "ana")
    assert _refusal(pipeline, run_id), "an approval without a reason waived the finding"

    # A LOWER-TIER CARD's note never answers the production bar.
    low, low_row = _card(pipeline, run_id, tier=2)
    with pipeline.engine.begin() as c:
        assert qb.record_acknowledgement(c, low_row, actor="ana", principal_id=None,
                                         note="ship it", acknowledge=True) is None
    _approve(pipeline, low, "ana")
    assert _refusal(pipeline, run_id)

    # ACKNOWLEDGED WITH A REASON, BUT THE CARD IS NOT APPROVED YET (the second person has not):
    # still refused.
    did, row = _card(pipeline, run_id)
    with pipeline.engine.begin() as c:
        ack = qb.record_acknowledgement(
            c, row, actor="ben", principal_id="prn_ben", acknowledge=True,
            note="The partner owns line 26 and fixes it in their next revision.")
    assert ack and ack["findings"] and ":26" in ack["findings"][0]
    assert ack["reason"].startswith("The partner owns") and ack["at"] and ack["actor"] == "ben"
    assert _refusal(pipeline, run_id), "a pending card waived the finding"

    # AN APPROVAL THE ACKNOWLEDGER IS NOT PART OF does not count for their acknowledgement.
    _approve(pipeline, did, "someone_else")
    assert _refusal(pipeline, run_id)

    # APPROVED, the acknowledger among the approvers: the bar honours exactly that finding.
    _approve(pipeline, did, "ben")
    assert _refusal(pipeline, run_id) is None

    # THE AUDIT TRAIL: who, when, why, which findings — on the card and as an event.
    with pipeline.engine.begin() as c:
        rec = c.execute(pipeline.text("SELECT recommendation FROM decisions WHERE id = :d"),
                        {"d": did}).scalar()
        ev = c.execute(pipeline.text(
            "SELECT actor, data FROM events WHERE event_type = :t AND entity_id = :d"),
            {"t": qb.ACK_EVENT, "d": did}).mappings().all()
    rec = rec if isinstance(rec, dict) else json.loads(rec)
    assert rec[qb.ACK_KEY][0]["findings"] == ack["findings"]
    assert len(ev) == 1 and ev[0]["actor"] == "ben"
    data = ev[0]["data"] if isinstance(ev[0]["data"], dict) else json.loads(ev[0]["data"])
    assert data["reason"] == ack["reason"] and data["findings"] == ack["findings"]
    assert data["decision_id"] == did and data["code_task_run_id"] == run_id

    # A FINDING THAT APPEARED AFTER THE APPROVAL was never shown: it blocks, alone.
    _review(pipeline, run_id, PARTNER, LATER)
    said = _refusal(pipeline, run_id)
    assert said and ":30" in said and ":26" not in said

    # A FINDING THE FIX INTRODUCED is never a person-decides finding: it blocks.
    _review(pipeline, run_id, PARTNER, FIX_MAJOR)
    said = _refusal(pipeline, run_id)
    assert said and ":12" in said and ":26" not in said
