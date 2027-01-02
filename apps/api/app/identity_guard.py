"""THE API's enforcement point: every route goes through `enforce_access`.

docs/product/IDENTITY.md §6.3/§6.6, frozen in Phase 0 (docs/maintainers/IDENTITY_BUILD.md §2.4).

    app = FastAPI(..., dependencies=[Depends(identity_guard.enforce_access)])

An app-level dependency is copied onto every route the app or any included router registers, so no
route can opt out; it runs after the transport middleware (it sees what that decided) and after
routing (it knows the matched route, its declaration and its path parameters).

What it does per request, by mode (BOSS_AUTHZ_MODE, per-router BOSS_AUTHZ_ROUTER_MODES):
  off      nothing.
  shadow   evaluate the route's declaration (authn -> scope -> authz.check); record every would-deny
           in the shadow ledger (first occurrence logged); never refuse. DEFAULT.
  enforce  refuse a deny with its status and the spec's error body; refuse 503 when the decision
           cannot be made (fail closed).

At boot `check_app_coverage(app)` walks every route and lists the undeclared ones; with
BOSS_AUTHZ_COVERAGE=fail (the default under enforce) the API refuses to start.

Stream ownership: this file is Phase 0's; S1 wires real authentication in identity.authn, S2 the
decision in identity.authz and the declarations on routes, S5 the legacy bridge, the ledger flush
and the per-router rollout. None of them should need to edit this file; an edit is an amendment.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Callable, Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute, APIWebSocketRoute
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import WebSocketException
from starlette.requests import HTTPConnection, Request
from starlette.routing import Mount, Route, WebSocketRoute

from boss_engine.config import get_settings
from boss_engine.identity import authn, authz, legacy
from boss_engine.identity import scope as scope_module
from boss_engine.identity.declarations import Access, Authenticated, Permit, access_of
from boss_engine.identity.enforcement import (
    LEDGER,
    AuthzMode,
    CoverageReport,
    Outcome,
    RouteEntry,
    check_coverage,
    coverage_policy,
    evaluate,
    evaluate_object_rules,
    mode_for,
)
from boss_engine.identity.scope import RequestValues

#: Set by main.py once its transport contextvars exist (the legacy bridge reads them).
_legacy_member: Callable[[], Optional[str]] = lambda: None  # noqa: E731
_legacy_method: Callable[[], Optional[str]] = lambda: None  # noqa: E731

#: Framework routes (Starlette's /openapi.json, /docs, /redoc) have no endpoint function to carry a
#: decorator; S2 declares them here by path. The API description is public: BOSS is open source,
#: the document names routes and shapes, never data (PublicReason.API_DESCRIPTION, amendment A1).
from boss_engine.identity.declarations import Public, PublicReason  # noqa: E402

FRAMEWORK_DECLARATIONS: dict[str, Access] = {
    path: Public(reason=PublicReason.API_DESCRIPTION, verifier=None)
    for path in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc")
}


class AccessRefused(Exception):
    """Raised by the dependency under enforce; rendered by the handler `install` registers."""

    def __init__(self, outcome: Outcome):
        super().__init__(outcome.reason)
        self.outcome = outcome


#: The legacy worker check (main.py: transport auth off, or the principal is BOSS_WORKER_PRINCIPAL).
#: Default refuses: an API that never configured it has no legacy worker.
_legacy_worker_ok: Callable[[], bool] = lambda: False  # noqa: E731


def configure(*, legacy_member: Callable[[], Optional[str]],
              legacy_method: Callable[[], Optional[str]],
              legacy_worker_ok: Optional[Callable[[], bool]] = None) -> None:
    global _legacy_member, _legacy_method, _legacy_worker_ok
    _legacy_member, _legacy_method = legacy_member, legacy_method
    if legacy_worker_ok is not None:
        _legacy_worker_ok = legacy_worker_ok


def is_worker_principal(ctx: Any) -> bool:
    """A system principal whose fixed set holds worker:lease: sys_worker, or the legacy worker
    key's principal while that bridge lives. Never a person, a key of a person, or an agent run."""
    from boss_engine.identity.permissions_gen import P
    from boss_engine.identity.principal import PrincipalKind

    if ctx is None or ctx.principal.kind != PrincipalKind.SYSTEM or ctx.run_token is not None:
        return False
    try:
        return P.WORKER_LEASE in authz.system_permissions(ctx.principal.id)
    except Exception:  # noqa: BLE001 — cannot tell: not a worker
        return False


def require_worker_principal() -> None:
    """THE worker-protocol check, for every handler of the worker protocol (claim, heartbeat,
    complete, fail, apply, execute, tick): only the worker's own principal may call it.

    Enforced route: the request's verified principal must be a worker principal — never taken on
    trust from the route's declaration. Shadow/off: an identity worker principal passes, and
    otherwise the legacy rule decides (BOSS_WORKER_PRINCIPAL, or transport auth off in local
    development). Raises HTTPException 403."""
    from fastapi import HTTPException

    ctx = REQUEST_IDENTITY.get()
    if is_worker_principal(ctx):
        return
    if identity_enforced() or not _legacy_worker_ok():
        raise HTTPException(status_code=403, detail={
            "error": "forbidden", "permission": "worker:lease",
            "message": "only the worker principal may call the worker protocol"})


def require_host_tools_principal() -> None:
    """THE HOST HELPER'S ROUTES (`boss steward`, BOSSAPP-1157: storage readings, the signed job
    lease and its result): only the Host tools service account (`sva_host_tools`, keyed from the
    host shell by `boss identity host-key`), with its own key — under every mode. A person's or
    an admin's token never posts a reading or a result: a forged reading would set the
    install-wide hold. Raises HTTPException 403."""
    from fastapi import HTTPException

    from boss_engine.identity.host_tools import HOST_TOOLS_PRINCIPAL
    from boss_engine.identity.principal import PrincipalKind

    ctx = REQUEST_IDENTITY.get()
    # No legacy bridge, under every mode: the host key is an identity key (boss identity
    # host-key), so nothing older than identity ever needs these routes, and a forged reading
    # from an Owner's key would set the install-wide hold.
    ok = (ctx is not None and ctx.run_token is None and ctx.principal.id == HOST_TOOLS_PRINCIPAL
          and ctx.principal.kind in (PrincipalKind.SERVICE_ACCOUNT, PrincipalKind.SYSTEM))
    if not ok:
        raise HTTPException(status_code=403, detail={
            "error": "forbidden", "permission": "system:operate",
            "message": "only the host tools key (boss identity host-key) may post storage "
                       "readings or take host jobs"})


def require_self_installer() -> None:
    """THE host self-installer's routes (BOSS fixes itself: tickets, reports, health): only its
    own system principal, `sys_self_installer`, with its own key — under every mode. There is no
    legacy bridge: a shared key, a person, an agent or the worker never takes an install ticket.
    Raises HTTPException 403."""
    from fastapi import HTTPException

    from boss_engine.identity.permissions_gen import P
    from boss_engine.identity.principal import PrincipalKind

    ctx = REQUEST_IDENTITY.get()
    ok = (ctx is not None and ctx.principal.kind == PrincipalKind.SYSTEM
          and ctx.run_token is None and ctx.principal.id == "sys_self_installer")
    if ok:
        try:
            ok = P.SELF_FIX_TICKET_READ in authz.system_permissions(ctx.principal.id)
        except Exception:  # noqa: BLE001 — cannot tell: not the self-installer
            ok = False
    if not ok:
        raise HTTPException(status_code=403, detail={
            "error": "forbidden", "permission": "self_fix:ticket_read",
            "message": "only the host self-installer may take or report self-fix tickets"})


def router_key_for(endpoint: Any) -> str:
    """The rollout unit: the endpoint's module tail (`main`, `setup`, `identity_auth`, ...)."""
    module = getattr(endpoint, "__module__", "") or ""
    return module.rsplit(".", 1)[-1] or "unknown"


def _credentials(conn: HTTPConnection) -> authn.RequestCredentials:
    client = conn.client.host if conn.client else None
    # F2: the PEER is the socket that connected (apps/api/serve.py records it before the forwarded
    # headers rewrite scope["client"]); trusted-proxy decisions must never read a forwarded value.
    peer = conn.scope.get("boss.raw_peer") or client
    return authn.RequestCredentials(
        method=conn.scope.get("method", "WEBSOCKET"),
        path=conn.scope.get("path", ""),
        headers={k.lower(): v for k, v in conn.headers.items()},
        cookies=dict(conn.cookies),
        client_ip=client,
        peer_ip=peer,
        request_id=conn.headers.get("x-request-id"),
        legacy_member_id=_legacy_member(),
        legacy_auth_method=_legacy_method(),
    )


#: Set for the rest of a request once the guard has ALLOWED it under `enforce`: the decision was
#: made here, against the catalogue, so main.py's legacy actor/member checks (zone L) defer to it.
#: Never set in shadow mode, where the legacy checks still decide.
IDENTITY_ENFORCED: ContextVar[bool] = ContextVar("boss_identity_enforced", default=False)

_UNSET = object()

#: The request's authz mode ("off" | "shadow" | "enforce") and its verified AuthContext, for code
#: deeper than the handler (a helper with no `request`): identity_access.require_production reads
#: them. Set by the guard on every request it decides.
IDENTITY_MODE: ContextVar[str] = ContextVar("boss_identity_mode", default="")
REQUEST_IDENTITY: ContextVar[Any] = ContextVar("boss_request_identity", default=None)
#: The request's connection, kept under EVERY mode so a check that needs to know who presented
#: the request (presented_identity) can ask even when the guard decided nothing: `off` (it returns
#: before authenticating) or shadow with no credential. Nothing else reads it.
REQUEST_CONN: ContextVar[Any] = ContextVar("boss_request_conn", default=None)


def presented_identity() -> Any:
    """WHO PRESENTED THIS REQUEST, whatever the mode: the guard's AuthContext when it decided the
    request, else the credential the request carries, authenticated now (once, cached on the
    request like every authentication) — never a refusal and never set as REQUEST_IDENTITY, so no
    other decision changes in off or shadow mode. None when the request carries no credential, or
    one that does not authenticate. For the few rules that must tell a person from an agent's run
    token under every mode (app_scope.a_person_asked: who may declare a new app)."""
    ctx = REQUEST_IDENTITY.get()
    if ctx is not None:
        return ctx
    conn = REQUEST_CONN.get()
    if conn is None:
        return None
    try:
        return request_auth(conn)
    except Exception:  # noqa: BLE001 — a credential that does not authenticate is nobody
        return None


def _authenticate(creds: authn.RequestCredentials, conn: Optional[HTTPConnection] = None):
    """Authenticate the request ONCE. The result (or the refusal) is kept on `request.state`, so the
    handler, the legacy transport middleware and the guard all see the same AuthContext and a
    DPoP proof or a session touch is never spent twice (S1-4)."""
    if conn is not None:
        cached = getattr(conn.state, "identity", None)
        if cached is not None:
            return cached
        failed = getattr(conn.state, "identity_error", None)
        if failed is not None:
            raise failed
        if getattr(conn.state, "identity_checked", False):
            return None
    from .request_metrics import auth_span

    try:
        try:
            with auth_span():
                ctx = authn.authenticate(creds)
        except NotImplementedError:
            # Until S1 lands, the only identity a request has is what the legacy transport decided.
            ctx = legacy.bridge(creds)
    except authn.AuthnError as exc:
        if conn is not None:
            conn.state.identity_error = exc
        raise
    if conn is not None:
        conn.state.identity_checked = True
        if ctx is not None:
            conn.state.identity = ctx
            conn.state.identity_ctx = ctx   # S1's handler cache name
    return ctx


def request_auth(conn: HTTPConnection):
    """The request's verified AuthContext (None when it carries no credential). Handlers call this;
    it never authenticates a second time. Raises AuthnError for a refused credential."""
    return _authenticate(_credentials(conn), conn)


def identity_enforced() -> bool:
    """Did the guard decide this request under `enforce` (and allow it)?"""
    return IDENTITY_ENFORCED.get()


def _is_delegate_key(ctx: Any) -> bool:
    """The request's credential is an approval-delegate key (identity/approval_delegations.py)."""
    if getattr(ctx, "credential", None) is None or ctx.principal.kind.value != "service_account":
        return False
    from boss_engine.db import get_engine
    from boss_engine.identity import approval_delegations

    with get_engine().connect() as db:
        return approval_delegations.is_delegate_context(db, ctx)


async def enforce_access(conn: HTTPConnection) -> None:
    """The dependency. Never raises in shadow mode; in enforce mode raises AccessRefused."""
    from .request_metrics import auth_span

    with auth_span():
        await _enforce_access(conn)


async def _enforce_access(conn: HTTPConnection) -> None:
    CLAIMED_OTHER.set(None)
    REQUEST_CONN.set(conn)
    route = conn.scope.get("route")
    endpoint = getattr(route, "endpoint", None) or conn.scope.get("endpoint")
    settings = get_settings()
    router_key = router_key_for(endpoint)
    mode = mode_for(router_key, global_mode=settings.authz_mode,
                    router_modes=settings.authz_router_modes)
    if mode == AuthzMode.OFF:
        return
    access = access_of(endpoint)
    body: Any = None
    if isinstance(access, (Permit, Authenticated)) and isinstance(conn, Request) and (
            (isinstance(access, Permit) and _reads_body(access)) or _json_body_expected(conn, route)):
        try:
            # FastAPI already read and cached it; this is free — and it is the SAME object FastAPI
            # validates the handler's body from, which is what lets the actor rule below replace a
            # claimed actor before the handler sees it.
            body = await conn.json()
        except Exception:  # noqa: BLE001 — a missing/invalid body leaves the scope unresolved
            body = None
    creds = _credentials(conn)
    path_params = dict(conn.path_params)
    query = dict(conn.query_params)
    # The route an approval-delegate key may use is decided by the PDP from this (§6.15): a
    # delegate key answers decisions on its routes and reaches nothing else.
    from boss_engine.identity import approval_delegations as _approval_delegations

    _approval_delegations.CURRENT_ROUTE.set(
        ((conn.scope.get("method") or "WS").upper(), getattr(route, "path", None) or ""))

    outcome: Outcome = await run_in_threadpool(
        evaluate, access,
        authenticate=lambda: _authenticate(creds, conn),
        values=lambda: RequestValues(path_params=path_params, query=query, body=body),
        org_id=lambda ctx: ctx.principal.org_id,
        check=lambda ctx, permission, scope: authz.check(ctx, permission, scope),
        resolve=lambda spec, values, org: scope_module.resolve(spec, values, org_id=org),
    )
    conn.state.identity_mode = mode.value
    ctx = getattr(conn.state, "identity", None)
    IDENTITY_MODE.set(mode.value)
    REQUEST_IDENTITY.set(ctx)
    if outcome.allowed and isinstance(access, Permit) and ctx is not None:
        # The object rules (object_rules.py): the declaration's confined ids and production
        # target, AND the central rule (F2 / M5, M9): every id the request names by an object-id
        # name — path, query or body at any depth — is in the project the permission was checked
        # at (the org, for an org-level check), and every org_id is the caller's org.
        decided = outcome.decision.scope if outcome.decision is not None else None
        if decided is not None:
            refused = await run_in_threadpool(
                evaluate_object_rules, access, ctx, decided,
                RequestValues(path_params=path_params, query=query, body=body),
                check=lambda c, permission, scope: authz.check(c, permission, scope),
                named_skip=(access.scope.location,) if access.scope.location else (),
                org_locations=_org_id_locations(route))
            if refused is not None:
                outcome = refused
    if (outcome.allowed and ctx is not None and not isinstance(access, Public)
            and _approval_delegations.CURRENT_ROUTE.get() not in _approval_delegations.DELEGATE_ROUTES
            and await run_in_threadpool(_is_delegate_key, ctx)):
        # An approval-delegate key reaches its decision routes and nothing else — not even an
        # `authenticated` route (§6.15). Refused in every mode but off.
        outcome = Outcome(False, authz.DenyReason.MISSING_PERMISSION,
                          getattr(access, "permission", "") or "",
                          access.describe() if access is not None else "undeclared",
                          ctx.principal.kind.value, detail="approval delegate: route not delegable")
        method = conn.scope.get("method") or "WS"
        LEDGER.record(router_key=router_key, method=method,
                      path_template=getattr(route, "path", None) or conn.scope.get("path", ""),
                      outcome=outcome, mode=AuthzMode.ENFORCE)
        raise AccessRefused(outcome)
    if not outcome.allowed and outcome.authn_code == authn.ENROLMENT_REQUIRED:
        # H1, not a mode question: an enrolment-only session (MFA required, no factor yet) is
        # refused everything but enrolment, sign-out and "me" in shadow too.
        method = conn.scope.get("method") or "WS"
        path_template = getattr(route, "path", None) or conn.scope.get("path", "")
        LEDGER.record(router_key=router_key, method=method, path_template=path_template,
                      outcome=outcome, mode=AuthzMode.ENFORCE)
        if conn.scope.get("type") == "websocket":
            raise WebSocketException(code=1008, reason=authn.ENROLMENT_REQUIRED)
        raise AccessRefused(outcome)
    csrf = _writing_get_csrf(conn, access, ctx, creds)
    if csrf is not None:
        # Not a mode question: like the CSRF check on every cookie write, a forged GET that
        # writes is refused in shadow too (only `off`, the rollback switch, skips it).
        method = conn.scope.get("method") or "GET"
        path_template = getattr(route, "path", None) or conn.scope.get("path", "")
        LEDGER.record(router_key=router_key, method=method, path_template=path_template,
                      outcome=csrf, mode=AuthzMode.ENFORCE)
        raise AccessRefused(csrf)
    if ctx is not None:
        # Who acts, for everything this request causes: jobs it enqueues carry the principal
        # (R8), delegated() reads it, and the tool registry's identity gate sees it.
        from boss_engine.identity import lineage

        lineage.enter(ctx)
        if not getattr(conn.state, "tool_auth_set", False):
            try:
                from boss_engine.tools.registry import CURRENT_TOOL_AUTH

                CURRENT_TOOL_AUTH.set(ctx)
                conn.state.tool_auth_set = True
            except Exception:  # noqa: BLE001 — the engine's tool layer is optional here
                pass
    if outcome.allowed:
        if ctx is not None:
            from boss_engine.identity import lineage as _lineage

            _lineage.mark_enforced(mode == AuthzMode.ENFORCE and not isinstance(access, Public))
        if mode == AuthzMode.ENFORCE and not isinstance(access, Public):
            IDENTITY_ENFORCED.set(True)
            conn.state.identity_enforced = True
            if ctx is not None:
                _bind_actor(conn, route, ctx, body)
        return
    if (not outcome.allowed and outcome.reason == authz.DenyReason.STEP_UP_REQUIRED
            and mode == AuthzMode.ENFORCE and isinstance(conn, Request)):
        # A REQUEST THAT CAN NEVER SUCCEED SAYS SO BEFORE STEP-UP (R5-2): the caller is signed in
        # and allowed, only the fresh check is missing; asking them to confirm who they are, then
        # refusing what they sent, wastes the confirmation and hides the reason.
        check = before_step_up_check(endpoint)
        if check is not None:
            problem = await run_in_threadpool(check, body if isinstance(body, dict) else {},
                                              path_params, query)
            if problem:
                from fastapi import HTTPException

                raise HTTPException(status_code=422, detail=problem)
    method = conn.scope.get("method") or "WS"
    path_template = getattr(route, "path", None) or conn.scope.get("path", "")
    LEDGER.record(router_key=router_key, method=method, path_template=path_template,
                  outcome=outcome, mode=mode)
    if mode == AuthzMode.ENFORCE:
        if conn.scope.get("type") == "websocket":
            raise WebSocketException(code=1008, reason=outcome.error_body().get("error", ""))
        raise AccessRefused(outcome)


# ---- THE ACTOR RULE (F2 / H7): under enforce, who acts is the verified principal, always ----------
#
# Hundreds of routes take a client-supplied `actor` (body field or query parameter) and handlers
# used it for history, ownership filters (agent threads listed "by actor") and legacy member checks.
# Under enforce those legacy checks return early — so a caller could name any actor and read or
# continue someone else's thread. One rule, here, before any handler runs: on an enforced, allowed
# request the claimed actor is REPLACED by the request's own actor (request_actor), in the body
# FastAPI validates from and in the query string. A difference is recorded
# (legacy.claimed_actor_ignored) but never decides anything (R6).
#
# The one exception is the worker principal: it replays work on behalf of the agent persona a job
# names (shepherd, metatron, system) and holds no person's identity to substitute.

ACTOR_FIELD = "actor"
#: EVERY request field whose value says WHO IS ACTING. One policy for all of them, no exceptions
#: per route: the value a client sends is ACCEPTED AND REPLACED by the principal's actor (never a
#: 400, so older clients that still send `actor` keep working); a difference is recorded as
#: `legacy.claimed_actor_ignored` and decides nothing. A field that names ANOTHER person (an
#: assignee, an approver, a sponsor) is not in this list: the route authorises it against the
#: principal's rights, and scripts/tests/test_no_acting_identity_from_the_request.py holds the allowlist
#: of those, each with its reason. A new acting-identity field is added HERE, never read raw.
ACTING_FIELDS: tuple[str, ...] = (ACTOR_FIELD, "submitted_by")
REQUEST_ACTOR: ContextVar[Optional[str]] = ContextVar("boss_request_actor", default=None)
#: A name the client sent that is not this principal and not its legacy member. The guard still
#: replaces it (R6). Read handlers that must refuse a second actor pass it to the binding check.
CLAIMED_OTHER: ContextVar[Optional[str]] = ContextVar("boss_claimed_other_actor", default=None)


def actor_for(ctx: Any) -> str:
    """The actor string for a verified principal: the legacy member it took over (the claimant
    who "is" ceo, the console key's `executive_console`), else its own principal id."""
    principal = ctx.principal
    if principal.legacy_member_ids:
        return str(principal.legacy_member_ids[0])
    return str(principal.id)


def request_actor() -> Optional[str]:
    """The enforced request's actor (None when the guard did not enforce this request)."""
    return REQUEST_ACTOR.get() if identity_enforced() else None


def named_other_actor() -> Optional[str]:
    """An actor the client named that is not the signed-in principal.

    None when they named nobody, or named this principal or its legacy member. The guard has
    already replaced the value the handler will read; this is the name it replaced."""
    if not identity_enforced():
        return None
    return CLAIMED_OTHER.get()


def actor_is_a_filter(fn: Any) -> Any:
    """Mark a route whose `actor` query parameter SELECTS rows by actor (the audit log's "who did
    it" filter) rather than claiming who acts. The actor rule leaves such a parameter alone; the
    route's own permission (audit:read) already decides what may be filtered."""
    fn._boss_actor_is_filter = True
    return fn


BEFORE_STEP_UP_ATTR = "_boss_before_step_up"


def checks_before_step_up(check: Callable[[dict, dict, dict], Optional[str]]) -> Callable[[Any], Any]:
    """Mark a route whose request can be refused on its own, before step-up is asked for.
    ``check(body, path_params, query)`` returns the refusal sentence (answered 422), or None. It
    reads only what the request names, and runs only for a caller who is signed in and
    holds the permission (the sole missing piece being step-up). The handler still enforces the
    same rule itself; this only moves the answer in front of the confirmation."""
    def deco(fn: Any) -> Any:
        setattr(fn, BEFORE_STEP_UP_ATTR, check)
        return fn
    return deco


def before_step_up_check(endpoint: Any) -> Optional[Callable[[dict, dict, dict], Optional[str]]]:
    return getattr(endpoint, BEFORE_STEP_UP_ATTR, None)


def _route_takes_actor(route: Any) -> tuple[bool, bool]:
    """(body has an `actor` field, query has an `actor` parameter) for a route; cached."""
    cached = getattr(route, "_boss_actor_params", None)
    if cached is not None:
        return cached
    in_body = in_query = False
    if getattr(getattr(route, "endpoint", None), "_boss_actor_is_filter", False):
        try:
            route._boss_actor_params = (False, False)
        except Exception:  # noqa: BLE001
            pass
        return False, False
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        in_query = any((p.alias or p.name) == ACTOR_FIELD for p in dependant.query_params)
        for p in dependant.body_params:
            fields = getattr(getattr(p.field_info, "annotation", None), "model_fields", None) or {}
            if (p.alias or p.name) == ACTOR_FIELD or any(
                    (f.alias or k) == ACTOR_FIELD for k, f in fields.items()):
                in_body = True
    try:
        route._boss_actor_params = (in_body, in_query)
    except Exception:  # noqa: BLE001
        pass
    return in_body, in_query


def _route_acting_fields(route: Any) -> tuple[frozenset[str], frozenset[str]]:
    """(body fields, query parameters) of ACTING_FIELDS a route declares; cached. A route marked
    `actor_is_a_filter` declares none in its query (there `actor` selects rows)."""
    cached = getattr(route, "_boss_acting_fields", None)
    if cached is not None:
        return cached
    in_body: set[str] = set()
    in_query: set[str] = set()
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        if not getattr(getattr(route, "endpoint", None), "_boss_actor_is_filter", False):
            in_query = {p.alias or p.name for p in dependant.query_params} & set(ACTING_FIELDS)
        for p in dependant.body_params:
            fields = getattr(getattr(p.field_info, "annotation", None), "model_fields", None) or {}
            names = {p.alias or p.name} | {f.alias or k for k, f in fields.items()}
            in_body |= names & set(ACTING_FIELDS)
    result = (frozenset(in_body), frozenset(in_query))
    try:
        route._boss_acting_fields = result
    except Exception:  # noqa: BLE001
        pass
    return result


def _same_principal(ctx: Any, actor: str) -> set[str]:
    principal = ctx.principal
    same = {str(actor), str(principal.id)}
    same.update(str(member) for member in (principal.legacy_member_ids or ()))
    return same


def _bind_actor(conn: HTTPConnection, route: Any, ctx: Any, body: Any) -> None:
    CLAIMED_OTHER.set(None)
    actor = actor_for(ctx)
    REQUEST_ACTOR.set(actor)
    conn.state.identity_actor = actor
    if is_worker_principal(ctx):
        return
    claimed: list[str] = []
    body_fields, query_fields = _route_acting_fields(route)
    if isinstance(body, dict):
        for name in ACTING_FIELDS:
            if name in body or name in body_fields:
                if body.get(name) not in (None, actor):
                    claimed.append(str(body.get(name)))
                body[name] = actor       # the same dict FastAPI validates the handler's body from
    query_string = conn.scope.get("query_string", b"") or b""
    if getattr(getattr(route, "endpoint", None), "_boss_actor_is_filter", False):
        query_fields = frozenset(query_fields - {ACTOR_FIELD})   # `actor` there is a filter
        named = ()
    else:
        named = tuple(n for n in ACTING_FIELDS if (n + "=").encode() in query_string)
    if query_fields or named:
        from urllib.parse import parse_qsl, urlencode

        pairs = parse_qsl(query_string.decode("latin-1"), keep_blank_values=True)
        replace = set(query_fields) | {k for k, _v in pairs if k in named}
        if replace:
            claimed += [v for k, v in pairs if k in replace and v != actor]
            pairs = [(k, v) for k, v in pairs if k not in replace] + [(n, actor) for n in
                                                                      sorted(replace)]
            conn.scope["query_string"] = urlencode(pairs).encode("latin-1")
            if hasattr(conn, "_query_params"):
                del conn._query_params       # Starlette caches it; FastAPI reads it after us
    same = _same_principal(ctx, actor)
    foreign = [str(value).strip() for value in claimed
               if str(value).strip() and str(value).strip() not in same]
    if foreign:
        CLAIMED_OTHER.set(foreign[0])
    for value in claimed[:1]:
        try:
            legacy.note_claimed_actor(ctx, value)
        except Exception:  # noqa: BLE001 — recording the difference never blocks the request
            pass


def _org_id_locations(route: Any) -> tuple[str, ...]:
    """Where this route READS an `org_id` (path, query, a body field); cached per route."""
    cached = getattr(route, "_boss_org_id_locations", None)
    if cached is not None:
        return cached
    out: list[str] = []
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        if any((p.alias or p.name) == "org_id" for p in dependant.path_params):
            out.append("path")
        if any((p.alias or p.name) == "org_id" for p in dependant.query_params):
            out.append("query")
        for p in dependant.body_params:
            fields = getattr(getattr(p.field_info, "annotation", None), "model_fields", None) or {}
            if (p.alias or p.name) == "org_id" or any((f.alias or k) == "org_id"
                                                      for k, f in fields.items()):
                out.append("body")
    else:   # no dependant to read (a stub): every location
        out = ["path", "query", "body"]
    result = tuple(out)
    try:
        route._boss_org_id_locations = result
    except Exception:  # noqa: BLE001
        pass
    return result


def _json_body_expected(conn: HTTPConnection, route: Any) -> bool:
    """Read the JSON body for the central rules: a body-carrying method whose content is JSON
    (or unlabelled, which FastAPI parses as JSON too). Never a form or an upload."""
    if (conn.scope.get("method") or "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return False
    kind = (conn.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if not kind:
        return bool(getattr(getattr(route, "dependant", None), "body_params", None))
    return kind == "application/json" or kind.endswith("+json")


#: A writing GET's POST twin lives at `<path>/load` (several of these paths already answer a
#: different POST, so the twin cannot always share the path).
WRITING_GET_TWIN_SUFFIX = "/load"
_TWINS: set[tuple[int, str]] = set()


def writing_get_twin(path: str) -> str:
    return path.rstrip("/") + WRITING_GET_TWIN_SUFFIX


def writing_get(registrar: Any, path: str, **kwargs: Any) -> Callable[[Any], Any]:
    """Register a GET that WRITES (it seeds defaults, reaps, freezes or probes): the GET stays as a
    deprecated alias and the same endpoint, with the same declaration, answers POST at
    `writing_get_twin(path)` — the method callers move to. The endpoint must be declared
    `@permit(..., writes_on_get=True)` (below this decorator), which makes the guard treat a
    cookie-authenticated GET to it as a write for CSRF."""
    def deco(fn: Any) -> Any:
        access = access_of(fn)
        if not (isinstance(access, Permit) and access.writes_on_get):
            raise RuntimeError(f"{getattr(fn, '__qualname__', fn)}: writing_get needs "
                               "@permit(..., writes_on_get=True) below it")
        registrar.get(path, deprecated=True, **kwargs)(fn)
        twin = writing_get_twin(path)
        key = (id(registrar), twin)
        if key not in _TWINS:
            _TWINS.add(key)
            registrar.post(twin, **kwargs)(fn)
        return fn
    return deco


def _reads_body(access: Permit) -> bool:
    """Does this declaration read the JSON body (its scope, a confined id or a production source)?"""
    if access.scope.body:
        return True
    if any(rule.where == "body" for rule in access.confine):
        return True
    production = access.production
    return production is not None and any(where == "body" for _k, where, _n in production._sources)


def _writing_get_csrf(conn: HTTPConnection, access: Any, ctx: Any,
                      creds: authn.RequestCredentials) -> Optional[Outcome]:
    """A cookie-authenticated GET to a `writes_on_get` route without proof it came from the
    console's own page: the refusal Outcome (403 csrf_failed), else None."""
    if not (isinstance(access, Permit) and access.writes_on_get):
        return None
    if (conn.scope.get("method") or "").upper() not in ("GET", "HEAD"):
        return None
    if access.writes_on_get_if and not any(
            conn.query_params.get(name) in values for name, values in access.writes_on_get_if):
        return None    # this GET, with these parameters, only reads
    from boss_engine.identity.principal import AuthMethod

    if ctx is None or ctx.method != AuthMethod.SESSION or ctx.session is None:
        return None
    try:
        authn.check_writing_get_csrf(creds, session_id=ctx.session.id)
    except authn.AuthnError as exc:
        return Outcome(False, authz.DenyReason.UNAUTHENTICATED, access.permission, access.describe(),
                       ctx.principal.kind.value, detail=f"authn: {exc.code}",
                       authn_status=exc.status, authn_code=exc.code)
    return None


async def _render_refusal(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AccessRefused)
    headers = {"WWW-Authenticate": "Bearer"} if exc.outcome.status == 401 else None
    if headers is not None and str(_request.url.path).startswith("/git/"):
        # The git remote (BOSSAPP-948): git answers a Basic challenge by asking for (or reading
        # its credential helper for) the BOSS token.
        headers = {"WWW-Authenticate": 'Basic realm="BOSS"'}
    return JSONResponse(status_code=exc.outcome.status, content=exc.outcome.error_body(),
                        headers=headers)


def install(app: FastAPI) -> None:
    """Register the refusal renderer. The dependency itself is passed to FastAPI(...)."""
    app.add_exception_handler(AccessRefused, _render_refusal)


def route_inventory(app: FastAPI) -> list[RouteEntry]:
    """Every route the app serves, with its declaration (None = undeclared)."""
    entries: list[RouteEntry] = []
    for route in app.router.routes:
        if isinstance(route, APIRoute):
            methods = tuple(sorted(m for m in (route.methods or ()) if m != "HEAD"))
            entries.append(RouteEntry(methods, route.path, "http", router_key_for(route.endpoint),
                                      access_of(route.endpoint)))
        elif isinstance(route, (APIWebSocketRoute, WebSocketRoute)):
            entries.append(RouteEntry((), route.path, "websocket", router_key_for(route.endpoint),
                                      access_of(route.endpoint)))
        elif isinstance(route, Mount):
            entries.append(RouteEntry((), route.path, "mount", "mount",
                                      FRAMEWORK_DECLARATIONS.get(route.path)))
        elif isinstance(route, Route):
            methods = tuple(sorted(m for m in (route.methods or {"GET"}) if m != "HEAD"))
            entries.append(RouteEntry(methods, route.path, "framework", "framework",
                                      FRAMEWORK_DECLARATIONS.get(route.path)))
    return entries


def check_app_coverage(app: FastAPI, *, echo: Callable[[str], None] = print) -> CoverageReport:
    """The boot-time check. Raises UndeclaredRoutesError under BOSS_AUTHZ_COVERAGE=fail."""
    settings = get_settings()
    policy = coverage_policy(global_mode=settings.authz_mode, coverage=settings.authz_coverage)
    return check_coverage(route_inventory(app), policy, echo=echo)


# ---- what the legacy transport middleware (main.py zone L) asks of identity ---------------------------
#
# The legacy middleware runs BEFORE routing, on every /v1 request, and under BOSS_REQUIRE_API_AUTH=true it
# used to refuse anything without a legacy key. Two things must reach the guard instead:
#   * the identity routes that authenticate by what they are (@public on an identity router: sign-in,
#     SSO, SCIM, token exchange, JWKS) — S1-8, otherwise sign-in is unreachable on a default install;
#   * a request that carries a NEW credential (a session cookie, a boss_ key, a DPoP run token). It is
#     authenticated here once (the guard reuses the result), and the legacy checks see the principal's
#     legacy member id (the claimant who "is" ceo) — or, once the route is enforced, defer to the guard.

_APP: Optional[FastAPI] = None
_IDENTITY_PREFIXES = ("/v1/identity/", "/v1/auth/", "/scim/", "/saml/v2/", "/.well-known/")


def bind_app(app: FastAPI) -> None:
    global _APP
    _APP = app


def _matched_route(scope: dict) -> Any:
    from starlette.routing import Match

    if _APP is None:
        return None
    for route in _APP.router.routes:
        if isinstance(route, (APIRoute, APIWebSocketRoute)):
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return route
    return None


def is_identity_public_route(scope: dict) -> bool:
    """Is this an identity router's @public route (it proves itself: password, signed assertion,
    SCIM bearer, a subject token)? Only identity paths are matched, so this costs nothing elsewhere."""
    path = scope.get("path", "")
    if not path.startswith(_IDENTITY_PREFIXES):
        return False
    route = _matched_route(scope)
    if route is None:
        return False
    return (router_key_for(route.endpoint).startswith("identity")
            and isinstance(access_of(route.endpoint), Public))


def route_mode(scope: dict) -> AuthzMode:
    """The authz mode of the route this request will reach (identity routers are always enforced)."""
    settings = get_settings()
    path = scope.get("path", "")
    if not (settings.authz_router_modes or "").strip():
        if path.startswith(_IDENTITY_PREFIXES):
            return mode_for("identity", global_mode=settings.authz_mode, router_modes="")
        return mode_for("main", global_mode=settings.authz_mode, router_modes="")
    route = _matched_route(scope)
    key = router_key_for(getattr(route, "endpoint", None)) if route is not None else "main"
    return mode_for(key, global_mode=settings.authz_mode, router_modes=settings.authz_router_modes)


def network_bridge_applies(conn: HTTPConnection) -> bool:
    """A credential-less request on a network-trusted install (BOSS_CONSOLE_AUTH=network, or the
    console container saying so as a trusted proxy) from a private peer: the network bridge
    (legacy.classify -> NETWORK_MODE, usr_network_operator) is who it is. Under
    BOSS_REQUIRE_API_AUTH — compose's only setting — the transport refused it before identity ran,
    so the bridge was dead (R2 #10)."""
    if conn.cookies.get(authn.SESSION_COOKIE) or conn.headers.get("authorization") \
            or conn.headers.get("x-boss-api-key"):
        return False
    try:
        path = legacy.classify(_credentials(conn))
    except Exception:  # noqa: BLE001 — cannot tell: not the bridge
        return False
    return path is not None and path.kind == legacy.LegacyKind.NETWORK_MODE


def presents_identity_credential(conn: HTTPConnection) -> bool:
    """A session cookie, or an Authorization bearer that is a boss_ key or a run token (JWT). The
    legacy console key / env keys (opaque hex) are not identity credentials: the bridge maps them."""
    if conn.cookies.get(authn.SESSION_COOKIE):
        return True
    raw = conn.headers.get("authorization", "")
    scheme, _, value = raw.partition(" ")
    value = value.strip()
    if scheme.lower() not in ("bearer", "dpop") or not value:
        # a boss_ key in X-Boss-Api-Key (the rc5 host tools' header) is an identity credential too
        return authn.api_key_header({k.lower(): v for k, v in conn.headers.items()}) is not None
    if authn.parse_api_key(value) is not None:
        return True
    from boss_engine.services.worker_credentials import is_worker_credential

    if is_worker_credential(value):
        return True
    return _is_run_token(value)


def _is_run_token(value: str) -> bool:
    """A BOSS run token's JOSE header says typ boss-run+jwt; a legacy OIDC bearer (also a JWT) does
    not, and stays with the legacy middleware until M5."""
    import base64
    import json

    if value.count(".") != 2 or not value.startswith("eyJ"):
        return False
    head = value.split(".", 1)[0]
    try:
        header = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))
    except Exception:  # noqa: BLE001
        return False
    from boss_engine.identity import delegation

    return isinstance(header, dict) and header.get("typ") in (delegation.TYP_RUN, getattr(delegation, "TYP_ACTOR", "boss-actor+jwt"))


def legacy_member_for(ctx: Any, *, console_member: Optional[str] = None) -> str:
    """The legacy member id the zone-L checks see for an identity principal (shadow mode, where
    the legacy checks still decide):
      - the seat it took over at the claim ("ceo");
      - the shared-password and network-bridge principals, and an org Owner, act as the member the
        console's own key acted as before identity (`console_member`, `ceo` on an install) —
        "the console behaves exactly as today until the routers are enforced"; an Owner holds
        every permission in the new model, so this widens nothing;
      - anyone else: the principal id itself, which no legacy membership names, so the legacy
        checks refuse it until its router is enforced (a new person never gains reach in shadow).
    """
    from boss_engine.identity import legacy as legacy_module

    principal = ctx.principal
    if principal.legacy_member_ids:
        return str(principal.legacy_member_ids[0])
    if console_member and (
            principal.id in (legacy_module.LEGACY_SHARED_PRINCIPAL,
                             legacy_module.NETWORK_OPERATOR_PRINCIPAL)
            or _is_org_owner(principal)):
        return console_member
    return str(principal.id)


def _is_org_owner(principal: Any) -> bool:
    if getattr(principal, "kind", None) is None or principal.kind.value != "user":
        return False
    from boss_engine.db import begin
    from boss_engine.identity import bindings

    try:
        with begin() as db:
            return principal.id in bindings.active_owners(db, principal.org_id)
    except Exception:  # noqa: BLE001 — unknown is not an Owner
        return False
