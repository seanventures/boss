"""The Phase 3 exit check, scripted (docs/packs/ROADMAP.md; the scenario shape ported from the
duplicate stream PR #686): a synthetic rule change produces a gap list, one gap is remediated
through a (stubbed) governed BOSS build whose evidence links back to the obligation, and the chain
requirement -> control -> code -> approval -> attestation shows end to end in the report and in the
signed-bundle attachments. The register, mapping and build are stubs until p3-ingest, p3-mapping
and p3-gaps land; swap them for the real adapters then."""
from __future__ import annotations

import json
from dataclasses import replace

from ._support import NOW, OWNER1, REVIEWER, at, item_for, seeded
from reg_attest import report
from reg_attest.interface import Evidence, Gap


def test_rule_change_to_gap_to_build_to_attestation():
    svc = seeded()
    reg = svc.register
    # 1. the rule change (2026.2) yields a gap list: obl-003 changed, its control is impacted
    reg._gaps = [g for g in reg._gaps if g.id != "gap-002"]
    reg._evidence = [e for e in reg._evidence if e.control_id != "ctl-300"]
    reg._gaps.append(Gap("gap-002", "obl-003", "impacted_control", "Cadence must become yearly.",
                         "ctl-300", "open"))
    before = report.build_report(reg, svc, now=NOW, regulation="SYN-OPRES", version="2026.2")
    assert {r["obligation"]["id"]: r["status"] for r in before["rows"]} == {"obl-003": "gap",
                                                                           "obl-004": "gap"}
    assert before["completeness"]["open_gaps"] == ["gap-001", "gap-002"]

    # 2. one gap is remediated through a governed build; its evidence links back to the obligation
    build = "crun_exitcheck0001"
    reg._evidence += [Evidence("ev-300-x", "ctl-300", "build", f"boss://builds/{build}",
                               "Remediation build (gate passed, PR approved)", NOW, f"build:{build}",
                               ("obl-003",))]
    reg._gaps = [replace(g, status="closed", remediation_build=build, evidence_ids=("ev-300-x",))
                 if g.id == "gap-002" else g for g in reg._gaps]

    # 3. the owner attests with that evidence; the checker approves (high-risk: four eyes)
    svc.open_due(NOW)
    att = item_for(svc, "ctl-300")
    svc.submit(att.id, statement="Yearly recovery tests now scheduled; build verified.",
               evidence_links=["ev-300-x"], signer=OWNER1, now=at(2027, 1, 8))
    svc.review(att.id, checker=REVIEWER, approve=True, note="", now=at(2027, 1, 9))

    # 4. the chain shows end to end
    after = report.build_report(reg, svc, now=at(2027, 1, 9), regulation="SYN-OPRES", version="2026.2")
    row = next(r for r in after["rows"] if r["obligation"]["id"] == "obl-003")
    assert row["status"] == "attested"
    c = row["controls"][0]
    assert c["implementations"][0]["kind"] == "code"                         # requirement -> code
    assert c["evidence"][0]["source"] == f"build:{build}"                    # -> governed build
    assert row["gaps"][0]["remediation_build"] == build
    assert (c["attestation"]["signer_id"], c["attestation"]["checker_id"]) == ("owner-1", "reviewer-1")
    assert after["completeness"]["open_gaps"] == ["gap-001"]                 # the other gap remains
    files = report.bundle_attachments(after, svc.audit)
    inner = files["attachments/regulatory-change/report.json"]
    assert report.verify_report_json(inner)["ok"]
    assert build in inner.decode() and build in files["attachments/regulatory-change/report.csv"].decode()
    audit_doc = json.loads(files["attachments/regulatory-change/attestation-audit.json"])
    assert audit_doc["verification"]["ok"]
    assert {"attestation.submitted", "attestation.approved"} <= {e["action"] for e in audit_doc["events"]}
