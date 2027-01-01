"""Record keeping for the Case Management pack: retention and legal hold (SPEC §7.3, AT-22), the
control mapping (controls.yaml, SPEC §7.4), the auditor export (J7, AT-25), and the mirror of
every case event into the BOSS security log, so the Phase 1 signed evidence bundle (#667,
identity/audit_export.py) carries them."""
from __future__ import annotations

import csv
import io
import json
import zipfile
from dataclasses import replace
import pytest

from case_decisions_support import (
    ANALYST_2, AUDITOR_1, CHECKER_1, INVESTIGATOR_1, MLRO_1, ORG, SYSTEM, TENANT, at, case_facts,
    log, policy)

from case_decisions import auditor_export as ax  # noqa: E402
from case_decisions import controls as ctl  # noqa: E402
from case_decisions import decisions as d  # noqa: E402
from case_decisions import evidence as ev  # noqa: E402
from case_decisions import retention as rt  # noqa: E402
from engine.tests.identity_s5_support import (  # noqa: F401,E402  (db, s5_engine: fixtures)
    ORG as S5_ORG, community_install, db, fake_claim, s5_engine, settings)
from case_decisions.audit import (BOSS_EVENT_TYPE, EVENTS, ChainedLog, mirror_details,  # noqa: E402
                                  to_security_event, verify_chain)

NOW = at(0)


# ---- retention and legal hold (AT-22) ------------------------------------------------------------

def _items():
    old = rt.years_ago(NOW, 5, days=1)
    return [
        rt.RetentionItem("case", "CASE-2021-0001", "h1", closed_at=old),
        rt.RetentionItem("decision", "DEC-1", "h2", case_id="CASE-2021-0001", closed_at=old),
        rt.RetentionItem("case", "CASE-2021-0002", "h3", closed_at=old, legal_hold=True),
        rt.RetentionItem("evidence_pack", "EVP-2", "h4", case_id="CASE-2021-0002", closed_at=old),
        rt.RetentionItem("case", "CASE-2022-0003", "h5", closed_at=rt.years_ago(NOW, 4)),
        rt.RetentionItem("audit", "EVT-purge", "h6", closed_at=old, action="retention.purge_run"),
        rt.RetentionItem("sar", "SAR-1", "h7", case_id="CASE-2021-0001",
                         filed_at=rt.years_ago(NOW, 4)),
    ]


def test_at22_only_the_case_without_a_hold_is_purged_and_a_tombstone_remains():
    sink = log()
    tombs = rt.run_purge([i for i in _items() if i.kind == "case"], now=NOW,
                         policy=rt.RetentionPolicy.from_overlay(), tenant=TENANT, actor=SYSTEM,
                         sink=sink)
    assert [(t.object_id, t.content_hash, t.purged_at) for t in tombs] == \
        [("CASE-2021-0001", "h1", NOW)]
    ev_ = sink.events[-1]
    assert ev_.action == "retention.purge_run" and ev_.after["count"] == 1
    assert ev_.after["skipped_legal_hold"] == 1


def test_a_hold_covers_the_cases_records_and_purge_records_are_never_purged():
    tombs, counts = rt.plan_purge(_items(), now=NOW, policy=rt.RetentionPolicy.from_overlay())
    purged = {t.object_id for t in tombs}
    assert purged == {"CASE-2021-0001", "DEC-1"}            # EVP-2 is under its case's hold
    assert counts["skipped_legal_hold"] == 2 and counts["by_kind"]["decision"] == 1
    assert "EVT-purge" not in purged and "SAR-1" not in purged   # SAR: 5 years after FILING


def test_the_relationship_end_anchors_retention_when_later():
    item = rt.RetentionItem("case", "C", "h", closed_at=rt.years_ago(NOW, 6),
                            relationship_ended_at=rt.years_ago(NOW, 2))
    p = rt.RetentionPolicy.from_overlay()
    assert rt.plan_purge([item], now=NOW, policy=p)[0] == []
    closure = rt.RetentionPolicy.from_overlay({"anchor": "closure"})
    assert len(rt.plan_purge([item], now=NOW, policy=closure)[0]) == 1


def test_retention_below_the_floor_needs_a_recorded_reason():
    problems = rt.validate_retention_overlay({"case_years": 3})
    assert problems and "5-year floor" in problems[0]
    with pytest.raises(ValueError):
        rt.RetentionPolicy.from_overlay({"case_years": 3})
    p = rt.RetentionPolicy.from_overlay({"case_years": 3}, override_reason="local rule 12 (sample)")
    assert p.years["case"] == 3 and p.years["decision"] == 3 and p.override_reason
    assert any("legal hold always blocks" in x for x in
               rt.validate_retention_overlay({"purge_on_legal_hold": True}))


# ---- the control mapping --------------------------------------------------------------------------

def test_controls_yaml_maps_every_control_to_real_features_events_and_tests():
    doc = ctl.load_controls()
    assert ctl.validate_controls(doc) == []
    ids = {c["id"] for c in doc["controls"]}
    assert {"CM-01", "IT-01", "IT-02", "FE-01", "FE-02", "RK-01", "RK-02"} <= ids   # the brief's four
    areas = {c["area"] for c in doc["controls"]}
    assert {"monitoring", "investigation_timeliness", "four_eyes", "record_keeping"} <= areas


def test_every_event_this_stream_writes_is_in_the_pack_catalogue():
    assert EVENTS <= ctl.SPEC_EVENTS


def test_a_broken_mapping_is_refused_with_words():
    doc = ctl.load_controls()
    bad = dict(doc, controls=[dict(doc["controls"][5], evidence=["decision.made_up"],
                                   acceptance_tests=["AT-99"],
                                   features=[{"name": "x", "stream": "case-decisions",
                                              "module": "case_decisions.nothing_here"}])])
    problems = ctl.validate_controls(bad)
    assert any("not in the pack's catalogue" in p for p in problems)
    assert any("AT-99" in p for p in problems)
    assert any("does not exist" in p for p in problems)


# ---- the auditor export (AT-25) ----------------------------------------------------------------------

def _closed_case():
    sink = ChainedLog()
    facts = case_facts(risk_band=case_facts().risk_band)
    dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="no_action",
                                 reason_code="NO-SUSPICION", at=at(1), policy=policy(), sink=sink)
    dec = d.approve(dec, approver=MLRO_1, at=at(2), policy=policy(), sink=sink, facts=facts)
    signer = ev.Ed25519Signer.generate(kid="evid-auditor-test")
    pack = ev.build_evidence_pack(replace(facts, state="closed"), decisions=[dec], sar=None,
                                  audit_events=sink.for_object(facts.case_id), org=ORG,
                                  signer=signer, built_at=at(3), actor=SYSTEM, sink=sink,
                                  outcome="no_action")
    return sink, pack, signer


def test_at25_one_signed_bundle_holds_packs_logs_overlays_controls_and_qa():
    sink, pack, signer = _closed_case()
    blob = ax.build_auditor_bundle(
        tenant=TENANT, since=at(-1), until=at(10), packs=[pack], audit_events=sink.events,
        overlay_versions=[{"version": "overlay-v3", "hash": "sha256:" + "ab" * 32}],
        qa_results=[{"item": "CASE-2026-0042", "result": "pass"}], signer=signer,
        actor=AUDITOR_1, at=at(11), sink=sink)
    names = set(zipfile.ZipFile(io.BytesIO(blob)).namelist())
    assert {f"evidence-packs/{pack.filename}", "audit/case-audit.json", "audit/case-audit.csv",
            "config/overlay-versions.json", "controls/control-mapping.json",
            "qa/qa-results.json", "manifest.json", "manifest.sig"} <= names
    report = ax.verify_auditor_bundle(blob)
    assert report["ok"], report["errors"]
    assert report["nested"][f"evidence-packs/{pack.filename}"] == "valid"
    zf = zipfile.ZipFile(io.BytesIO(blob))
    controls = {c["id"]: c for c in json.loads(zf.read("controls/control-mapping.json"))["controls"]}
    assert controls["FE-01"]["status"] == "evidenced"
    assert controls["FE-01"]["evidence"]["decision.approved"] == 1
    assert controls["CM-01"]["status"] == "no_evidence_in_range"      # reported, never hidden
    audit_doc = json.loads(zf.read("audit/case-audit.json"))
    assert audit_doc["chain"]["ok"] is True
    assert sink.events[-1].action == "export.audit_bundle"
    # a tampered nested pack fails the whole bundle
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as out:
        for n in zf.namelist():
            body = zf.read(n)
            out.writestr(n, body + b"x" if n.startswith("evidence-packs/") else body)
    assert ax.verify_auditor_bundle(bad.getvalue())["ok"] is False


def test_the_range_cuts_packs_and_events_and_only_auditors_or_the_mlro_export():
    sink, pack, signer = _closed_case()
    blob = ax.build_auditor_bundle(tenant=TENANT, since=at(5), until=at(10), packs=[pack],
                                   audit_events=sink.events, overlay_versions=[], qa_results=[],
                                   signer=signer, actor=MLRO_1, at=at(11), sink=log())
    names = zipfile.ZipFile(io.BytesIO(blob)).namelist()
    assert not [n for n in names if n.startswith("evidence-packs/")]
    for who in (ANALYST_2, CHECKER_1):
        with pytest.raises(PermissionError):
            ax.build_auditor_bundle(tenant=TENANT, since=None, until=None, packs=[],
                                    audit_events=[], overlay_versions=[], qa_results=[],
                                    signer=signer, actor=who, at=at(11), sink=log())


def test_the_audit_csv_cannot_execute_as_a_spreadsheet_formula():
    sink = ChainedLog()
    facts = case_facts()
    d.escalate(facts, actor=INVESTIGATOR_1, reason="=HYPERLINK(\"http://192.0.2.1\")", at=at(1),
               sink=sink)
    rows = list(csv.DictReader(io.StringIO(ax.audit_csv(sink.events).decode())))
    assert rows[0]["reason"].startswith("'=")


def test_a_changed_row_breaks_the_chain_at_that_row():
    sink, _, _ = _closed_case()
    events = list(sink.events)
    assert verify_chain(events) is None
    events[2] = replace(events[2], reason="edited in the database")
    assert verify_chain(events) == 2


# ---- the mirror into the BOSS security log (Phase 1 audit export, #667) -----------------------------

def test_every_case_event_mirrors_as_a_valid_boss_security_event_without_content():
    from boss_engine.identity import audit as boss_audit

    assert BOSS_EVENT_TYPE in boss_audit.EVENT_TYPES
    sink, _, _ = _closed_case()
    for event in sink.events:
        prepared = boss_audit.prepare(to_security_event(event, org_id="org_sample"))
        assert prepared.event_type == "pack.audit_event"
        details = prepared.details
        assert details["action"] == event.action and details["pack_event_hash"] == event.hash
        assert "before" not in details and "after" not in details and "reason" not in details
    # a reason or a narrative never crosses: only ids and enums from `after`
    escal = ChainedLog()
    d.escalate(case_facts(), actor=INVESTIGATOR_1, reason="Customer A told us about X", at=at(1),
               sink=escal)
    text = json.dumps(mirror_details(escal.events[0]))
    assert "Customer A" not in text and "told us" not in text


def test_the_mirror_is_called_for_every_chained_event():
    seen = []
    sink = ChainedLog(mirror=seen.append)
    d.escalate(case_facts(), actor=INVESTIGATOR_1, reason="r", at=at(1), sink=sink)
    assert [e.hash for e in seen] == [e.hash for e in sink.events]


def test_mirrored_case_events_ride_in_the_signed_boss_evidence_bundle(db, monkeypatch):
    """Against the real BOSS log (Postgres): mirror a case's events with boss_mirror, export the
    Phase 1 evidence bundle, verify it offline, and find every case event in it by its hash."""
    import base64

    from boss_engine.identity import audit_export, vault
    from case_decisions.audit import boss_mirror

    monkeypatch.setenv("BOSS_MASTER_KEY",
                       base64.b64encode(b"case-decisions-master-key-32byt!"[:32]).decode())
    monkeypatch.delenv("BOSS_MASTER_KEY_FILE", raising=False)
    vault.reset_master_key_cache()
    try:
        community_install(db)
        owner = fake_claim(db, name="Owner One", email="owner@example.com", via="setup_token",
                           now=NOW, cfg=settings())
        sink = ChainedLog(mirror=boss_mirror(org_id=S5_ORG, db=db))
        facts = case_facts()
        dec = d.propose_case_outcome(facts, maker=INVESTIGATOR_1, outcome="no_action",
                                     reason_code="NO-SUSPICION", at=at(1), policy=policy(),
                                     sink=sink)
        d.approve(dec, approver=MLRO_1, at=at(2), policy=policy(), sink=sink, facts=facts)
        blob = audit_export.evidence_bundle(S5_ORG, db=db, ctx=owner.ctx)
        report = audit_export.verify_bundle(blob)
        assert report["ok"], report["errors"]
        events = json.loads(zipfile.ZipFile(io.BytesIO(blob)).read("audit.json"))["events"]
        mirrored = {e["details"]["pack_event_hash"] for e in events
                    if e["event_type"] == "pack.audit_event"}
        assert {e.hash for e in sink.events} <= mirrored
    finally:
        vault.reset_master_key_cache()
