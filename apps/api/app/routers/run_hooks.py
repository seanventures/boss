"""Run hooks over HTTP (BOSSAPP-1516): a waiting run resumed by an authenticated caller.

Domain logic lives in ``boss_engine.services.run_hooks``; these routes stay thin.

THE PUBLIC DOOR, ``POST /v1/run-hooks/{token}``, is exempt from transport auth (main.py) because
what authenticates it is the HMAC signature over its timestamp and raw body with the HOOK'S OWN
secret, checked in ``run_hooks.receive_signed`` (its declared verifier). The token only finds the
hook. Before anything is looked up, the request is counted per address and per token
(identity_rate_limits) and its body is capped at ``MAX_BODY_BYTES``, both answered the same for
every token. Every refusal a sender can cause past those two — unknown token, expired or
answered hook, missing, stale or forged signature, a hook another policy guards — is the SAME
404, so the door says nothing about which tokens exist.

THE AUTHENTICATED DOOR, ``POST /v1/runs/{run_id}/hooks/{hook_id}/resume``, is for hooks whose
policy names a person or a service account: ``@permit(run_hook:resume)`` at the run's project,
then the hook's own policy (its named permission, separation of duties, the named account). A
hook of another run or project, a closed hook and a caller the policy does not name: the same 404.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from boss_engine.identity import P, PublicReason, Scope, permit, public
from boss_engine.services import run_hooks as hooks

from ..db import begin, get_engine

log = logging.getLogger("boss.api.run_hooks")

router = APIRouter(tags=["run-hooks"])

#: THE ONE REFUSAL, as the response. Unknown, closed, forged, not yours: all of them.
_NOT_FOUND = {"detail": "Not Found"}


class RunHookResumeBody(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict,
                                    description="What the waiting step is handed. Checked "
                                                "against the hook's schema.")
    delivery_id: Optional[str] = Field(default=None, description="Your id for this delivery; "
                                       "a retry with the same id is answered duplicate.")
    actor: str = "executive_console"


class RunHookActionBody(BaseModel):
    project_id: Optional[str] = None
    actor: str = "executive_console"


class RunHookAnswer(BaseModel):
    status: str
    hook_id: Optional[str] = None
    run_id: Optional[str] = None
    delivery_id: Optional[str] = None


class RunHook(BaseModel):
    id: str
    run_id: str
    step_run_id: Optional[str] = None
    purpose: Optional[str] = None
    policy: dict[str, Any]
    status: str
    on_expiry: Optional[str] = None
    schema_: dict[str, Any] = Field(default_factory=dict, alias="schema")
    has_secret: bool = False
    received_by: Optional[str] = None
    received_via: Optional[str] = None
    received_at: Optional[Any] = None
    escalated_at: Optional[Any] = None
    refused_count: int = 0
    expires_at: Optional[Any] = None
    retain_until: Optional[Any] = None
    created_at: Optional[Any] = None


class RunHookList(BaseModel):
    hooks: list[RunHook]


class RunHookWithSecret(RunHook):
    secret: str = Field(description="The new signing secret. Returned only here, once.")


def _client_ip(request: Request) -> str:
    """The address the limit counts: the real peer, or behind a TRUSTED proxy the right-most
    X-Forwarded-For hop that is not itself one (routers/improve.client_ip) — a client cannot
    pick its bucket by writing the header. Blocking (a proxy named by host): threadpool only."""
    from ..config import get_settings
    from .improve import client_ip

    return client_ip(request.client.host if request.client else "",
                     request.headers.get("x-forwarded-for") or "",
                     str(getattr(get_settings(), "trusted_proxies", "") or "")) or "unknown"


def _limited(request: Request) -> bool:
    """Counted per caller address before anything is looked up, in a transaction of its own so
    the count stands even when the request is refused. The PER-TOKEN limit is counted only for
    a request whose signature verified (run_hooks.receive_signed): knowing a deterministic URL
    never lets anyone spend the real sender's allowance."""
    from boss_engine.identity import ratelimit

    try:
        with begin(get_engine()) as connection:
            by_ip = ratelimit.hit("run_hook.ip", _client_ip(request),
                                  limit=hooks.IP_LIMIT_PER_MINUTE, window_seconds=60,
                                  db=connection)
        return not by_ip.allowed
    except Exception:  # noqa: BLE001 — a limiter that cannot count lets the request be judged
        log.debug("run hook rate limit unavailable", exc_info=True)
        return False


async def _read_bounded(request: Request) -> tuple[bytes, bool]:
    """The raw body, stopping at MAX_BODY_BYTES + 1 so an oversized one is never held whole."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > hooks.MAX_BODY_BYTES:
        return b"", True
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > hooks.MAX_BODY_BYTES:
            return b"", True
        chunks.append(chunk)
    return b"".join(chunks), False


def _wake(result: dict[str, Any]) -> None:
    """A received hook's run moves NOW in this process; the step's status change is announced on
    boss_workflow_wake at commit for every other one."""
    if result.get("status") != "received" or not result.get("run_id"):
        return
    try:
        from boss_engine.services import workflow_advancer

        advancer = workflow_advancer.running()
        if advancer is not None:
            advancer.wake(str(result["run_id"]), "hook")
    except Exception:  # noqa: BLE001 — the NOTIFY wakes it anyway
        pass


def _answer(result: dict[str, Any]) -> JSONResponse:
    status = result.get("status")
    if status == "rate_limited":
        return JSONResponse(status_code=429, content={"detail": "Too Many Requests"})
    if status == "refused":
        return JSONResponse(status_code=404, content=dict(_NOT_FOUND))
    if status == "invalid":
        return JSONResponse(status_code=422, content={"status": "invalid",
                                                      "problems": result.get("problems") or []})
    body = {"status": status, "hook_id": result.get("hook_id"), "run_id": result.get("run_id"),
            "delivery_id": result.get("delivery_id")}
    return JSONResponse(status_code=200 if status == "duplicate" else 202, content=body)


@router.post("/v1/run-hooks/{token}", status_code=202, response_model=RunHookAnswer)
@public(reason=PublicReason.HMAC_SIGNED_WEBHOOK, verifier=hooks.receive_signed)
async def receive_run_hook(token: str, request: Request):
    """Resume the run waiting on this hook with this JSON body as its payload.

    Signed with the hook's secret: ``X-BOSS-Signature: v1=<hex HMAC-SHA256(secret,
    "<timestamp>.<raw body>")>`` and ``X-BOSS-Timestamp: <unix seconds>``; ``X-BOSS-Delivery``
    (optional) is the dedupe key. 202 received, 200 duplicate, 422 a body the hook's schema
    refuses; 404 for everything else a sender can get wrong, whatever it was."""
    import asyncio
    import secrets as _secrets
    import time as _time

    from fastapi.concurrency import run_in_threadpool
    from starlette.background import BackgroundTask

    arrived = _time.perf_counter()
    if await run_in_threadpool(_limited, request):
        return JSONResponse(status_code=429, content={"detail": "Too Many Requests"})
    raw_body, too_large = await _read_bounded(request)
    if too_large:
        return JSONResponse(status_code=413, content={"detail": "Payload Too Large"})
    headers = {key.lower(): value for key, value in request.headers.items()}
    refusals: list[tuple[str, str]] = []

    def _receive() -> dict[str, Any]:
        with begin(get_engine()) as connection:
            return hooks.receive_signed(connection, token, raw_body, headers,
                                        refusals=refusals)

    result = await run_in_threadpool(_receive)
    _wake(result)
    if result.get("status") == "refused":
        # EVERY REFUSAL ANSWERS AT THE SAME TIME: a real hook's secret read costs a few ms a miss
        # does not. Waited out HERE, after the transaction ended (no thread, no row lock held),
        # with a little jitter, never inside the verifier.
        floor = hooks.REFUSAL_FLOOR_SECONDS + (
            _secrets.randbelow(1000) / 1000 * hooks.REFUSAL_JITTER_SECONDS)
        left = floor - (_time.perf_counter() - arrived)
        if left > 0:
            await asyncio.sleep(left)
    answer = _answer(result)
    if result.get("status") == "refused":
        # COUNTED AFTER THE ANSWER LEFT: a refusal for a real hook costs the request no write.
        # Every refusal carries the task, an empty one for a miss, so the two finish alike.
        answer.background = BackgroundTask(hooks.note_refusals, get_engine(), list(refusals))
    return answer


def _caller(request: Request, actor: str) -> hooks.Caller:
    """Who is asking, as the credential says — never as the body says. A person signed in, a
    service account's key, an agent's run token (which no network policy names); without an
    identity credential, the legacy member the request carries (the guard has already put the
    signed-in principal's name in `actor` when identity is enforced)."""
    from apps.api.app import identity_guard
    from apps.api.app.main import current_api_principal

    ctx = identity_guard.presented_identity()
    if ctx is None or getattr(ctx, "legacy", None):
        # THE AUTHENTICATED NAME, never the body's when there is one: the legacy key's member,
        # or the guard's bound actor. Only an install with no transport auth at all (a laptop
        # in development) is left with the name the request gives.
        name = (identity_guard.actor_for(ctx) if ctx is not None else None) \
            or identity_guard.request_actor() or current_api_principal.get() or actor
        return hooks.Caller(kind="person", actor=str(name), via="legacy")
    principal = ctx.principal
    credential = getattr(ctx, "credential", None)
    scopes = frozenset(credential.scopes) if credential is not None else None
    projects = (frozenset(credential.project_ids)
                if credential is not None and credential.project_ids is not None else None)
    if getattr(ctx, "run_token", None) is not None:
        kind = "agent"
    elif principal.kind.value == "service_account":
        kind = "service_account"
    elif principal.is_person:
        kind = "person"
    else:
        kind = principal.kind.value
    return hooks.Caller(kind=kind, actor=identity_guard.actor_for(ctx),
                        principal_id=str(principal.id), scopes=scopes, project_ids=projects,
                        via=f"{kind}:{getattr(ctx.method, 'value', ctx.method)}")


def _run_project(connection, run_id: str) -> Optional[str]:
    from sqlalchemy import text

    return connection.execute(text("SELECT project_id FROM workflow_runs WHERE id = :r"),
                              {"r": run_id}).scalar()


@router.post("/v1/runs/{run_id}/hooks/{hook_id}/resume", status_code=202,
             response_model=RunHookAnswer)
@permit(P.RUN_HOOK_RESUME, scope=Scope.of("workflow_run", path="run_id"))
async def resume_run_hook(run_id: str, hook_id: str, request: Request):
    """Resume a run waiting on a hook whose policy names you (a person holding its permission,
    or a service account with `run_hook:resume`). 202 received, 200 duplicate, 422 a payload
    the hook's schema refuses, 404 for any hook you cannot resume."""
    from fastapi.concurrency import run_in_threadpool

    raw_body, too_large = await _read_bounded(request)
    if too_large:
        return JSONResponse(status_code=413, content={"detail": "Payload Too Large"})
    try:
        body = RunHookResumeBody(**(json.loads(raw_body or b"{}") or {}))
    except (Exception, RecursionError):  # noqa: BLE001 — a body nested past the parser: 422
        raise HTTPException(status_code=422, detail="body must be {payload, delivery_id}") from None
    caller = _caller(request, body.actor)

    def _resume() -> dict[str, Any]:
        with begin(get_engine()) as connection:
            if _run_project(connection, run_id) is None:
                return dict(hooks.REFUSED)
            try:
                return hooks.resume_authenticated(
                    connection, run_id=run_id, hook_id=hook_id, payload=body.payload,
                    caller=caller, delivery_id=request.headers.get("x-boss-delivery")
                    or body.delivery_id, body_bytes=len(raw_body))
            except hooks.PayloadRefused as refused:
                return {"status": "invalid", "problems": refused.problems}

    result = await run_in_threadpool(_resume)
    _wake(result)
    return _answer(result)


@router.get("/v1/runs/{run_id}/hooks", response_model=RunHookList)
@permit(P.WORKFLOW_RUN_READ, scope=Scope.of("workflow_run", path="run_id"))
def list_run_hooks(run_id: str, actor: str = "executive_console") -> dict:
    """The run's hooks: who may resume each, its state, when it expires. Never a token or a
    secret."""
    from apps.api.app.main import require_project_reader

    with begin(get_engine()) as connection:
        project_id = _run_project(connection, run_id)
        if project_id is None:
            raise HTTPException(status_code=404, detail="workflow run not found")
        require_project_reader(connection, project_id)
        return {"hooks": hooks.list_for_run(connection, project_id, run_id)}


@router.post("/v1/runs/{run_id}/hooks/{hook_id}/rotate-secret",
             response_model=RunHookWithSecret)
@permit(P.WORKFLOW_RUN_CONTROL, scope=Scope.of("workflow_run", path="run_id"))
def rotate_run_hook_secret(run_id: str, hook_id: str, payload: RunHookActionBody,
                           request: Request) -> dict:
    """A new signing secret for an open signed hook, shown once; the old one stops verifying.

    Whoever is handed a hook's secret can resume it, so this needs `run_hook:resume` as well as
    the route's `workflow_run:control`, and it is audited under the AUTHENTICATED principal."""
    from apps.api.app.main import require_project_actor

    from .identity_access import require_permission

    caller = _caller(request, payload.actor)
    with begin(get_engine()) as connection:
        project_id = _run_project(connection, run_id)
        if project_id is None or (payload.project_id and payload.project_id != project_id):
            raise HTTPException(status_code=404, detail="workflow run not found")
        require_permission(request, P.RUN_HOOK_RESUME, project_id, label="rotate-secret")
        if caller.principal_id is None:
            # No identity credential: the legacy member check, on the authenticated name.
            require_project_actor(connection, project_id, caller.actor, "workflow_execute")
        try:
            return hooks.rotate_secret(connection, project_id=project_id, run_id=run_id,
                                       hook_id=hook_id, actor=caller.actor)
        except hooks.HookRefused:
            raise HTTPException(status_code=404, detail="Not Found") from None


__all__ = ["router"]
