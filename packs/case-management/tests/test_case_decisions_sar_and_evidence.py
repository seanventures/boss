"""SAR/STR from a generated draft, the case evidence pack and its integrity (SPEC §4.2, §7.2;
AT-15, AT-16, AT-17, AT-18). The J1 golden path from proposal to a verified evidence pack, then
every tamper the offline verifier must catch."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import replace

import pypdf
import pytest

from case_decisions_support import (
    AGENT, ANALYST_2, AUDITOR_1, CHECKER_1, INVESTIGATOR_1, MLRO_1, MLRO_2, ORG, SYSTEM, at,
    case_facts, log, policy, user)

from case_decisions import decisions as d  # noqa: E402
from case_decisions import evidence as ev  # noqa: E402
from case_decisions import sar as s  # noqa: E402
from case_decisions.audit import verify_chain  # noqa: E402
from case_decisions.model import Band, DecisionKind  # noqa: E402

SIGNER = ev.Ed25519Signer.generate(kid="evid-test-1")


def _golden(sink=None):
    """AT-15: propose sar_filed → checker → MLRO → draft → edit → ready → export → filing."""
    sink = sink or log()
    facts = case_facts()
    dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="sar_filed",
                                 reason_code="SAR-FANOUT", at=at(1), policy=policy(), sink=sink)
    dec = d.approve(dec, approver=CHECKER_1, at=at(2), policy=policy(), sink=sink, facts=facts)
    dec = d.approve(dec, approver=MLRO_1, at=at(3), policy=policy(), sink=sink, facts=facts)
    assert dec.next_state == "sar_drafting"
    sar = s.draft_sar(facts, dec, org=ORG, mlro_id="mlro-1", at=at(4), sink=sink, actor=SYSTEM)
    sar = s.edit_sar(sar, actor=MLRO_1, changes={"narrative": facts.narrative.body + " Edited."},
                     at=at(5), sink=sink)
    sar = s.mark_ready(sar, actor=MLRO_1, at=at(6), sink=sink)
    sar, sar_json, sar_pdf = s.export_sar(sar, actor=MLRO_1, at=at(7), sink=sink)
    sar = s.record_filing(sar, actor=MLRO_1, external_ref="TEST-REF-001", filed_at=at(8),
                          at=at(8), sink=sink)
    closed = replace(facts, state="closed")
    pack = ev.build_evidence_pack(closed, decisions=[dec], sar=sar,
                                  audit_events=sink.for_object(facts.case_id), org=ORG,
                                  signer=SIGNER, built_at=at(9), actor=SYSTEM, sink=sink,
                                  outcome="sar_filed")
    return facts, dec, sar, pack, sink, (sar_json, sar_pdf)


def test_at15_the_sar_path_end_to_end_is_audited_in_order():
    facts, dec, sar, pack, sink, (sar_json, sar_pdf) = _golden()
    assert sar.state == "filed" and sar.external_ref == "TEST-REF-001"
    assert [e.action for e in sink.events] == [
        "decision.proposed", "case.state_changed",                     # → pending_approval
        "decision.routed_next_tier",                                    # checker → MLRO tier
        "decision.approved", "case.state_changed",                      # → sar_drafting
        "sar.drafted", "sar.edited", "sar.marked_ready", "sar.exported",
        "sar.filing_recorded", "case.state_changed",                    # → sar_filed
        "evidence_pack.built",
    ]
    assert verify_chain(sink.events) is None
    # the SAR export is the generic-sar-v1 file, not a transmission
    doc = json.loads(sar_json)
    assert doc["format"] == "generic-sar-v1" and doc["fields"]["amount"] == "48000.00"
    assert doc["fields"]["filer"]["institution"] == "Northbank (sample)"
    assert sar_pdf.startswith(b"%PDF")
    assert pack.version == 1 and pack.filename == "CASE-2026-0042_v1.zip"


def test_the_sar_draft_is_the_template_plus_case_facts_with_a_source_per_field():
    facts = case_facts()
    dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="str_filed",
                                 reason_code="R", at=at(1), policy=policy(), sink=log())
    dec = d.approve(dec, approver=MLRO_1, at=at(2), policy=policy(), sink=log())
    assert dec.state == "proposed"            # an MLRO satisfies the checker tier; the MLRO tier is due
    dec = d.approve(dec, approver=MLRO_2, at=at(2), policy=policy(), sink=log())
    sar = s.draft_sar(facts, dec, org=ORG, mlro_id="mlro-1", at=at(3), sink=log(), actor=SYSTEM)
    tpl = s.load_template()
    assert set(sar.fields) == {f["key"] for f in tpl["fields"]} == set(sar.sources)
    assert sar.fields["report_type"] == "STR"
    assert [t["txn_id"] for t in sar.fields["transactions"]] == ["TXN-9001", "TXN-9002", "TXN-9003"]
    assert sar.fields["activity_period"] == {"from": "2026-12-20", "to": "2026-12-24"}
    assert s.missing_fields(sar) == []


def test_sar_actions_are_mlro_only_and_agents_are_refused():
    facts = case_facts()
    dec = d.approve(d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="sar_filed",
                                           reason_code="R", at=at(1), policy=policy(), sink=log()),
                    approver=CHECKER_1, at=at(2), policy=policy(), sink=log())
    dec = d.approve(dec, approver=MLRO_1, at=at(2), policy=policy(), sink=log())
    sink = log()
    sar = s.draft_sar(facts, dec, org=ORG, mlro_id="mlro-1", at=at(3), sink=sink, actor=SYSTEM)
    for who in (AGENT, CHECKER_1, INVESTIGATOR_1):
        with pytest.raises(s.Forbidden):
            s.mark_ready(sar, actor=who, at=at(4), sink=sink)
    assert sink.events[-1].action == "auth.denied"
    # a required field emptied by an edit blocks "ready"
    blank = s.edit_sar(sar, actor=INVESTIGATOR_1, changes={"narrative": ""}, at=at(4), sink=sink,
                       assigned_investigator="investigator-1")
    with pytest.raises(d.GuardFailed) as err:
        s.mark_ready(blank, actor=MLRO_1, at=at(5), sink=sink)
    assert "narrative" in str(err.value)
    ready = s.mark_ready(sar, actor=MLRO_1, at=at(5), sink=sink)
    with pytest.raises(d.GuardFailed):              # no filing before the file is exported
        s.record_filing(ready, actor=MLRO_1, external_ref="X", filed_at=at(6), at=at(6), sink=sink)
    with pytest.raises(s.Forbidden):
        s.record_filing(ready, actor=AGENT, external_ref="X", filed_at=at(6), at=at(6), sink=sink)
    # a SAR drafted from anything but this case's approved SAR decision is refused
    with pytest.raises(d.GuardFailed):
        s.draft_sar(facts, replace(dec, state="proposed"), org=ORG, mlro_id="m", at=at(3),
                    sink=log(), actor=SYSTEM)


def test_withdrawing_a_sar_needs_a_second_approver():
    facts = case_facts()
    dec = d.approve(d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="sar_filed",
                                           reason_code="R", at=at(1), policy=policy(), sink=log()),
                    approver=CHECKER_1, at=at(2), policy=policy(), sink=log())
    dec = d.approve(dec, approver=MLRO_1, at=at(2), policy=policy(), sink=log())
    sink = log()
    sar = s.mark_ready(s.draft_sar(facts, dec, org=ORG, mlro_id="mlro-1", at=at(3), sink=sink,
                                   actor=SYSTEM), actor=MLRO_1, at=at(4), sink=sink)
    with pytest.raises(d.GuardFailed) as err:
        s.withdraw(sar, actor=MLRO_1, reason="new facts", at=at(5), sink=sink)
    assert err.value.code == "withdraw_needs_checker"
    wd = d.propose(DecisionKind.SAR_WITHDRAW, target_type="sar", target_id=sar.sar_id,
                   tenant_id=facts.tenant_id, band=Band.HIGH, exposure=facts.exposure_amount,
                   reason_code="WITHDRAW", reason="new facts", maker=MLRO_1, at=at(5),
                   policy=policy(), sink=sink, maker_roles=("mlro",))
    with pytest.raises(d.FourEyesViolation):
        d.approve(wd, approver=MLRO_1, at=at(6), policy=policy(), sink=sink)
    with pytest.raises(d.Forbidden):                 # a checker is not enough: MLRO-only kind
        d.approve(wd, approver=CHECKER_1, at=at(6), policy=policy(), sink=sink)
    wd = d.approve(wd, approver=MLRO_2, at=at(6), policy=policy(), sink=sink)
    out = s.withdraw(sar, actor=MLRO_1, reason="new facts", at=at(7), sink=sink, decision=wd)
    assert out.state == "withdrawn" and wd.next_state == "closed"


def test_at16_a_sar_is_invisible_to_anyone_off_the_case_and_answers_404():
    facts, dec, sar, _, _, _ = _golden()
    for who in (MLRO_1, AUDITOR_1, INVESTIGATOR_1, CHECKER_1):
        assert s.sar_for(who, facts, sar, [dec]) is sar
    for who in (ANALYST_2, AGENT, user("investigator-9", "investigator"), user("checker-9", "checker")):
        assert s.can_see_sar(who, facts, [dec]) is False
        with pytest.raises(s.SarNotFound) as err:
            s.sar_for(who, facts, sar, [dec])
        assert err.value.status == 404
    # a missing SAR and a hidden one are the same answer
    with pytest.raises(s.SarNotFound) as missing:
        s.sar_for(MLRO_1, facts, None)
    assert str(missing.value) == "Not found."


# ---- the evidence pack (AT-17) ------------------------------------------------------------------------

def _zip(pack):
    return zipfile.ZipFile(io.BytesIO(pack.zip_bytes))


def test_at17_the_pack_holds_every_part_and_verifies(tmp_path):
    facts, dec, sar, pack, _, _ = _golden()
    names = set(_zip(pack).namelist())
    assert {"evidence.pdf", "evidence.json", "manifest.json", "manifest.sig"} <= names
    assert "attachments/ATT-0001_statement-oct.txt" in names
    report = ev.verify_pack(pack.zip_bytes)
    assert report["verdict"] == "valid", report["errors"]
    assert report["checks"]["schema"] == "ok" and report["checks"]["signature"]["ok"]
    # evidence.pdf has all 14 sections, in order
    text = "\n".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(
        _zip(pack).read("evidence.pdf"))).pages)
    positions = [text.find(title) for title in ev.SECTIONS]
    assert all(p >= 0 for p in positions), [t for t, p in zip(ev.SECTIONS, positions) if p < 0]
    assert positions == sorted(positions)
    # evidence.json: the decision record with maker, tiers and the rule; AI authorship marked
    doc = json.loads(_zip(pack).read("evidence.json"))
    record = doc["decisions"][0]
    assert record["maker_id"] == "investigator-1"
    assert [(a["tier"], a["approver_id"]) for a in record["approvals"]] == \
        [("checker", "checker-1"), ("mlro", "mlro-1")]
    assert record["limit_rule"] == "sar_recommendation.high = ['checker', 'mlro']"
    assert doc["narrative"]["authorship"] == "ai_draft_edited_by_people"
    assert doc["narrative"]["model_id"] == "configured-model"
    assert doc["sar"]["external_ref"] == "TEST-REF-001"
    assert doc["config"]["overlay_version"] == "overlay-v3"
    assert doc["attachments"][0]["sha256"] == hashlib.sha256(
        _zip(pack).read("attachments/ATT-0001_statement-oct.txt")).hexdigest()
    # the standard variant never carries an mlro_only note; the MLRO variant does
    assert [n["note_id"] for n in doc["notes"]] == ["NOTE-1"]
    mlro_pack = ev.build_evidence_pack(replace(facts, state="closed"), decisions=[dec], sar=sar,
                                       audit_events=[], org=ORG, signer=SIGNER, built_at=at(9),
                                       actor=SYSTEM, sink=log(), outcome="sar_filed",
                                       variant="mlro")
    assert [n["note_id"] for n in json.loads(_zip(mlro_pack).read("evidence.json"))["notes"]] == \
        ["NOTE-1", "NOTE-2"]
    # the CLI: boss-evidence verify <zip>
    path = tmp_path / pack.filename
    path.write_bytes(pack.zip_bytes)
    assert ev.main(["verify", str(path)]) == 0


def test_a_pack_is_reproducible_and_a_reclosure_is_a_new_version():
    facts, dec, sar, pack, _, _ = _golden()
    closed = replace(facts, state="closed")
    kw = dict(decisions=[dec], sar=sar, audit_events=[], org=ORG, signer=SIGNER, built_at=at(9),
              actor=SYSTEM, outcome="sar_filed")
    a = ev.build_evidence_pack(closed, sink=log(), **kw)
    b = ev.build_evidence_pack(closed, sink=log(), **kw)
    assert _zip(a).read("evidence.pdf") == _zip(b).read("evidence.pdf")
    assert a.manifest_sha256 == b.manifest_sha256
    v2 = ev.build_evidence_pack(closed, sink=log(), previous=[pack], **kw)
    assert v2.version == 2 and v2.filename == "CASE-2026-0042_v2.zip"
    old = ev.supersede(pack, v2)
    assert old.superseded_by == v2.pack_id and old.zip_bytes == pack.zip_bytes   # kept, unchanged
    with pytest.raises(ValueError):
        ev.supersede(v2, pack)


def test_an_attachment_changed_in_storage_fails_the_build():
    facts = case_facts(state="closed")
    bad = replace(facts.attachments[0], content=b"tampered in storage")
    with pytest.raises(ValueError, match="upload hash"):
        ev.build_evidence_pack(replace(facts, attachments=(bad,)), decisions=[], sar=None,
                               audit_events=[], org=ORG, signer=SIGNER, built_at=at(9),
                               actor=SYSTEM, sink=log(), outcome="no_action")


# ---- tamper detection (AT-18) ------------------------------------------------------------------------

def _rezip(blob, replace_=None, add=None, drop=()):
    src = zipfile.ZipFile(io.BytesIO(blob))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name in src.namelist():
            if name not in drop:
                zf.writestr(name, (replace_ or {}).get(name, src.read(name)))
        for name, body in (add or {}).items():
            zf.writestr(name, body)
    return out.getvalue()


def test_at18_one_changed_byte_of_evidence_json_is_caught(tmp_path):
    _, _, _, pack, _, _ = _golden()
    body = bytearray(_zip(pack).read("evidence.json"))
    i = body.index(b"TEST-REF-001")
    body[i] = ord("X")
    report = ev.verify_pack(_rezip(pack.zip_bytes, {"evidence.json": bytes(body)}))
    assert report["verdict"] == "invalid: evidence.json hash mismatch"
    path = tmp_path / "tampered.zip"
    path.write_bytes(_rezip(pack.zip_bytes, {"evidence.json": bytes(body)}))
    assert ev.main(["verify", str(path)]) == 1


def test_every_other_tamper_is_caught():
    _, _, _, pack, _, _ = _golden()
    blob, z = pack.zip_bytes, _zip(pack)
    att = "attachments/ATT-0001_statement-oct.txt"
    cases = {
        "attachment": _rezip(blob, {att: b"swapped"}),
        "pdf": _rezip(blob, {"evidence.pdf": z.read("evidence.pdf") + b"\n"}),
        "dropped file": _rezip(blob, drop=(att,)),
        "extra file": _rezip(blob, add={"attachments/planted.txt": b"x"}),
        "no signature": _rezip(blob, drop=("manifest.sig",)),
        "not a zip": b"not a zip",
    }
    # a manifest re-written to match a forged evidence.json fails the signature
    forged_json = z.read("evidence.json").replace(b"TEST-REF-001", b"TEST-REF-999")
    manifest = json.loads(z.read("manifest.json"))
    manifest["files"]["evidence.json"] = {"sha256": hashlib.sha256(forged_json).hexdigest(),
                                          "bytes": len(forged_json)}
    cases["forged manifest"] = _rezip(blob, {"evidence.json": forged_json, "manifest.json":
                                             json.dumps(manifest, indent=1, sort_keys=True).encode()})
    # ... and re-signing with another key is caught by nothing but a pinned kid: the key differs
    other = ev.Ed25519Signer.generate(kid="evid-attacker")
    files = {n: z.read(n) for n in z.namelist() if n not in ("manifest.json", "manifest.sig")}
    files["evidence.json"] = forged_json
    m_bytes, sig = ev.signed_manifest(files, {k: v for k, v in manifest.items()
                                              if k not in ("files", "signature")}, other)
    resigned = _rezip(blob, {"evidence.json": forged_json, "manifest.json": m_bytes,
                             "manifest.sig": sig})
    for name, data in cases.items():
        assert ev.verify_pack(data)["ok"] is False, name
    resigned_report = ev.verify_pack(resigned)
    assert resigned_report["checks"]["signature"]["kid"] == "evid-attacker" != pack.kid
    # a structurally wrong evidence.json (re-signed, so only the schema can catch it) is refused
    bad_doc = json.loads(z.read("evidence.json"))
    bad_doc.pop("decisions")
    bad = json.dumps(bad_doc).encode()
    files2 = dict(files, **{"evidence.json": bad})
    m2, sig2 = ev.signed_manifest(files2, {k: v for k, v in manifest.items()
                                           if k not in ("files", "signature")}, SIGNER)
    schema_report = ev.verify_pack(_rezip(blob, {"evidence.json": bad, "manifest.json": m2,
                                                 "manifest.sig": sig2}))
    assert schema_report["ok"] is False and schema_report["checks"]["schema"] == "failed"
