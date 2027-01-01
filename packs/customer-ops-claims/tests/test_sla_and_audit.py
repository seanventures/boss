"""SLA timers from stored timestamps and an explicit clock; the hash-chained audit trail."""
from __future__ import annotations

import pytest
from conftest import fnol_payload, live_policy

from claims_app.service import Forbidden
from claims_app.store import verify_chain
from claims_app.triage import parse_ts, sla_status


def test_at_sla_tracking(service, people, clock):
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock),
                                                               clock))
    assert claim["queue"] == "fast_track"                       # 4 h first contact, 2 days
    due = parse_ts(claim["sla"]["first_contact_due_at"])
    assert (due - parse_ts(claim["reported_at"])).total_seconds() == 4 * 3600
    assert sla_status(claim, clock(), service.config)["first_contact"]["status"] == "on_track"
    assert service.sla_sweep() == []

    clock.advance(hours=3, minutes=1)                             # 75% of the window gone
    raised = service.sla_sweep()
    assert [(r["timer"], r["status"]) for r in raised] == [("first_contact", "at_risk")]
    assert service.sla_sweep() == []                              # alerts once

    clock.advance(hours=1)
    assert [(r["timer"], r["status"]) for r in service.sla_sweep()] == [
        ("first_contact", "breached")]
    events = [e["action"] for e in service.store.audit(claim["id"]) if e["action"]
              .startswith("sla.")]
    assert events == ["sla.at_risk", "sla.breached"]

    service.assign(people["senior"], claim["id"], people["adjuster"]["id"])
    service.record_contact(people["adjuster"], claim["id"], "Reached them at last.")
    now = sla_status(service.store.get("claim", claim["id"]), clock(), service.config)
    assert now["first_contact"]["status"] == "missed"


def test_the_queue_orders_by_the_decision_due_time(service, people, clock):
    policy = live_policy(service, clock)
    standard = service.submit_fnol(people["intake"], fnol_payload(
        policy, clock, loss={"amount_claimed_minor": 900_017}))
    fast = service.submit_fnol(people["intake"], fnol_payload(policy, clock, loss={
        "description": "A second synthetic loss for the queue."}))
    rows = service.queue(people["adjuster"])
    assert [r["id"] for r in rows] == [fast["id"], standard["id"]]
    assert service.queue(people["adjuster"], queue="standard")[0]["id"] == standard["id"]


def test_at_audit_chain(service, people, clock):
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock),
                                                               clock))
    service.assign(people["senior"], claim["id"], people["adjuster"]["id"])
    service.record_contact(people["adjuster"], claim["id"], "Called.")
    trail = service.audit_trail(people["auditor"], claim["id"])
    assert trail["chain_ok"] and trail["first_bad_seq"] is None
    actions = [e["action"] for e in trail["events"]]
    assert actions[0] == "claim.fnol_received" and "claim.assigned" in actions
    for event in trail["events"]:
        assert event["actor_id"] and event["actor_role"] and event["at"] and event["hash"]
    with pytest.raises(Forbidden):
        service.audit_trail(people["adjuster"], claim["id"])
    # an edited event breaks the chain at that event
    target = trail["events"][1]["seq"]
    service.store._tamper_audit(target, reason="edited later")
    broken = service.audit_trail(people["auditor"], claim["id"])
    assert not broken["chain_ok"] and broken["first_bad_seq"] == target


def test_a_deleted_event_breaks_the_chain():
    from claims_app.store import MemoryStore
    store = MemoryStore()
    for i in range(3):
        store.append_audit({"action": f"a{i}", "claim_id": "c"})
    events = store.audit()
    assert verify_chain(events) == (True, None)
    assert verify_chain([events[0], events[2]]) == (False, events[2]["seq"])
