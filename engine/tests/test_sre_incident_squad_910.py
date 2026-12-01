"""Comprehensive backend tests for BOSSAPP-910: Ambient AI SRE Incident Squad Pack.

Covers:
  1. All 5 policy-guarded SRE adapters (PagerDuty, Opsgenie, Datadog, Grafana, Sentry):
     webhook alert parsing, policy enforcement, and receipt dedupe idempotency.
  2. Full Order API D2 end-to-end flow: alert → 5-seat squad with lease & budget →
     KG-backed RCA (route → endpoint → symbols/tables ∩ release diff) → past incident
     recall as hypothesis → corroboration → rollback proposal with recorded dissent →
     production Needs-you approval gate → verified recovery → fix PR + regression test →
     postmortem written to KG + ≥ 2 hardening roadmap items.
  3. Staging automatic (A3, reported) mitigation flow.
  4. Uncorroborated learning remains a hypothesis (never blindly applied).
  5. Failed post-mitigation verification automatically undoes mitigation and escalates.
  6. 15-minute tier-1 action rate limit per service (enforced within window, isolated
     per service, lifted after 15 minutes).
  7. Diagram-first projection word-count budget (≤ 4 words per node, ≤ 3 words per edge),
     dissent split arrow, amber Needs-you node + action button, and click-to-open details.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from boss_engine.connectors.sre_adapters import (
    AdapterPolicy,
    DatadogAdapter,
    DryRunSRETransport,
    GrafanaAdapter,
    OpsgenieAdapter,
    PagerDutyAdapter,
    PolicyViolationError,
    ReceiptLedger,
    SentryAdapter,
    get_sre_adapter,
)
from boss_engine.services.sre_incident_squad import (
    MAX_EDGE_WORDS,
    MAX_NODE_WORDS,
    ORDER_API_COUPON_SHA,
    ORDER_API_PREVIOUS_SHA,
    ORDER_API_ROUTE,
    ORDER_API_SERVICE,
    ORDER_API_SERVING_SHA,
    CodeGraphEndpoint,
    EnvironmentMitigationPolicy,
    KnowledgeGraphSnapshot,
    PastIncidentPrecedent,
    ReleaseDiffCommit,
    SREIncidentSquadOrchestrator,
    Tier1ActionRateGuard,
    build_incident_flow_diagram,
    clamp_words,
    run_order_api_incident_rehearsal,
)


# ── 1. All 5 Policy-Guarded SRE Adapters & Receipt Dedupe Idempotency ────────────────────────

def test_pagerduty_adapter_parse_and_receipt_dedupe():
    transport = DryRunSRETransport()
    adapter = PagerDutyAdapter(receipts=ReceiptLedger(), transport=transport)
    alert = adapter.parse_webhook(
        {
            "event": {
                "event_type": "incident.triggered",
                "occurred_at": "2026-11-15T14:00:00Z",
                "data": {
                    "id": "PD-910",
                    "title": "Order API 5xx spike",
                    "urgency": "high_urgency",
                    "status": "triggered",
                    "service": {"summary": "order-api"},
                    "custom_details": {
                        "environment": "production",
                        "route": "POST /orders",
                        "error_signature": "TypeError in bulk_discount",
                    },
                },
            }
        }
    )
    assert alert.provider == "pagerduty"
    assert alert.external_id == "PD-910"
    assert alert.service == "order-api"
    assert alert.environment == "production"
    assert alert.severity == "critical"
    assert alert.status == "firing"
    assert alert.route == "POST /orders"

    r1 = adapter.ack(external_incident_id="PD-910", actor="agent:sre", incident_id="inc_1", note="On it")
    r2 = adapter.ack(external_incident_id="PD-910", actor="agent:sre", incident_id="inc_1", note="On it")
    assert r1.status == "succeeded" and not r1.replayed
    assert r2.replayed is True
    assert r2.receipt_id == r1.receipt_id
    assert r2.dedupe_key == r1.dedupe_key
    assert len(transport.calls) == 1

    r3 = adapter.resolve(external_incident_id="PD-910", actor="agent:sre", resolution="Rolled back", incident_id="inc_1")
    assert r3.action == "resolve" and not r3.replayed
    assert r3.dedupe_key != r1.dedupe_key
    assert len(transport.calls) == 2


def test_opsgenie_adapter_parse_and_receipt_dedupe():
    transport = DryRunSRETransport()
    adapter = OpsgenieAdapter(receipts=ReceiptLedger(), transport=transport)
    alert = adapter.parse_webhook(
        {
            "action": "Create",
            "alert": {
                "alertId": "OG-441",
                "message": "order-api 5xx > 5%",
                "priority": "P1",
                "tags": ["service:order-api", "env:staging"],
                "details": {"route": "POST /orders", "error_signature": "TypeError@pricing.py"},
            },
        }
    )
    assert alert.provider == "opsgenie"
    assert alert.external_id == "OG-441"
    assert alert.service == "order-api"
    assert alert.environment == "staging"
    assert alert.severity == "critical"

    ack1 = adapter.ack(alert_id="OG-441", actor="agent:sre", incident_id="inc_og")
    ack2 = adapter.ack(alert_id="OG-441", actor="agent:sre", incident_id="inc_og")
    assert not ack1.replayed and ack2.replayed
    assert ack1.receipt_id == ack2.receipt_id
    assert len(transport.calls) == 1

    close1 = adapter.close(alert_id="OG-441", actor="agent:sre", note="Recovered", incident_id="inc_og")
    assert close1.action == "close" and not close1.replayed
    assert len(transport.calls) == 2


def test_datadog_adapter_parse_and_receipt_dedupe():
    transport = DryRunSRETransport()
    adapter = DatadogAdapter(receipts=ReceiptLedger(), transport=transport)
    alert = adapter.parse_webhook(
        {
            "alert_id": "DD-772",
            "title": "[Triggered] Order API 5xx monitor",
            "alert_transition": "Triggered",
            "priority": "P2",
            "tags": "service:order-api,env:production,route:POST /orders",
            "event_msg": "Error rate 6.6%",
        }
    )
    assert alert.provider == "datadog"
    assert alert.service == "order-api"
    assert alert.severity == "high"
    assert alert.route == "POST /orders"

    ev1 = adapter.post_event(monitor_id="DD-772", title="Squad active", text="Investigating", incident_id="inc_dd")
    ev2 = adapter.post_event(monitor_id="DD-772", title="Squad active", text="Investigating", incident_id="inc_dd")
    assert not ev1.replayed and ev2.replayed
    assert ev1.dedupe_key == ev2.dedupe_key
    assert len(transport.calls) == 1

    dt1 = adapter.create_downtime(
        monitor_id="DD-772",
        scope="service:order-api",
        duration_minutes=15,
        reason="Rollback verification",
        incident_id="inc_dd",
    )
    dt2 = adapter.create_downtime(
        monitor_id="DD-772",
        scope="service:order-api",
        duration_minutes=15,
        reason="Rollback verification",
        incident_id="inc_dd",
    )
    assert not dt1.replayed and dt2.replayed
    assert len(transport.calls) == 2


def test_grafana_adapter_parse_and_annotation_dedupe():
    transport = DryRunSRETransport()
    adapter = GrafanaAdapter(receipts=ReceiptLedger(), transport=transport)
    alert = adapter.parse_webhook(
        {
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "fingerprint": "gf-fp-910",
                    "labels": {
                        "alertname": "OrderApiErrorRate",
                        "service": "order-api",
                        "env": "production",
                        "method": "POST",
                        "route": "/orders",
                        "severity": "critical",
                    },
                    "annotations": {"summary": "Order API 5xx at 6.6%"},
                    "dashboardURL": "https://grafana.local/d/order-api",
                }
            ],
        }
    )
    assert alert.provider == "grafana"
    assert alert.external_id == "gf-fp-910"
    assert alert.service == "order-api"
    assert alert.route == "POST /orders"
    assert alert.url == "https://grafana.local/d/order-api"

    a1 = adapter.create_annotation(dashboard_uid="order-api", text="Rollback started", tags=["boss"], incident_id="inc_gf")
    a2 = adapter.create_annotation(dashboard_uid="order-api", text="Rollback started", tags=["boss"], incident_id="inc_gf")
    assert not a1.replayed and a2.replayed
    assert a1.receipt_id == a2.receipt_id
    assert len(transport.calls) == 1


def test_sentry_adapter_parse_and_resolve_comment_dedupe():
    transport = DryRunSRETransport()
    adapter = SentryAdapter(receipts=ReceiptLedger(), transport=transport)
    alert = adapter.parse_webhook(
        {
            "action": "triggered",
            "data": {
                "issue": {
                    "id": "SENTRY-881",
                    "title": "TypeError: NoneType * float",
                    "culprit": "app.pricing.bulk_discount",
                    "level": "error",
                    "status": "unresolved",
                    "project": {"slug": "order-api"},
                    "metadata": {"type": "TypeError", "value": "NoneType * float"},
                },
                "event": {
                    "environment": "production",
                    "transaction": "POST /orders",
                    "tags": [["service", "order-api"], ["route", "POST /orders"]],
                },
            },
        }
    )
    assert alert.provider == "sentry"
    assert alert.external_id == "SENTRY-881"
    assert alert.service == "order-api"
    assert alert.route == "POST /orders"
    assert "TypeError" in (alert.error_signature or "")

    c1 = adapter.add_comment(issue_id="SENTRY-881", actor="agent:sre", text="RCA matched 6bf2672", incident_id="inc_s")
    c2 = adapter.add_comment(issue_id="SENTRY-881", actor="agent:sre", text="RCA matched 6bf2672", incident_id="inc_s")
    assert not c1.replayed and c2.replayed
    assert len(transport.calls) == 1

    r1 = adapter.resolve_issue(issue_id="SENTRY-881", actor="agent:sre", in_release="boss-demo/order-api#17", incident_id="inc_s")
    r2 = adapter.resolve_issue(issue_id="SENTRY-881", actor="agent:sre", in_release="boss-demo/order-api#17", incident_id="inc_s")
    assert not r1.replayed and r2.replayed
    assert len(transport.calls) == 2


def test_adapter_policy_blocks_unpermitted_provider_action_and_raw_external_transport():
    class _FakeExternalTransport:
        is_external = True

        def __init__(self) -> None:
            self.called = False

        def dispatch(self, **kwargs):
            self.called = True
            return {"ok": True}

    restricted = AdapterPolicy(
        allowed_providers=frozenset({"pagerduty"}),
        allowed_actions=frozenset({"ack"}),
        allow_external_transport=False,
        require_approval_for_actions=frozenset({"ack"}),
    )
    with pytest.raises(PolicyViolationError):
        get_sre_adapter("sentry", policy=restricted)

    ext = _FakeExternalTransport()
    pd = PagerDutyAdapter(policy=restricted, transport=ext)
    # Blocked by missing approval_id and disallowed external transport
    with pytest.raises(PolicyViolationError):
        pd.ack(external_incident_id="PD-1", actor="agent:sre")
    assert ext.called is False

    # Blocked action ("resolve" not in allowed_actions)
    pd_dry = PagerDutyAdapter(policy=restricted)
    with pytest.raises(PolicyViolationError):
        pd_dry.resolve(external_incident_id="PD-1", actor="agent:sre", resolution="done")


# ── 2. Full Order API D2 End-to-End Flow ─────────────────────────────────────────────────────

def test_order_api_d2_production_end_to_end_flow():
    t0 = datetime(2026, 11, 15, 14, 0, 0, tzinfo=timezone.utc)
    # Phase 1: Alert arrives in production → pauses at Needs you with dissent & rollback plan
    paused = run_order_api_incident_rehearsal(
        environment="production",
        provider="pagerduty",
        approve_as=None,
        now=t0,
    )
    run = paused["run"]
    diag_paused = paused["diagram"]

    assert run.status == "needs_you"
    assert len(run.squad) == 5
    assert {m.seat for m in run.squad} == {"SRE Lead", "Investigator", "App Engineer", "Reviewer", "Scribe"}
    assert run.lease.lease_id.startswith("lease_") and len(run.lease.heartbeats) >= 2
    assert run.budget.reserved_usd == 0.25 and run.budget.consumed_usd > 0

    # KG-backed RCA assertions
    assert run.rca is not None
    assert run.rca.route == ORDER_API_ROUTE
    assert "app.pricing.bulk_discount" in run.rca.implicated_symbols
    assert set(run.rca.implicated_tables) == {"orders", "pricing_tiers"}
    assert ORDER_API_SERVING_SHA in run.rca.implicated_commits
    assert ORDER_API_COUPON_SHA not in run.rca.implicated_commits
    # Past incident recalled and corroborated
    assert run.rca.recalled_learning is not None
    assert run.rca.recalled_learning.precedent_id == "INC-1"
    assert run.rca.recalled_learning.status == "corroborated"
    assert len(run.rca.recalled_learning.corroborating_evidence) >= 2

    # Dissent recorded cleanly on proposal & approval card
    assert run.proposal is not None and len(run.proposal.dissent) == 1
    assert run.proposal.dissent[0].party == "agent:adversarial_reviewer"
    assert ORDER_API_COUPON_SHA[:7] in run.proposal.dissent[0].reason
    assert run.approval_card is not None and run.approval_card.status == "pending"
    assert run.approval_card.rollback_plan.previous_ref == ORDER_API_PREVIOUS_SHA

    # Paused diagram assertions: amber Needs-you node + one action button + dissent split arrow
    assert diag_paused["badges"]["needs_you"] is True
    assert diag_paused["badges"]["dissent"] is True
    ny_nodes = [n for n in diag_paused["nodes"] if n["type"] == "needs_you"]
    assert len(ny_nodes) == 1
    assert ny_nodes[0]["tone"] == "amber"
    assert ny_nodes[0]["action_button"] is not None
    assert ny_nodes[0]["action_button"]["action"] == "approve_mitigation"
    dissent_edges = [e for e in diag_paused["edges"] if e["dissent"]]
    assert len(dissent_edges) == 1

    # Phase 2: Human approves the Needs-you card → rollback, verify, fix PR, postmortem + ≥ 2 hardening items
    orch: SREIncidentSquadOrchestrator = paused["orchestrator"]
    kg = paused["kg"]
    initial_precedent_count = len(kg.past_incidents)
    completed = orch.approve_mitigation(run, actor="ceo", action="approve", note="Ship rollback now", now=t0 + timedelta(minutes=2))
    diag_done = build_incident_flow_diagram(completed)

    assert completed.status == "resolved"
    assert completed.approval_card is not None and completed.approval_card.status == "approved"
    assert completed.mitigation is not None and not completed.mitigation.reverted
    assert completed.mitigation.changeset.target_ref == ORDER_API_PREVIOUS_SHA
    assert completed.verification is not None and completed.verification.status == "recovered"
    assert completed.fix_pr is not None and "regression" in completed.fix_pr.regression_test
    assert completed.postmortem is not None
    assert len(completed.postmortem.hardening_items) >= 2
    assert len(kg.past_incidents) == initial_precedent_count + 1
    assert len(kg.postmortems_written) == 1
    assert completed.budget.status in ("released", "consumed")
    assert completed.lease.released_at is not None
    # Adapter ack + resolve receipts both recorded with unique dedupe keys
    assert [r.action for r in completed.adapter_receipts] == ["ack", "resolve"]
    assert len({r.dedupe_key for r in completed.adapter_receipts}) == 2
    assert len({r.dedupe_key for r in completed.resource_receipts}) == len(completed.resource_receipts)

    assert diag_done["badges"]["outcome"] == "resolved"
    assert diag_done["badges"]["needs_you"] is False
    outcome_node = [n for n in diag_done["nodes"] if n["type"] == "outcome"][0]
    assert outcome_node["detail"]["postmortem"]["postmortem_id"] == completed.postmortem.postmortem_id
    assert len(outcome_node["detail"]["hardening_items"]) >= 2


def test_staging_rollback_is_automatic_a3_and_reported():
    res = run_order_api_incident_rehearsal(environment="staging", provider="grafana")
    run = res["run"]
    diag = res["diagram"]

    assert run.status == "resolved"
    assert run.autonomy_level == "A3"
    assert run.approval_card is None
    assert run.mitigation is not None
    assert run.mitigation.automatic is True
    assert run.mitigation.reported is True
    assert run.mitigation.autonomy_level == "A3"
    assert diag["badges"]["autonomy_level"] == "A3"
    assert diag["badges"]["needs_you"] is False
    assert not any(n["type"] == "needs_you" for n in diag["nodes"])


def test_uncorroborated_learning_stays_hypothesis():
    kg = KnowledgeGraphSnapshot(
        service="order-api",
        repo="boss-demo/order-api",
        serving_sha="aaa1111000000000000000000000000000000000",
        previous_healthy_sha="bbb2222000000000000000000000000000000000",
        endpoints=[
            CodeGraphEndpoint(
                route="POST /checkout",
                handler="app.checkout.submit",
                symbols=["app.checkout.submit"],
                files=["app/checkout.py"],
                tables=["checkouts"],
            )
        ],
        release_diff=[
            ReleaseDiffCommit(
                sha="ccc3333000000000000000000000000000000000",
                message="Unrelated docs tweak",
                files_changed=["README.md"],
                symbols_changed=[],
            )
        ],
        past_incidents=[
            PastIncidentPrecedent(
                precedent_id="INC-OLD",
                service="order-api",
                route="POST /orders",
                error_signature="TimeoutError in checkout submit",
                root_cause="DB pool exhaustion",
                mitigation_worked="restart",
                fix_summary="Tune pool",
                occurred_at="2026-09-01T00:00:00+00:00",
            )
        ],
    )
    orch = SREIncidentSquadOrchestrator()
    run = orch.start_incident(
        kg=kg,
        provider="sentry",
        webhook_payload={
            "action": "triggered",
            "data": {
                "issue": {
                    "id": "S-UNCORR",
                    "title": "TimeoutError in checkout submit",
                    "culprit": "app.checkout.submit",
                    "level": "error",
                    "project": {"slug": "order-api"},
                    "metadata": {"type": "TimeoutError", "value": "checkout submit timeout"},
                },
                "event": {"environment": "production", "transaction": "POST /checkout"},
            },
        },
    )
    assert run.rca is not None
    assert run.rca.recalled_learning is not None
    assert run.rca.recalled_learning.precedent_id == "INC-OLD"
    # Route differed and no serving diff matched → must stay hypothesis, NOT corroborated!
    assert run.rca.recalled_learning.status == "hypothesis"


# ── 3. Failed Post-Mitigation Verification Automatically Undoes & Escalates ─────────────────

@pytest.mark.parametrize("environment,approve_as", [("staging", None), ("production", "ceo")])
def test_failed_verification_automatically_undoes_mitigation_and_escalates(environment, approve_as):
    res = run_order_api_incident_rehearsal(
        environment=environment,
        provider="datadog",
        approve_as=approve_as,
        verification_outcome="failed",
    )
    run = res["run"]
    diag = res["diagram"]

    assert run.status == "reverted_and_escalated"
    assert run.verification is not None and run.verification.status == "failed"
    assert run.mitigation is not None
    assert run.mitigation.reverted is True
    assert run.mitigation.undo_changeset is not None
    assert run.mitigation.undo_changeset.operation == "undo_rollback"
    assert run.mitigation.undo_changeset.target_ref == ORDER_API_SERVING_SHA
    assert run.mitigation.undo_receipt is not None
    assert run.mitigation.undo_receipt.dedupe_key != run.mitigation.receipt.dedupe_key

    assert run.escalation is not None
    assert run.escalation.auto_undone is True
    assert run.escalation.undo_receipt_id == run.mitigation.undo_receipt.receipt_id
    assert run.fix_pr is None
    assert run.postmortem is None
    assert run.approval_card is not None and run.approval_card.status == "pending"

    assert diag["badges"]["outcome"] == "reverted_and_escalated"
    assert diag["badges"]["needs_you"] is True
    assert any(e["kind"] == "reverted" for e in diag["edges"])
    assert any(n["type"] == "needs_you" and n["tone"] == "amber" for n in diag["nodes"])


# ── 4. 15-Minute Tier-1 Action Rate Limit Per Service ───────────────────────────────────────

def test_tier1_action_rate_limit_enforced_per_service_within_15_minutes():
    t0 = datetime(2026, 11, 15, 14, 0, 0, tzinfo=timezone.utc)
    guard = Tier1ActionRateGuard()
    orch = SREIncidentSquadOrchestrator(rate_guard=guard)

    # First staging rollback on order-api succeeds at t0
    first = run_order_api_incident_rehearsal(
        environment="staging",
        provider="opsgenie",
        orchestrator=orch,
        now=t0,
    )
    assert first["run"].status == "resolved"

    # Second staging rollback on order-api 5 minutes later is blocked by 15-min rate guard
    second = run_order_api_incident_rehearsal(
        environment="staging",
        provider="opsgenie",
        orchestrator=orch,
        now=t0 + timedelta(minutes=5),
    )
    assert second["run"].status == "rate_limited"
    assert second["run"].mitigation is None
    assert second["run"].escalation is not None
    assert "15 min" in second["run"].escalation.reason
    assert second["diagram"]["badges"]["needs_you"] is True

    # Different service within the same 15-min window is NOT blocked
    allowed_other, reason_other = guard.check("billing-api", "rollback", now=t0 + timedelta(minutes=6))
    assert allowed_other is True and reason_other is None

    # Same service after 15 minutes (+17 min so > 15 min after first execution) IS allowed again
    third = run_order_api_incident_rehearsal(
        environment="staging",
        provider="opsgenie",
        orchestrator=orch,
        now=t0 + timedelta(minutes=17),
    )
    assert third["run"].status == "resolved"


# ── 5. Diagram-First Node Label Word-Count Budget (≤ 4 words) ───────────────────────────────

def test_flow_diagram_enforces_four_word_node_budget_across_all_states():
    scenarios = [
        run_order_api_incident_rehearsal(environment="production", approve_as=None)["diagram"],
        run_order_api_incident_rehearsal(environment="production", approve_as="ceo")["diagram"],
        run_order_api_incident_rehearsal(environment="staging")["diagram"],
        run_order_api_incident_rehearsal(environment="staging", verification_outcome="failed")["diagram"],
    ]
    for diag in scenarios:
        assert diag["nodes"], "Diagram must contain nodes"
        assert diag["edges"], "Diagram must contain edges"
        for node in diag["nodes"]:
            words = node["label"].split()
            assert 1 <= len(words) <= MAX_NODE_WORDS, f"Node label too long: {node['label']!r}"
        for edge in diag["edges"]:
            words = edge["label"].split()
            assert 1 <= len(words) <= MAX_EDGE_WORDS, f"Edge label too long: {edge['label']!r}"
        assert {"problem_type", "outcome", "needs_you", "cost_usd", "autonomy_level"} <= set(diag["badges"].keys())

    assert clamp_words("This label has way too many words for a diagram node", 4) == "This label has way"


@pytest.mark.parametrize("provider", ["pagerduty", "opsgenie", "datadog", "grafana", "sentry"])
def test_order_api_rehearsal_works_across_all_five_sre_providers(provider):
    res = run_order_api_incident_rehearsal(environment="staging", provider=provider)
    run = res["run"]
    assert run.status == "resolved"
    assert run.alert.provider == provider
    assert len(run.adapter_receipts) == 2
    assert len({r.dedupe_key for r in run.adapter_receipts}) == 2
    assert run.postmortem is not None and len(run.postmortem.hardening_items) >= 2


def test_production_policy_override_and_human_rejection():
    # Policy allowing auto-mitigation in prod executes without Needs-you pause
    auto_prod = run_order_api_incident_rehearsal(
        environment="production",
        provider="pagerduty",
        policy=EnvironmentMitigationPolicy(allow_prod_auto_mitigation=True),
    )
    assert auto_prod["run"].status == "resolved"
    assert auto_prod["run"].mitigation is not None and auto_prod["run"].mitigation.automatic is True

    # Human rejecting production approval card holds the incident without executing rollback
    paused = run_order_api_incident_rehearsal(environment="production", provider="pagerduty", approve_as=None)
    orch: SREIncidentSquadOrchestrator = paused["orchestrator"]
    held = orch.approve_mitigation(paused["run"], actor="ceo", action="reject", note="Hotfixing manually")
    assert held.status == "held"
    assert held.mitigation is None
    assert held.lease.released_at is not None
    assert held.budget.status in ("released", "consumed")
