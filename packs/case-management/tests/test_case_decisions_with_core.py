"""case-decisions wired into case-core's CaseCore (integration.py): the limits policy drives the
state machine's routing, the Decision record follows every approval, the SAR draft is generated
at sar_drafting and gated on mark_ready / record_filing / withdraw, and every closure builds a
signed evidence pack that verifies offline (J1, AT-12, AT-15, AT-16, AT-17, AT-18)."""
from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from case_mgmt_support import add_customer, ingest_one, make_core

from case_mgmt import TransitionRefused
from case_mgmt.model import Transaction as CoreTxn

from case_decisions import evidence as ev
from case_decisions.integration import DecisionsStream
from case_decisions.limits import LimitsPolicy

SIGNER = ev.Ed25519Signer.generate(kid="evid-core-test")


def _stream(overlay=None, mirror=None):
    core = make_core(overlay)
    return core, DecisionsStream.install(core, signer=SIGNER, mirror=mirror)


def _pending(core, *, outcome="no_action", reason="NA-NO-CONCERN", exposure="5000", kyc="low",
             raw=10, typ="TYP-KYC-REFRESH"):
    add_customer(core, "CUST-A", kyc=kyc)
    a = ingest_one(core, ref="R-case", amount=exposure, raw=raw, typologies=typ)
    for i, txn in enumerate(a.flagged_txn_ids):
        core._save(CoreTxn(txn_id=txn, account_id="ACC-A-01", amount=Decimal("2500"),
                           booked_at=datetime(2026, 12, 20 + i, 9, tzinfo=timezone.utc),
                           counterparty_id=f"CP-000{i + 1}", country="US"), core.actor("system"))
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    a = core.transition_alert(a.alert_id, "promote", inv)
    core.add_attachment(inv, filename="statement.txt", content=b"synthetic statement\n",
                        mime="text/plain", case_id=a.case_id)
    core.transition_case(a.case_id, "start", inv)
    core.transition_case(a.case_id, "propose", inv, {"outcome": outcome, "reason_code": reason})
    return a.case_id


def test_the_stream_installs_its_policy_and_the_routing_is_the_same():
    core, stream = _stream()
    assert isinstance(core.policy, LimitsPolicy)
    case_id = _pending(core)
    d = stream.decision(case_id)
    assert d.state == "proposed" and d.maker_id == "investigator-1"
    assert list(d.chain) == core.case(case_id).approval_chain
    assert core.case(case_id).decision_id == d.decision_id


def test_the_decision_record_follows_the_approvals_and_a_closure_builds_a_verified_pack():
    core, stream = _stream()
    case_id = _pending(core)
    case = core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert case.state == "closed"
    d = stream.decision(case_id)
    assert d.state == "approved" and [a.approver_id for a in d.approvals] == ["checker-1"]
    assert d.satisfied == ("checker",)
    packs = stream.evidence_packs(case_id)
    assert [p["version"] for p in packs] == [1]
    assert core.case(case_id).evidence_pack_ids == [packs[0]["pack_id"]]
    blob = stream.evidence_pack_zip(case_id)
    report = ev.verify_pack(blob)
    assert report["verdict"] == "valid", report["errors"]
    doc = json.loads(zipfile.ZipFile(io.BytesIO(blob)).read("evidence.json"))
    assert doc["decisions"][0]["maker_id"] == "investigator-1"
    assert doc["attachments"][0]["filename"] == "statement.txt"
    assert [t["to"] for t in doc["timeline"]][-1] == "closed"
    assert "display_name" not in doc["subject_profile"]          # P fields never in the profile
    actions = [e["action"] for e in core.audit_log(case_id)]
    assert "evidence_pack.built" in actions
    assert core.verify_audit_chain()["valid"]


def test_at15_the_sar_path_through_the_core():
    core, stream = _stream()
    case_id = _pending(core, outcome="sar_filed", reason="TP-SAR")
    mlro = core.actor("mlro-1")
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    case = core.transition_case(case_id, "approve", mlro)
    assert case.state == "sar_drafting"
    sar = stream.sar_for(case_id, mlro)
    assert sar.state == "draft" and case.sar_id == sar.sar_id
    assert sar.fields["case_reference"] == case_id and sar.fields["amount"] == "5000"
    # mark_ready is refused while a required field is empty, then allowed
    stream.edit_sar(case_id, mlro, {"narrative": ""})
    with pytest.raises(TransitionRefused) as err:
        core.transition_case(case_id, "mark_ready", mlro)
    assert "narrative" in err.value.reason
    stream.edit_sar(case_id, mlro, {"narrative": "Customer A fanned out 5,000 USD [1]."})
    core.transition_case(case_id, "mark_ready", mlro)
    # no filing before the file is exported
    with pytest.raises(TransitionRefused):
        core.transition_case(case_id, "record_filing", mlro,
                             {"external_ref": "TEST-REF-001", "filed_at": "2026-12-30"})
    body, pdf = stream.export_sar(case_id, mlro)
    assert json.loads(body)["format"] == "generic-sar-v1" and pdf.startswith(b"%PDF")
    core.transition_case(case_id, "record_filing", mlro,
                         {"external_ref": "TEST-REF-001", "filed_at": "2026-12-30"})
    case = core.transition_case(case_id, "close", mlro)
    assert case.state == "closed"
    sar = stream.sar_for(case_id, mlro)
    assert (sar.state, sar.external_ref, sar.filed_by) == ("filed", "TEST-REF-001", "mlro-1")
    blob = stream.evidence_pack_zip(case_id)
    assert ev.verify_pack(blob)["verdict"] == "valid"
    doc = json.loads(zipfile.ZipFile(io.BytesIO(blob)).read("evidence.json"))
    assert doc["sar"]["external_ref"] == "TEST-REF-001"
    assert [(a["tier"], a["approver_id"]) for a in doc["decisions"][-1]["approvals"]] == \
        [("checker", "checker-1"), ("mlro", "mlro-1")]
    order = [e["action"] for e in core.audit_log(case_id)]
    for earlier, later in [("decision.proposed", "decision.routed_next_tier"),
                           ("decision.approved", "sar.drafted"), ("sar.drafted", "sar.edited"),
                           ("sar.marked_ready", "sar.exported"),
                           ("sar.exported", "sar.filing_recorded"),
                           ("sar.filing_recorded", "evidence_pack.built")]:
        assert order.index(earlier) < order.index(later), (earlier, later)
    assert core.verify_audit_chain()["valid"]


def test_at16_the_sar_answers_404_to_anyone_outside_the_circle():
    core, stream = _stream()
    case_id = _pending(core, outcome="sar_filed", reason="TP-SAR")
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    core.transition_case(case_id, "approve", core.actor("mlro-1"))
    for who in ("analyst-2", "checker-2", "qa-1"):
        with pytest.raises(TransitionRefused) as err:
            stream.sar_for(case_id, core.actor(who))
        assert err.value.status == 404
    with pytest.raises(TransitionRefused) as err:
        stream.edit_sar(case_id, core.actor("analyst-2"), {"narrative": "x"})
    assert err.value.status == 404
    assert stream.sar_for(case_id, core.actor("auditor-1")).state == "draft"


def test_a_sar_withdrawal_needs_a_second_mlro():
    core, stream = _stream()
    core.upsert_user("mlro-2", display_name="MLRO 2", roles=("mlro",))
    case_id = _pending(core, outcome="sar_filed", reason="TP-SAR")
    mlro, mlro2 = core.actor("mlro-1"), core.actor("mlro-2")
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    core.transition_case(case_id, "approve", mlro)
    stream.edit_sar(case_id, mlro, {"narrative": "Customer A fanned out 5,000 USD [1]."})
    core.transition_case(case_id, "mark_ready", mlro)
    with pytest.raises(TransitionRefused) as err:
        core.transition_case(case_id, "withdraw", mlro, {"reason": "new facts"})
    assert "second approver" in err.value.reason
    stream.propose_withdrawal(case_id, mlro, reason="new facts")
    with pytest.raises(TransitionRefused) as err:
        stream.approve_withdrawal(case_id, mlro)
    assert err.value.status == 409                       # the maker never approves
    stream.approve_withdrawal(case_id, mlro2)
    case = core.transition_case(case_id, "withdraw", mlro, {"reason": "new facts"})
    assert case.state == "closed" and case.outcome == "no_action"
    assert stream.sar_for(case_id, mlro).state == "withdrawn"
    assert stream.evidence_packs(case_id)                # the closure built the pack


def test_a_reopen_and_reclosure_builds_version_two_and_keeps_version_one():
    core, stream = _stream()
    case_id = _pending(core)
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    v1 = stream.evidence_pack_zip(case_id)
    inv = core.actor("investigator-1")
    core.transition_case(case_id, "reopen", core.actor("mlro-1"), {"reason": "QA finding"})
    core.transition_case(case_id, "propose", inv, {"outcome": "no_action",
                                                   "reason_code": "NA-NO-CONCERN"})
    core.transition_case(case_id, "approve", core.actor("checker-2"))
    packs = stream.evidence_packs(case_id)
    assert [p["version"] for p in packs] == [1, 2]
    assert packs[0]["superseded_by"] == packs[1]["pack_id"]
    assert stream.evidence_pack_zip(case_id, version=1) == v1
    assert len(stream.decisions(case_id)) == 2


def test_the_policy_refuses_an_overlay_that_would_weaken_four_eyes():
    core, stream = _stream()
    core.config.values["limits"]["matrix"]["case_close"][0]["low"] = []
    with pytest.raises(ValueError):
        stream.policy()


def test_every_case_event_is_mirrored_as_it_is_sealed():
    seen = []
    core, stream = _stream(mirror=seen.append)
    case_id = _pending(core)
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    assert [e["hash"] for e in seen] == [e["hash"] for e in core.audit_log()][-len(seen):]
    from case_decisions.audit import mirror_details
    details = [mirror_details(e) for e in seen]
    assert {"decision.approved", "evidence_pack.built"} <= {x["action"] for x in details}
    assert all("before" not in x and "reason" not in x for x in details)


def test_defence_in_depth_a_machine_bug_that_lets_the_maker_approve_never_commits():
    """Break the state machine on purpose (drop its four-eyes guards): the Decision record's own
    check refuses the maker's approval inside the transaction, so nothing commits."""
    import dataclasses

    from case_decisions.integration import FourEyesInvariantBroken

    core, stream = _stream()
    core.case_machine.transitions = [
        dataclasses.replace(t, guards=()) if t.action == "approve" else t
        for t in core.case_machine.transitions]
    case_id = _pending(core)
    events_before = len(core.audit_log(case_id))
    with pytest.raises(FourEyesInvariantBroken):
        core.transition_case(case_id, "approve", core.actor("investigator-1"))
    case = core.case(case_id)
    assert case.state == "pending_approval" and case.approver_ids == []
    assert len(core.audit_log(case_id)) == events_before
    assert stream.decision(case_id).approvals == ()


def test_controls_yaml_and_the_manifest_name_the_same_controls():
    import yaml
    from pathlib import Path

    from case_decisions.controls import load_controls

    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "boss-pack.yaml")
                              .read_text(encoding="utf-8"))
    in_manifest = [c["control"] for c in manifest["evidence"]["control_mapping"]]
    assert [c["id"] for c in load_controls()["controls"]] == in_manifest
    assert manifest["evidence"]["evidence_pack_export"]["format"] == ev.FORMAT
