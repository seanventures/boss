"""The claims app over HTTP: the staff API, the portal's claim-status API, and the web screens
(static files under web/, no build step). One process binds $PORT (app runtime contract).

Identity:
  * Staff send `Authorization: Bearer <session token>`: `<staff id>.<expiry>.<HMAC>` signed
    with CLAIMS_SESSION_SECRET — stateless, so any worker verifies it. In the sandbox
    (CLAIMS_DEMO_LOGIN=1) `POST /api/session` signs one in for a seeded synthetic staff member;
    otherwise sign-in belongs to the SSO in front of the app.
  * The portal (feat/p4-portal) sends `Authorization: Bearer <CLAIMS_PORTAL_TOKEN>` and a
    claim number + policy number pair the customer gave it.
  * The AI assessor runs as the agent identity `svc_ai_assessor`: the service refuses it every
    decision (403, audited)."""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, Header, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from . import assessors
from .config import QUEUES, build_config
from .coverage import CAUSES
from .documents import DOCUMENT_KINDS
from .portal import CONTRACT, STAGES
from .service import DECLINE_REASONS, PERMISSIONS, ClaimsError, ClaimsService, Forbidden
from .store import MemoryStore
from .triage import iso, parse_ts

WEB = Path(__file__).resolve().parents[1] / "web"
SESSION_TTL = 8 * 3600


class Unauthorized(ClaimsError):
    status, code = 401, "unauthorized"


# ---- request bodies (typed: an unknown shape is a 422 before any rule runs) ------------------

class SessionIn(BaseModel):
    staff_id: str


class AssignIn(BaseModel):
    assignee_id: str
    reason: str = ""


class TextIn(BaseModel):
    text: str = Field("", max_length=4000)


class ContactIn(BaseModel):
    summary: str = Field("", max_length=4000)


class RequestDocsIn(BaseModel):
    kinds: list[str]
    message: str = Field("", max_length=1000)


class DispositionIn(BaseModel):
    disposition: str
    note: str = Field("", max_length=2000)


class ReasonIn(BaseModel):
    reason: str = Field("", max_length=2000)


class FindingIn(BaseModel):
    finding: str = Field("", max_length=2000)


class NoteIn(BaseModel):
    note: str = Field("", max_length=2000)


class ReserveIn(BaseModel):
    amount_minor: int
    reason: str = Field("", max_length=2000)


class PayoutIn(BaseModel):
    amount_minor: int
    payee_name: str = Field("", max_length=120)
    payee_account: str = Field("", max_length=34)
    final: bool = False
    reason: str = Field("", max_length=2000)


class DeclineIn(BaseModel):
    reason_code: str
    note: str = Field("", max_length=4000)


class DecisionIn(BaseModel):
    decision: str
    note: str = Field("", max_length=2000)


# ---- the clock: real time, or the sandbox's shifted business time ---------------------------

def sandbox_clock(store):
    def now() -> datetime:
        real = datetime.now(timezone.utc)
        setting = store.get("setting", "sandbox_clock")
        if not setting:
            return real
        return parse_ts(setting["as_of"]) + (real - parse_ts(setting["anchored_at"]))
    return now


class ConfigurationError(RuntimeError):
    pass


MIN_SECRET_LENGTH = 32


def load_session_secret(given: Optional[str] = None) -> bytes:
    """THE session signing key. Every worker and every restart must share it, or a session
    signed by one process is refused by the next: it comes from configuration, never from a
    per-process random value. Sources, first found wins:
      * CLAIMS_SESSION_SECRET       the value (BOSS resolves a vault ref into it);
      * CLAIMS_SESSION_SECRET_FILE  a file holding it (a mounted secret; the sandbox preview
                                    generates one once and reuses it).
    Without one, or with one shorter than 32 characters, the app refuses to start. The value is
    never logged or echoed."""
    value = given if given is not None else os.environ.get("CLAIMS_SESSION_SECRET", "")
    if not value and os.environ.get("CLAIMS_SESSION_SECRET_FILE"):
        try:
            value = Path(os.environ["CLAIMS_SESSION_SECRET_FILE"]).read_text(
                encoding="utf-8").strip()
        except OSError:
            raise ConfigurationError("CLAIMS_SESSION_SECRET_FILE cannot be read") from None
    if not value:
        raise ConfigurationError(
            "no session secret: set CLAIMS_SESSION_SECRET (or CLAIMS_SESSION_SECRET_FILE); "
            "the installer generates it once so every worker and restart shares it")
    if len(value) < MIN_SECRET_LENGTH:
        raise ConfigurationError(
            f"the session secret must be at least {MIN_SECRET_LENGTH} characters")
    return value.encode("utf-8")


def create_app(service: Optional[ClaimsService] = None, *,
               session_secret: Optional[str] = None,
               portal_token: Optional[str] = None,
               demo_login: Optional[bool] = None,
               sandbox: Optional[bool] = None) -> FastAPI:
    if service is None:
        url = os.environ.get("DATABASE_URL")
        if url:
            from .pg_store import PostgresStore, migrate
            migrate(url)
            store = PostgresStore(url)
        else:
            store = MemoryStore()
        service = ClaimsService(store, build_config(), assessor=assessors.from_env())
        if not url and os.environ.get("CLAIMS_SANDBOX", "1") == "1":
            from .synthetic import seed_store
            seed_store(service)               # an in-memory sandbox starts with a desk of work
        service.clock = sandbox_clock(store)
    secret = load_session_secret(session_secret)
    portal_secret = portal_token if portal_token is not None else \
        os.environ.get("CLAIMS_PORTAL_TOKEN", "")
    demo = demo_login if demo_login is not None else os.environ.get("CLAIMS_DEMO_LOGIN") == "1"
    is_sandbox = sandbox if sandbox is not None else \
        os.environ.get("CLAIMS_SANDBOX", "1") == "1"

    app = FastAPI(title="Claims desk", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; "
            "script-src 'self'; object-src 'none'; frame-ancestors 'none'")
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ClaimsError)
    async def claims_error(_request: Request, error: ClaimsError):
        return JSONResponse({"error": error.code, "message": str(error)},
                            status_code=error.status)

    # ---- identity ---------------------------------------------------------------------------

    def sign(staff_id: str, ttl: int = SESSION_TTL) -> str:
        exp = str(int(time.time()) + ttl)
        mac = hmac.new(secret, f"{staff_id}.{exp}".encode(), hashlib.sha256).hexdigest()
        return f"{staff_id}.{exp}.{mac}"

    def actor(authorization: Optional[str], request_id: Optional[str] = None
              ) -> dict[str, Any]:
        token = (authorization or "").removeprefix("Bearer ").strip()
        parts = token.rsplit(".", 2)
        if len(parts) != 3:
            raise Unauthorized("sign in first")
        staff_id, exp, mac = parts
        good = hmac.new(secret, f"{staff_id}.{exp}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, mac) or not exp.isdigit() or int(exp) < time.time():
            raise Unauthorized("the session is not valid; sign in again")
        person = service.store.get("staff", staff_id)
        if person is None or not person.get("active", True):
            raise Unauthorized("the session is not valid; sign in again")
        return {"id": person["id"], "name": person["name"], "role": person["role"],
                "kind": person["kind"], "request_id": request_id}

    def portal(authorization: Optional[str]) -> None:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if not portal_secret:
            raise ClaimsError("the status portal is not configured (CLAIMS_PORTAL_TOKEN)",
                              "portal_not_configured")
        if not hmac.compare_digest(token.encode(), portal_secret.encode()):
            raise Unauthorized("the portal credential is not valid")

    def who(request: Request, authorization: Optional[str]) -> dict[str, Any]:
        return actor(authorization, request.headers.get("x-request-id"))

    # ---- health -------------------------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        with service.store.transaction():
            service.store.get("setting", "sandbox_clock")
        return {"ok": True, "policy_admin": service.policy_admin.connector.health().ok,
                "payments": service.payments.health().ok}

    # ---- session and reference data ---------------------------------------------------------

    @app.get("/api/session/options")
    def session_options():
        if not demo:
            return {"demo_login": False, "staff": []}
        return {"demo_login": True, "staff": [
            {"id": s["id"], "name": s["name"], "role": s["role"]}
            for s in service.staff() if s["kind"] == "user"]}

    @app.post("/api/session")
    def session(body: SessionIn):
        if not demo:
            raise Forbidden("sign-in is through your organisation's single sign-on",
                            "demo_login_off")
        person = service.store.get("staff", body.staff_id)
        if person is None or person["kind"] != "user":
            raise Unauthorized("no such staff member")
        return {"token": sign(person["id"]), "expires_in": SESSION_TTL,
                "me": {k: person[k] for k in ("id", "name", "role")}}

    @app.get("/api/me")
    def me(request: Request, authorization: Optional[str] = Header(None)):
        a = who(request, authorization)
        return {**{k: a[k] for k in ("id", "name", "role", "kind")},
                "allowed": {act: service.can(a, act) for act in PERMISSIONS}}

    @app.get("/api/config")
    def config(request: Request, authorization: Optional[str] = Header(None)):
        who(request, authorization)
        cfg = service.config
        setting = service.store.get("setting", "sandbox_clock")
        return {
            "branding": dict(cfg.sections["branding"]),
            "forms": dict(cfg.sections["forms"]),
            "fields": dict(cfg.sections["fields"]),
            "causes": list(CAUSES), "document_kinds": list(DOCUMENT_KINDS),
            "allowed_document_types": list(cfg.rule("allowed_document_types")),
            "max_document_mb": cfg.rule("max_document_mb"),
            "currency": cfg.rule("currency"), "queues": list(QUEUES),
            "decline_reasons": list(DECLINE_REASONS),
            "ai_assessment_enabled": bool(cfg.rule("ai_assessment_enabled")
                                          and service.assessor is not None),
            "sandbox": is_sandbox,
            "sandbox_date": iso(service.clock()) if setting else None,
            "limits": {r: {"reserve_minor": cfg.reserve_limit_minor(r),
                           "payout_minor": cfg.payout_limit_minor(r)}
                       for r in ("adjuster", "senior_adjuster", "claims_manager",
                                 "claims_director")},
        }

    @app.get("/api/staff")
    def staff(request: Request, authorization: Optional[str] = Header(None)):
        who(request, authorization)
        return [{k: s[k] for k in ("id", "name", "role", "kind")} for s in service.staff()]

    # ---- policies -----------------------------------------------------------------------------

    @app.get("/api/policies")
    def policies(request: Request, q: str = "", authorization: Optional[str] = Header(None)):
        return service.search_policies(who(request, authorization), q)

    @app.get("/api/policies/{policy_id}")
    def policy(policy_id: str, request: Request,
               authorization: Optional[str] = Header(None)):
        return service.lookup_policy(who(request, authorization), policy_id)

    # ---- claims -------------------------------------------------------------------------------

    @app.post("/api/claims", status_code=201)
    async def fnol(request: Request, authorization: Optional[str] = Header(None)):
        a = who(request, authorization)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ClaimsError("send the FNOL as a JSON object", "fnol_invalid")
        payload.pop("reported_at", None)          # the server stamps the report time
        return service.submit_fnol(a, payload)

    @app.get("/api/claims")
    def claims(request: Request, queue: Optional[str] = None, state: Optional[str] = None,
               assignee: Optional[str] = None, closed: bool = False,
               authorization: Optional[str] = Header(None)):
        a = who(request, authorization)
        if assignee == "me":
            assignee = a["id"]
        return service.queue(a, queue=queue, state=state, assignee=assignee,
                             include_closed=closed)

    @app.get("/api/claims/{claim_id}")
    def workspace(claim_id: str, request: Request,
                  authorization: Optional[str] = Header(None)):
        return service.workspace(who(request, authorization), claim_id)

    @app.post("/api/claims/{claim_id}/documents", status_code=201)
    async def upload(claim_id: str, request: Request, kind: str = Form(...),
                     file: UploadFile = File(...),
                     authorization: Optional[str] = Header(None)):
        a = who(request, authorization)
        content = await _read_capped(file, service.config.max_document_bytes)
        return service.add_document(a, claim_id, kind=kind, filename=file.filename or "",
                                    content=content, declared_type=file.content_type)

    @app.get("/api/documents/{document_id}/content")
    def document(document_id: str, request: Request,
                 authorization: Optional[str] = Header(None)):
        doc, content = service.document_content(who(request, authorization), document_id)
        return Response(content, media_type=doc["media_type"], headers={
            "Content-Disposition": f'inline; filename="{doc["filename"]}"'})

    @app.post("/api/claims/{claim_id}/assign")
    def assign(claim_id: str, body: AssignIn, request: Request,
               authorization: Optional[str] = Header(None)):
        return service.assign(who(request, authorization), claim_id, body.assignee_id,
                              body.reason)

    @app.post("/api/claims/{claim_id}/contact")
    def contact(claim_id: str, body: ContactIn, request: Request,
                authorization: Optional[str] = Header(None)):
        return service.record_contact(who(request, authorization), claim_id, body.summary)

    @app.post("/api/claims/{claim_id}/request-documents")
    def request_documents(claim_id: str, body: RequestDocsIn, request: Request,
                          authorization: Optional[str] = Header(None)):
        return service.request_documents(who(request, authorization), claim_id, body.kinds,
                                         body.message)

    @app.post("/api/claims/{claim_id}/notes", status_code=201)
    def note(claim_id: str, body: TextIn, request: Request,
             authorization: Optional[str] = Header(None)):
        return service.add_note(who(request, authorization), claim_id, body.text)

    @app.post("/api/claims/{claim_id}/flags/{flag_id}/disposition")
    def disposition(claim_id: str, flag_id: str, body: DispositionIn, request: Request,
                    authorization: Optional[str] = Header(None)):
        return service.disposition_flag(who(request, authorization), claim_id, flag_id,
                                        body.disposition, body.note)

    @app.post("/api/claims/{claim_id}/refer-siu")
    def refer(claim_id: str, body: ReasonIn, request: Request,
              authorization: Optional[str] = Header(None)):
        return service.refer_siu(who(request, authorization), claim_id, body.reason)

    @app.post("/api/claims/{claim_id}/clear-siu")
    def clear(claim_id: str, body: FindingIn, request: Request,
              authorization: Optional[str] = Header(None)):
        return service.clear_siu(who(request, authorization), claim_id, body.finding)

    @app.post("/api/claims/{claim_id}/ai-assessment", status_code=201)
    def assess(claim_id: str, request: Request, authorization: Optional[str] = Header(None)):
        return service.assess_with_ai(who(request, authorization), claim_id)

    @app.post("/api/claims/{claim_id}/coverage/confirm")
    def confirm(claim_id: str, body: NoteIn, request: Request,
                authorization: Optional[str] = Header(None)):
        return service.confirm_coverage(who(request, authorization), claim_id, body.note)

    @app.post("/api/claims/{claim_id}/reserve")
    def reserve(claim_id: str, body: ReserveIn, request: Request,
                authorization: Optional[str] = Header(None)):
        return service.set_reserve(who(request, authorization), claim_id, body.amount_minor,
                                   body.reason)

    @app.post("/api/claims/{claim_id}/payouts", status_code=201)
    def payout(claim_id: str, body: PayoutIn, request: Request,
               authorization: Optional[str] = Header(None)):
        return service.request_payout(who(request, authorization), claim_id,
                                      amount_minor=body.amount_minor,
                                      payee_name=body.payee_name,
                                      payee_account=body.payee_account, final=body.final,
                                      reason=body.reason)

    @app.post("/api/claims/{claim_id}/decline")
    def decline(claim_id: str, body: DeclineIn, request: Request,
                authorization: Optional[str] = Header(None)):
        return service.decline(who(request, authorization), claim_id, body.reason_code,
                               body.note)

    @app.post("/api/claims/{claim_id}/withdraw")
    def withdraw(claim_id: str, body: NoteIn, request: Request,
                 authorization: Optional[str] = Header(None)):
        return service.withdraw(who(request, authorization), claim_id, body.note)

    @app.get("/api/approvals")
    def approvals(request: Request, status: str = "pending",
                  authorization: Optional[str] = Header(None)):
        return service.approvals(who(request, authorization), status)

    @app.post("/api/approvals/{approval_id}/decision")
    def decide(approval_id: str, body: DecisionIn, request: Request,
               authorization: Optional[str] = Header(None)):
        return service.decide_approval(who(request, authorization), approval_id,
                                       body.decision, body.note)

    @app.get("/api/audit")
    def audit(request: Request, claim_id: Optional[str] = None,
              authorization: Optional[str] = Header(None)):
        return service.audit_trail(who(request, authorization), claim_id)

    @app.post("/api/sla/sweep")
    def sweep(request: Request, authorization: Optional[str] = Header(None)):
        a = who(request, authorization)
        if a["role"] not in ("claims_manager", "claims_director"):
            raise Forbidden("the SLA sweep is run by the scheduler or a claims manager")
        return {"raised": service.sla_sweep()}

    @app.post("/api/sandbox/payouts/{payout_id}/settle")
    def settle(payout_id: str, request: Request, authorization: Optional[str] = Header(None)):
        a = who(request, authorization)
        if not is_sandbox:
            raise ClaimsError("settlement comes from the payment rail", "not_sandbox")
        if a["kind"] != "user":
            raise Forbidden("only a person may simulate the rail", "agents_cannot_decide")
        rail = {"id": "rail:sandbox", "kind": "system", "role": "payments_rail",
                "request_id": a.get("request_id"), "on_behalf_of": a["id"]}
        return service.settle_payout(rail, payout_id)

    # ---- the portal's claim-status API (contract claim-status/v1) ---------------------------

    @app.get("/api/portal/v1/claims/{claim_number}")
    def portal_status(claim_number: str, policy_number: str,
                      authorization: Optional[str] = Header(None)):
        portal(authorization)
        return service.portal_status(claim_number, policy_number)

    @app.get("/api/portal/v1/policies/{policy_number}/claims")
    def portal_policy(policy_number: str, authorization: Optional[str] = Header(None)):
        portal(authorization)
        return {"contract": CONTRACT,
                "claims": service.portal_claims_for_policy(policy_number)}

    @app.get("/api/portal/v1/events")
    def portal_events(after: int = 0, limit: int = 100,
                      authorization: Optional[str] = Header(None)):
        portal(authorization)
        return {"contract": CONTRACT, "events": service.portal_events(after, limit)}

    @app.get("/api/portal/v1/stages")
    def portal_stages(authorization: Optional[str] = Header(None)):
        portal(authorization)
        return {"contract": CONTRACT,
                "stages": [{"stage": k, "label": v[0], "next_step": v[1]}
                           for k, v in STAGES.items()]}

    @app.post("/api/portal/v1/fnol", status_code=201)
    async def portal_fnol(request: Request, authorization: Optional[str] = Header(None)):
        portal(authorization)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ClaimsError("send the FNOL as a JSON object", "fnol_invalid")
        payload.pop("reported_at", None)
        payload["channel"] = "portal"
        customer = {"id": "customer:" + str(payload.get("policy_id")), "kind": "customer",
                    "role": "customer", "policy_id": str(payload.get("policy_id") or "")}
        claim = service.submit_fnol(customer, payload)
        return service.portal_status(claim["number"], claim["policy_id"])

    @app.post("/api/portal/v1/claims/{claim_number}/documents", status_code=201)
    async def portal_upload(claim_number: str, policy_number: str = Form(...),
                            kind: str = Form(...), file: UploadFile = File(...),
                            authorization: Optional[str] = Header(None)):
        portal(authorization)
        status = service.portal_status(claim_number, policy_number)   # verifies the pair
        claim = service.store.list("claim", number=status["claim_number"])[0]
        customer = {"id": "customer:" + policy_number, "kind": "customer",
                    "role": "customer", "policy_id": policy_number}
        content = await _read_capped(file, service.config.max_document_bytes)
        service.add_document(customer, claim["id"], kind=kind, filename=file.filename or "",
                             content=content, declared_type=file.content_type)
        return service.portal_status(claim_number, policy_number)

    # ---- the web screens ----------------------------------------------------------------------

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/web/{name:path}")
    def asset(name: str):
        target = (WEB / name).resolve()
        if WEB.resolve() not in target.parents or not target.is_file() or \
                "tests" in target.relative_to(WEB.resolve()).parts:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return FileResponse(target, headers={"Cache-Control": "no-cache"})

    return app


async def _read_capped(file: UploadFile, max_bytes: int) -> bytes:
    """Read at most max_bytes + 1, so an oversized upload is refused without being held."""
    return await file.read(max_bytes + 1)
