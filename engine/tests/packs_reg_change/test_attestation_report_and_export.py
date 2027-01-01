"""The regulator-ready report: completeness, filters and export integrity (Phase 3, feat/p3-attest).

Every live obligation in scope appears exactly once, with its controls, implementations, evidence
and attestation; an unmapped obligation or an open gap is a `gap` row, never missing. The JSON
export re-verifies (content_sha256), the PDF is deterministic, and both ride in the signed
evidence bundle as attachments.
"""
from __future__ import annotations

import json

import pytest

from ._support import ADMIN, NOW, OWNER1, OWNER2, OWNER3, REVIEWER, at, item_for, seeded
from reg_attest import report, samples
from reg_attest.interface import Obligation, StubRegister


def _all_attested():
    svc = seeded()
    svc.open_due(NOW)
    signers = {"ctl-100": OWNER1, "ctl-200": OWNER2, "ctl-300": OWNER1, "ctl-500": OWNER3}
    for cid, who in signers.items():
        a = item_for(svc, cid)
        ev = svc.register.evidence(cid)[0].id
        svc.submit(a.id, statement=f"{cid} operated as designed.", evidence_links=[ev], signer=who,
                   now=NOW)
        if a.maker_checker:
            svc.review(a.id, checker=REVIEWER, approve=True, note="", now=NOW)
    return svc


def test_every_obligation_in_scope_appears_once_with_the_whole_chain():
    svc = _all_attested()
    rep = report.build_report(svc.register, svc, now=NOW)
    ids = [r["obligation"]["id"] for r in rep["rows"]]
    assert sorted(ids) == sorted(o.id for o in svc.register.obligations())
    assert len(ids) == len(set(ids))
    row = next(r for r in rep["rows"] if r["obligation"]["id"] == "obl-003")
    ctl = row["controls"][0]
    assert ctl["control"]["id"] == "ctl-300"
    assert ctl["implementations"][0]["ref"].startswith("repo:resilience-runner/")
    assert {e["id"] for e in ctl["evidence"]} == {"ev-300-a", "ev-300-b"}
    assert ctl["attestation"]["status"] == "attested"
    assert ctl["attestation"]["signer_id"] == "owner-1" and ctl["attestation"]["checker_id"] == "reviewer-1"
    assert row["gaps"][0]["remediation_build"] == "crun_synthetic0001", \
        "the remediated gap links the build back to the obligation"
    assert row["status"] == "attested"
    gap_row = next(r for r in rep["rows"] if r["obligation"]["id"] == "obl-004")
    assert gap_row["status"] == "gap" and gap_row["controls"] == []
    comp = rep["completeness"]
    assert comp["unmapped_obligations"] == ["obl-004"] and comp["open_gaps"] == ["gap-001"]
    assert comp["controls_without_current_attestation"] == [] and not comp["complete"]


def test_a_fully_mapped_attested_register_is_complete():
    svc = _all_attested()
    reg = svc.register
    clean = StubRegister(obligations=[o for o in reg.obligations() if o.id != "obl-004"],
                         controls=reg.controls(), mappings=reg.mappings(),
                         implementations=[i for c in reg.controls() for i in reg.implementations(c.id)],
                         evidence=[e for c in reg.controls() for e in reg.evidence(c.id)],
                         gaps=[g for g in reg.gaps() if g.status == "closed"])
    svc.register = clean
    assert report.build_report(clean, svc, now=NOW)["completeness"]["complete"] is True


def test_statuses_overdue_unowned_and_pending():
    svc = seeded(owners=False)
    svc.assign_owner("ctl-100", "owner-1", by=ADMIN, now=NOW)
    svc.assign_owner("ctl-300", "owner-1", by=ADMIN, now=NOW)
    svc.open_due(NOW)
    late = at(2027, 1, 20)
    rep = report.build_report(svc.register, svc, now=late)
    by = {r["obligation"]["id"]: r["status"] for r in rep["rows"]}
    assert by["obl-001"] == "overdue"
    assert by["obl-002"] == "unowned"
    assert by["obl-004"] == "gap"
    early = report.build_report(svc.register, svc, now=NOW)
    assert {r["obligation"]["id"]: r["status"] for r in early["rows"]}["obl-001"] == "pending"
    assert sorted(rep["completeness"]["controls_without_owner"]) == ["ctl-200", "ctl-500"]


def test_filters_by_regulation_version_and_status():
    svc = _all_attested()
    only = report.build_report(svc.register, svc, now=NOW, regulation="SYN-OPRES", version="2026.2")
    assert sorted(r["obligation"]["id"] for r in only["rows"]) == ["obl-003", "obl-004"]
    assert only["completeness"]["obligations_in_scope"] == 2
    gaps = report.build_report(svc.register, svc, now=NOW, status="gap")
    assert [r["obligation"]["id"] for r in gaps["rows"]] == ["obl-004"]
    assert gaps["summary"]["by_status"]["attested"] == 4, "the summary counts the whole scope"
    with pytest.raises(ValueError):
        report.build_report(svc.register, svc, now=NOW, status="bogus")


def test_a_retired_obligation_is_counted_not_listed():
    svc = _all_attested()
    reg = svc.register
    reg._obligations.append(Obligation("obl-900", samples.REGULATION, "2025.1", "SYN-OPRES 1.1",
                                       "Old rule", status="retired"))
    rep = report.build_report(reg, svc, now=NOW)
    assert "obl-900" not in [r["obligation"]["id"] for r in rep["rows"]]
    assert rep["completeness"]["retired_excluded"] == 1


def test_the_json_export_verifies_and_any_change_is_caught():
    svc = _all_attested()
    rep = report.build_report(svc.register, svc, now=NOW)
    blob = report.to_json(rep)
    assert report.verify_report_json(blob) == {"ok": True, "errors": []}
    assert json.loads(blob) == rep
    doc = json.loads(blob)
    doc["rows"][0]["controls"][0]["attestation"]["signer_id"] = "someone-else"
    assert not report.verify_report_json(json.dumps(doc).encode())["ok"]
    assert not report.verify_report_json(b"{not json")["ok"]
    assert not report.verify_report_json(b'{"format": "other"}')["ok"]
    # the same state gives the same content hash (the report is a pure function of its inputs)
    assert report.build_report(svc.register, svc, now=NOW)["content_sha256"] == rep["content_sha256"]


def test_the_pdf_is_deterministic_and_carries_the_chain():
    svc = _all_attested()
    rep = report.build_report(svc.register, svc, now=NOW)
    first, second = report.to_pdf(rep), report.to_pdf(rep)
    assert first.startswith(b"%PDF-") and first == second
    text = _pdf_text(first)
    for needle in ("SYN-OPRES 5.3", "ctl-300", "ev-300-a", "owner-1", "crun_synthetic0001",
                   rep["content_sha256"]):
        assert needle in text, needle


def test_register_text_is_escaped_in_the_pdf():
    svc = _all_attested()
    reg = svc.register
    reg._obligations.append(Obligation("obl-950", "SYN-X", "1", "X 1", "<b>bold</b> & <script>",
                                       text="<font color=red>x</font>"))
    assert report.to_pdf(report.build_report(reg, svc, now=NOW)).startswith(b"%PDF-")


def test_bundle_attachments_are_named_for_the_evidence_bundle():
    svc = _all_attested()
    rep = report.build_report(svc.register, svc, now=NOW)
    files = report.bundle_attachments(rep, svc.audit)
    assert sorted(files) == ["attachments/regulatory-change/attestation-audit.json",
                             "attachments/regulatory-change/report.csv",
                             "attachments/regulatory-change/report.json",
                             "attachments/regulatory-change/report.pdf"]
    audit_doc = json.loads(files["attachments/regulatory-change/attestation-audit.json"])
    assert audit_doc["verification"]["ok"] and audit_doc["events"]
    from boss_engine.identity.audit_export import check_attachments
    assert check_attachments(files) == files


def _pdf_text(blob: bytes) -> str:
    import io

    from pypdf import PdfReader

    return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(blob)).pages)


def test_the_csv_has_one_row_per_obligation_and_control_and_is_formula_safe():
    """Ported from the duplicate stream PR #686: an auditor opens the CSV in a spreadsheet, so a
    register title that starts like a formula must not execute."""
    import csv
    import io

    svc = _all_attested()
    reg = svc.register
    reg._obligations.append(Obligation("obl-960", "SYN-X", "1", "X 2", "=HYPERLINK(\"http://x\")"))
    rep = report.build_report(reg, svc, now=NOW)
    rows = list(csv.reader(io.StringIO(report.to_csv(rep).decode("utf-8"))))
    assert tuple(rows[0]) == report.CSV_COLUMNS
    body = rows[1:]
    assert len(body) == sum(max(1, len(r["controls"])) for r in rep["rows"])
    evil = next(r for r in body if r[3] == "obl-960")
    assert evil[4].startswith("'=")
    ctl300 = next(r for r in body if r[6] == "ctl-300")
    assert ctl300[12] == "attested" and ctl300[14] == "owner-1" and ctl300[15] == "reviewer-1"
    assert "gap-002:closed:crun_synthetic0001" in ctl300[-1]
