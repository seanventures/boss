"""Enterprise ITSM & IAM Turnkey Connectors HTTP API (BOSSAPP-1549).

Routes:
- ``POST /v1/itsm/servicenow/changesets/sync`` — bidirectional ServiceNow Change Request
  (``CHG...``) <-> BOSS ``ChangeSet`` sync (propose, approval webhook, close/rollback).
- ``POST /v1/itsm/jira/sync`` — bidirectional Jira Cloud (v3 ADF) & Jira Data Center (v2 REST)
  inbound webhook / outbound run status & evidence sync.
- ``POST /v1/identity/iam/rehearse`` — deterministic Okta and/or Microsoft Entra ID OIDC + SCIM
  2.0 group-to-BOSS-role & immediate deprovisioning rehearsal harness.
"""
from __future__ import annotations

import json
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.connectors.itsm_enterprise import (
    BossChangeSet,
    ChangeSetTransitionError,
    CredentialConfig,
    CredentialResolutionError,
    HttpRequest,
    HttpResponse,
    ItsmConnectorError,
    JiraConfig,
    JiraEnterpriseAdapter,
    ReceiptStore,
    ServiceNowChangeAdapter,
    ServiceNowConfig,
    TenantScopeError,
    UrlPolicyRefusedError,
    WebhookVerificationError,
    validate_enterprise_url,
)
from boss_engine.identity import P, Scope, permit
from boss_engine.identity.iam_rehearsal import (
    rehearse_entra_oidc_scim,
    rehearse_okta_oidc_scim,
)

router = APIRouter(tags=["itsm-iam-connectors"])

# Tenant-scoped receipt & link stores for dry-run / turnkey API invocations.
_RECEIPT_STORE = ReceiptStore()
_SN_ADAPTERS: dict[tuple[str, str], ServiceNowChangeAdapter] = {}


def _dry_run_servicenow_transport(request: HttpRequest) -> HttpResponse:
    """Deterministic local transport for dry-run ServiceNow sync (URL policy already enforced)."""
    if request.method == "POST" and "/api/now/table/change_request" in request.url:
        body = json.loads((request.body or b"{}").decode("utf-8") or "{}")
        cs_id = str(body.get("correlation_id") or "cs")
        digits = "".join(ch for ch in cs_id if ch.isdigit())[-7:].zfill(7)
        return HttpResponse(
            status_code=201,
            headers={"content-type": "application/json"},
            body=json.dumps(
                {
                    "result": {
                        "sys_id": f"sn_sys_{cs_id}",
                        "number": f"CHG{digits}",
                        "state": body.get("state", "-3"),
                    }
                }
            ).encode("utf-8"),
        )
    if request.method == "PATCH" and "/api/now/table/change_request/" in request.url:
        return HttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps({"result": {"state": "3"}}).encode("utf-8"),
        )
    return HttpResponse(status_code=404, body=b'{"error":"not_found"}')


def _dry_run_jira_transport(request: HttpRequest) -> HttpResponse:
    """Deterministic local transport for dry-run Jira sync (URL policy already enforced)."""
    if request.method == "POST" and request.url.endswith("/comment"):
        return HttpResponse(
            status_code=201,
            headers={"content-type": "application/json"},
            body=json.dumps({"id": "10001"}).encode("utf-8"),
        )
    if request.method == "POST" and request.url.endswith("/remotelink"):
        return HttpResponse(
            status_code=201,
            headers={"content-type": "application/json"},
            body=json.dumps({"id": "20001"}).encode("utf-8"),
        )
    if request.method == "GET" and request.url.endswith("/transitions"):
        return HttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps(
                {
                    "transitions": [
                        {"id": "11", "name": "To Do", "to": {"name": "To Do", "statusCategory": {"key": "new"}}},
                        {"id": "21", "name": "In Progress", "to": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
                        {"id": "31", "name": "Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}},
                    ]
                }
            ).encode("utf-8"),
        )
    if request.method == "POST" and request.url.endswith("/transitions"):
        return HttpResponse(status_code=204, headers={}, body=b"")
    return HttpResponse(status_code=404, body=b'{"error":"not_found"}')


# -------------------------------------------------------------------------------------------------
# Request Schemas
# -------------------------------------------------------------------------------------------------

class ServiceNowChangeSetSyncBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=200)
    project_id: str = Field(min_length=1, max_length=200)
    instance_url: str = Field(min_length=1, max_length=500)
    action: Literal["propose", "webhook_approval", "close"]
    changeset_id: str = Field(min_length=1, max_length=128)
    title: Optional[str] = Field(default=None, max_length=300)
    description: str = Field(default="", max_length=10000)
    target_environment: str = Field(default="staging", max_length=100)
    risk_level: Literal["low", "moderate", "high", "critical"] = "moderate"
    rollback_plan: str = Field(default="", max_length=10000)
    destructive: bool = False
    change_type: Literal["standard", "normal", "emergency"] = "normal"
    initial_state: Literal["Assess", "Authorize"] = "Authorize"
    outcome: Optional[Literal["applied", "rolled_back"]] = None
    implementation_receipt_id: Optional[str] = Field(default=None, max_length=200)
    evidence_summary: str = Field(default="", max_length=10000)
    rollback_notes: str = Field(default="", max_length=10000)
    webhook_headers: dict[str, str] = Field(default_factory=dict)
    webhook_payload: Optional[dict[str, Any]] = None
    secret_ref: Optional[str] = Field(default=None, max_length=300)
    webhook_secret_ref: Optional[str] = Field(default=None, max_length=300)
    authorized_approvers: list[str] = Field(default_factory=list)
    dry_run: bool = True
    actor: str = Field(default="itsm_api", max_length=200)


class JiraSyncBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=200)
    project_id: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=500)
    deployment_mode: Literal["cloud", "datacenter"] = "cloud"
    direction: Literal["inbound_webhook", "outbound_run_status"]
    email: Optional[str] = Field(default=None, max_length=320)
    secret_ref: Optional[str] = Field(default=None, max_length=300)
    issue_key: Optional[str] = Field(default=None, max_length=64)
    run_id: Optional[str] = Field(default=None, max_length=200)
    run_status: Optional[str] = Field(default=None, max_length=100)
    pr_url: Optional[str] = Field(default=None, max_length=500)
    evidence_summary: str = Field(default="", max_length=10000)
    evidence_artifacts: list[str] = Field(default_factory=list)
    target_status: Optional[str] = Field(default=None, max_length=100)
    status_category: Optional[Literal["todo", "doing", "done"]] = None
    version: Optional[str] = Field(default=None, max_length=128)
    webhook_headers: dict[str, str] = Field(default_factory=dict)
    webhook_payload: Optional[dict[str, Any]] = None
    verify_webhook_signature: bool = True
    dry_run: bool = True
    actor: str = Field(default="itsm_api", max_length=200)


class IamRehearseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["okta", "entra", "both"] = "both"
    org_id: str = Field(default="org_iam_rehearsal", min_length=1, max_length=200)
    okta_issuer: str = Field(
        default="https://acme.okta.com/oauth2/default", min_length=1, max_length=500
    )
    okta_client_id: str = Field(default="boss-okta-enterprise", min_length=1, max_length=200)
    entra_tenant_id: str = Field(
        default="11111111-2222-3333-4444-555555555555", min_length=1, max_length=100
    )
    entra_client_id: str = Field(default="boss-entra-enterprise", min_length=1, max_length=200)
    group_guid_map: Optional[dict[str, str]] = None
    actor: str = Field(default="iam_rehearsal_api", max_length=200)


# -------------------------------------------------------------------------------------------------
# Endpoints
# -------------------------------------------------------------------------------------------------

@router.post("/v1/itsm/servicenow/changesets/sync")
@permit(P.DEPLOYMENT_CREATE, scope=Scope.project(body="project_id"))
def post_servicenow_changeset_sync(body: ServiceNowChangeSetSyncBody) -> dict[str, Any]:
    """Synchronize a BOSS ChangeSet bidirectionally with a ServiceNow Change Request."""
    try:
        validate_enterprise_url(body.instance_url, provider="servicenow")
        key = (body.org_id, body.project_id)
        adapter = _SN_ADAPTERS.get(key)
        if adapter is None or adapter.config.instance_url != body.instance_url:
            cred = CredentialConfig(
                secret_ref=body.secret_ref or ("secret://dry-run/servicenow" if body.dry_run else None),
                secret_resolver=(lambda _ref: "dry-run-ephemeral-token") if body.dry_run else None,
            )
            cfg = ServiceNowConfig(
                org_id=body.org_id,
                project_id=body.project_id,
                instance_url=body.instance_url,
                credential=cred,
                webhook_secret_ref=body.webhook_secret_ref,
                authorized_approvers=tuple(body.authorized_approvers),
            )
            adapter = ServiceNowChangeAdapter(
                cfg,
                transport=_dry_run_servicenow_transport if body.dry_run else None,
                receipt_store=_RECEIPT_STORE,
            )
            _SN_ADAPTERS[key] = adapter

        if body.action == "propose":
            if not body.title:
                raise HTTPException(status_code=422, detail="title is required for action='propose'")
            cs = BossChangeSet(
                changeset_id=body.changeset_id,
                org_id=body.org_id,
                project_id=body.project_id,
                title=body.title,
                description=body.description or body.title,
                target_environment=body.target_environment,
                risk_level=body.risk_level,
                rollback_plan=body.rollback_plan,
                destructive=body.destructive,
                change_type=body.change_type,
            )
            link, receipt = adapter.propose_change_request(
                cs, initial_state=body.initial_state, actor=body.actor
            )
            return {"action": "propose", "link": link.to_dict(), "receipt": receipt.to_dict()}

        if body.action == "webhook_approval":
            if body.webhook_payload is None:
                raise HTTPException(
                    status_code=422, detail="webhook_payload is required for action='webhook_approval'"
                )
            raw_body = json.dumps(body.webhook_payload, sort_keys=True).encode("utf-8")
            link, receipt = adapter.handle_approval_webhook(body.webhook_headers, raw_body)
            return {
                "action": "webhook_approval",
                "link": link.to_dict(),
                "receipt": receipt.to_dict(),
            }

        # action == "close"
        if not body.outcome or not body.implementation_receipt_id:
            raise HTTPException(
                status_code=422,
                detail="outcome and implementation_receipt_id are required for action='close'",
            )
        link, receipt = adapter.close_change_request(
            body.changeset_id,
            org_id=body.org_id,
            outcome=body.outcome,
            implementation_receipt_id=body.implementation_receipt_id,
            evidence_summary=body.evidence_summary,
            rollback_notes=body.rollback_notes,
            actor=body.actor,
        )
        return {"action": "close", "link": link.to_dict(), "receipt": receipt.to_dict()}

    except TenantScopeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (
        UrlPolicyRefusedError,
        ChangeSetTransitionError,
        CredentialResolutionError,
        ItsmConnectorError,
    ) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/v1/itsm/jira/sync")
@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(body="project_id"))
def post_jira_sync(body: JiraSyncBody) -> dict[str, Any]:
    """Bidirectional Jira Cloud (v3) / Jira Data Center (v2) sync endpoint."""
    try:
        validate_enterprise_url(body.base_url, provider="jira")
        cred = CredentialConfig(
            secret_ref=body.secret_ref or ("secret://dry-run/jira" if body.dry_run else None),
            secret_resolver=(lambda _ref: "dry-run-ephemeral-token") if body.dry_run else None,
            email=body.email or ("boss-bot@example.com" if body.dry_run and body.deployment_mode == "cloud" else None),
        )
        adapter = JiraEnterpriseAdapter(
            JiraConfig(
                org_id=body.org_id,
                project_id=body.project_id,
                base_url=body.base_url,
                deployment_mode=body.deployment_mode,
                credential=cred,
            ),
            transport=_dry_run_jira_transport if body.dry_run else None,
            receipt_store=_RECEIPT_STORE,
        )

        if body.direction == "inbound_webhook":
            if body.webhook_payload is None:
                raise HTTPException(
                    status_code=422, detail="webhook_payload is required for inbound_webhook"
                )
            raw_body = json.dumps(body.webhook_payload, sort_keys=True).encode("utf-8")
            work_item = adapter.ingest_webhook(
                body.webhook_headers,
                raw_body,
                org_id=body.org_id,
                verify_signature=body.verify_webhook_signature,
                actor=body.actor,
            )
            return {"direction": "inbound_webhook", "work_item": work_item.to_dict()}

        if not body.issue_key or not body.run_id or not body.run_status:
            raise HTTPException(
                status_code=422,
                detail="issue_key, run_id, and run_status are required for outbound_run_status",
            )
        receipt = adapter.sync_run_status(
            body.issue_key,
            run_id=body.run_id,
            run_status=body.run_status,
            pr_url=body.pr_url,
            evidence_summary=body.evidence_summary,
            evidence_artifacts=body.evidence_artifacts,
            target_status=body.target_status,
            status_category=body.status_category,
            version=body.version,
            org_id=body.org_id,
            actor=body.actor,
        )
        return {"direction": "outbound_run_status", "receipt": receipt.to_dict()}

    except TenantScopeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (
        UrlPolicyRefusedError,
        CredentialResolutionError,
        ItsmConnectorError,
    ) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/v1/identity/iam/rehearse")
@permit(P.IDENTITY_PROVIDER_MANAGE, scope=Scope.org())
def post_iam_rehearse(body: IamRehearseBody) -> dict[str, Any]:
    """Run deterministic Okta and/or Microsoft Entra ID OIDC + SCIM 2.0 rehearsal."""
    reports: dict[str, Any] = {}
    try:
        if body.provider in ("okta", "both"):
            okta_report = rehearse_okta_oidc_scim(
                org_id=body.org_id,
                issuer=body.okta_issuer,
                client_id=body.okta_client_id,
                actor=body.actor,
            )
            reports["okta"] = okta_report.to_dict()
        if body.provider in ("entra", "both"):
            entra_report = rehearse_entra_oidc_scim(
                org_id=body.org_id,
                tenant_id=body.entra_tenant_id,
                client_id=body.entra_client_id,
                group_guid_map=body.group_guid_map,
                actor=body.actor,
            )
            reports["entra"] = entra_report.to_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    all_passed = all(rep["passed"] for rep in reports.values())
    return {
        "org_id": body.org_id,
        "provider": body.provider,
        "passed": all_passed,
        "reports": reports,
    }
