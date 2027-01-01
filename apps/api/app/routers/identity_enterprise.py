"""/v1/identity/audit/export/csv, /v1/identity/audit/evidence, /v1/identity/org/residency:
enterprise basics (P1) — the audit trail as CSV, the SIGNED evidence bundle (manifest + checksum +
Ed25519 signature; verifier: boss_engine/identity/audit_export.py, offline), and the org's
data-residency tag (a recorded label, not an enforcement boundary: identity/residency.py,
docs/enterprise/AUDIT-EXPORT.md).

Extends identity_admin's audit surface; same rules: the identity routers are ALWAYS enforced, no
route writes an audit event from a request body (A77) — every export records its own
`audit.exported` inside audit.export, in the same transaction.

Include it in main.py next to identity_admin:
    from .routers.identity_enterprise import build_identity_enterprise_router
    app.include_router(build_identity_enterprise_router())
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import JSONResponse

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit
from boss_engine.identity import audit_export, residency
from boss_engine.identity.principal import AuthContext


def _context(request: Request) -> Optional[AuthContext]:
    """The request's verified AuthContext (the guard's; never built from the body)."""
    from apps.api.app import identity_guard
    return identity_guard.request_auth(request)


def _refuse(status: int, error: str, detail: Optional[str] = None) -> JSONResponse:
    body: dict[str, Any] = {"error": error}
    if detail:
        body["detail"] = detail
    return JSONResponse(status_code=status, content=body)


def _when(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_identity_enterprise_router() -> APIRouter:
    router = APIRouter(tags=["identity"])

    # ---- audit exports: CSV and the signed evidence bundle --------------------------------------

    @router.post("/v1/identity/audit/export/csv")
    @permit(P.AUDIT_EXPORT, scope=Scope.org())
    def export_audit_csv(request: Request, since: Optional[str] = None, until: Optional[str] = None):
        """The audit trail as CSV (one row per event, audit_export.CSV_COLUMNS, formula-safe
        cells). Records `audit.exported` like the JSON export."""
        ctx = _context(request)
        if ctx is None:
            return _refuse(401, "unauthenticated")
        try:
            frm, to = _when(since), _when(until)
        except ValueError:
            return _refuse(422, "invalid_time")
        with begin() as db:
            text = audit_export.export_csv(ctx.principal.org_id, db=db, ctx=ctx, since=frm, until=to)
        return Response(content=text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":
                                 f'attachment; filename="boss-audit-{_stamp()}.csv"',
                                 "Cache-Control": "no-store"})

    @router.post("/v1/identity/audit/evidence")
    @permit(P.AUDIT_EXPORT, scope=Scope.org())
    def export_audit_evidence(request: Request, since: Optional[str] = None,
                              until: Optional[str] = None):
        """The signed evidence bundle (zip: audit.json, audit.csv, manifest.json, manifest.sig).
        Verify it offline: python -m boss_engine.identity.audit_export verify bundle.zip"""
        ctx = _context(request)
        if ctx is None:
            return _refuse(401, "unauthenticated")
        try:
            frm, to = _when(since), _when(until)
        except ValueError:
            return _refuse(422, "invalid_time")
        with begin() as db:
            blob = audit_export.evidence_bundle(ctx.principal.org_id, db=db, ctx=ctx,
                                                since=frm, until=to)
        return Response(content=blob, media_type="application/zip",
                        headers={"Content-Disposition":
                                 f'attachment; filename="boss-audit-evidence-{_stamp()}.zip"',
                                 "Cache-Control": "no-store"})

    # ---- org data residency ----------------------------------------------------------------------

    @router.get("/v1/identity/org/residency")
    @permit(P.ORG_READ, scope=Scope.org())
    def get_org_residency(request: Request):
        """The org's data-residency setting: {region, note, set_by, set_at, suggested_regions,
        disclosure}. region is null until an Owner/Admin sets it."""
        ctx = _context(request)
        if ctx is None:
            return _refuse(401, "unauthenticated")
        with begin() as db:
            return residency.get_residency(db, ctx.principal.org_id)

    @router.put("/v1/identity/org/residency")
    @permit(P.ORG_UPDATE, scope=Scope.org())
    def put_org_residency(request: Request, payload: Optional[dict] = Body(default=None)):
        """Set {region, note} (region null clears it). org:update is a step-up permission, so the
        guard asks for fresh MFA; the change is audited (`policy.changed`, setting data_residency)."""
        ctx = _context(request)
        if ctx is None:
            return _refuse(401, "unauthenticated")
        body = payload or {}
        region = body.get("region")
        note = body.get("note")
        if region is not None and not isinstance(region, str):
            return _refuse(422, "invalid_region", "region is a string tag such as 'eu', or null")
        if note is not None and not isinstance(note, str):
            return _refuse(422, "invalid_note", "note is a string")
        try:
            with begin() as db:
                return residency.set_residency(db, ctx, region=region, note=note)
        except residency.ResidencyError as exc:
            return _refuse(422, exc.code, exc.message)

    return router
