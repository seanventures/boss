"""The pack API the web views call (`/v1/packs/reg-change/...`).

Who is calling comes from `resolve_actor(request)`. The pack app runs behind BOSS's app runtime,
which authenticates the person and forwards their id and roles; `build_app` takes the resolver so
the deployment decides how it trusts that (tests pass their own). No resolver answer = 401.

    GET  /obligations                 the obligation register (report rows; regulation/version/status)
    GET  /controls/{id}               control detail: mapping, implementations, evidence, history, gaps
    PUT  /controls/{id}/owner         assign the owner               (admin or compliance lead)
    GET  /attestations/inbox          what the caller has to attest, review or chase
    POST /attestations/{id}/submit    sign: statement + evidence links          (the owner)
    POST /attestations/{id}/review    approve or return                          (a checker)
    POST /attestations/{id}/close     close an exception with the fix's evidence (a checker or
                                      the lead who did not raise it)
    POST /schedule/run                open due attestations, then escalate        (admin/lead)
    GET  /gaps                        the gap list (feat/p3-gaps)
    GET  /report                      the report as JSON (filters: regulation, version, status)
    GET  /report.pdf                  the same report as a PDF
    GET  /report.csv                  the same report as CSV (formula-safe)
    GET  /audit                       the hash-chained attestation audit log   (admin/lead/auditor)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import report as report_mod
from .attestation import Actor, AttestationRefused, AttestationService
from .interface import RegisterSource, control_of

PREFIX = "/v1/packs/reg-change"
AUDITOR_ROLE = "auditor"
_STATUS = {"not_allowed": 403, "not_owner": 403, "not_checker": 403, "four_eyes": 403,
           "self_closure": 403, "not_found": 404, "unknown_control": 404, "not_open": 409,
           "not_pending": 409, "not_an_exception": 409}


@dataclass
class PackState:
    register: RegisterSource
    service: AttestationService
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)


class SubmitBody(BaseModel):
    statement: str = Field(max_length=8000)
    evidence_links: list[str] = Field(default_factory=list, max_length=50)
    outcome: Literal["effective", "exception"] = "effective"


class CloseBody(BaseModel):
    note: str = Field(max_length=2000)
    evidence_links: list[str] = Field(default_factory=list, max_length=50)


class ReviewBody(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=2000)


class OwnerBody(BaseModel):
    owner_id: str = Field(min_length=1, max_length=200)


def make_state(database_url: str, register: RegisterSource, directory: Any, overlay: Any = None,
               notifier: Any = None) -> PackState:
    """A deployment's state: the pack's Postgres (migrations applied, idempotent), never memory.
    Every worker builds its own; they share the database and nothing else."""
    from sqlalchemy import create_engine

    from .attestation import MemoryNotifier
    from .config import load
    from .store import PgStore, apply_migrations

    engine = create_engine(database_url, future=True, pool_pre_ping=True)
    apply_migrations(engine)
    service = AttestationService(register=register, directory=directory, cfg=load(overlay),
                                 store=PgStore(engine), notifier=notifier or MemoryNotifier())
    return PackState(register=register, service=service)


def _refusal(exc: AttestationRefused) -> HTTPException:
    return HTTPException(_STATUS.get(exc.code, 422), {"code": exc.code, "reason": exc.message})


def build_app(state: PackState, resolve_actor: Callable[[Request], Optional[Actor]]) -> FastAPI:
    app = FastAPI(title="Regulatory change: attestation")
    app.include_router(build_router(state, resolve_actor))
    return app


def build_router(state: PackState, resolve_actor: Callable[[Request], Optional[Actor]]) -> APIRouter:
    router = APIRouter(prefix=PREFIX)
    svc, reg = state.service, state.register
    cfg = svc.cfg

    def actor(request: Request) -> Actor:
        who = resolve_actor(request)
        if who is None or not who.id:
            raise HTTPException(401, {"code": "signed_out", "reason": "sign in first"})
        return who

    def lead_or_admin(who: Actor) -> None:
        if not (who.has(cfg.admin_role) or who.has(cfg.compliance_lead_role)):
            raise HTTPException(403, {"code": "not_allowed",
                                      "reason": f"needs {cfg.admin_role} or {cfg.compliance_lead_role}"})

    def filters(request: Request) -> dict[str, Optional[str]]:
        q = request.query_params
        status = q.get("status") or None
        if status is not None and status not in report_mod.STATUSES:
            raise HTTPException(422, {"code": "bad_status",
                                      "reason": "status is one of " + ", ".join(report_mod.STATUSES)})
        return {"regulation": q.get("regulation") or None, "version": q.get("version") or None,
                "status": status}

    @router.get("/me")
    def me(who: Actor = Depends(actor)) -> dict[str, Any]:
        return {"id": who.id, "roles": sorted(who.roles),
                "display_name": svc.directory.display_name(who.id),
                "can_assign": who.has(cfg.admin_role) or who.has(cfg.compliance_lead_role),
                "can_review": who.has(cfg.checker_role)}

    @router.get("/obligations")
    def obligations(request: Request, who: Actor = Depends(actor)) -> dict[str, Any]:
        rep = report_mod.build_report(reg, svc, now=state.clock(), **filters(request))
        regs = sorted({(o.regulation, o.version) for o in reg.obligations()})
        return {"rows": rep["rows"], "summary": rep["summary"],
                "regulations": [{"regulation": r, "version": v} for r, v in regs]}

    @router.get("/controls/{control_id}")
    def control(control_id: str, who: Actor = Depends(actor)) -> dict[str, Any]:
        c = control_of(reg, control_id)
        if c is None:
            raise HTTPException(404, {"code": "unknown_control", "reason": f"no control {control_id}"})
        ob_by_id = {o.id: o for o in reg.obligations()}
        mapped = [{"obligation": asdict(ob_by_id[m.obligation_id]), "status": m.status,
                   "rationale": m.rationale}
                  for m in reg.mappings() if m.control_id == c.id and m.obligation_id in ob_by_id]
        status, current = report_mod.control_status(svc, c.id, state.clock())
        return report_mod._plain({
            "control": asdict(c), "owner_id": svc.owners.get(c.id), "status": status,
            "current": current, "cadence": svc.cadence_of(c.id),
            "maker_checker": cfg.maker_checker_applies(high_risk=c.high_risk),
            "obligations": mapped,
            "implementations": [asdict(i) for i in reg.implementations(c.id)],
            "evidence": [asdict(e) for e in reg.evidence(c.id)],
            "history": [a.as_dict() for a in svc.history(c.id)],
            "gaps": [asdict(g) for g in reg.gaps() if g.control_id == c.id],
            "audit": [asdict(e) for a in svc.history(c.id) for e in svc.audit.events(object_id=a.id)],
        })

    @router.put("/controls/{control_id}/owner")
    def assign(control_id: str, body: OwnerBody, who: Actor = Depends(actor)) -> dict[str, Any]:
        try:
            svc.assign_owner(control_id, body.owner_id.strip(), by=who, now=state.clock())
        except AttestationRefused as exc:
            raise _refusal(exc) from None
        return {"control_id": control_id, "owner_id": svc.owners[control_id]}

    @router.get("/attestations/inbox")
    def inbox(who: Actor = Depends(actor)) -> dict[str, Any]:
        rows = svc.inbox(who)
        for r in rows:
            c = control_of(reg, r["attestation"]["control_id"])
            r["control"] = asdict(c) if c else None
            r["evidence_options"] = [asdict(e) for e in reg.evidence(r["attestation"]["control_id"])]
        return report_mod._plain({"items": rows, "min_evidence": cfg.min_evidence})

    @router.post("/attestations/{attestation_id}/submit")
    def submit(attestation_id: str, body: SubmitBody, who: Actor = Depends(actor)) -> dict[str, Any]:
        try:
            item = svc.submit(attestation_id, statement=body.statement,
                              evidence_links=body.evidence_links, signer=who, now=state.clock(),
                              outcome=body.outcome)
        except AttestationRefused as exc:
            raise _refusal(exc) from None
        return item.as_dict()

    @router.post("/attestations/{attestation_id}/review")
    def review(attestation_id: str, body: ReviewBody, who: Actor = Depends(actor)) -> dict[str, Any]:
        try:
            item = svc.review(attestation_id, checker=who, approve=body.approve, note=body.note,
                              now=state.clock())
        except AttestationRefused as exc:
            raise _refusal(exc) from None
        return item.as_dict()

    @router.post("/attestations/{attestation_id}/close")
    def close(attestation_id: str, body: CloseBody, who: Actor = Depends(actor)) -> dict[str, Any]:
        try:
            item = svc.close_exception(attestation_id, closer=who, note=body.note,
                                       evidence_links=body.evidence_links, now=state.clock())
        except AttestationRefused as exc:
            raise _refusal(exc) from None
        return item.as_dict()

    @router.post("/schedule/run")
    def run_schedule(who: Actor = Depends(actor)) -> dict[str, Any]:
        lead_or_admin(who)
        now = state.clock()
        opened = svc.open_due(now)
        sent = svc.run_escalations(now)
        return {"opened": [a.id for a in opened], "notifications": [asdict(n) for n in sent],
                "unowned_controls": svc.unowned_controls()}

    @router.get("/gaps")
    def gaps(who: Actor = Depends(actor)) -> dict[str, Any]:
        ob_by_id = {o.id: o for o in reg.obligations()}
        return report_mod._plain({"items": [
            dict(asdict(g), obligation=asdict(ob_by_id[g.obligation_id]) if g.obligation_id in ob_by_id else None)
            for g in sorted(reg.gaps(), key=lambda g: (g.status == "closed", g.id))]})

    def _report(request: Request, who: Actor, kind: str) -> dict[str, Any]:
        now = state.clock()
        rep = report_mod.build_report(reg, svc, now=now, **filters(request))
        svc.audit.emit("report.exported" if kind != "view" else "report.generated", actor_id=who.id,
                       object_type="report", object_id=rep["content_sha256"][:16], at=now,
                       details={"format": kind, "filters": rep["filters"],
                                "content_sha256": rep["content_sha256"]})
        return rep

    @router.get("/report")
    def report_json(request: Request, who: Actor = Depends(actor)) -> Response:
        download = request.query_params.get("download") == "1"
        rep = _report(request, who, "json" if download else "view")
        headers = {"X-Content-SHA256": rep["content_sha256"]}
        if download:
            headers["Content-Disposition"] = 'attachment; filename="attestation-report.json"'
            return Response(report_mod.to_json(rep), media_type="application/json", headers=headers)
        return JSONResponse(rep, headers=headers)

    @router.get("/report.pdf")
    def report_pdf(request: Request, who: Actor = Depends(actor)) -> Response:
        rep = _report(request, who, "pdf")
        return Response(report_mod.to_pdf(rep), media_type="application/pdf",
                        headers={"X-Content-SHA256": rep["content_sha256"],
                                 "Content-Disposition": 'attachment; filename="attestation-report.pdf"'})

    @router.get("/report.csv")
    def report_csv(request: Request, who: Actor = Depends(actor)) -> Response:
        rep = _report(request, who, "csv")
        return Response(report_mod.to_csv(rep), media_type="text/csv; charset=utf-8",
                        headers={"X-Content-SHA256": rep["content_sha256"],
                                 "Content-Disposition": 'attachment; filename="attestation-report.csv"'})

    @router.get("/audit")
    def audit(who: Actor = Depends(actor)) -> dict[str, Any]:
        if not (who.has(AUDITOR_ROLE) or who.has(cfg.admin_role) or who.has(cfg.compliance_lead_role)):
            raise HTTPException(403, {"code": "not_allowed", "reason": "the audit log is for auditors, "
                                      "admins and the compliance lead"})
        return svc.audit.export()

    return router
