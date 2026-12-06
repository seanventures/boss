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


class _Run:
    """A workflow run with gated steps, its cards bound to steps by capability."""

    def __init__(self, pipeline):
        self.p, self.c_ids = pipeline, []
        h = os.urandom(4).hex()
        self.wid, self.vid, self.id = f"wfd_ack{h}", f"wfv_ack{h}", f"wfr_ack{h}"
        with pipeline.engine.begin() as c:
            c.execute(pipeline.text(
                "INSERT INTO workflow_definitions (id, project_id, workflow_key, name, created_by) "
                "VALUES (:i, :p, :k, 'ack test', 'test')"),
                {"i": self.wid, "p": pipeline.project, "k": f"ack_{h}"})
            c.execute(pipeline.text(
                "INSERT INTO workflow_versions (id, project_id, workflow_definition_id, version, "
                "spec, content_hash, created_by) VALUES (:i, :p, :w, 1, '{}'::jsonb, 'h', 'test')"),
                {"i": self.vid, "p": pipeline.project, "w": self.wid})
            c.execute(pipeline.text(
                "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                "workflow_version_id, actor, status) VALUES (:i, :p, :w, :v, 'ceo', 'running')"),
                {"i": self.id, "p": pipeline.project, "w": self.wid, "v": self.vid})

    def card(self, run_id, *, capability="promote_config", tier=3, status="waiting"):
        """A card on a step of `capability`; returns (decision id, the row transition reads)."""
        p = self.p
        did = f"dec_ack{os.urandom(4).hex()}"
        with p.engine.begin() as c:
            c.execute(p.text(
                "INSERT INTO decisions (id, project_id, question, recommendation, risk_tier) "
                "VALUES (:d, :p, 'Production — config', CAST(:r AS jsonb), :t)"),
                {"d": did, "p": p.project, "t": tier, "r": json.dumps(
                    {"build": {"code_task_run_id": run_id},
                     "action_preview": {"content_hash": "hash-" + did}})})
            c.execute(p.text(
                "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, "
                "step_kind, status, binding_snapshot, decision_id) VALUES (:i, :p, :r, :s, "
                "'capability', :st, CAST(:b AS jsonb), :d)"),
                {"i": f"wsr_{did}", "p": p.project, "r": self.id, "s": f"step_{did}",
                 "st": status, "b": json.dumps({"capability": capability}), "d": did})
            row = dict(c.execute(p.text("SELECT * FROM decisions WHERE id = :d"),
                                 {"d": did}).mappings().one())
        return did, row

    def finish(self, did):
        with self.p.engine.begin() as c:
            c.execute(self.p.text("UPDATE workflow_step_runs SET status = 'succeeded' "
                                  "WHERE decision_id = :d"), {"d": did})

    def close(self):
        with self.p.engine.begin() as c:
            for sql in ("DELETE FROM workflow_step_runs WHERE workflow_run_id = :r",
                        "DELETE FROM workflow_runs WHERE id = :r"):
                c.execute(self.p.text(sql), {"r": self.id})
            c.execute(self.p.text("DELETE FROM workflow_versions WHERE id = :v"), {"v": self.vid})
            c.execute(self.p.text("DELETE FROM workflow_definitions WHERE id = :w"), {"w": self.wid})


def _ack(pipeline, row, *, actor="ben", note="The partner owns line 26 and fixes it next.",
         acknowledge=True):
    with pipeline.engine.begin() as c:
        return qb.record_acknowledgement(c, row, actor=actor, principal_id=f"prn_{actor}",
                                         note=note, acknowledge=acknowledge)


def _approve(pipeline, did, by):
    with pipeline.engine.begin() as c:
        c.execute(pipeline.text("UPDATE decisions SET status = 'approved', approved_by = :a, "
                                "recommendation = recommendation || jsonb_build_object("
                                "'approved_content_hash', recommendation->'action_preview'->>"
                                "'content_hash') WHERE id = :d"), {"a": by, "d": did})


def _refusal(pipeline, run_id, wf=None, gate=None):
    with pipeline.engine.begin() as c:
        return qb.production_refusal(c, code_task_run_id=run_id, workflow_run_id=wf,
                                     approval_decision_id=gate)


@pytestmark_db
def test_the_production_bar_honours_a_person_decides_acknowledgement(pipeline, monkeypatch):
    # The test's workflow run has no spec to read Pass 2 from: Pass 2 is not what is judged here.
    monkeypatch.setattr(qb, "pass_two_needs", lambda *_a, **_k: [])
    run_id, repo = pipeline.build(tag="qb-ack")
    assert pipeline.run(run_id, repo) is None
    assert pipeline.result(run_id)["run"]["status"] == "completed"
    _review(pipeline, run_id, PARTNER)
    said = _refusal(pipeline, run_id)
    assert said and "a person decides" in said and ":26" in said
    wf = _Run(pipeline)
    try:
        # A NOTE WITHOUT acknowledge_findings never acknowledges, whatever it says.
        did, row = wf.card(run_id)
        assert _ack(pipeline, row, acknowledge=None) is None
        assert _ack(pipeline, row, acknowledge=False) is None
        # acknowledge_findings without a reason (or with a surface placeholder) is refused.
        for note in ("  ", "Approved from the console."):
            with pytest.raises(ValueError, match="needs your reason"):
                _ack(pipeline, row, note=note)
        _approve(pipeline, did, "ben")
        assert _refusal(pipeline, run_id, wf.id, did), "a plain note waived the finding"
        wf.finish(did)

        # ANOTHER TIER-3 CARD OF THE SAME RUN (not a deploy step's): nothing is recorded, and
        # an acknowledgement on an earlier deploy card (its step finished) never carries over.
        other, other_row = wf.card(run_id, capability="merge_pr")
        assert _ack(pipeline, other_row) is None
        _approve(pipeline, other, "ben")
        early, early_row = wf.card(run_id)
        assert _ack(pipeline, early_row)
        _approve(pipeline, early, "ben")
        wf.finish(early)
        # A lower-tier deploy card never records one.
        low, low_row = wf.card(run_id, tier=2)
        assert _ack(pipeline, low_row) is None
        wf.finish(low)

        # THE PRODUCTION CARD THAT GATES THIS DEPLOY, acknowledged but not approved yet.
        prod, prod_row = wf.card(run_id)
        assert _refusal(pipeline, run_id, wf.id), "the earlier card's acknowledgement carried over"
        ack = _ack(pipeline, prod_row)
        assert ack and ack["decision_id"] == prod and ack["code_task_run_id"] == run_id
        assert ack["findings"] and ":26" in ack["findings"][0] and ack["actor"] == "ben"
        assert ack["reason"].startswith("The partner owns") and ack["at"]
        assert _refusal(pipeline, run_id, wf.id), "a pending card waived the finding"
        # Approved by someone the acknowledger is not: does not count for their acknowledgement.
        _approve(pipeline, prod, "someone_else")
        assert _refusal(pipeline, run_id, wf.id)
        # Approved with the acknowledger: honoured — found as the deploy step's gate, or named.
        _approve(pipeline, prod, "ben")
        assert _refusal(pipeline, run_id, wf.id) is None
        assert _refusal(pipeline, run_id, None, prod) is None
        # Named as the gate, a tier-3 card that is not a deploy card never answers it.
        assert _refusal(pipeline, run_id, None, other)

        # THE AUDIT TRAIL: who, when, why, which findings, which card and build.
        with pipeline.engine.begin() as c:
            ev = c.execute(pipeline.text(
                "SELECT actor, data FROM events WHERE event_type = :t AND entity_id = :d"),
                {"t": qb.ACK_EVENT, "d": prod}).mappings().all()
        assert len(ev) == 1 and ev[0]["actor"] == "ben"
        data = ev[0]["data"] if isinstance(ev[0]["data"], dict) else json.loads(ev[0]["data"])
        assert data["reason"] == ack["reason"] and data["findings"] == ack["findings"]
        assert data["decision_id"] == prod and data["code_task_run_id"] == run_id

        # A REBUILD is another build, even with the very same findings text.
        assert _refusal(pipeline, "crun_a_rebuild", None, prod) != None  # noqa: E711
        with pipeline.engine.begin() as c:
            assert qb.acknowledged_findings(c, decision_id=prod,
                                            code_task_run_ids=["crun_a_rebuild"]) == set()
            assert qb.acknowledged_findings(c, decision_id=prod, code_task_run_ids=[run_id])

        # A FINDING THAT APPEARED AFTER THE APPROVAL was never shown: it blocks, alone.
        _review(pipeline, run_id, PARTNER, LATER)
        said = _refusal(pipeline, run_id, wf.id)
        assert said and ":30" in said and ":26" not in said
        # A FINDING THE FIX INTRODUCED is never a person-decides finding: it blocks.
        _review(pipeline, run_id, PARTNER, FIX_MAJOR)
        said = _refusal(pipeline, run_id, wf.id)
        assert said and ":12" in said and ":26" not in said
    finally:
        wf.close()
