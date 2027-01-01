"""Acceptance: ingest, dedupe, scoring, routing, SLA timers and breach risk (SPEC §3.3–§3.4,
§5, §10). AT-01, AT-02, AT-03, AT-04, AT-07, AT-08, AT-09, AT-23 (the config half), plus
ingest through the Phase 1 connectors (mock_file_drop, mock_rest)."""
from __future__ import annotations

import csv
import json
import shutil
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from case_mgmt_support import AGENT_ID, Clock, add_customer, alert_row, make_core

from case_mgmt import CaseCore, Ingester, PackConfig, TransitionRefused
from case_mgmt.model import Alert
from case_mgmt.queues import breach_risk, case_clocks, sla_status
from case_mgmt.store import MemoryStore
from case_mgmt.seed import SEED_NOW, generate_seed, load_seed, sample_csv

SAMPLES = Path(__file__).resolve().parents[1] / "samples"


def _drop(tmp_path: Path, name: str) -> Path:
    inbound = tmp_path / "inbound" / "alerts"
    inbound.mkdir(parents=True, exist_ok=True)
    shutil.copy(SAMPLES / name, inbound / name)
    return inbound


def _seeded_customers(core: CaseCore) -> None:
    for c in generate_seed()["customers"]:
        add_customer(core, c["customer_id"], kyc=c["kyc_risk_rating"], segment=c["segment"])


def _connector(key: str, config: dict):
    from boss_engine.connectors.packs import create_connector

    return create_connector(key, config, seed=7)


# ---- AT-01 / AT-02 ----------------------------------------------------------------------------

def test_the_sample_files_are_the_generators_output():
    assert (SAMPLES / "alerts_sample_100.csv").read_text() == sample_csv(100)
    assert (SAMPLES / "alerts_sample_98_2_bad.csv").read_text() == sample_csv(
        100, missing_subject=2)


def test_at01_a_dropped_file_of_100_becomes_100_queued_alerts(tmp_path):
    core = make_core()
    _seeded_customers(core)
    inbound = _drop(tmp_path, "alerts_sample_100.csv")
    drop = _connector("mock_file_drop", {"drop_dir": str(inbound)})
    reports = Ingester(core).poll_drop("sample-sftp", drop)
    assert len(reports) == 1
    rep = reports[0]
    assert (rep.received, rep.created, rep.duplicate, rep.rejected) == (100, 100, 0, 0)
    assert len(core.store.list(Alert, state="queued")) == 100
    assert (inbound / "processed" / "alerts_sample_100.csv").is_file()
    assert not (inbound / "alerts_sample_100.csv").exists()
    done = [e for e in core.audit_log() if e["action"] == "ingest.file_processed"]
    assert done[-1]["after"]["received"] == 100 and done[-1]["after"]["created"] == 100
    # the cursor is stored: the next poll finds nothing new
    assert Ingester(core).poll_drop("sample-sftp", drop) == []


def test_at02_rejected_rows_are_listed_and_the_counts_reconcile(tmp_path):
    core = make_core()
    _seeded_customers(core)
    inbound = _drop(tmp_path, "alerts_sample_98_2_bad.csv")
    rep = Ingester(core).ingest_file("sample-sftp", inbound / "alerts_sample_98_2_bad.csv")
    assert (rep.created, rep.rejected) == (98, 2)
    assert rep.created + rep.duplicate + rep.rejected == rep.received == 100
    errors = inbound / "processed" / "alerts_sample_98_2_bad.csv.errors.csv"
    rows = list(csv.DictReader(errors.open()))
    assert [r["row"] for r in rows] == ["99", "100"]
    assert all("subject_customer_id" in r["reason"] for r in rows)
    assert sum(1 for e in core.audit_log() if e["action"] == "ingest.row_rejected") == 2


def test_a_file_is_idempotent_on_its_hash(tmp_path):
    core = make_core()
    _seeded_customers(core)
    inbound = _drop(tmp_path, "alerts_sample_100.csv")
    first = Ingester(core).ingest_file("sample-sftp", inbound / "alerts_sample_100.csv")
    again = inbound / "again.csv"
    shutil.copy(inbound / "processed" / "alerts_sample_100.csv", again)
    second = Ingester(core).ingest_file("sample-sftp", again)
    assert second.replayed and second.created == first.created == 100
    assert len(core.store.list(Alert)) == 100


def test_a_file_with_nothing_usable_moves_to_rejected(tmp_path):
    core = make_core()
    inbound = tmp_path / "in"
    inbound.mkdir()
    (inbound / "broken.csv").write_text("source_ref,type\nR1,not_a_type\n")
    rep = Ingester(core).ingest_file("sample-sftp", inbound / "broken.csv")
    assert rep.disposition == "rejected" and rep.rejected == 1
    assert (inbound / "rejected" / "broken.csv").is_file()
    assert (inbound / "rejected" / "broken.csv.errors.csv").is_file()


def test_the_file_drop_connectors_own_alert_files_are_read_through_a_mapping(tmp_path):
    """mock_file_drop seeds JSON alerts in its own shape (kind, account_id, transaction_id);
    an ingest source's mapping and the account -> customer lookup through the core-banking
    connector make them pack alerts."""
    overlay = {"integrations": {"ingest_sources": [{
        "id": "vendor-drop", "kind": "folder", "path": str(tmp_path), "schema": "vendor/v1",
        "mapping": {"source_ref": "id", "flagged_txn_ids": "transaction_id",
                    "typology_ids": "kind"},
        "expected_every_hours": 1}]}}
    core = make_core(overlay)
    drop = _connector("mock_file_drop", {"drop_dir": str(tmp_path)})
    bank = _connector("mock_core_banking", {})
    names = drop.call("seed_drop", count=3)
    for name in names:                       # the vendor's files carry no type or amount
        path = tmp_path / name
        doc = json.loads(path.read_text())
        doc.update(type="aml_tm", amount_total=1000)
        path.write_text(json.dumps(doc))
    reports = Ingester(core, core_banking=bank).poll_drop("vendor-drop", drop)
    assert sum(r.created + r.duplicate for r in reports) == 3, [r.errors for r in reports]
    alert = core.store.list(Alert)[0]
    assert alert.subject_customer_id.startswith("cus_")


# ---- AT-03 ------------------------------------------------------------------------------------

def test_at03_the_same_alert_again_over_rest_is_merged():
    core = make_core()
    add_customer(core, "CUST-A")
    ing = Ingester(core)
    first = ing.ingest_rows("sample-sftp", [alert_row("SRC-1", txns=("T1", "T2"))])
    again = ing.ingest_batch([alert_row("SRC-1-RESENT", txns=("T2", "T1"))],
                             idempotency_key="batch-1", actor=core.actor("svc-ingest"))
    assert (again.created, again.duplicate) == (0, 1)
    alerts = core.store.list(Alert)
    assert len(alerts) == 1 and alerts[0].source_refs == ["SRC-1", "SRC-1-RESENT"]
    assert alerts[0].alert_id == first.alert_ids[0]
    assert [e["action"] for e in core.audit_log(alerts[0].alert_id)].count(
        "alert.deduplicated") == 1


def test_a_match_on_a_closed_alert_makes_a_new_related_alert():
    core = make_core()
    add_customer(core, "CUST-A", kyc="low")
    ing = Ingester(core)
    aid = ing.ingest_rows("sample-sftp", [alert_row("S-1", amount="100", raw=0,
                                                    typologies="TYP-KYC-REFRESH")]).alert_ids[0]
    an = core.actor("analyst-1")
    core.transition_alert(aid, "claim", an)
    core.transition_alert(aid, "close_fp", an, {"reason_code": "FP-DATA-QUALITY", "note": "x"})
    rep = ing.ingest_rows("sample-sftp", [alert_row("S-2", amount="100", raw=0,
                                                    typologies="TYP-KYC-REFRESH",
                                                    txns=("S-1-T1", "S-1-T2"))])
    assert rep.created == 1
    assert core.alert(rep.alert_ids[0]).related_alert_id == aid


def test_a_rest_batch_is_idempotent_and_bounded():
    core = make_core()
    add_customer(core, "CUST-A")
    ing = Ingester(core)
    one = ing.ingest_batch([alert_row("R-1")], idempotency_key="k1")
    two = ing.ingest_batch([alert_row("R-1")], idempotency_key="k1")
    assert two.replayed and two.alert_ids == one.alert_ids
    with pytest.raises(TransitionRefused) as e:
        ing.ingest_batch([alert_row(f"R-{i}") for i in range(1001)], idempotency_key="k2")
    assert e.value.status == 413
    with pytest.raises(TransitionRefused):
        ing.ingest_batch([alert_row("R-9")], idempotency_key="")


def test_a_rest_source_is_pulled_through_the_mock_rest_connector():
    overlay = {"integrations": {"ingest_sources": [
        {"id": "tm-rest", "kind": "rest", "endpoint": "/v1/alerts", "schema": "alert-json/v1",
         "mapping": {}, "expected_every_hours": 1}]}}
    core = make_core(overlay)
    add_customer(core, "CUST-A")
    rest = _connector("mock_rest", {"endpoints": {
        "GET /v1/alerts": [alert_row("P-1"), alert_row("P-2", txns=("X",))]}})
    rep = Ingester(core).pull_rest("tm-rest", rest)
    assert rep.created == 2
    assert Ingester(core).pull_rest("tm-rest", rest).replayed


# ---- AT-04 ------------------------------------------------------------------------------------

def test_at04_alr_000123_scores_82_high_with_a_breakdown_and_routes_to_aml_high():
    core = CaseCore(MemoryStore())
    info = load_seed(core)
    alert = core.alert(info["j1_alert"])
    assert alert.alert_id == "ALR-000123"
    assert alert.typology_ids == ["TYP-FANOUT"] and alert.amount_total == Decimal("48000")
    assert core.customer(alert.subject_customer_id).kyc_risk_rating == "high"
    assert (alert.risk_score, alert.risk_band) == (82, "high")
    parts = alert.score_breakdown["components"]
    assert set(parts) == {"source", "typology", "kyc", "amount", "history", "pep"}
    assert parts["history"]["input"] == 3
    assert round(sum(p["contribution"] for p in parts.values()), 2) == 82.25
    assert alert.queue_id == "aml-high" and alert.state == "queued"
    assert alert.sla_due_at == alert.ingested_at + timedelta(hours=48)
    scored = [e for e in core.audit_log(alert.alert_id) if e["action"] == "alert.scored"]
    assert scored[0]["after"]["risk_score"] == 82


def test_the_seed_is_deterministic_and_synthetic():
    a, b = generate_seed(), generate_seed()
    assert a == b and generate_seed(seed=7) != a
    names = {c["display_name"] for c in a["customers"]}
    assert "Customer A" in names and all(n.startswith("Customer ") for n in names)
    assert {cp["name"] for cp in a["counterparties"]} >= {"Counterparty 7"}
    assert next(cp for cp in a["counterparties"]
                if cp["name"] == "Counterparty 7")["tags"] == ["screen:sanction"]
    assert 280 <= len(a["alerts"]) <= 320
    assert {r["type"] for r in a["alerts"]} == {"aml_tm", "fraud_card", "fraud_payment",
                                               "kyc_review", "screening"}


def test_the_loaded_seed_has_every_band_41_cases_and_two_sar_cases():
    core = CaseCore(MemoryStore(), clock=lambda: SEED_NOW)
    info = load_seed(core)
    assert info["next_case"] == "CASE-2026-0042"
    alerts = core.store.list(Alert)
    assert {a.risk_band for a in alerts} == {"low", "medium", "high", "critical"}
    cases = core.list_cases()
    assert len(cases) == 41
    open_ = [c for c in cases if c.state != "closed"]
    assert len(open_) == 15
    assert sorted(c.state for c in cases if c.state.startswith("sar")) == ["sar_drafting",
                                                                          "sar_ready"]
    assert core.verify_audit_chain()["valid"]
    inv = core.actor("investigator-1")
    core.transition_alert("ALR-000123", "claim", inv)
    assert core.transition_alert("ALR-000123", "promote", inv).case_id == "CASE-2026-0042"


# ---- AT-07 ------------------------------------------------------------------------------------

def test_at07_a_high_fraud_card_alert_is_amber_at_6h_and_breached_at_8h01():
    clock = Clock()
    core = make_core(clock=clock)
    add_customer(core, "CUST-A", kyc="high")
    rep = Ingester(core).ingest_rows("sample-sftp", [alert_row(
        "F-1", type_="fraud_card", amount="30000", raw=80, typologies="TYP-ACCOUNT-TAKEOVER")])
    alert = core.alert(rep.alert_ids[0])
    assert (alert.queue_id, alert.risk_band) == ("fraud-card", "high")
    assert alert.sla_due_at == alert.ingested_at + timedelta(hours=8)
    core.transition_alert(alert.alert_id, "claim", core.actor("analyst-1"))
    before = core.breach_count()
    clock.advance(hours=6)
    assert core.sla_tick() == {"warned": 1, "breached": 0}
    assert sla_status(core.alert(alert.alert_id), clock(), 75) == "amber"
    assert [n.kind for n in core.notifications("analyst-1")] == ["sla_warning"]
    clock.advance(hours=2, minutes=1)
    assert core.sla_tick() == {"warned": 0, "breached": 1}
    alert = core.alert(alert.alert_id)
    assert alert.breached and sla_status(alert, clock(), 75) == "red"
    assert "alert.sla_breached" in [e["action"] for e in core.audit_log(alert.alert_id)]
    assert core.breach_count() == before + 1
    # the queue owner (the MLRO here) heard at the warning and at the breach
    assert [n.kind for n in core.notifications("role:mlro")] == ["sla_warning", "sla_breached"]
    assert core.sla_tick() == {"warned": 0, "breached": 0}        # once, never again
    # a breach is never hidden: closing keeps the flag
    core.transition_alert(alert.alert_id, "close_fp", core.actor("analyst-1"),
                          {"reason_code": "FP-CUSTOMER-CONFIRMED", "note": "Card was lost."})
    assert core.alert(alert.alert_id).breached


def test_the_sla_pauses_in_fp_approval_only_when_configured():
    clock = Clock()
    core = make_core({"rules": {"sla_pause_on_approval": True}}, clock=clock)
    add_customer(core, "CUST-A", kyc="medium")
    aid = Ingester(core).ingest_rows("sample-sftp", [alert_row(
        "P-1", amount="9000", raw=40, typologies="TYP-STRUCTURING")]).alert_ids[0]
    due = core.alert(aid).sla_due_at
    an = core.actor("analyst-1")
    core.transition_alert(aid, "claim", an)
    core.transition_alert(aid, "close_fp", an, {"reason_code": "FP-DATA-QUALITY", "note": "x"})
    clock.advance(hours=10)
    alert = core.transition_alert(aid, "return", core.actor("checker-1"), {"comment": "More."})
    assert alert.sla_due_at == due + timedelta(hours=10)


# ---- AT-08 ------------------------------------------------------------------------------------

def test_at08_twelve_alerts_due_within_4h_at_one_per_hour_are_at_risk():
    now = SEED_NOW
    alerts = []
    for i in range(40):
        due = now + (timedelta(minutes=15 + i * 18) if i < 12 else timedelta(hours=10 + i))
        alerts.append(Alert(alert_id=f"ALR-{i:06d}", state="queued", queue_id="aml-high",
                            ingested_at=now - timedelta(hours=40), sla_due_at=due))
    risk = breach_risk(alerts, now, horizon_hours=4, clearance_rate_per_hour=1)
    assert risk["count"] == 12 and risk["first_breach_at"] == now + timedelta(minutes=15)


# ---- AT-09 ------------------------------------------------------------------------------------

def test_at09_a_p2_case_escalated_26_days_ago_is_overdue_with_4_days_left_on_the_sar_clock():
    clock = Clock(SEED_NOW - timedelta(days=26))
    core = make_core(clock=clock)
    add_customer(core, "CUST-A", kyc="high")
    aid = Ingester(core).ingest_rows("sample-sftp", [alert_row(
        "S-1", amount="48000", raw=75)]).alert_ids[0]
    inv = core.actor("investigator-1")
    core.transition_alert(aid, "claim", inv)
    case_id = core.transition_alert(aid, "promote", inv).case_id
    assert core.case(case_id).priority == "P2"
    core.transition_case(case_id, "start", inv)
    core.transition_case(case_id, "escalate", inv, {"reason": "Fan-out to a sanctioned party."})
    core.transition_case(case_id, "start", core.actor("mlro-1"), {"owner_id": "investigator-1"})
    core.transition_case(case_id, "propose", inv, {"outcome": "sar_filed",
                                                   "reason_code": "TP-SAR"})
    clock.at = SEED_NOW
    clocks = case_clocks(core.config, core.case(case_id), clock())
    assert clocks["sla_overdue"] and clocks["sla_days"] == 15
    assert clocks["sar_deadline"]["days_left"] == 4
    assert clocks["sar_deadline"]["label"] == "4 days left" and clocks["sar_deadline"]["red"]
    view = core.case_view(case_id, inv)
    assert view["clocks"]["sar_deadline"]["label"] == "4 days left"


# ---- AT-23 (the config half) ------------------------------------------------------------------

def test_at23_the_new_sla_and_required_field_apply_to_new_alerts():
    queues = PackConfig().queues
    next(q for q in queues if q["id"] == "fraud-card")["sla_hours"]["high"] = 6
    overlay = {"rules": {"queues": queues}, "fields": {"alert_fields": [{
        "key": "branch_code", "label": "Branch code", "type": "string", "required": True,
        "data_class": "I", "applies_to_types": ["fraud_card", "fraud_payment"]}]}}
    core = make_core(overlay)
    add_customer(core, "CUST-A", kyc="high")
    ing = Ingester(core)
    rep = ing.ingest_rows("sample-sftp", [
        alert_row("F-1", type_="fraud_card", amount="30000", raw=80,
                  typologies="TYP-ACCOUNT-TAKEOVER"),
        alert_row("F-2", type_="fraud_card", amount="30000", raw=80,
                  typologies="TYP-ACCOUNT-TAKEOVER", branch_code="BR-017"),
        alert_row("A-1", amount="100")])
    assert (rep.created, rep.rejected) == (2, 1)
    assert "branch_code: required" in rep.errors[0]["reason"]
    fraud = core.alert(rep.alert_ids[0])
    assert fraud.custom_fields == {"branch_code": "BR-017"}
    assert fraud.sla_due_at == fraud.ingested_at + timedelta(hours=6)


def test_an_unrouted_alert_lands_in_unrouted_with_a_24h_sla():
    queues = [q for q in PackConfig().queues if q["id"] != "kyc-reviews"]
    core = make_core({"rules": {"queues": queues}})
    add_customer(core, "CUST-A")
    aid = Ingester(core).ingest_rows("sample-sftp", [alert_row(
        "K-1", type_="kyc_review", typologies="TYP-KYC-REFRESH")]).alert_ids[0]
    alert = core.alert(aid)
    assert alert.queue_id == "unrouted"
    assert alert.sla_due_at == alert.ingested_at + timedelta(hours=24)


def test_the_assistant_cannot_post_alerts_or_claim():
    core = make_core()
    add_customer(core, "CUST-A")
    aid = Ingester(core).ingest_rows("sample-sftp", [alert_row("Z-1")]).alert_ids[0]
    with pytest.raises(TransitionRefused) as e:
        core.transition_alert(aid, "claim", core.actor(AGENT_ID))
    assert e.value.status == 403
