"""FNOL intake with documents, and the document checks (type from the bytes, size, count)."""
from __future__ import annotations

import pytest
from conftest import fnol_payload, live_policy

from claims_app.service import Forbidden, Invalid
from claims_app.synthetic import sample_document

PDF = sample_document("application/pdf", "x")
JPEG = sample_document("image/jpeg", "y")


def test_at_fnol_with_documents(service, people, clock):
    policy = live_policy(service, clock)
    claim = service.submit_fnol(people["intake"], fnol_payload(policy, clock))
    assert claim["number"].startswith("CLM-") and claim["state"] == "triaged"
    assert claim["holder_name"] == policy["holder_name"]          # from the policy-admin mock
    cov = claim["coverage"]
    assert cov["in_force"] and cov["cause_covered"] and cov["clean"]
    assert cov["sum_insured_minor"] == policy["sum_insured_minor"]
    photo = service.add_document(people["intake"], claim["id"], kind="photo",
                                 filename="kitchen.jpg", content=JPEG,
                                 declared_type="image/jpeg")
    report = service.add_document(people["intake"], claim["id"], kind="police_report",
                                  filename="report.pdf", content=PDF,
                                  declared_type="application/pdf")
    docs = service.store.list("document", claim["id"])
    assert {d["id"] for d in docs} == {photo["id"], report["id"]}
    assert photo["media_type"] == "image/jpeg" and report["size"] == len(PDF)
    assert service.store.get_blob(report["id"]) == PDF
    actions = [e["action"] for e in service.store.audit(claim["id"])]
    assert actions[:2] == ["claim.fnol_received", "coverage.checked"]
    assert "claim.triaged" in actions and actions.count("document.added") == 2


@pytest.mark.parametrize("kind, name, content, declared, code", [
    ("photo", "big.jpg", b"\xff\xd8\xff" + b"0" * (1024 * 1024 + 5), "image/jpeg",
     "document_too_large"),
    ("photo", "notes.txt", b"just some text", "text/plain", "document_type_not_allowed"),
    ("invoice", "invoice.pdf", b"MZ\x90\x00 an executable", "application/pdf",
     "document_type_not_allowed"),
    ("invoice", "invoice.exe", PDF, "application/pdf", "document_type_mismatch"),
    ("photo", "photo.jpg", PDF, "image/jpeg", "document_type_mismatch"),
    ("photo", "empty.jpg", b"", "image/jpeg", "document_empty"),
    ("selfie", "a.jpg", JPEG, "image/jpeg", "document_unknown_kind"),
])
def test_at_document_checks(clock, people, kind, name, content, declared, code):
    from conftest import make_service
    service = make_service(clock, {"rules": {"max_document_mb": 1}})
    policy = live_policy(service, clock)
    claim = service.submit_fnol(people["intake"], fnol_payload(policy, clock))
    with pytest.raises(Invalid) as refused:
        service.add_document(people["intake"], claim["id"], kind=kind, filename=name,
                             content=content, declared_type=declared)
    assert refused.value.code == code
    assert service.store.list("document", claim["id"]) == []
    refusals = [e for e in service.store.audit(claim["id"]) if e["action"] == "document.refused"]
    assert refusals and refusals[-1]["after"]["code"] == code.removeprefix("document_")


def test_a_claim_holds_a_bounded_number_of_documents(clock, people):
    from conftest import make_service
    service = make_service(clock, {"rules": {"max_documents_per_claim": 2}})
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock), clock))
    for i in range(2):
        service.add_document(people["intake"], claim["id"], kind="photo", filename=f"{i}.jpg",
                             content=JPEG + bytes([i]), declared_type="image/jpeg")
    with pytest.raises(Invalid) as refused:
        service.add_document(people["intake"], claim["id"], kind="photo", filename="3.jpg",
                             content=JPEG + b"3", declared_type="image/jpeg")
    assert refused.value.code == "document_too_many"


def test_the_file_name_is_reduced_to_a_safe_basename(service, people, clock):
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock), clock))
    doc = service.add_document(people["intake"], claim["id"], kind="photo",
                               filename="../../etc/<script>.jpg", content=JPEG,
                               declared_type="image/jpeg")
    assert doc["filename"] == "_script_.jpg"


@pytest.mark.parametrize("change, message", [
    ({"policy_id": ""}, "policy_id"),
    ({"loss": {"cause": "alien_abduction"}}, "loss.cause"),
    ({"loss": {"date": "yesterday"}}, "loss.date"),
    ({"loss": {"description": "short"}}, "loss.description"),
    ({"loss": {"amount_claimed_minor": 10.5}}, "loss.amount_claimed_minor"),
    ({"loss": {"amount_claimed_minor": -1}}, "loss.amount_claimed_minor"),
    ({"reporter": {"name": "A Sampleton", "email": ""}}, "reporter: an email or a phone"),
])
def test_an_fnol_names_every_missing_fact(service, people, clock, change, message):
    payload = fnol_payload(live_policy(service, clock), clock)
    for key, value in change.items():
        if isinstance(value, dict) and isinstance(payload.get(key), dict):
            payload[key] = {**payload[key], **value}
        else:
            payload[key] = value
    with pytest.raises(Invalid) as refused:
        service.submit_fnol(people["intake"], payload)
    assert message in str(refused.value)


def test_an_unknown_policy_is_a_clear_refusal(service, people, clock):
    payload = fnol_payload(live_policy(service, clock), clock, policy_id="pol_nope")
    with pytest.raises(Invalid) as refused:
        service.submit_fnol(people["intake"], payload)
    assert refused.value.code == "policy_not_found"


def test_a_loss_after_the_report_is_refused(service, people, clock):
    from datetime import timedelta
    payload = fnol_payload(live_policy(service, clock), clock,
                           loss={"date": (clock() + timedelta(days=3)).date().isoformat()})
    with pytest.raises(Invalid) as refused:
        service.submit_fnol(people["intake"], payload)
    assert refused.value.code == "loss_in_future"


def test_a_customer_reports_only_on_their_own_policy(service, clock):
    policy = live_policy(service, clock)
    stranger = {"id": "customer:x", "kind": "customer", "role": "customer",
                "policy_id": "pol_someone_else"}
    with pytest.raises(Forbidden):
        service.submit_fnol(stranger, fnol_payload(policy, clock))


def test_required_extra_fields_from_the_overlay_are_enforced(clock, people):
    from conftest import make_service
    service = make_service(clock, {"fields": {"fnol_extra_fields": [
        {"key": "vehicle_reg", "label": "Vehicle registration", "required": True}]}})
    payload = fnol_payload(live_policy(service, clock), clock)
    with pytest.raises(Invalid) as refused:
        service.submit_fnol(people["intake"], payload)
    assert "Vehicle registration is required" in str(refused.value)
    payload["extra_fields"] = {"vehicle_reg": "ZZ-123-TEST"}
    assert service.submit_fnol(people["intake"], payload)["extra_fields"] == {
        "vehicle_reg": "ZZ-123-TEST"}
