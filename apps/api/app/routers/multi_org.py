"""Hard Multi-Org Isolation HTTP API (BOSSAPP-1523).

Routes:
- ``GET  /v1/orgs/{org_id}/isolation-policy``    — read per-org isolation policy
  (CMK key ref/generation, SSO/SCIM IdP binding, MCP allowlist mode, budget ceilings).
- ``PUT  /v1/orgs/{org_id}/isolation-policy``    — upsert per-org isolation policy
  under Postgres RLS context (``boss.current_org_id``).
- ``POST /v1/orgs/isolation/verify-penetration`` — execute the deterministic
  cross-org isolation penetration matrix on demand and return pass/fail proof.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import ProgrammingError

from boss_engine.identity import P, Scope, permit
from boss_engine.services.multi_org_isolation import (
    CrossOrgAccessDeniedError,
    InvalidIsolationPolicyError,
    SuperAdminAuditRecord,
    SuperAdminAuditRequiredError,
    get_org_isolation_policy_db,
    record_super_admin_audit_db,
    run_penetration_verification_matrix,
    upsert_org_isolation_policy_db,
)

from ..config import get_settings
from ..db import begin, get_engine

router = APIRouter(tags=["multi-org-isolation"])


class OrgIsolationPolicyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cmk_key_ref: Optional[str] = Field(default=None, max_length=300)
    cmk_generation: int = Field(default=1, ge=1, le=100_000)
    idp_binding_id: Optional[str] = Field(default=None, max_length=200)
    mcp_allowlist_mode: Literal["enforce", "audit", "disabled"] = "enforce"
    daily_budget_ceiling_micros: int = Field(default=0, ge=0)
    monthly_budget_ceiling_micros: int = Field(default=0, ge=0)
    status: Literal["active", "enforced", "migrating", "suspended"] = "active"
    metadata: dict[str, Any] = Field(default_factory=dict)
    actor: Optional[str] = Field(default=None, max_length=200)


class VerifyPenetrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_a: str = Field(default="org_alpha", min_length=1, max_length=120)
    org_b: str = Field(default="org_beta", min_length=1, max_length=120)


def _request_auth(request: Request) -> Any:
    from apps.api.app import identity_guard

    return identity_guard.request_auth(request)


def _enforce_org_boundary(
    request: Request,
    target_org_id: str,
    *,
    action: str,
) -> Optional[SuperAdminAuditRecord]:
    """Enforce strict tenant confinement at the HTTP boundary.

    Returns a ``SuperAdminAuditRecord`` if and only if an explicit audited
    cross-org super-admin break-glass header pair is presented; otherwise raises
    HTTP 403 on cross-org access.
    """
    ctx = _request_auth(request)
    if ctx is None:
        return None
    principal = getattr(ctx, "principal", None)
    actor_org_id = getattr(principal, "org_id", None)
    if not actor_org_id or actor_org_id == target_org_id:
        return None

    reason = (request.headers.get("X-Boss-Super-Admin-Reason") or "").strip()
    audit_id = (request.headers.get("X-Boss-Super-Admin-Audit-Id") or "").strip()
    ticket_ref = (request.headers.get("X-Boss-Super-Admin-Ticket") or "").strip()
    justification = (request.headers.get("X-Boss-Super-Admin-Justification") or "").strip()

    if not reason or not audit_id:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "cross_org_access_denied",
                "message": (
                    f"Principal in org {actor_org_id!r} cannot {action} for org "
                    f"{target_org_id!r} without explicit audited super-admin break-glass"
                ),
            },
        )
    return SuperAdminAuditRecord(
        audit_id=audit_id,
        actor=str(getattr(principal, "id", "super_admin")),
        actor_org_id=str(actor_org_id),
        target_org_id=target_org_id,
        action=action,
        resource_type="org_isolation_policy",
        resource_id=target_org_id,
        reason=reason,
        ticket_ref=ticket_ref,
        justification=justification,
    )


def _handle_db_error(exc: Exception) -> None:
    if isinstance(exc, (CrossOrgAccessDeniedError, SuperAdminAuditRequiredError)):
        raise HTTPException(
            status_code=403,
            detail={"error": exc.code, "message": str(exc)},
        ) from exc
    if isinstance(exc, InvalidIsolationPolicyError):
        status = 404 if exc.code == "org_not_found" else 422
        raise HTTPException(
            status_code=status,
            detail={"error": exc.code, "message": str(exc)},
        ) from exc
    if isinstance(exc, ProgrammingError):
        orig = getattr(exc, "orig", None)
        name = type(orig).__name__ if orig is not None else type(exc).__name__
        if name == "UndefinedTable" or "does not exist" in str(orig or exc).lower():
            raise HTTPException(
                status_code=503,
                detail="Multi-org isolation schema (BOSSAPP-1523) is not applied.",
            ) from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/v1/orgs/{org_id}/isolation-policy")
@permit(P.ORG_READ, scope=Scope.org())
def get_org_isolation_policy(org_id: str, request: Request) -> dict[str, Any]:
    """Read an organisation's hard isolation policy under Postgres RLS context."""
    break_glass = _enforce_org_boundary(request, org_id, action="read_isolation_policy")
    settings = get_settings()
    engine = get_engine(settings)
    try:
        with begin(engine) as connection:
            if break_glass is not None:
                record_super_admin_audit_db(connection, break_glass)
            return get_org_isolation_policy_db(connection, org_id)
    except Exception as exc:
        _handle_db_error(exc)
        raise  # pragma: no cover


@router.put("/v1/orgs/{org_id}/isolation-policy")
@permit(P.ORG_UPDATE, scope=Scope.org())
def put_org_isolation_policy(
    org_id: str,
    body: OrgIsolationPolicyUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    """Create or update an organisation's hard isolation policy under Postgres RLS context."""
    break_glass = _enforce_org_boundary(request, org_id, action="update_isolation_policy")
    ctx = _request_auth(request)
    principal = getattr(ctx, "principal", None) if ctx is not None else None
    actor = (body.actor or "").strip() or str(getattr(principal, "id", "") or "org_admin")
    settings = get_settings()
    engine = get_engine(settings)
    try:
        with begin(engine) as connection:
            if break_glass is not None:
                record_super_admin_audit_db(connection, break_glass)
            return upsert_org_isolation_policy_db(
                connection,
                org_id,
                cmk_key_ref=body.cmk_key_ref,
                cmk_generation=body.cmk_generation,
                idp_binding_id=body.idp_binding_id,
                mcp_allowlist_mode=body.mcp_allowlist_mode,
                daily_budget_ceiling_micros=body.daily_budget_ceiling_micros,
                monthly_budget_ceiling_micros=body.monthly_budget_ceiling_micros,
                status=body.status,
                metadata=body.metadata,
                actor=actor,
            )
    except Exception as exc:
        _handle_db_error(exc)
        raise  # pragma: no cover


@router.post("/v1/orgs/isolation/verify-penetration")
@permit(P.ASSURANCE_READ, scope=Scope.org(), readonly_post=True)
def post_verify_multi_org_penetration(
    body: Optional[VerifyPenetrationRequest] = None,
) -> dict[str, Any]:
    """Run the deterministic cross-org isolation penetration verification matrix on demand."""
    org_a = body.org_a if body is not None else "org_alpha"
    org_b = body.org_b if body is not None else "org_beta"
    if org_a.strip() == org_b.strip():
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_orgs", "message": "org_a and org_b must be distinct"},
        )
    return run_penetration_verification_matrix(org_a=org_a.strip(), org_b=org_b.strip())
