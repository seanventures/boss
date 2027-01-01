"""The pack API the web views call (Phase 3, feat/p3-attest): signed-out is 401, roles gate owner
assignment, the schedule run and the audit log; refusals answer with their code and reason; the
report downloads as JSON and PDF carrying the same content hash, and each export is audited."""
from __future__ import annotations

import pytest

from ._support import NOW, at, seeded
from reg_attest import report
from reg_attest.attestation import Actor
from reg_attest.routes import PREFIX, PackState, build_app

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

ROLES = {"admin-1": {"compliance_admin"}, "lead-1": {"compliance_lead"},
         "reviewer-1": {"compliance_reviewer"}, "owner-1": {"control_owner"},
         "owner-2": {"control_owner", "compliance_reviewer"}, "auditor-1": {"auditor"}}


@pytest.fixture()
def world():
    svc = seeded()
    clock = {"now": NOW}
    state = PackState(register=svc.register, service=svc, clock=lambda: clock["now"])

    def resolve(request):
        who = request.headers.get("x-test-user")
        return Actor(who, frozenset(ROLES.get(who, ()))) if who else None

    client = TestClient(build_app(state, resolve))

    def call(method, path, user=None, **kw):
        headers = {"x-test-user": user} if user else {}
        return client.request(method, PREFIX + path, headers=headers, **kw)

    return svc, clock, call


def test_signed_out_is_401_everywhere(world):
    _, _, call = world
    for path in ("/me", "/obligations", "/controls/ctl-100", "/attestations/inbox", "/gaps", "/report"):
        assert call("GET", path).status_code == 401, path


def test_the_owner_attests_through_the_inbox_and_the_checker_approves(world):
    svc, clock, call = world
    assert call("POST", "/schedule/run", "owner-1").status_code == 403
    run = call("POST", "/schedule/run", "lead-1").json()
    assert len(run["opened"]) == 4 and run["unowned_controls"] == []
    inbox = call("GET", "/attestations/inbox", "owner-1").json()
    hi = next(i for i in inbox["items"] if i["attestation"]["control_id"] == "ctl-300")
    assert hi["why"] == "attest" and {e["id"] for e in hi["evidence_options"]} == {"ev-300-a", "ev-300-b"}
    att_id = hi["attestation"]["id"]
    bad = call("POST", f"/attestations/{att_id}/submit", "owner-1",
               json={"statement": "ok", "evidence_links": ["javascript:alert(1)"]})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "bad_evidence_link"
    assert call("POST", f"/attestations/{att_id}/submit", "owner-2",
                json={"statement": "ok", "evidence_links": ["ev-300-a"]}).status_code == 403
    ok = call("POST", f"/attestations/{att_id}/submit", "owner-1",
              json={"statement": "Yearly test ran.", "evidence_links": ["ev-300-a"]})
    assert ok.status_code == 200 and ok.json()["status"] == "pending_review"
    review_inbox = call("GET", "/attestations/inbox", "reviewer-1").json()["items"]
    assert [i["why"] for i in review_inbox] == ["review"]
    assert call("POST", f"/attestations/{att_id}/review", "reviewer-1",
                json={"approve": True}).json()["status"] == "attested"
    again = call("POST", f"/attestations/{att_id}/review", "reviewer-1", json={"approve": True})
    assert again.status_code == 409
    detail = call("GET", "/controls/ctl-300", "auditor-1").json()
    assert detail["status"] == "attested" and detail["maker_checker"] is True
    assert [o["obligation"]["id"] for o in detail["obligations"]] == ["obl-003"]
    assert [a["action"] for a in detail["audit"]] == ["attestation.opened", "attestation.refused",
                                                      "attestation.refused", "attestation.submitted",
                                                      "attestation.approved", "attestation.refused"]
    assert call("GET", "/controls/ctl-999", "owner-1").status_code == 404


def test_owner_assignment_needs_admin_or_lead(world):
    _, _, call = world
    assert call("PUT", "/controls/ctl-100/owner", "owner-1", json={"owner_id": "owner-2"}).status_code == 403
    r = call("PUT", "/controls/ctl-100/owner", "admin-1", json={"owner_id": "owner-2"})
    assert r.status_code == 200 and r.json()["owner_id"] == "owner-2"


def test_escalation_through_the_schedule_run(world):
    svc, clock, call = world
    call("POST", "/schedule/run", "admin-1")
    clock["now"] = at(2027, 1, 30)
    run = call("POST", "/schedule/run", "admin-1").json()
    assert {(n["recipient_id"], n["level"]) for n in run["notifications"]} >= {
        ("owner-1", 1), ("manager-1", 2), ("lead-1", 3)}
    assert {i["why"] for i in call("GET", "/attestations/inbox", "lead-1").json()["items"]} == {"escalated"}


def test_register_gaps_and_filters(world):
    _, _, call = world
    reg = call("GET", "/obligations?regulation=SYN-OPRES&version=2026.2", "owner-1").json()
    assert sorted(r["obligation"]["id"] for r in reg["rows"]) == ["obl-003", "obl-004"]
    assert {"regulation": "SYN-RECORDS", "version": "2025.1"} in reg["regulations"]
    assert call("GET", "/obligations?status=nope", "owner-1").status_code == 422
    gaps = call("GET", "/gaps", "owner-1").json()["items"]
    assert [g["id"] for g in gaps] == ["gap-001", "gap-002"], "open gaps first"
    assert gaps[0]["obligation"]["citation"] == "SYN-OPRES 6.1"


def test_report_exports_carry_one_content_hash_and_are_audited(world):
    svc, _, call = world
    call("POST", "/schedule/run", "lead-1")
    j = call("GET", "/report?download=1&regulation=SYN-OPRES", "auditor-1")
    assert j.status_code == 200 and "attachment" in j.headers["content-disposition"]
    assert report.verify_report_json(j.content)["ok"]
    pdf = call("GET", "/report.pdf?regulation=SYN-OPRES", "auditor-1")
    assert pdf.content.startswith(b"%PDF-")
    assert pdf.headers["x-content-sha256"] == j.headers["x-content-sha256"]
    exported = [e for e in svc.audit.events() if e.action == "report.exported"]
    assert [e.details["format"] for e in exported] == ["json", "pdf"]
    assert all(e.actor_id == "auditor-1" for e in exported)


def test_the_audit_log_is_for_auditors_admins_and_the_lead(world):
    _, _, call = world
    assert call("GET", "/audit", "owner-1").status_code == 403
    log = call("GET", "/audit", "auditor-1").json()
    assert log["verification"]["ok"] and log["events"][0]["action"] == "owner.assigned"


def test_an_exception_is_raised_by_the_owner_and_closed_by_someone_else(world):
    svc, _, call = world
    call("POST", "/schedule/run", "lead-1")
    hi = next(i for i in call("GET", "/attestations/inbox", "owner-1").json()["items"]
              if i["attestation"]["control_id"] == "ctl-100")
    aid = hi["attestation"]["id"]
    r = call("POST", f"/attestations/{aid}/submit", "owner-1",
             json={"statement": "The map review was skipped.", "outcome": "exception"})
    assert r.status_code == 200 and r.json()["status"] == "exception"
    assert call("POST", f"/attestations/{aid}/close", "owner-1",
                json={"note": "done", "evidence_links": ["ev-100-a"]}).status_code == 403
    assert [i["why"] for i in call("GET", "/attestations/inbox", "lead-1").json()["items"]
            if i["attestation"]["id"] == aid] == ["close_exception"]
    ok = call("POST", f"/attestations/{aid}/close", "lead-1",
              json={"note": "Review ran late; map current.", "evidence_links": ["ev-100-a"]})
    assert ok.status_code == 200 and ok.json()["exception_closed_by"] == "lead-1"
    assert call("POST", f"/attestations/{aid}/close", "lead-1",
                json={"note": "x", "evidence_links": ["ev-100-a"]}).status_code == 409


def test_the_csv_export_carries_the_same_content_hash(world):
    _, _, call = world
    j = call("GET", "/report?download=1", "auditor-1")
    c = call("GET", "/report.csv", "auditor-1")
    assert c.status_code == 200 and c.headers["content-type"].startswith("text/csv")
    assert c.headers["x-content-sha256"] == j.headers["x-content-sha256"]
    assert c.text.splitlines()[0].startswith("regulation,version,citation,obligation_id")
