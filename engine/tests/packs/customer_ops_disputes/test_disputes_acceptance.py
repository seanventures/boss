"""The disputes pack's acceptance tests, one per `acceptance_tests` id in
packs/customer-ops-disputes/boss-pack.yaml, each written given / when / then.

They drive the pack app over HTTP (the real routes, the real service, the framework's connector
mocks), on the sandbox business clock, so every date below is exact."""
from __future__ import annotations

import re

import pytest

from ._support import CUSTOMER, CUSTOMER_USER, PACK_ROOT, Desk  # noqa: I001 (sets the path)

from disputes_app.audit import verify_chain  # noqa: E402
from disputes_app.payments import PaymentsRail  # noqa: E402


@pytest.fixture()
def desk() -> Desk:
    return Desk()


def test_customer_intake_gets_a_reference(desk):
    # Given a cardholder with a card payment inside its window
    txn = desk.open_txn("13.1")
    # When they dispute it themselves
    out = desk.intake(CUSTOMER_USER, "13.1", txn)
    # Then they get a reference and an access code
    dispute = out["dispute"]
    assert dispute["id"] == "DSP-2025-00001" and out["access_code"] == "CODE0001"
    assert dispute["state"] == "submitted" and dispute["channel"] == "customer"
    assert "portal" not in dispute, "the access code's hash never leaves the store"
    # ... the SLA clocks start
    clocks = {c["key"]: c for c in dispute["sla_status"]["clocks"]}
    assert clocks["acknowledge"]["due"] == "2025-04-08T09:00:00Z"
    assert clocks["resolution"]["due"] == "2025-05-22T09:00:00Z"
    assert clocks["provisional_credit"]["due"] == "2025-04-21T23:59:59Z"   # 10 business days
    assert {c["status"] for c in clocks.values()} <= {"on_track", "n/a"}
    # ... and a provisional credit is proposed for a person to approve (nothing moved yet)
    assert dispute["provisional_credit"]["status"] == "proposed"
    approval = desk.approval_for(dispute["id"], "provisional_credit")
    assert approval["status"] == "pending" and approval["maker_id"] == "system:policy"
    assert approval["amount_minor"] == txn["amount_minor"]
    actions = [e["action"] for e in desk.ok("GET", f"/disputes/{dispute['id']}/audit",
                                            "usr_auditor1")]
    assert actions == ["dispute.submitted", "payment.proposed"]


def test_outside_the_window_is_refused(desk):
    # Given a card payment older than its reason code's chargeback window (11.3: 75 days)
    old = next(t for t in desk.card_debits() if "11.3" not in t["open_reason_codes"])
    # When anyone disputes it
    res = desk.call("POST", "/disputes", "usr_rep1", {
        "customer_id": CUSTOMER, "transaction_id": old["id"], "reason_code": "11.3",
        "description": "Not authorised (synthetic)."})
    # Then the intake is refused, and nothing is stored
    assert res.status_code == 422 and res.json()["error"] == "outside_chargeback_window"
    assert desk.ok("GET", "/disputes", "usr_super1") == []
    assert desk.ok("GET", "/audit", "usr_auditor1") == []


def test_chargeback_needs_evidence_and_a_person(desk):
    # Given a dispute under review
    dispute_id = desk.intake(code="13.1")["dispute"]["id"]
    desk.ok("POST", f"/disputes/{dispute_id}/claim", "usr_analyst1")
    # When it is filed with no evidence
    res = desk.call("POST", f"/disputes/{dispute_id}/chargeback", "usr_analyst1")
    # Then it is refused
    assert res.status_code == 409 and res.json()["error"] == "evidence_required"
    # When the AI assistant (an agent identity) tries to file it, even with evidence
    desk.ok("POST", f"/disputes/{dispute_id}/evidence", "usr_analyst1", {
        "kind": "receipt", "title": "Order confirmation", "content_base64": "aGVsbG8="})
    desk.ok("POST", f"/disputes/{dispute_id}/notes", "agt_assistant",
            {"text": "Suggest reason 13.1: no delivery scan on the order."})
    res = desk.call("POST", f"/disputes/{dispute_id}/chargeback", "agt_assistant")
    # Then it is refused: filing is a person's decision
    assert res.status_code == 403 and res.json()["error"] == "agent_cannot_decide"
    # When the analyst files it with evidence
    filed = desk.ok("POST", f"/disputes/{dispute_id}/chargeback", "usr_analyst1")
    # Then it is with the network, and the network's deadline is recorded
    assert filed["state"] == "chargeback_filed"
    assert filed["network"]["opened_on"] == "2025-04-07"
    assert filed["network"]["representment_due"] == "2025-04-27"        # 13.1: 20 days
    clocks = {c["key"]: c for c in filed["sla_status"]["clocks"]}
    assert clocks["file_chargeback"]["status"] == "met"
    assert clocks["representment"]["due"] == "2025-04-27T23:59:59Z"
    evidence = filed["evidence"][0]
    assert evidence["sha256"] == ("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b"
                                  "9824")
    assert filed["notes"][0]["author_kind"] == "agent"


def test_representment_then_network_decision(desk):
    # Given a filed chargeback whose provisional credit was paid
    dispute_id = desk.intake(code="13.3")["dispute"]["id"]
    credit = desk.approval_for(dispute_id, "provisional_credit")
    desk.ok("POST", f"/approvals/{credit['id']}/approve", desk.checker_for(credit))
    desk.file(dispute_id)
    # When the merchant represents, and the network decides for the merchant
    represented = desk.ok("POST", f"/disputes/{dispute_id}/representment", "usr_analyst1",
                          {"evidence": "Proof of delivery signed at the door (synthetic)."})
    assert represented["state"] == "represented"
    assert represented["evidence"][-1]["kind"] == "merchant_response"
    closed = desk.ok("POST", f"/disputes/{dispute_id}/network-decision", "usr_analyst1",
                     {"outcome": "merchant_won"})
    # Then the dispute closes lost, and a reversal of the credit is PROPOSED (not made)
    assert closed["state"] == "closed_lost" and closed["outcome"] == "merchant_won"
    assert closed["provisional_credit"]["status"] == "credited"
    reversal = desk.approval_for(dispute_id, "reverse_credit")
    assert reversal["status"] == "pending" and reversal["maker_id"] == "system:policy"
    # ... and once a person approves it, the credit is taken back through the rail
    desk.ok("POST", f"/approvals/{reversal['id']}/approve", desk.checker_for(reversal))
    after = desk.dispute(dispute_id)
    assert after["provisional_credit"]["status"] == "reversed"
    assert [p["direction"] for p in after["payments"]] == ["credit", "debit"]


def test_approval_limits_follow_the_overlay():
    # Given the overlay's approval limits
    desk = Desk({"limits": {"approval_limit_analyst_usd": 100,
                            "approval_limit_supervisor_usd": 1000,
                            "approval_limit_manager_usd": 100000}})
    txn = max(desk.card_debits(), key=lambda t: t["amount_minor"] if "13.1" in
              t["open_reason_codes"] else -1)
    dispute_id = desk.intake(code="13.1", txn=txn, provisional_credit=False)["dispute"]["id"]
    # When an analyst proposes a payment
    desk.ok("POST", f"/disputes/{dispute_id}/payments", "usr_analyst1",
            {"kind": "provisional_credit", "reason": "Cardholder is a long-standing customer"})
    approval = desk.approval_for(dispute_id, "provisional_credit")
    # Then the required role is the lowest whose limit covers the amount in USD
    rate = {"USD": 1.0, "EUR": 1.1, "GBP": 1.25}[txn["currency"]]
    usd = round(txn["amount_minor"] / 100 * rate, 2)
    assert approval["amount_usd"] == usd
    expected = "analyst" if usd <= 100 else "supervisor" if usd <= 1000 else "manager"
    assert approval["required_role"] == expected == "manager"
    # ... the maker cannot approve it
    res = desk.call("POST", f"/approvals/{approval['id']}/approve", "usr_analyst1")
    assert res.status_code == 403 and res.json()["error"] == "maker_cannot_check"
    # ... a checker below the limit is refused
    res = desk.call("POST", f"/approvals/{approval['id']}/approve", "usr_super1")
    assert res.status_code == 403 and res.json()["error"] == "above_your_limit"
    listed = next(a for a in desk.approvals("usr_super1") if a["id"] == approval["id"])
    assert listed["can_approve"] is False and "above your limit" in listed["why_not"]
    # ... and a checker whose limit covers it approves
    done = desk.ok("POST", f"/approvals/{approval['id']}/approve", "usr_manager1")
    assert done["status"] == "executed"

    # Given a manager limit below the amount, a person's proposal is refused outright
    low = Desk({"limits": {"approval_limit_manager_usd": 10,
                           "approval_limit_supervisor_usd": 5,
                           "approval_limit_analyst_usd": 1}})
    dispute_id = low.intake(code="13.1", provisional_credit=False)["dispute"]["id"]
    res = low.call("POST", f"/disputes/{dispute_id}/payments", "usr_analyst1",
                   {"kind": "provisional_credit", "reason": "goodwill"})
    assert res.status_code == 422 and res.json()["error"] == "above_every_limit"


def test_payments_move_once_through_the_sandbox(desk):
    # Given an approved payment
    dispute = desk.intake(code="13.1")["dispute"]
    approval = desk.approval_for(dispute["id"], "provisional_credit")
    # When it executes
    done = desk.ok("POST", f"/approvals/{approval['id']}/approve", desk.checker_for(approval),
                   {"comment": "Within policy"})
    # Then it moved once, through the sandbox payments connector
    rail = PaymentsRail(desk.settings)
    moved = rail.c.call("list_payments", account_id=dispute["account_id"])
    assert [p["id"] for p in moved] == [done["payment"]["id"]]
    assert moved[0]["sandbox"] is True and moved[0]["kind"] == "provisional_credit"
    # ... a second approval is refused, and a retried rail call never moves it again
    res = desk.call("POST", f"/approvals/{approval['id']}/approve", "usr_manager1")
    assert res.status_code == 409
    again = rail.credit(account_id=dispute["account_id"],
                        amount_minor=approval["amount_minor"], currency=approval["currency"],
                        kind="provisional_credit", key=approval["id"], on="2025-04-07",
                        reference=dispute["id"])
    assert again["id"] == done["payment"]["id"]
    assert len(rail.c.call("list_payments", account_id=dispute["account_id"])) == 1
    assert desk.dispute(dispute["id"])["provisional_credit"]["status"] == "credited"


def test_sla_breach_is_visible(desk):
    # Given an open dispute, raised at 09:00 on the sandbox's first day (24 h to acknowledge)
    dispute_id = desk.intake(code="13.1")["dispute"]["id"]
    # When less than a quarter of the acknowledge time is left
    desk.advance("2025-04-08T04:00:00Z")
    # Then it is at risk in the queue
    at_risk = desk.ok("GET", "/disputes?sla=at_risk", "usr_super1")
    assert [d["id"] for d in at_risk] == [dispute_id]
    # When the business clock passes the due time
    desk.advance("2025-04-08T10:00:00Z")
    # Then it is breached in the queue, and in the summary
    breached = desk.ok("GET", "/disputes?sla=breached", "usr_super1")
    assert [d["id"] for d in breached] == [dispute_id]
    assert desk.ok("GET", "/summary", "usr_manager1")["by_sla"] == {"breached": 1}
    # ... and a late claim is recorded as a breached clock, never quietly "met"
    claimed = desk.ok("POST", f"/disputes/{dispute_id}/claim", "usr_analyst1")
    ack = next(c for c in claimed["sla_status"]["clocks"] if c["key"] == "acknowledge")
    assert ack["status"] == "breached" and ack["met_at"] == "2025-04-08T10:00:00Z"


def test_audit_trail_is_complete_and_tamper_evident(desk):
    # Given a worked dispute
    dispute_id = desk.intake(code="13.1")["dispute"]["id"]
    credit = desk.approval_for(dispute_id, "provisional_credit")
    desk.ok("POST", f"/approvals/{credit['id']}/approve", desk.checker_for(credit))
    desk.file(dispute_id)
    # When the audit trail is read
    events = desk.ok("GET", f"/disputes/{dispute_id}/audit", "usr_auditor1")
    # Then every action is in it, in order, with who did it
    assert [e["action"] for e in events] == [
        "dispute.submitted", "payment.proposed", "payment.approved", "dispute.claim",
        "dispute.add_evidence", "dispute.file_chargeback"]
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    approved = events[2]
    assert approved["actor_id"] == desk.checker_for(credit)
    assert approved["detail"]["maker_id"] == "system:policy"
    assert events[-1]["from_state"] == "in_review"
    assert events[-1]["to_state"] == "chargeback_filed"
    assert desk.ok("GET", "/audit/verify", "usr_auditor1")["ok"] is True
    # ... and editing any event breaks the verified chain, at that event
    desk.store.audit[2]["detail"]["amount_minor"] = 1
    broken = desk.ok("GET", "/audit/verify", "usr_auditor1")
    assert broken["ok"] is False and broken["broken_at"] == 3
    desk.store.audit[2]["detail"]["amount_minor"] = credit["amount_minor"]
    del desk.store.audit[1]
    assert verify_chain(desk.store.audit)["broken_at"] == 3


def test_customer_status_shows_progress_without_internals(desk):
    # Given a dispute with internal work on it
    out = desk.intake(code="13.1")
    dispute_id, code = out["dispute"]["id"], out["access_code"]
    desk.ok("POST", f"/disputes/{dispute_id}/notes", "usr_rep1",
            {"text": "INTERNAL: cardholder called twice."})
    desk.file(dispute_id)
    # When the cardholder asks the status API with their reference and code
    res = desk.client.get(f"/api/v1/status/{dispute_id}", headers={"X-Status-Code": code})
    # Then they see its steps and amounts
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    status = res.json()
    assert status["format"] == "customer-status/v1" and status["reference"] == dispute_id
    assert status["status"]["code"] == "chargeback_filed"
    assert [(s["key"], s["state"]) for s in status["steps"]] == [
        ("received", "done"), ("review", "done"), ("network", "current"),
        ("merchant_response", "upcoming"), ("resolved", "upcoming")]
    assert status["amounts"]["disputed"]["minor"] == out["dispute"]["transaction"]["amount_minor"]
    # ... and nothing internal: no notes, staff, approvals, evidence or network ids
    text = res.text
    for leak in ("INTERNAL", "usr_", "APR-", "EVD-", "dsp_", "sha256", "code_hash",
                 out["dispute"]["customer_name"]):
        assert leak not in text, leak
    # A wrong code, no code and an unknown reference are the same 404
    for headers, ref in (({"X-Status-Code": "WRONG123"}, dispute_id), ({}, dispute_id),
                         ({"X-Status-Code": code}, "DSP-2025-99999")):
        res = desk.client.get(f"/api/v1/status/{ref}", headers=headers)
        assert res.status_code == 404 and res.json()["error"] == "not_found"


def test_end_to_end_journey(desk):
    # A cardholder disputes a payment
    out = desk.intake(CUSTOMER_USER, "13.1")
    dispute_id, code = out["dispute"]["id"], out["access_code"]
    # ... gets provisional credit (a supervisor approves the policy's proposal)
    credit = desk.approval_for(dispute_id, "provisional_credit")
    desk.ok("POST", f"/approvals/{credit['id']}/approve", desk.checker_for(credit))
    # ... adds their own receipt, and the analyst files with evidence
    desk.ok("POST", f"/disputes/{dispute_id}/evidence", CUSTOMER_USER,
            {"kind": "receipt", "title": "My order receipt"})
    desk.file(dispute_id)
    # ... the merchant does not answer inside its window, and the network decides
    desk.advance("2025-04-28T09:00:00Z")
    closed = desk.ok("POST", f"/disputes/{dispute_id}/network-decision", "usr_analyst1", {})
    # Then the cardholder wins and the credit becomes final (no second payment)
    assert closed["state"] == "closed_won" and closed["outcome"] == "cardholder_won"
    assert closed["provisional_credit"]["status"] == "final"
    assert len(closed["payments"]) == 1
    assert closed["sla_status"]["status"] == "met"
    status = desk.client.get(f"/api/v1/status/{dispute_id}",
                             headers={"X-Status-Code": code}).json()
    assert status["outcome"] == "in_your_favour" and status["status"]["closed"] is True
    assert status["amounts"]["provisional_credit"]["status"] == "final"
    # ... the cardholder sees it in their own list
    assert [d["id"] for d in desk.ok("GET", "/disputes", CUSTOMER_USER)] == [dispute_id]
    assert desk.ok("GET", "/audit/verify", "usr_auditor1")["ok"] is True


def test_every_acceptance_test_in_the_manifest_is_here():
    import yaml

    manifest = yaml.safe_load((PACK_ROOT / "boss-pack.yaml").read_text())
    ids = [t["id"] for t in manifest["acceptance_tests"]]
    here = {name for name in globals() if name.startswith("test_")}
    missing = [i for i in ids if "test_" + re.sub(r"[^a-z0-9]+", "_", i) not in here]
    assert not missing, f"acceptance tests with no test: {missing}"
