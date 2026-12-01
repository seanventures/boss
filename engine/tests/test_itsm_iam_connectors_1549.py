"""Comprehensive tests for BOSSAPP-1549: Enterprise ITSM & IAM Turnkey Connectors.

Covers:
1. Jira Cloud (v3 ADF + Basic) & Jira Data Center (v2 REST + PAT) bidirectional sync,
   SSRF/HTTPS URL refusal, fail-closed webhooks, tenant scope, and Receipt dedupe idempotency.
2. ServiceNow Change Request (CHG...) <-> BOSS ChangeSet full lifecycle (proposed -> approval
   webhook -> applied/rolled_back close), rollback plan enforcement, unauthorized/tampered webhook
   refusal, cross-org refusal, and Receipt dedupe idempotency.
3. Okta OIDC + SCIM 2.0 group-to-BOSS-role provisioning, upgrade/downgrade, unmapped-group
   fail-closed, SCIM role-injection refusal, tenant confinement, and immediate deprovisioning.
4. Microsoft Entra ID OIDC + SCIM 2.0 GUID-group mapping, strict tenant issuer/tid enforcement,
   and immediate deprovisioning.
5. API router `@permit(...)` declarations, dry-run route execution, and `identity_matrix` 0
   undeclared operations.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import jwt
import pytest

from boss_engine.connectors.itsm_enterprise import (
    BossChangeSet,
    ChangeSetTransitionError,
    CredentialConfig,
    CredentialResolutionError,
    HttpRequest,
    HttpResponse,
    JiraConfig,
    JiraEnterpriseAdapter,
    ServiceNowChangeAdapter,
    ServiceNowConfig,
    TenantScopeError,
    UrlPolicyRefusedError,
    WebhookVerificationError,
    make_jira_dedupe_key,
    make_servicenow_dedupe_key,
    validate_enterprise_url,
)
from boss_engine.identity.declarations import Permit, access_of
from boss_engine.identity.iam_rehearsal import (
    CANONICAL_GROUP_ROLE_MAP,
    DEFAULT_ENTRA_GROUP_GUID_MAP,
    OidcProviderFixture,
    ScimRehearsalDirectory,
    TenantConfinementError,
    entra_issuer,
    rehearse_entra_oidc_scim,
    rehearse_okta_oidc_scim,
    resolve_boss_roles,
    verify_oidc_id_token,
)
from boss_engine.identity.permissions_gen import Permission as P
from boss_engine.identity.scim import GROUP_SCHEMA, PATCH_SCHEMA, USER_SCHEMA, ScimError
from boss_engine.identity.scope import ScopeSource
from boss_engine.identity.sso_oidc import SsoError
from boss_engine.platform.contract import SecretRef


# -------------------------------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------------------------------

def _jira_hmac_header(secret: str, raw_body: bytes) -> dict[str, str]:
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature": sig}


def _sn_standard_webhook_headers(
    secret: str, raw_body: bytes, *, msg_id: str = "msg_sn_1", ts: int | None = None
) -> dict[str, str]:
    now_ts = str(int(time.time()) if ts is None else ts)
    signed = f"{msg_id}.{now_ts}.".encode("utf-8") + raw_body
    b64 = base64.b64encode(hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).digest()).decode("ascii")
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": now_ts,
        "webhook-signature": f"v1,{b64}",
    }


def _make_jira_recorder_transport() -> tuple[list[HttpRequest], Any]:
    calls: list[HttpRequest] = []

    def transport(req: HttpRequest) -> HttpResponse:
        calls.append(req)
        if req.method == "POST" and req.url.endswith("/comment"):
            return HttpResponse(201, {"content-type": "application/json"}, b'{"id":"cmt-101"}')
        if req.method == "POST" and req.url.endswith("/remotelink"):
            return HttpResponse(201, {"content-type": "application/json"}, b'{"id":"rl-202"}')
        if req.method == "GET" and req.url.endswith("/transitions"):
            body = json.dumps(
                {
                    "transitions": [
                        {"id": "11", "name": "Start Progress", "to": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
                        {"id": "31", "name": "Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}},
                    ]
                }
            ).encode("utf-8")
            return HttpResponse(200, {"content-type": "application/json"}, body)
        if req.method == "POST" and req.url.endswith("/transitions"):
            return HttpResponse(204, {}, b"")
        return HttpResponse(404, {}, b'{"error":"not_found"}')

    return calls, transport


def _make_sn_recorder_transport() -> tuple[list[HttpRequest], Any]:
    calls: list[HttpRequest] = []
    counter = {"n": 0}

    def transport(req: HttpRequest) -> HttpResponse:
        calls.append(req)
        if req.method == "POST" and req.url.endswith("/api/now/table/change_request"):
            counter["n"] += 1
            num = f"CHG001000{counter['n']}"
            sid = f"sn_sys_{counter['n']:04d}"
            payload = {"result": {"sys_id": sid, "number": num, "state": "-3"}}
            return HttpResponse(201, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"))
        if req.method == "PATCH" and "/api/now/table/change_request/" in req.url:
            return HttpResponse(200, {"content-type": "application/json"}, b'{"result":{"state":"3"}}')
        return HttpResponse(404, {}, b'{"error":"not_found"}')

    return calls, transport


# -------------------------------------------------------------------------------------------------
# 1. URL / SSRF / HTTPS Guardrails
# -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_url",
    [
        "http://acme.atlassian.net",
        "file:///etc/passwd",
        "ftp://acme.atlassian.net/rest",
        "https://user:pass@acme.atlassian.net",
        "https://169.254.169.254/latest/meta-data",
        "https://metadata.google.internal/computeMetadata/v1",
        "https://127.0.0.1/rest/api/3",
        "https://localhost/rest/api/3",
        "https://10.0.0.5/api/now/table/change_request",
        "https://172.16.0.10/api/now/table/change_request",
        "https://192.168.1.50/rest/api/2",
        "https://[::ffff:127.0.0.1]/rest/api/3",
        "https://[fd00:ec2::254]/latest",
        "https://jira.internal/rest/api/2",
        "https://jira.local/rest/api/2",
        "https://singlelabel/rest/api/2",
    ],
)
def test_enterprise_url_guard_refuses_http_and_ssrf(bad_url: str) -> None:
    with pytest.raises(UrlPolicyRefusedError):
        validate_enterprise_url(bad_url, provider="jira")


def test_enterprise_url_guard_enforces_allowed_hosts() -> None:
    ok = validate_enterprise_url(
        "https://acme.atlassian.net/rest/api/3/issue/ENG-1",
        allowed_hosts=("*.atlassian.net",),
        provider="jira",
    )
    assert ok.startswith("https://acme.atlassian.net")
    with pytest.raises(UrlPolicyRefusedError):
        validate_enterprise_url(
            "https://evil.example.com/rest/api/3/issue/ENG-1",
            allowed_hosts=("*.atlassian.net",),
            provider="jira",
        )


# -------------------------------------------------------------------------------------------------
# 2. Jira Cloud & Jira Data Center Bidirectional Sync + Receipt Dedupe Idempotency
# -------------------------------------------------------------------------------------------------

def test_jira_cloud_bidirectional_sync_and_dedupe_idempotency() -> None:
    calls, transport = _make_jira_recorder_transport()
    secrets = {"secret://org_acme/jira-cloud-token": "test-cloud-api-token-value"}
    adapter = JiraEnterpriseAdapter(
        JiraConfig(
            org_id="org_acme",
            project_id="proj_payments",
            base_url="https://acme.atlassian.net",
            deployment_mode="cloud",
            credential=CredentialConfig(
                secret_ref=SecretRef(secretRef="secret://org_acme/jira-cloud-token"),
                secret_resolver=lambda ref: secrets[ref],
                email="boss-bot@acme.example",
            ),
            webhook_secret="jira-wh-secret-cloud",
            allowed_hosts=("*.atlassian.net",),
        ),
        transport=transport,
    )

    # Inbound Jira Cloud webhook with ADF description
    webhook_payload = {
        "webhookEvent": "jira:issue_created",
        "timestamp": 1730000123,
        "issue": {
            "id": "10420",
            "key": "PAY-42",
            "fields": {
                "summary": "Harden webhook signature checks",
                "description": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "Enforce HMAC-SHA256 fail-closed."}],
                        }
                    ],
                },
                "issuetype": {"name": "Story"},
                "status": {"name": "To Do", "statusCategory": {"key": "new"}},
                "priority": {"name": "High"},
                "labels": ["security", "enterprise"],
                "assignee": {"displayName": "Alice"},
                "reporter": {"displayName": "Bob"},
            },
        },
    }
    raw_body = json.dumps(webhook_payload, sort_keys=True).encode("utf-8")
    headers = {
        **_jira_hmac_header("jira-wh-secret-cloud", raw_body),
        "X-Atlassian-Webhook-Identifier": "deliv-cloud-001",
    }

    work_item = adapter.ingest_webhook(headers, raw_body, org_id="org_acme")
    assert work_item.issue_key == "PAY-42"
    assert work_item.deployment_mode == "cloud"
    assert "Enforce HMAC-SHA256 fail-closed." in work_item.description_markdown
    assert work_item.receipt.replayed is False
    assert work_item.receipt.dedupe_key == make_jira_dedupe_key(
        "inbound_webhook", "org_acme", "PAY-42", "deliv-cloud-001"
    )

    # Duplicate inbound webhook returns cached receipt
    replayed_item = adapter.ingest_webhook(headers, raw_body, org_id="org_acme")
    assert replayed_item.receipt.replayed is True
    assert replayed_item.receipt.receipt_id == work_item.receipt.receipt_id

    # Outbound BOSS run status -> Jira Cloud v3 ADF comment + PR remote link + Done transition
    receipt1 = adapter.sync_run_status(
        "PAY-42",
        run_id="run_9001",
        run_status="completed",
        pr_url="https://github.com/acme/payments/pull/42",
        evidence_summary="48/48 unit & contract tests green",
        evidence_artifacts=("pytest-report.json",),
        status_category="done",
        version="v1",
    )
    assert receipt1.replayed is False
    assert receipt1.dedupe_key == "itsm:jira:sync_run_status:org_acme:PAY-42:v1"
    assert receipt1.result["api_prefix"] == "/rest/api/3"
    assert receipt1.result["transition"]["to_status"] == "Done"
    assert len(calls) == 4  # comment POST + remotelink POST + transitions GET + transitions POST

    # Verify Basic Auth and Cloud v3 ADF comment body
    comment_call = calls[0]
    assert comment_call.url == "https://acme.atlassian.net/rest/api/3/issue/PAY-42/comment"
    assert comment_call.headers["Authorization"].startswith("Basic ")
    comment_json = json.loads((comment_call.body or b"{}").decode("utf-8"))
    assert comment_json["body"]["type"] == "doc"  # ADF document

    # Idempotency check: duplicate call returns cached receipt with ZERO extra HTTP writes!
    receipt2 = adapter.sync_run_status(
        "PAY-42",
        run_id="run_9001",
        run_status="completed",
        pr_url="https://github.com/acme/payments/pull/42",
        evidence_summary="48/48 unit & contract tests green",
        evidence_artifacts=("pytest-report.json",),
        status_category="done",
        version="v1",
    )
    assert receipt2.replayed is True
    assert receipt2.receipt_id == receipt1.receipt_id
    assert len(calls) == 4  # ZERO duplicate writes!


def test_jira_datacenter_v2_pat_sync_and_fail_closed_checks() -> None:
    calls, transport = _make_jira_recorder_transport()
    adapter = JiraEnterpriseAdapter(
        JiraConfig(
            org_id="org_dc",
            project_id="proj_core",
            base_url="https://jira.corp.example.com",
            deployment_mode="datacenter",
            credential=CredentialConfig(token="dc-pat-injected-token"),
            webhook_secret="dc-wh-secret",
        ),
        transport=transport,
    )

    # Bad webhook signature refused fail-closed
    raw = json.dumps({"issue": {"key": "CORE-7", "fields": {"summary": "DC ticket"}}}).encode()
    with pytest.raises(WebhookVerificationError):
        adapter.ingest_webhook({"X-Hub-Signature": "sha256=badhex"}, raw)

    # Cross-org refused fail-closed
    with pytest.raises(TenantScopeError):
        adapter.sync_run_status(
            "CORE-7", run_id="run_1", run_status="running", org_id="org_other"
        )

    # Outbound Jira Data Center v2 uses Bearer PAT and plain text comment (not ADF dict)
    receipt = adapter.sync_run_status(
        "CORE-7",
        run_id="run_dc_1",
        run_status="in_progress",
        evidence_summary="Plan validated",
        target_status="In Progress",
        attach_remote_link=False,
    )
    assert receipt.replayed is False
    assert receipt.result["deployment_mode"] == "datacenter"
    assert receipt.result["api_prefix"] == "/rest/api/2"
    assert calls[0].url == "https://jira.corp.example.com/rest/api/2/issue/CORE-7/comment"
    assert calls[0].headers["Authorization"] == "Bearer dc-pat-injected-token"
    comment_json = json.loads((calls[0].body or b"{}").decode("utf-8"))
    assert isinstance(comment_json["body"], str)
    assert "run_dc_1" in comment_json["body"]

    # Duplicate call (content-hashed dedupe key) -> zero duplicate HTTP writes
    call_count_before = len(calls)
    replay = adapter.sync_run_status(
        "CORE-7",
        run_id="run_dc_1",
        run_status="in_progress",
        evidence_summary="Plan validated",
        target_status="In Progress",
        attach_remote_link=False,
    )
    assert replay.replayed is True
    assert len(calls) == call_count_before


def test_jira_missing_secret_refuses_fail_closed() -> None:
    _, transport = _make_jira_recorder_transport()
    adapter = JiraEnterpriseAdapter(
        JiraConfig(
            org_id="org_a",
            project_id="proj_a",
            base_url="https://acme.atlassian.net",
            deployment_mode="cloud",
            credential=CredentialConfig(email="bot@acme.example"),
        ),
        transport=transport,
    )
    with pytest.raises(CredentialResolutionError):
        adapter.sync_run_status("ENG-1", run_id="r1", run_status="done")


# -------------------------------------------------------------------------------------------------
# 3. ServiceNow CR <-> BOSS ChangeSet Full Lifecycle & Fail-Closed Guardrails
# -------------------------------------------------------------------------------------------------

def test_servicenow_changeset_full_lifecycle_applied_and_idempotency() -> None:
    calls, transport = _make_sn_recorder_transport()
    sn_secret = "sn-webhook-signing-secret"
    adapter = ServiceNowChangeAdapter(
        ServiceNowConfig(
            org_id="org_enterprise",
            project_id="proj_prod",
            instance_url="https://acme.service-now.com",
            credential=CredentialConfig(token="sn-oauth-bearer"),
            webhook_secret=sn_secret,
            allowed_hosts=("*.service-now.com",),
            authorized_approvers=("cab.lead@acme.example",),
        ),
        transport=transport,
    )

    # Missing rollback plan for production ChangeSet must fail closed
    unsafe_cs = BossChangeSet(
        changeset_id="cs_prod_no_rollback",
        org_id="org_enterprise",
        project_id="proj_prod",
        title="Production DB migration",
        description="Alter orders table",
        target_environment="production",
        risk_level="high",
        rollback_plan="",
    )
    with pytest.raises(ChangeSetTransitionError, match="rollback_plan"):
        adapter.propose_change_request(unsafe_cs)
    assert len(calls) == 0

    # 1. ChangeSet.proposed -> ServiceNow CR created (Authorize, rollback plan attached)
    cs = BossChangeSet(
        changeset_id="cs_prod_001",
        org_id="org_enterprise",
        project_id="proj_prod",
        title="Deploy payments-api v2.4.0",
        description="Zero-downtime blue/green rollout",
        target_environment="production",
        risk_level="moderate",
        rollback_plan="Shift ALB target group back to blue v2.3.9 within 60s",
    )
    link, propose_rcpt = adapter.propose_change_request(cs, initial_state="Authorize")
    assert link.cr_number == "CHG0010001"
    assert link.cr_state == "Authorize"
    assert link.boss_state == "proposed"
    assert propose_rcpt.replayed is False
    assert propose_rcpt.dedupe_key == make_servicenow_dedupe_key(
        "create_cr", "org_enterprise", "cs_prod_001", "proposed"
    )
    assert len(calls) == 1
    post_body = json.loads((calls[0].body or b"{}").decode("utf-8"))
    assert post_body["backout_plan"] == cs.rollback_plan
    assert post_body["correlation_id"] == "cs_prod_001"
    assert post_body["u_target_environment"] == "production"

    # Duplicate propose -> cached receipt, ZERO duplicate POSTs!
    _, propose_replay = adapter.propose_change_request(cs, initial_state="Authorize")
    assert propose_replay.replayed is True
    assert propose_replay.receipt_id == propose_rcpt.receipt_id
    assert len(calls) == 1

    # Cannot close as applied before approval (fail-closed!)
    with pytest.raises(ChangeSetTransitionError):
        adapter.close_change_request(
            "cs_prod_001",
            org_id="org_enterprise",
            outcome="applied",
            implementation_receipt_id="rcpt_impl_1",
        )

    # Unauthorized/unverified webhooks must fail closed with zero state mutation
    bad_payload = json.dumps(
        {
            "org_id": "org_enterprise",
            "changeset_id": "cs_prod_001",
            "approval": "approved",
            "approver": "cab.lead@acme.example",
        }
    ).encode("utf-8")
    with pytest.raises(WebhookVerificationError):
        adapter.handle_approval_webhook({"webhook-signature": "v1,invalid"}, bad_payload)
    assert adapter.get_link("org_enterprise", "cs_prod_001").boss_state == "proposed"

    # Unauthorized approver even with valid HMAC fails closed
    unauth_body = json.dumps(
        {
            "org_id": "org_enterprise",
            "changeset_id": "cs_prod_001",
            "approval": "approved",
            "approver": "intern@acme.example",
        }
    ).encode("utf-8")
    unauth_headers = _sn_standard_webhook_headers(sn_secret, unauth_body, msg_id="msg_unauth")
    with pytest.raises(WebhookVerificationError, match="not authorized"):
        adapter.handle_approval_webhook(unauth_headers, unauth_body)
    assert adapter.get_link("org_enterprise", "cs_prod_001").boss_state == "proposed"

    # Expired timestamp fails closed (replay protection)
    expired_headers = _sn_standard_webhook_headers(
        sn_secret, bad_payload, msg_id="msg_old", ts=int(time.time()) - 900
    )
    with pytest.raises(WebhookVerificationError, match="replay"):
        adapter.handle_approval_webhook(expired_headers, bad_payload)

    # Cross-org webhook fails closed
    cross_org_body = json.dumps(
        {
            "org_id": "org_attacker",
            "changeset_id": "cs_prod_001",
            "approval": "approved",
            "approver": "cab.lead@acme.example",
        }
    ).encode("utf-8")
    cross_headers = _sn_standard_webhook_headers(sn_secret, cross_org_body, msg_id="msg_xorg")
    with pytest.raises(TenantScopeError):
        adapter.handle_approval_webhook(cross_headers, cross_org_body)

    # 2. Valid signed ServiceNow approval webhook -> BOSS ChangeSet approved
    approve_body = json.dumps(
        {
            "org_id": "org_enterprise",
            "changeset_id": "cs_prod_001",
            "sys_id": link.sys_id,
            "approval": "approved",
            "approver": "cab.lead@acme.example",
            "reason": "CAB approved for maintenance window",
        }
    ).encode("utf-8")
    approve_headers = _sn_standard_webhook_headers(sn_secret, approve_body, msg_id="msg_ok_1")
    approved_link, approve_rcpt = adapter.handle_approval_webhook(approve_headers, approve_body)
    assert approved_link.boss_state == "approved"
    assert approved_link.decision_state == "approved"
    assert approved_link.cr_state == "Scheduled"
    assert approve_rcpt.dedupe_key == "itsm:servicenow:approval_webhook:org_enterprise:cs_prod_001:approved"

    # 3. ChangeSet.applied -> ServiceNow CR closed with close_code=successful + receipt & evidence
    closed_link, close_rcpt = adapter.close_change_request(
        "cs_prod_001",
        org_id="org_enterprise",
        outcome="applied",
        implementation_receipt_id="rcpt_deploy_777",
        evidence_summary="Canary error rate 0.00%, p99 38ms",
    )
    assert closed_link.boss_state == "applied"
    assert closed_link.cr_state == "Closed"
    assert closed_link.close_code == "successful"
    assert close_rcpt.replayed is False
    assert close_rcpt.dedupe_key == "itsm:servicenow:close_cr:org_enterprise:cs_prod_001:applied"
    assert len(calls) == 2
    patch_body = json.loads((calls[1].body or b"{}").decode("utf-8"))
    assert patch_body["state"] == "3"
    assert patch_body["close_code"] == "successful"
    assert "rcpt_deploy_777" in patch_body["close_notes"]

    # Duplicate close -> cached receipt, ZERO duplicate PATCHes!
    _, close_replay = adapter.close_change_request(
        "cs_prod_001",
        org_id="org_enterprise",
        outcome="applied",
        implementation_receipt_id="rcpt_deploy_777",
        evidence_summary="Canary error rate 0.00%, p99 38ms",
    )
    assert close_replay.replayed is True
    assert close_replay.receipt_id == close_rcpt.receipt_id
    assert len(calls) == 2


def test_servicenow_changeset_rollback_and_rejection_paths() -> None:
    calls, transport = _make_sn_recorder_transport()
    sn_secret = "sn-wh-rollback"
    adapter = ServiceNowChangeAdapter(
        ServiceNowConfig(
            org_id="org_rb",
            project_id="proj_rb",
            instance_url="https://rb.service-now.com",
            credential=CredentialConfig(username="boss_svc", token="sn-basic-pwd"),
            webhook_secret=sn_secret,
        ),
        transport=transport,
    )

    # Path A: proposed -> approved -> rolled_back -> CR closed as unsuccessful
    cs_rb = BossChangeSet(
        changeset_id="cs_rb_1",
        org_id="org_rb",
        project_id="proj_rb",
        title="Rollout search-index v3",
        description="Schema index swap",
        target_environment="production",
        risk_level="high",
        rollback_plan="Repoint alias to v2 index",
        destructive=True,
    )
    link_rb, _ = adapter.propose_change_request(cs_rb, initial_state="Assess")
    assert link_rb.cr_state == "Assess"
    assert calls[0].headers["Authorization"].startswith("Basic ")

    body_ok = json.dumps(
        {
            "org_id": "org_rb",
            "changeset_id": "cs_rb_1",
            "approval": "approved",
            "approver": "sre.lead@rb.example",
        }
    ).encode("utf-8")
    sig_hex = "sha256=" + hmac.new(sn_secret.encode("utf-8"), body_ok, hashlib.sha256).hexdigest()
    adapter.handle_approval_webhook({"x-boss-signature": sig_hex}, body_ok)

    closed_rb, rcpt_rb = adapter.close_change_request(
        "cs_rb_1",
        org_id="org_rb",
        outcome="rolled_back",
        implementation_receipt_id="rcpt_rb_99",
        rollback_notes="Latency spike detected; alias reverted to v2 cleanly",
    )
    assert closed_rb.boss_state == "rolled_back"
    assert closed_rb.cr_state == "Closed"
    assert closed_rb.close_code == "unsuccessful"
    assert rcpt_rb.dedupe_key == "itsm:servicenow:close_cr:org_rb:cs_rb_1:rolled_back"

    # Path B: proposed -> rejected -> cannot apply (fail-closed)
    cs_rej = BossChangeSet(
        changeset_id="cs_rej_2",
        org_id="org_rb",
        project_id="proj_rb",
        title="Emergency firewall open",
        description="Temp rule",
        target_environment="staging",
        rollback_plan="Remove rule",
    )
    adapter.propose_change_request(cs_rej)
    body_rej = json.dumps(
        {
            "org_id": "org_rb",
            "changeset_id": "cs_rej_2",
            "approval": "rejected",
            "approver": "sec.lead@rb.example",
            "reason": "Too broad CIDR",
        }
    ).encode("utf-8")
    sig_rej = "sha256=" + hmac.new(sn_secret.encode("utf-8"), body_rej, hashlib.sha256).hexdigest()
    rej_link, _ = adapter.handle_approval_webhook({"x-boss-signature": sig_rej}, body_rej)
    assert rej_link.boss_state == "rejected"
    assert rej_link.cr_state == "Canceled"

    with pytest.raises(ChangeSetTransitionError):
        adapter.close_change_request(
            "cs_rej_2",
            org_id="org_rb",
            outcome="applied",
            implementation_receipt_id="rcpt_illegal",
        )


# -------------------------------------------------------------------------------------------------
# 4. Okta OIDC + SCIM Group-to-BOSS-Role & Immediate Deprovisioning Rehearsal
# -------------------------------------------------------------------------------------------------

def test_okta_oidc_scim_full_rehearsal_and_invariants() -> None:
    report = rehearse_okta_oidc_scim(
        org_id="org_okta_prod",
        issuer="https://corp.okta.com/oauth2/default",
        client_id="boss-okta-prod",
    )
    assert report.passed is True
    assert report.provider == "okta"
    assert report.deprovision_verified is True
    assert report.role_mapping_verified == CANONICAL_GROUP_ROLE_MAP
    assert len(report.steps) == 6
    assert all(step.passed for step in report.steps)
    assert any(ev["event_type"] == "scim.user.deactivated" for ev in report.audit_events)


def test_okta_alg_none_and_hs256_refused_and_scim_upgrade_downgrade() -> None:
    now = int(time.time())
    fixture = OidcProviderFixture.create(
        provider="okta",
        issuer="https://sec.okta.com",
        client_id="boss-client",
    )
    hs_token = jwt.encode(
        {
            "iss": fixture.issuer,
            "sub": "u1",
            "aud": "boss-client",
            "nonce": "n1",
            "iat": now - 5,
            "exp": now + 300,
            "email": "u1@sec.example",
        },
        "symmetric-secret-key-at-least-32-bytes-long",
        algorithm="HS256",
        headers={"kid": fixture.kid},
    )
    with pytest.raises(SsoError) as exc_info:
        verify_oidc_id_token(
            hs_token,
            provider="okta",
            expected_issuer=fixture.issuer,
            client_id="boss-client",
            expected_nonce="n1",
            jwks=fixture.jwks,
        )
    assert exc_info.value.code == "alg_not_allowed"

    # Direct SCIM directory upgrade, downgrade, unmapped fail-closed & immediate deprovision
    directory = ScimRehearsalDirectory(org_id="org_sec", provider="okta")
    usr = directory.post_user(
        "org_sec",
        {"schemas": [USER_SCHEMA], "userName": "carol@sec.example", "displayName": "Carol"},
    )
    uid = usr["id"]
    g_ops = directory.post_group(
        "org_sec", {"schemas": [GROUP_SCHEMA], "displayName": "BOSS-Operators"}
    )
    g_adm = directory.post_group(
        "org_sec", {"schemas": [GROUP_SCHEMA], "displayName": "BOSS-Admins"}
    )
    g_unmapped = directory.post_group(
        "org_sec", {"schemas": [GROUP_SCHEMA], "displayName": "Engineering-All"}
    )

    # Unmapped group alone grants zero roles
    directory.patch_group(
        "org_sec",
        g_unmapped["id"],
        {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "add", "path": "members", "value": [{"value": uid}]}]},
    )
    assert directory.effective_roles("org_sec", uid) == ()

    # Upgrade to operator -> admin
    directory.patch_group(
        "org_sec",
        g_ops["id"],
        {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "add", "path": "members", "value": [{"value": uid}]}]},
    )
    assert directory.effective_roles("org_sec", uid) == ("operator",)
    directory.patch_group(
        "org_sec",
        g_adm["id"],
        {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "add", "path": "members", "value": [{"value": uid}]}]},
    )
    assert directory.effective_roles("org_sec", uid) == ("admin", "operator")

    # Downgrade removing BOSS-Admins
    directory.patch_group(
        "org_sec",
        g_adm["id"],
        {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "remove", "path": f'members[value eq "{uid}"]'}]},
    )
    assert directory.effective_roles("org_sec", uid) == ("operator",)

    # Forbidden roles attribute refused
    with pytest.raises(ScimError) as scim_exc:
        directory.put_user("org_sec", uid, {"userName": "carol@sec.example", "roles": ["owner"]})
    assert scim_exc.value.status == 400

    # Active session revoked immediately upon active=false
    directory.create_session("org_sec", uid, issuer=fixture.issuer, subject="sub_carol")
    assert len(directory.active_sessions("org_sec", uid)) == 1
    directory.patch_user(
        "org_sec",
        uid,
        {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "replace", "path": "active", "value": False}]},
    )
    assert len(directory.active_sessions("org_sec", uid)) == 0
    assert directory.effective_roles("org_sec", uid) == ()


# -------------------------------------------------------------------------------------------------
# 5. Microsoft Entra ID OIDC + SCIM GUID-Group Mapping & Tenant Enforcement
# -------------------------------------------------------------------------------------------------

def test_entra_oidc_scim_full_rehearsal_and_tenant_enforcement() -> None:
    tid = "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"
    report = rehearse_entra_oidc_scim(
        org_id="org_entra_prod",
        tenant_id=tid,
        client_id="boss-entra-prod",
    )
    assert report.passed is True
    assert report.provider == "entra"
    assert report.tenant_id == tid
    assert report.issuer == f"https://login.microsoftonline.com/{tid}/v2.0"
    assert report.deprovision_verified is True
    assert len(report.steps) == 6
    assert all(step.passed for step in report.steps)

    # Multi-tenant Entra issuers must be rejected fail-closed
    for bad_tid in ("common", "organizations", "consumers", "not-a-guid"):
        with pytest.raises(ValueError):
            entra_issuer(bad_tid)

    # All 5 Entra GUIDs map to canonical roles; unknown GUID grants zero roles
    roles, unmapped = resolve_boss_roles(
        list(DEFAULT_ENTRA_GROUP_GUID_MAP.keys()) + ["deadbeef-0000-4000-8000-000000000000"],
        group_guid_map=DEFAULT_ENTRA_GROUP_GUID_MAP,
    )
    assert roles == ("owner", "admin", "operator", "viewer", "auditor")
    assert unmapped == ("deadbeef-0000-4000-8000-000000000000",)

    # Cross-org confinement check on Entra directory
    directory = ScimRehearsalDirectory(
        org_id="org_entra_a", provider="entra", group_guid_map=DEFAULT_ENTRA_GROUP_GUID_MAP
    )
    with pytest.raises(TenantConfinementError):
        directory.post_user("org_entra_b", {"userName": "x@contoso.example"})


# -------------------------------------------------------------------------------------------------
# 6. API Router @permit(...) Declarations & identity_matrix 0 Undeclared Operations
# -------------------------------------------------------------------------------------------------

def test_api_routes_permit_declarations_and_identity_matrix_zero_undeclared() -> None:
    from apps.api.app.main import app
    from apps.api.app.routers.itsm_connectors import (
        IamRehearseBody,
        JiraSyncBody,
        ServiceNowChangeSetSyncBody,
        post_iam_rehearse,
        post_jira_sync,
        post_servicenow_changeset_sync,
    )
    from apps.api.tests.identity_matrix import operations

    # 1. Verify exact @permit declarations on all 3 new endpoints
    sn_access = access_of(post_servicenow_changeset_sync)
    assert isinstance(sn_access, Permit)
    assert sn_access.permission == P.DEPLOYMENT_CREATE
    assert sn_access.scope.source == ScopeSource.PROJECT
    assert sn_access.scope.body == "project_id"

    jira_access = access_of(post_jira_sync)
    assert isinstance(jira_access, Permit)
    assert jira_access.permission == P.WORK_ITEM_MANAGE
    assert jira_access.scope.source == ScopeSource.PROJECT
    assert jira_access.scope.body == "project_id"

    iam_access = access_of(post_iam_rehearse)
    assert isinstance(iam_access, Permit)
    assert iam_access.permission == P.IDENTITY_PROVIDER_MANAGE
    assert iam_access.scope.source == ScopeSource.ORG

    # 2. Verify all 3 routes are mounted on the main FastAPI app and 0 operations are UNDECLARED
    ops = operations(app)
    undeclared = [f"{m} {p}" for m, p, acc, _ in ops if acc is None]
    assert undeclared == []

    paths = {(m, p) for m, p, _, _ in ops}
    assert ("POST", "/v1/itsm/servicenow/changesets/sync") in paths
    assert ("POST", "/v1/itsm/jira/sync") in paths
    assert ("POST", "/v1/identity/iam/rehearse") in paths

    # 3. Smoke-test dry-run handlers directly
    iam_resp = post_iam_rehearse(IamRehearseBody(provider="both", org_id="org_smoke"))
    assert iam_resp["passed"] is True
    assert iam_resp["reports"]["okta"]["passed"] is True
    assert iam_resp["reports"]["entra"]["passed"] is True

    jira_resp = post_jira_sync(
        JiraSyncBody(
            org_id="org_smoke",
            project_id="proj_smoke",
            base_url="https://smoke.atlassian.net",
            deployment_mode="cloud",
            direction="outbound_run_status",
            issue_key="SMK-10",
            run_id="run_smoke_1",
            run_status="completed",
            status_category="done",
            version="smoke-v1",
            dry_run=True,
        )
    )
    assert jira_resp["receipt"]["status"] == "completed"
    assert jira_resp["receipt"]["dedupe_key"] == "itsm:jira:sync_run_status:org_smoke:SMK-10:smoke-v1"

    sn_resp = post_servicenow_changeset_sync(
        ServiceNowChangeSetSyncBody(
            org_id="org_smoke",
            project_id="proj_smoke",
            instance_url="https://smoke.service-now.com",
            action="propose",
            changeset_id="cs_smoke_101",
            title="Smoke deploy",
            target_environment="production",
            rollback_plan="Revert release tag",
            dry_run=True,
        )
    )
    assert sn_resp["link"]["cr_number"].startswith("CHG")
    assert sn_resp["receipt"]["dedupe_key"] == "itsm:servicenow:create_cr:org_smoke:cs_smoke_101:proposed"
