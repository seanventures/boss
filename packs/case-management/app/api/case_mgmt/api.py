"""The pack app's HTTP API (FastAPI), a thin client of CaseCore. Mounted at
`/v1/packs/case-mgmt`. Stateless: every request reads and writes the store; timers run from
`POST .../sla/tick` (the pack's scheduler) against DB timestamps.

Authentication: `Authorization: Bearer <token>`. The app holds only SHA-256 digests of the
tokens (`token_digests`: digest -> user id), so no raw credential sits in its config. In an
install the tokens are issued to the web app and to Phase 1 service accounts; people's roles
come from SSO group mapping (`roles.<role>_sso_groups`) applied when the user is upserted.

Refusals keep one shape: `{error, reason, allowed, action, state}` with 409 (invalid move or
guard), 403 (role, or an agent asking for a decision), 404 (no such record, or a SAR the caller
may not know exists), 401 (no identity).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Any, Callable, Mapping, Optional

from fastapi import APIRouter, Body, Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse

from . import pii
from .ingest import Ingester
from .queues import queue_stats
from .service import CaseCore
from .statemachine import Actor, TransitionRefused

PREFIX = "/v1/packs/case-mgmt"


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_app(core: CaseCore, *, token_digests: Mapping[str, str],
               ingester: Optional[Ingester] = None,
               ready: Optional[Callable[[], bool]] = None) -> FastAPI:
    app = FastAPI(title="Case Management pack API", version="1.0.0")
    ingester = ingester or Ingester(core)
    digests = dict(token_digests)

    @app.exception_handler(TransitionRefused)
    async def _refused(_req: Request, err: TransitionRefused):
        return JSONResponse(status_code=err.status, content=err.to_dict())

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        ok = ready() if ready else True
        return JSONResponse(status_code=200 if ok else 503, content={"ok": ok})

    def who(authorization: Optional[str] = Header(default=None)) -> Actor:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise TransitionRefused("sign in first", status=401, code="unauthenticated")
        given = token_digest(authorization.split(" ", 1)[1].strip())
        user_id = next((uid for d, uid in digests.items() if hmac.compare_digest(d, given)),
                       None)
        if user_id is None:
            raise TransitionRefused("unknown token", status=401, code="unauthenticated")
        return core.actor(user_id)

    r = APIRouter(prefix=PREFIX)

    def need(actor: Actor, *roles: str) -> None:
        if not actor.has(*roles):
            core.record("auth.denied", actor=actor, object_type="api", object_id="",
                        reason=f"needs one of {', '.join(roles)}")
            raise TransitionRefused(f"needs one of the roles {', '.join(roles)}", status=403,
                                    code="role_not_permitted")

    # ---- config --------------------------------------------------------------------------

    @r.get("/config")
    def config(actor: Actor = Depends(who)):
        return {"version": core.config.version, "values": core.config.values}

    @r.get("/me")
    def me(actor: Actor = Depends(who)):
        """Who the bearer token is, for the web app (case-ui): roles and the personal approval
        ceiling (limits.users_max_exposure by user id or SSO group; the tightest wins)."""
        caps = core.config.get("limits", "users_max_exposure") or {}
        mine = [float(v) for k, v in caps.items()
                if (k == actor.id or k in actor.groups) and v is not None]
        return {"user_id": actor.id, "display_name": actor.display_name or actor.id,
                "roles": sorted(actor.roles), "kind": actor.kind,
                "max_exposure": min(mine) if mine else None}

    # ---- alerts --------------------------------------------------------------------------

    @r.post("/alerts")
    def post_alerts(body: Any = Body(...), actor: Actor = Depends(who),
                    idempotency_key: Optional[str] = Header(default=None)):
        if actor.kind != "service" and not actor.has("admin"):
            need(actor, "service")
        alerts = body.get("alerts") if isinstance(body, dict) else body
        if not isinstance(alerts, list):
            raise TransitionRefused("the body is {alerts: [...]} or a list", status=400,
                                    code="bad_request")
        report = ingester.ingest_batch(alerts, idempotency_key=idempotency_key or "",
                                       actor=actor)
        return JSONResponse(status_code=200 if report.replayed else 201,
                            content=report.to_dict())

    @r.get("/alerts")
    def list_alerts(actor: Actor = Depends(who), queue_id: Optional[str] = None,
                    state: Optional[str] = None, assignee_id: Optional[str] = None,
                    limit: int = Query(default=200, le=1000)):
        rows = core.list_alerts(queue_id=queue_id, state=state.split(",") if state else None,
                                assignee_id=assignee_id, limit=limit)
        now = core.now()
        warn = core.config.get("rules", "sla_warn_at_pct")
        from .queues import sla_status
        out = []
        for a in rows:
            item = pii.alert_dict(a)
            cust = core.customer(a.subject_customer_id)
            item["subject"] = pii.customer_view(cust, actor, core.config)
            item["sla"] = sla_status(a, now, warn)
            out.append(item)
        return {"alerts": out}

    @r.get("/alerts/{alert_id}")
    def get_alert(alert_id: str, actor: Actor = Depends(who), unmask: bool = False):
        view = core.alert_view(alert_id, actor, unmask=unmask)
        if unmask and view["subject"] and not view["subject"].get("can_unmask"):
            raise TransitionRefused("unmasking is for case roles", status=403,
                                    code="role_not_permitted")
        return view

    @r.post("/alerts/{alert_id}/transition")
    def alert_transition(alert_id: str, body: dict = Body(...), actor: Actor = Depends(who),
                         x_request_id: Optional[str] = Header(default=None)):
        action = str(body.pop("action", ""))
        alert = core.transition_alert(alert_id, action, actor, body, request_id=x_request_id)
        return core.alert_view(alert.alert_id, actor)

    @r.post("/alerts/{alert_id}/notes")
    def alert_note(alert_id: str, body: dict = Body(...), actor: Actor = Depends(who)):
        n = core.add_note(actor, str(body.get("body", "")), alert_id=alert_id,
                          visibility=body.get("visibility", "team"))
        return JSONResponse(status_code=201, content=pii.plain(n.to_dict()))

    # ---- queues --------------------------------------------------------------------------

    @r.get("/queues")
    def queues(actor: Actor = Depends(who)):
        from .config import UNROUTED_QUEUE
        now = core.now()
        out = []
        for q in [*core.config.queues, UNROUTED_QUEUE]:
            alerts = core.list_alerts(queue_id=q["id"])
            out.append({"id": q["id"], "name": q["name"], "alert_types": q["alert_types"],
                        "sla_hours": q["sla_hours"], "assignment": q.get("assignment"),
                        **queue_stats(alerts, now)})
        return {"queues": out}

    # ---- cases ---------------------------------------------------------------------------

    @r.get("/cases")
    def list_cases(actor: Actor = Depends(who), state: Optional[str] = None,
                   owner_id: Optional[str] = None):
        eq: dict[str, Any] = {}
        if state:
            eq["state"] = state.split(",")
        if owner_id:
            eq["owner_id"] = owner_id
        return {"cases": [pii.case_dict(c, sar_visible=core.sar_visible(c, actor))
                          for c in core.list_cases(**eq)]}

    @r.get("/cases/{case_id}")
    def get_case(case_id: str, actor: Actor = Depends(who)):
        view = core.case_view(case_id, actor)
        view["suggested_alert_links"] = core.suggested_links(case_id)
        core.record("case.viewed", actor=actor, object_type="case", object_id=case_id)
        return view

    @r.post("/cases/{case_id}/transition")
    def case_transition(case_id: str, body: dict = Body(...), actor: Actor = Depends(who),
                        x_request_id: Optional[str] = Header(default=None)):
        action = str(body.pop("action", ""))
        core.transition_case(case_id, action, actor, body, request_id=x_request_id)
        return core.case_view(case_id, actor)

    @r.patch("/cases/{case_id}")
    def patch_case(case_id: str, body: dict = Body(...), actor: Actor = Depends(who)):
        reason = str(body.pop("reason", ""))
        core.update_case_fields(case_id, actor, body, reason=reason)
        return core.case_view(case_id, actor)

    @r.post("/cases/{case_id}/notes")
    def case_note(case_id: str, body: dict = Body(...), actor: Actor = Depends(who)):
        n = core.add_note(actor, str(body.get("body", "")), case_id=case_id,
                          visibility=body.get("visibility", "team"))
        return JSONResponse(status_code=201, content=pii.plain(n.to_dict()))

    @r.get("/cases/{case_id}/notes")
    def case_notes(case_id: str, actor: Actor = Depends(who)):
        core.case(case_id)
        return {"notes": [pii.plain(n.to_dict()) for n in core.notes(actor, case_id=case_id)]}

    @r.post("/cases/{case_id}/attachments")
    def case_attachment(case_id: str, body: dict = Body(...), actor: Actor = Depends(who)):
        try:
            content = base64.b64decode(str(body.get("content_base64", "")), validate=True)
        except ValueError:
            raise TransitionRefused("content_base64 is not base64", status=400,
                                    code="bad_request") from None
        att = core.add_attachment(actor, filename=str(body.get("filename", "file")),
                                  content=content, mime=str(body.get("mime",
                                                                     "application/octet-stream")),
                                  data_class=str(body.get("data_class", "C")), case_id=case_id)
        return JSONResponse(status_code=201, content=pii.plain(att.to_dict()))

    # ---- audit, notifications, timers ----------------------------------------------------

    @r.get("/audit")
    def audit_log(actor: Actor = Depends(who), object_id: Optional[str] = None):
        need(actor, "auditor", "mlro")
        return {"events": core.audit_log(object_id)}

    @r.get("/audit/verify")
    def audit_verify(actor: Actor = Depends(who)):
        need(actor, "auditor", "mlro")
        return core.verify_audit_chain()

    @r.get("/notifications")
    def notifications(actor: Actor = Depends(who)):
        mine = core.notifications(actor.id)
        for role in sorted(actor.roles):
            mine += core.notifications(f"role:{role}")
        return {"notifications": [pii.plain(n.to_dict()) for n in mine]}

    @r.post("/sla/tick")
    def sla_tick(actor: Actor = Depends(who)):
        if actor.kind != "service":
            need(actor, "admin")
        return core.sla_tick()

    @r.get("/breaches")
    def breaches(actor: Actor = Depends(who)):
        return {"breached": core.breach_count()}

    app.include_router(r)
    return app


__all__ = ["PREFIX", "create_app", "token_digest"]
