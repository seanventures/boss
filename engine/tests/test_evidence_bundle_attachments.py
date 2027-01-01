"""Attachments in the signed evidence bundle (generic framework hook, feat/p3-attest).

A Solution Pack adds its own regulator-facing files (the regulatory-change pack's report as JSON
and PDF, its attestation audit log) to the org's signed bundle (`boss-audit-evidence/1`, PR #667)
through `evidence_bundle(attachments=...)`. Each attachment is listed in the manifest with its
sha256 and size, so the Ed25519 signature covers it and the offline verifier checks it like the
core files: a changed or dropped attachment turns the verifier red. Names are confined to
`attachments/<lowercase path>`: nothing can shadow a core file or escape the zip root.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from boss_engine.identity import audit_export
from boss_engine.identity.audit_export import EvidenceError, check_attachments

# The DB fixtures and helpers of the bundle's own test (same master key, same claimed owner).
from engine.tests.test_identity_audit_evidence_bundle import (  # noqa: F401
    ORG, _claimed, _rezip, _some_events, db, master_key, s5_engine,
)


@pytest.mark.parametrize("name", [
    "report.json",                         # not under attachments/
    "attachments/../manifest.json",        # escapes
    "attachments//x.json",
    "/attachments/x.json",
    "attachments/Report.json",             # lowercase only
    "attachments/a\\b.json",
    "manifest.json",
    "attachments/",
])
def test_an_attachment_name_is_confined(name):
    with pytest.raises(EvidenceError) as info:
        check_attachments({name: b"x"})
    assert info.value.code == "bad_attachment_name"


def test_an_attachment_is_bytes_and_bounded():
    with pytest.raises(EvidenceError):
        check_attachments({"attachments/x.json": "text"})  # type: ignore[dict-item]
    with pytest.raises(EvidenceError):
        check_attachments({"attachments/x.bin": b"0" * (audit_export.ATTACHMENT_MAX_BYTES + 1)})
    assert check_attachments(None) == {}
    assert check_attachments({"attachments/pack-a/report.json": b"{}"}) == {
        "attachments/pack-a/report.json": b"{}"}


def test_attachments_are_listed_signed_and_verified(db):
    owner = _claimed(db)
    _some_events(db, owner, n=2)
    files = {"attachments/regulatory-change/report.json": b'{"format": "x"}\n',
             "attachments/regulatory-change/report.pdf": b"%PDF-1.4 synthetic\n"}
    blob = audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx, attachments=files)
    report = audit_export.verify_bundle(blob)
    assert report["ok"] is True, report["errors"]
    assert report["checks"]["files"]["listed"] == 4
    zf = zipfile.ZipFile(io.BytesIO(blob))
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["attachments"] == sorted(files)
    for name, body in files.items():
        assert zf.read(name) == body
    # a changed attachment byte and a dropped attachment are both caught
    changed = _rezip(blob, replace={"attachments/regulatory-change/report.json": b'{"format": "y"}\n'})
    assert not audit_export.verify_bundle(changed)["ok"]
    dropped = _rezip(blob, drop=("attachments/regulatory-change/report.pdf",))
    assert any("missing" in e for e in audit_export.verify_bundle(dropped)["errors"])


def test_no_attachments_keeps_the_four_file_bundle(db):
    owner = _claimed(db)
    _some_events(db, owner, n=1)
    blob = audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx)
    names = sorted(zipfile.ZipFile(io.BytesIO(blob)).namelist())
    assert names == ["audit.csv", "audit.json", "manifest.json", "manifest.sig"]


def test_the_regulatory_change_report_rides_in_the_signed_bundle(db):
    """End to end for the Phase 3 pack: the report (JSON + PDF) and the attestation audit log are
    attached, signed, verified offline, and the report inside still re-verifies its own hash."""
    from engine.tests.packs_reg_change._support import NOW, seeded
    from reg_attest import report as reg_report

    svc = seeded()
    svc.open_due(NOW)
    rep = reg_report.build_report(svc.register, svc, now=NOW)
    owner = _claimed(db)
    blob = audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx,
                                        attachments=reg_report.bundle_attachments(rep, svc.audit))
    assert audit_export.verify_bundle(blob)["ok"]
    zf = zipfile.ZipFile(io.BytesIO(blob))
    inner = zf.read(reg_report.ATTACHMENT_DIR + "report.json")
    assert reg_report.verify_report_json(inner)["ok"]
    assert zf.read(reg_report.ATTACHMENT_DIR + "report.pdf").startswith(b"%PDF-")
