"""The disputes app: API + web on ONE public port ($PORT), Postgres from DATABASE_URL (the app
runtime contract, docs/community/APP_RUNTIME_CONTRACT.md).

    exec python3 -m uvicorn disputes_app.main:app --host 0.0.0.0 --port "$PORT"

Without DATABASE_URL the app refuses to start: there is no fallback store. Health is
`/healthz`; readiness (`/readyz`) checks the database.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import auth
from .config import Settings, load_settings
from .domain import DisputeError
from .service import DisputeService
from .store import PostgresStore

WEB = Path(__file__).resolve().parent / "web"
API = "/api/v1"


def build_service(settings: Optional[Settings] = None, store: Any = None, *,
                  seed: Optional[bool] = None) -> DisputeService:
    settings = settings or load_settings()
    if not settings.sandbox and os.environ.get("DISPUTES_TRUSTED_PROXY") != "1":
        raise RuntimeError("with real connectors the app must sit behind the sign-in proxy "
                           "that sets X-Disputes-User (set DISPUTES_TRUSTED_PROXY=1)")
    if store is None:
        url = os.environ.get("DATABASE_URL")
        if not url:
            # Never a silent in-memory fallback: work would vanish on restart and differ per
            # worker. Tests pass their own store explicitly.
            raise RuntimeError("DATABASE_URL is not set: the disputes app needs its Postgres "
                               "(the app runtime contract gives one to every preview)")
        store = PostgresStore(url)
    store.migrate()
    service = DisputeService(store, settings)
    from .synthetic import seed_directory, seed_disputes

    if settings.sandbox:
        seed_directory(store, settings)
        want = seed if seed is not None else os.environ.get("DISPUTES_SEED", "1") != "0"
        with store.unit() as tx:
            empty = not tx.list("dispute")
        if want and empty:
            seed_disputes(service, count=int(os.environ.get("DISPUTES_SEED_COUNT", "12")),
                          seed=settings.connector_seed)
    return service


def create_app(service: Optional[DisputeService] = None) -> FastAPI:
    app = FastAPI(title="Card disputes", docs_url=None, redoc_url=None)
    holder: dict[str, DisputeService] = {}

    def svc() -> DisputeService:
        if "s" not in holder:
            holder["s"] = service or build_service()
        return holder["s"]

    @app.exception_handler(DisputeError)
    async def _refused(_: Request, error: DisputeError) -> JSONResponse:
        return JSONResponse(error.body(), status_code=error.status)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/readyz")
    def readyz() -> Response:
        ok = svc().store.ready()
        return JSONResponse({"ok": ok}, status_code=200 if ok else 503)

    user = Header(default=None, alias=auth.HEADER)

    # ---- directory, config, reference data ----------------------------------------------------
    @app.get(f"{API}/me")
    def me(x_user: Optional[str] = user) -> dict[str, Any]:
        with svc().store.unit() as tx:
            actor = auth.resolve(tx, x_user)
        return {"id": actor.id, "name": actor.name, "kind": actor.kind,
                "roles": list(actor.roles), "customer_id": actor.customer_id}

    @app.get(f"{API}/users")
    def users() -> list[dict[str, Any]]:
        """The sandbox sign-in list. With real connectors there is none: sign-in is SSO."""
        s = svc()
        if not s.settings.sandbox:
            raise DisputeError("sign in through your identity provider", code="not_sandbox",
                               status=404)
        with s.store.unit() as tx:
            return [{k: u.get(k) for k in ("id", "name", "kind", "roles", "customer_id")}
                    for u in tx.list("user")]

    @app.get(f"{API}/config")
    def config(x_user: Optional[str] = user) -> dict[str, Any]:
        s = svc()
        with s.store.unit() as tx:
            auth.resolve(tx, x_user)
        sections = s.settings.sections
        return {"sandbox": s.settings.sandbox,
                "branding": dict(sections.get("branding") or {}),
                "forms": dict(sections.get("forms") or {}),
                "fields": dict(sections.get("fields") or {}),
                "limits": dict(sections.get("limits") or {}),
                "rules": dict(sections.get("rules") or {}),
                "roles": {"role_names": sections["roles"]["role_names"]}}

    @app.get(f"{API}/reason-codes")
    def reason_codes(x_user: Optional[str] = user) -> list[dict[str, Any]]:
        return svc().reason_codes(x_user)

    @app.get(f"{API}/customers")
    def customers(x_user: Optional[str] = user) -> list[dict[str, Any]]:
        return svc().customers(x_user)

    @app.get(f"{API}/customers/{{customer_id}}/transactions")
    def transactions(customer_id: str, x_user: Optional[str] = user) -> list[dict[str, Any]]:
        return svc().disputable_transactions(x_user, customer_id)

    # ---- disputes ------------------------------------------------------------------------------
    @app.post(f"{API}/disputes", status_code=201)
    def intake(body: dict[str, Any] = Body(...), x_user: Optional[str] = user
               ) -> dict[str, Any]:
        return svc().intake(x_user, body)

    @app.get(f"{API}/disputes")
    def list_disputes(state: Optional[str] = Query(default=None),
                      sla: Optional[str] = Query(default=None), mine: bool = False,
                      x_user: Optional[str] = user) -> list[dict[str, Any]]:
        return svc().list(x_user, state=state, sla_status=sla, mine=mine)

    @app.get(f"{API}/disputes/{{dispute_id}}")
    def get_dispute(dispute_id: str, x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().get(x_user, dispute_id)

    @app.post(f"{API}/disputes/{{dispute_id}}/claim")
    def claim(dispute_id: str, body: dict[str, Any] = Body(default={}),
              x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().claim(x_user, dispute_id, body.get("assignee_id"))

    @app.post(f"{API}/disputes/{{dispute_id}}/evidence")
    def evidence(dispute_id: str, body: dict[str, Any] = Body(...),
                 x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().add_evidence(x_user, dispute_id, body)

    @app.post(f"{API}/disputes/{{dispute_id}}/notes")
    def notes(dispute_id: str, body: dict[str, Any] = Body(...),
              x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().add_note(x_user, dispute_id, body)

    @app.post(f"{API}/disputes/{{dispute_id}}/chargeback")
    def chargeback(dispute_id: str, x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().file_chargeback(x_user, dispute_id)

    @app.post(f"{API}/disputes/{{dispute_id}}/representment")
    def representment(dispute_id: str, body: dict[str, Any] = Body(...),
                      x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().record_representment(x_user, dispute_id, body)

    @app.post(f"{API}/disputes/{{dispute_id}}/network-decision")
    def decision(dispute_id: str, body: dict[str, Any] = Body(default={}),
                 x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().network_decision(x_user, dispute_id, body)

    @app.post(f"{API}/disputes/{{dispute_id}}/reject")
    def reject(dispute_id: str, body: dict[str, Any] = Body(...),
               x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().reject(x_user, dispute_id, body)

    @app.post(f"{API}/disputes/{{dispute_id}}/withdraw")
    def withdraw(dispute_id: str, body: dict[str, Any] = Body(...),
                 x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().withdraw(x_user, dispute_id, body)

    @app.post(f"{API}/disputes/{{dispute_id}}/payments")
    def propose(dispute_id: str, body: dict[str, Any] = Body(...),
                x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().propose_payment(x_user, dispute_id, body)

    @app.get(f"{API}/disputes/{{dispute_id}}/audit")
    def dispute_audit(dispute_id: str, x_user: Optional[str] = user) -> list[dict[str, Any]]:
        return svc().audit_trail(x_user, dispute_id)

    @app.get(f"{API}/evidence/{{evidence_id}}/content")
    def evidence_content(evidence_id: str, x_user: Optional[str] = user) -> Response:
        blob = svc().attachment(x_user, evidence_id)
        return Response(blob["content"], media_type="application/octet-stream",
                        headers={"X-Content-SHA256": blob["sha256"],
                                 "Content-Disposition": "attachment"})

    # ---- approvals -----------------------------------------------------------------------------
    @app.get(f"{API}/approvals")
    def approvals(status: str = "pending", x_user: Optional[str] = user
                  ) -> list[dict[str, Any]]:
        return svc().list_approvals(x_user, status)

    @app.post(f"{API}/approvals/{{approval_id}}/approve")
    def approve(approval_id: str, body: dict[str, Any] = Body(default={}),
                x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().approve(x_user, approval_id, str(body.get("comment") or ""))

    @app.post(f"{API}/approvals/{{approval_id}}/reject")
    def reject_approval(approval_id: str, body: dict[str, Any] = Body(...),
                        x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().reject_approval(x_user, approval_id, str(body.get("comment") or ""))

    # ---- audit, summary, sandbox ----------------------------------------------------------------
    @app.get(f"{API}/audit")
    def audit_all(x_user: Optional[str] = user) -> list[dict[str, Any]]:
        return svc().audit_trail(x_user)

    @app.get(f"{API}/audit/verify")
    def audit_verify(x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().verify_audit(x_user)

    @app.get(f"{API}/summary")
    def summary(x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().summary(x_user)

    @app.get(f"{API}/sandbox/clock")
    def get_clock(x_user: Optional[str] = user) -> dict[str, Any]:
        return svc().get_clock(x_user)

    @app.post(f"{API}/sandbox/clock")
    def set_clock(body: dict[str, Any] = Body(...), x_user: Optional[str] = user
                  ) -> dict[str, Any]:
        return svc().set_clock(x_user, str(body.get("now") or ""))

    # ---- the customer status API (customer-status/v1, for the shared status portal) ------------
    @app.get(f"{API}/status/{{reference}}")
    def customer_status(reference: str, x_status_code: Optional[str] = Header(
            default=None, alias="X-Status-Code")) -> JSONResponse:
        body = svc().customer_status(reference, x_status_code)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    # ---- the web screens -------------------------------------------------------------------------
    app.mount("/assets", StaticFiles(directory=WEB), name="assets")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(WEB / "index.html")

    return app


def _lazy() -> FastAPI:
    return create_app()


app = _lazy()
__all__ = ["app", "build_service", "create_app"]
