"""Acceptance: the audit chain (AT-21), tipping-off protection (AT-16, the case-core half), PII
masking (AT-26), the HTTP API's shape, and the Postgres store (run where a test Postgres is
configured: BOSS_TEST_PG_URL, as in CI)."""
from __future__ import annotations

import base64
import os
import uuid
from decimal import Decimal

import pytest
from case_mgmt_support import AGENT_ID, add_customer, alert_row, ingest_one, make_core

from case_mgmt import CaseCore, Ingester, TransitionRefused
from case_mgmt.api import PREFIX, create_app, token_digest
from case_mgmt.model import Alert, Case
from case_mgmt.store import VersionConflict


def _sar_case(core: CaseCore) -> str:
    add_customer(core, "CUST-A", kyc="high")
    a = ingest_one(core, ref="J1", amount="48000", raw=75)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    case_id = core.transition_alert(a.alert_id, "promote", inv).case_id
    core.transition_case(case_id, "start", inv)
    core.transition_case(case_id, "propose", inv, {"outcome": "sar_filed",
                                                   "reason_code": "TP-SAR"})
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    core.transition_case(case_id, "approve", core.actor("mlro-1"))
    return case_id


# ---- AT-21 ------------------------------------------------------------------------------------

def test_at21_the_chain_verifies_and_a_changed_row_names_the_first_broken_event():
    core = make_core()
    case_id = _sar_case(core)
    mlro = core.actor("mlro-1")
    core.transition_case(case_id, "mark_ready", mlro)
    core.transition_case(case_id, "record_filing", mlro,
                         {"external_ref": "TEST-REF-001", "filed_at": "2026-12-30"})
    core.transition_case(case_id, "close", mlro)
    report = core.verify_audit_chain()
    assert report["valid"] and report["first_broken"] is None and report["count"] > 20
    events = core.audit_log()
    target = events[len(events) // 2]
    core.store.tamper_audit(core.tenant, target["seq"], reason="edited in the database")
    report = core.verify_audit_chain()
    assert not report["valid"] and report["first_broken"] == target["event_id"]


def test_the_case_trail_is_in_order():
    core = make_core()
    case_id = _sar_case(core)
    actions = [e["action"] for e in core.audit_log(case_id)]
    assert actions[:2] == ["case.created", "case.alert_linked"]
    order = ["case.state_changed", "decision.proposed", "decision.approved",
             "decision.routed_next_tier", "decision.approved", "case.state_changed"]
    it = iter(actions)
    assert all(a in it for a in order), actions


def test_a_refused_write_leaves_no_partial_state():
    core = make_core()
    add_customer(core, "CUST-A")
    a = ingest_one(core)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    core.alert_machine.add_guard("promote", lambda alert, ctx: None)
    before = (len(core.list_cases()), len(core.audit_log()))
    core.alert_machine.add_guard("promote", lambda alert, ctx: "blocked for the test")
    with pytest.raises(TransitionRefused):
        core.transition_alert(a.alert_id, "promote", inv)
    assert (len(core.list_cases()), len(core.audit_log())) == before
    assert core.alert(a.alert_id).state == "in_triage"


def test_a_stale_write_is_refused():
    core = make_core()
    add_customer(core, "CUST-A")
    a = ingest_one(core)
    one, two = core.alert(a.alert_id), core.alert(a.alert_id)
    one.assignee_id = "analyst-1"
    core.store.put(one)
    two.assignee_id = "analyst-2"
    with pytest.raises(VersionConflict):
        core.store.put(two)


# ---- AT-16 (case-core half) -------------------------------------------------------------------

def test_at16_outside_the_sar_circle_no_sar_shows_and_sar_actions_are_404():
    core = make_core()
    case_id = _sar_case(core)
    outsider = core.actor("analyst-2")
    view = core.case_view(case_id, outsider)
    assert view["state"] == "pending_closure" and view["sar_restricted"]
    assert view["outcome"] is None and view["proposed_outcome"] is None
    assert "sar_deadline" not in view["clocks"]
    assert "sar" not in " ".join(view["allowed_actions"])
    with pytest.raises(TransitionRefused) as e:
        core.transition_case(case_id, "mark_ready", outsider)
    assert e.value.status == 404
    insider = core.case_view(case_id, core.actor("mlro-1"))
    assert insider["state"] == "sar_drafting" and insider["outcome"] == "sar_filed"
    assert core.case_view(case_id, core.actor("investigator-1"))["state"] == "sar_drafting"


# ---- AT-26 ------------------------------------------------------------------------------------

def test_at26_qa_sees_masked_pii_and_an_investigators_unmask_is_logged():
    core = make_core()
    add_customer(core, "CUST-A", name="Customer A")
    a = ingest_one(core)
    qa = core.alert_view(a.alert_id, core.actor("qa-1"), unmask=True)
    assert qa["subject"]["masked"] and not qa["subject"]["can_unmask"]
    assert qa["subject"]["display_name"] != "Customer A"
    assert qa["subject"]["national_id"].endswith("1234") and "•" in qa["subject"]["national_id"]
    assert not [e for e in core.audit_log() if e["action"] == "pii.unmask"]
    inv = core.alert_view(a.alert_id, core.actor("investigator-1"), unmask=True)
    assert inv["subject"]["display_name"] == "Customer A"
    unmasks = [e for e in core.audit_log() if e["action"] == "pii.unmask"]
    assert [e["actor"] for e in unmasks] == ["investigator-1"]
    auditor = core.alert_view(a.alert_id, core.actor("auditor-1"), unmask=True)
    assert auditor["subject"]["masked"]
    core2 = make_core({"rules": {"auditor_pii_unmasked": True}})
    add_customer(core2, "CUST-A", name="Customer A")
    b = ingest_one(core2)
    assert not core2.alert_view(b.alert_id, core2.actor("auditor-1"),
                                unmask=True)["subject"]["masked"]


# ---- notes and attachments --------------------------------------------------------------------

def test_notes_and_attachments_are_hashed_classified_and_audited():
    core = make_core()
    add_customer(core, "CUST-A")
    a = ingest_one(core)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    case_id = core.transition_alert(a.alert_id, "promote", inv).case_id
    core.add_note(inv, "Team note", case_id=case_id)
    core.add_note(core.actor("mlro-1"), "Sensitive", case_id=case_id, visibility="mlro_only")
    assert [n.body for n in core.notes(core.actor("analyst-1"), case_id=case_id)] == \
        ["Team note"]
    assert len(core.notes(core.actor("mlro-1"), case_id=case_id)) == 2
    att = core.add_attachment(inv, filename="kyc.pdf", content=b"%PDF-1.4 synthetic",
                              mime="application/pdf", data_class="P", case_id=case_id)
    assert att.sha256 == __import__("hashlib").sha256(b"%PDF-1.4 synthetic").hexdigest()
    assert core.attachment_content(att.attachment_id) == b"%PDF-1.4 synthetic"
    with pytest.raises(TransitionRefused):
        core.add_attachment(core.actor(AGENT_ID), filename="x", content=b"x", case_id=case_id)
    assert {"note.added", "attachment.uploaded"} <= {e["action"]
                                                     for e in core.audit_log(case_id)}


def test_linking_an_alert_updates_the_exposure_and_band():
    core = make_core()
    add_customer(core, "CUST-A", kyc="high")
    a = ingest_one(core, ref="L-1", amount="1000", raw=10)
    b = ingest_one(core, ref="L-2", amount="48000", raw=90)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    case_id = core.transition_alert(a.alert_id, "promote", inv).case_id
    assert core.suggested_links(case_id) == [b.alert_id]
    core.transition_alert(b.alert_id, "claim", inv)
    core.transition_alert(b.alert_id, "link_case", inv, {"case_id": case_id})
    case = core.case(case_id)
    assert case.linked_alert_ids == [a.alert_id, b.alert_id]
    assert case.exposure_amount == Decimal("49000")
    assert case.risk_band == core.alert(b.alert_id).risk_band


# ---- the HTTP API -----------------------------------------------------------------------------

def _client(core: CaseCore):
    from fastapi.testclient import TestClient

    tokens = {uid: f"tok-{uid}" for uid in ("analyst-1", "checker-1", "qa-1", "auditor-1",
                                            "svc-ingest", AGENT_ID, "investigator-1")}
    app = create_app(core, token_digests={token_digest(t): uid for uid, t in tokens.items()})
    client = TestClient(app)

    def as_(uid):
        return {"Authorization": f"Bearer {tokens[uid]}"}
    return client, as_


def test_the_api_ingests_triages_and_refuses_in_one_shape():
    core = make_core()
    add_customer(core, "CUST-A", kyc="medium")
    client, as_ = _client(core)
    assert client.get(f"{PREFIX}/alerts").status_code == 401
    body = {"alerts": [alert_row("API-1", amount="9000", raw=40,
                                 typologies="TYP-STRUCTURING")]}
    r = client.post(f"{PREFIX}/alerts", json=body, headers=as_("analyst-1"))
    assert r.status_code == 403
    r = client.post(f"{PREFIX}/alerts", json=body,
                    headers={**as_("svc-ingest"), "Idempotency-Key": "b-1"})
    assert r.status_code == 201 and r.json()["created"] == 1
    again = client.post(f"{PREFIX}/alerts", json=body,
                        headers={**as_("svc-ingest"), "Idempotency-Key": "b-1"})
    assert again.status_code == 200 and again.json()["replayed"]
    aid = r.json()["alert_ids"][0]
    r = client.post(f"{PREFIX}/alerts/{aid}/transition",
                    json={"action": "close_fp", "reason_code": "FP-DATA-QUALITY", "note": "x"},
                    headers=as_("analyst-1"))
    assert r.status_code == 409
    assert r.json() == {"error": "invalid_transition", "reason":
                        "close_fp is not allowed from queued", "allowed": ["claim"],
                        "action": "close_fp", "state": "queued"}
    r = client.post(f"{PREFIX}/alerts/{aid}/transition", json={"action": "claim"},
                    headers=as_(AGENT_ID))
    assert r.status_code == 403 and r.json()["error"] == "agent_cannot_decide"
    r = client.post(f"{PREFIX}/alerts/{aid}/transition", json={"action": "claim"},
                    headers=as_("analyst-1"))
    assert r.status_code == 200 and r.json()["state"] == "in_triage"
    assert "close_fp" in r.json()["allowed_actions"]
    r = client.post(f"{PREFIX}/alerts/{aid}/transition",
                    json={"action": "close_fp", "reason_code": "FP-DATA-QUALITY",
                          "note": "Feed glitch."}, headers=as_("analyst-1"))
    assert r.json()["state"] == "pending_fp_approval"
    r = client.post(f"{PREFIX}/alerts/{aid}/transition", json={"action": "approve"},
                    headers=as_("checker-1"))
    assert r.status_code == 200 and r.json()["state"] == "closed_fp"
    listed = client.get(f"{PREFIX}/alerts", headers=as_("qa-1")).json()["alerts"]
    assert listed[0]["subject"]["masked"]
    assert client.get(f"{PREFIX}/alerts/{aid}?unmask=true",
                      headers=as_("qa-1")).status_code == 403
    assert client.get(f"{PREFIX}/audit/verify", headers=as_("analyst-1")).status_code == 403
    verify = client.get(f"{PREFIX}/audit/verify", headers=as_("auditor-1")).json()
    assert verify["valid"]
    queues = client.get(f"{PREFIX}/queues", headers=as_("analyst-1")).json()["queues"]
    assert {q["id"] for q in queues} >= {"aml-standard", "aml-high", "fraud-card",
                                          "unrouted"}
    assert client.get("/healthz").json() == {"ok": True}


def test_the_api_cases_attachments_and_tipping_off():
    core = make_core()
    case_id = _sar_case(core)
    client, as_ = _client(core)
    r = client.get(f"{PREFIX}/cases/{case_id}", headers=as_("analyst-1"))
    assert r.status_code == 200 and r.json()["state"] == "pending_closure"
    r = client.post(f"{PREFIX}/cases/{case_id}/transition", json={"action": "mark_ready"},
                    headers=as_("analyst-1"))
    assert r.status_code == 404
    content = base64.b64encode(b"synthetic statement").decode()
    r = client.post(f"{PREFIX}/cases/{case_id}/attachments",
                    json={"filename": "statement.txt", "content_base64": content,
                          "data_class": "C"}, headers=as_("investigator-1"))
    assert r.status_code == 201 and len(r.json()["sha256"]) == 64
    listed = client.get(f"{PREFIX}/cases", headers=as_("analyst-1")).json()["cases"]
    assert [c["state"] for c in listed] == ["pending_closure"]


def test_two_workers_on_one_store_see_the_same_attachment():
    """Two CaseCore instances (two API workers) over one store: what one stores, the other
    reads. The bytes live in the store, never in a worker's memory."""
    from case_mgmt import PackConfig
    from case_mgmt.store import MemoryStore

    shared = MemoryStore()
    one = make_core()
    one.store = shared
    for uid in ("investigator-1",):
        one.upsert_user(uid, roles=("investigator",))
    two = CaseCore(shared, PackConfig())
    add_customer(one, "CUST-A")
    a = ingest_one(one)
    inv = one.actor("investigator-1")
    one.transition_alert(a.alert_id, "claim", inv)
    case_id = one.transition_alert(a.alert_id, "promote", inv).case_id
    att = one.add_attachment(inv, filename="id.pdf", content=b"synthetic id", case_id=case_id)
    assert two.attachment_content(att.attachment_id) == b"synthetic id"


def test_the_app_refuses_to_start_without_a_database(monkeypatch):
    from case_mgmt import serve

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as e:
        serve.build()
    assert "DATABASE_URL is not set" in str(e.value)
    with pytest.raises(ValueError):
        CaseCore(None)                         # no store is never silently a memory store


def test_nothing_outside_the_tests_builds_a_memory_store():
    from pathlib import Path

    api = Path(__file__).resolve().parents[1] / "app" / "api" / "case_mgmt"
    users = [p.name for p in api.glob("*.py") if p.name != "store.py"
             and "MemoryStore(" in p.read_text(encoding="utf-8")]
    assert users == []


# ---- Postgres ---------------------------------------------------------------------------------

@pytest.fixture
def pg_store():
    base = os.environ.get("BOSS_TEST_PG_URL")
    if not base:
        pytest.skip("no test Postgres (BOSS_TEST_PG_URL); CI sets it")
    import psycopg

    from case_mgmt.store import PgStore

    name = f"boss_test_case_mgmt_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(f"{base.rstrip('/')}/postgres", autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    store = PgStore(f"{base.rstrip('/')}/{name}")
    try:
        store.migrate()
        store.migrate()                       # idempotent
        yield store
    finally:
        conn = getattr(store._local, "conn", None)
        if conn is not None:
            conn.close()
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def test_the_postgres_store_runs_the_same_flow(pg_store):
    from case_mgmt import PackConfig
    from case_mgmt_support import STAFF

    core = CaseCore(pg_store, PackConfig())
    for uid, (name, roles) in STAFF.items():
        core.upsert_user(uid, display_name=name, roles=roles)
    add_customer(core, "CUST-A", kyc="medium")
    rep = Ingester(core).ingest_rows("sample-sftp", [alert_row("PG-1", amount="9000", raw=40,
                                                               typologies="TYP-STRUCTURING")])
    dup = Ingester(core).ingest_rows("sample-sftp", [alert_row("PG-1b", txns=("PG-1-T1",
                                                                              "PG-1-T2"),
                                                               amount="9000", raw=40,
                                                               typologies="TYP-STRUCTURING")])
    assert (rep.created, dup.duplicate) == (1, 1)
    aid = rep.alert_ids[0]
    alert = core.alert(aid)
    assert alert.source_refs == ["PG-1", "PG-1b"] and alert.amount_total == Decimal("9000")
    an = core.actor("analyst-1")
    core.transition_alert(aid, "claim", an)
    core.transition_alert(aid, "close_fp", an, {"reason_code": "FP-DATA-QUALITY", "note": "x"})
    with pytest.raises(TransitionRefused):
        core.transition_alert(aid, "approve", an)
    assert core.transition_alert(aid, "approve", core.actor("checker-1")).state == "closed_fp"
    assert core.store.list(Alert, state=["closed_fp"])[0].alert_id == aid
    assert core.verify_audit_chain()["valid"]
    stale = core.alert(aid)
    stale.version -= 1
    with pytest.raises(VersionConflict):
        core.store.put(stale)
    import psycopg

    with pytest.raises(psycopg.errors.RaiseException):
        pg_store._exec("UPDATE cm_audit_events SET reason = 'x' WHERE seq = 1")
    inv = core.actor("investigator-1")
    aid2 = Ingester(core).ingest_rows("sample-sftp", [alert_row("PG-2")]).alert_ids[0]
    core.transition_alert(aid2, "claim", inv)
    case_id = core.transition_alert(aid2, "promote", inv).case_id
    assert isinstance(core.case(case_id), Case) and core.case(case_id).linked_alert_ids == [aid2]
    # two workers: a second store instance (its own connection) reads the same attachment
    from case_mgmt.store import PgStore

    att = core.add_attachment(inv, filename="stmt.pdf", content=b"synthetic statement",
                              case_id=case_id)
    worker_two = CaseCore(PgStore(pg_store.conninfo), PackConfig())
    assert worker_two.attachment_content(att.attachment_id) == b"synthetic statement"
    with pytest.raises(psycopg.errors.RaiseException):
        pg_store._exec("UPDATE cm_blobs SET content = 'x'")
