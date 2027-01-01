"""Regulatory change to controls, Phase 3: attestation and the traceability report.

  GET  /v1/regulatory/attestations            recorded attestations (?control_id=)
  GET  /v1/regulatory/attestations/due        due and overdue periods (?overdue_only=)
  POST /v1/regulatory/attestations            record one (the attester is the signed-in caller)
  POST /v1/regulatory/attestations/sweep      escalate what is overdue (owner, manager, head)
  GET  /v1/regulatory/report                  ?format=json|csv|html
  GET  /v1/regulatory/report/bundle           signed zip (json, csv, html, manifest, signature)

Thin over boss_engine.services.regulatory; reading needs assurance:read, writing and exporting
assurance:manage. Every write and every export is audited.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.identity import P, Scope, lineage, permit
from boss_engine.services.regulatory.attest.models import AttestationError
from boss_engine.services.regulatory.attest.runtime import runtime
from boss_engine.services.regulatory.report import build_report, sign_report, to_csv, to_html, to_json
from boss_engine.services.regulatory.report.sign import sha256_manifest_signer

_STATUS = {"duplicate": 409, "already_closed": 409, "self_closure_refused": 403,
           "unknown_control": 404}

router = APIRouter(prefix="/v1/regulatory", tags=["regulatory"])


class AttestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    control_id: str = Field(min_length=1, max_length=200)
    period: str = Field(min_length=1, max_length=40)
    statement: str = Field(min_length=1, max_length=4000)
    outcome: Literal["attested", "exception"]
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    closes: Optional[str] = Field(default=None, max_length=100)


def _caller() -> str:
    ctx = lineage.current_context()
    if ctx is None:
        raise HTTPException(403, "Sign in to attest.")
    return str(ctx.principal.id)


def _audit():
    """The identity audit chain, in its own transaction; None when no database is configured."""
    from boss_engine.config import get_settings
    from boss_engine.db import begin, get_engine
    from boss_engine.identity import audit
    from boss_engine.services.regulatory.attest.adapters import IdentityAuditSink

    ctx = lineage.current_context()
    org = str(ctx.principal.org_id) if ctx else None
    return begin(get_engine(get_settings())), IdentityAuditSink, org, audit


def _record(event_type: str, target_id: str, details: dict) -> None:
    cm, sink_cls, org, _ = _audit()
    with cm as db:
        sink_cls(db, org).record(event_type, actor=_caller(), target_type="regulatory_report",
                                 target_id=target_id, details=details)


@router.get("/attestations")
@permit(P.ASSURANCE_READ, scope=Scope.org())
def list_attestations(control_id: Optional[str] = Query(default=None)) -> dict:
    rows = runtime.store.for_control(control_id) if control_id else runtime.store.all()
    return {"attestations": [a.to_dict() for a in rows]}


@router.get("/attestations/due")
@permit(P.ASSURANCE_READ, scope=Scope.org())
def due(overdue_only: bool = Query(default=False)) -> dict:
    svc = runtime.service()
    items = svc.overdue() if overdue_only else svc.due_items()
    return {"items": [{"control_id": i.control_id, "period": i.period, "due": i.due.isoformat(),
                       "days_overdue": i.days_overdue, "status": i.status, "owner": i.owner}
                      for i in items]}


@router.post("/attestations", status_code=201)
@permit(P.ASSURANCE_MANAGE, scope=Scope.org())
def attest(body: AttestBody) -> dict:
    who = _caller()
    if not runtime.can_attest(body.control_id, who):
        raise HTTPException(403, "Only the control's owner may attest it.")
    cm, sink_cls, org, _ = _audit()
    with cm as db:
        try:
            rec = runtime.service(audit=sink_cls(db, org)).attest(
                control_id=body.control_id, period=body.period, attester=who,
                statement=body.statement, outcome=body.outcome,
                evidence_refs=body.evidence_refs, closes=body.closes)
        except AttestationError as exc:
            raise HTTPException(_STATUS.get(exc.code, 422), exc.code) from exc
    return rec.to_dict()


@router.post("/attestations/sweep")
@permit(P.ASSURANCE_MANAGE, scope=Scope.org())
def sweep() -> dict:
    cm, sink_cls, org, _ = _audit()
    with cm as db:
        fired = runtime.service(audit=sink_cls(db, org)).sweep()
    return {"escalations": [{"control_id": e.control_id, "period": e.period, "level": e.level,
                             "recipient": e.recipient, "days_overdue": e.days_overdue}
                            for e in fired]}


def _report(period: Optional[str]) -> dict:
    return build_report(runtime.chain_source, runtime.store,
                        generated_at=datetime.now(timezone.utc), period=period)


@router.get("/report")
@permit(P.ASSURANCE_MANAGE, scope=Scope.org())
def report(format: Literal["json", "csv", "html"] = Query(default="json"),
           period: Optional[str] = Query(default=None)):
    rep = _report(period)
    _record("regulatory.report.exported", "report", {"format": format, "period": period,
                                                     "obligations": rep["summary"]["obligations"]})
    if format == "csv":
        return Response(to_csv(rep), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="regulatory-report.csv"'})
    if format == "html":
        return HTMLResponse(to_html(rep))
    return JSONResponse(content=json.loads(to_json(rep)))


@router.get("/report/bundle")
@permit(P.ASSURANCE_MANAGE, scope=Scope.org())
def report_bundle(period: Optional[str] = Query(default=None)) -> Response:
    rep = _report(period)
    data = sign_report(rep, runtime.sign_bundle or sha256_manifest_signer)
    _record("regulatory.report.exported", "bundle", {"format": "bundle", "period": period,
                                                     "obligations": rep["summary"]["obligations"]})
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="regulatory-report.zip"'})
