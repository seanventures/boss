"""P0: WHO ACTS COMES FROM THE SIGNED-IN PRINCIPAL, NEVER FROM THE REQUEST (class fix).

Routes kept adding a request field that says who is acting (`actor`, `submitted_by`, ...) and
passing it on to audit rows and decision-maker arguments. That is identity spoofing whatever
CodeQL says about the flow. The rule is central (identity_guard.ACTING_FIELDS, the actor rule):
under enforce, every such field in the body or the query is ACCEPTED AND REPLACED by the
principal's actor before the handler runs (older clients that send one keep working; a difference
is recorded as `legacy.claimed_actor_ignored` and decides nothing).

This guard fails when:
  * a request body or query, anywhere in the API (the OpenAPI schema AND each route's declared
    parameters, so a route hidden from the schema is walked too), declares a field named like an
    acting identity that is neither central (ACTING_FIELDS) nor in ANOTHER_PERSON, the allowlist
    of fields that legitimately name someone else, each with the reason it is authorised;
  * a handler passes a request-supplied value (other than an ACTING_FIELDS one, which the guard
    has already replaced) to an `actor=`-style or decision-maker argument, unless the flow is in
    FLOWS with the reason the value is proven;
  * the guard does not see, for some route, an ACTING_FIELDS field the route declares.
"""
from __future__ import annotations

import ast
import inspect
import re
import textwrap
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from fastapi.routing import APIRoute

from apps.api.app import identity_guard
from apps.api.app.main import app

#: A field or parameter named like this says who someone is. Either it is who ACTS (central) or it
#: names another person (ANOTHER_PERSON, authorised by the route). `*_by` counts too.
IDENTITY_NAME = re.compile(
    r"^(actor|actor_id|acting_as|acting_for|as_user|on_behalf_of|principal|principal_id|user|"
    r"user_id|member|member_id|caller|caller_id|author|author_id|approver|approver_id|reviewer|"
    r"reviewer_id|decider|operator_id|owner_actor|sponsor|sponsor_principal_id|requester|"
    r"requester_id|signer|submitter|[a-z_]+_by)$")
NOT_IDENTITY = {"group_by", "sort_by", "order_by"}
#: Identity facts a body may carry only to be REFUSED by name (422 "Identity fields are fixed").
_REFUSED = ("declared only so a body carrying it is refused by name (agents.IDENTITY_FIELDS, 422)",
            {("PATCH", "/v1/agents/{role_key}")})

#: Fields that NAME ANOTHER PERSON (or agent), never who acts. field -> (reason, routes allowed).
ANOTHER_PERSON: dict[str, tuple[str, set[tuple[str, str]]]] = {
    "actor": ("a FILTER on the audit log's who-did-it column (actor_is_a_filter); audit:read "
              "decides what may be filtered", set()),   # query only, on routes marked a filter
    "born_by": _REFUSED,
    "sponsor": _REFUSED,
    "actor_id": ("the agent persona a leased WORKER job acknowledges as; worker-principal only "
                 "(require_worker_principal) and the persona is the job's", {
                     ("POST", "/v1/a2a/deliveries/{delivery_id}/acknowledge")}),
    "approver_id": ("the SECOND person a P0 waive asks; must be a user principal holding "
                    "github:merge on the project and not the actor (finding_overrides."
                    "approver_may_merge), and approves separately as themselves", {
                        ("POST", "/v1/changes/{project_id}/{number}/findings/{finding_id}/override")}),
    "caller": ("the agent role a skill runs as / the forwarded external caller a run-plane host "
               "admits; the skill's caller is checked by skill_runtime permissions, the run-plane "
               "caller is authenticated by caller_context and the PDP (agent:invoke)", {
                   ("POST", "/v1/skills/{skill_id}/invoke"), ("POST", "/v1/run-plane/admit")}),
    "owner_actor": ("who OWNS the provider account / work item (an assignment); the principal "
                    "must hold providerops_manage / command_submit on the project", {
                        ("PATCH", "/v1/providers/{provider_account_id}"),
                        ("POST", "/v1/work-orchestration/items")}),
    "sponsor_principal_id": ("the person who sponsors an outside agent; must be the caller or an "
                             "active person of the caller's organization (external_agents._sponsor)",
                             {("POST", "/v1/external-agents")}),
    "as_user": ("an END USER of a built app whose field ACL is previewed or written; app users "
                "are not BOSS principals, and project:read/update decides", {
                    ("GET", "/v1/field-acl/apps/{app_id}/open"),
                    ("PUT", "/v1/field-acl/apps/{app_id}/record")}),
    "member_id": ("the member being CREATED or added; member/org administration permissions "
                  "decide", {("POST", "/v1/members"), ("POST", "/v1/org-members")}),
    "principal_id": ("the person a session list is filtered to, added to a group, or made an "
                     "instance admin; session:read / group and instance admin permissions decide", {
                         ("GET", "/v1/identity/sessions"),
                         ("POST", "/v1/identity/groups/{group_id}/members"),
                         ("POST", "/v1/instance/admins")}),
    "user": ("the person whose delegations an administrator lists (delegation:read_all)", {
        ("GET", "/v1/identity/delegations")}),
}

#: Handler flows of a request value into an actor-style argument that are PROVEN, with why.
FLOWS: dict[tuple[str, str, str, str], str] = {
    ("POST", "/v1/a2a/messages/{message_id}/dispatch", "actor", "payload.worker_id"):
        "the worker id is proven by the lease token (jobs.require_active_lease), worker-only",
    ("POST", "/v1/skills/{skill_id}/invoke", "actor", "payload.worker_id"):
        "the worker id is proven by the lease token (jobs.require_active_lease)",
    ("POST", "/v1/work-orchestration/tracker-sync/execute", "actor", "payload.worker_id"):
        "the worker id is proven by the lease token (jobs.require_active_lease), worker-only",
    ("POST", "/v1/a2a/deliveries/{delivery_id}/acknowledge", "actor_id", "payload.actor_id"):
        ANOTHER_PERSON["actor_id"][0],
    ("POST", "/v1/changes/{project_id}/{number}/findings/{finding_id}/override", "approver_id",
     "payload.approver_id"): ANOTHER_PERSON["approver_id"][0],
    ("POST", "/v1/run-plane/admit", "caller", "body.caller"): ANOTHER_PERSON["caller"][0],
    ("PATCH", "/v1/providers/{provider_account_id}", "owner_actor", "payload.owner_actor"):
        ANOTHER_PERSON["owner_actor"][0],
    ("POST", "/v1/work-orchestration/items", "owner_actor", "payload.owner_actor"):
        ANOTHER_PERSON["owner_actor"][0],
}

#: Arguments that record or decide WHO ACTS.
DECISION_KWARGS = {"actor", "actor_id", "created_by", "approved_by", "decided_by", "submitted_by",
                   "requested_by", "asked_by", "reviewed_by", "resolved_by", "updated_by",
                   "granted_by", "revoked_by", "by", "decider", "approver", "approver_id",
                   "reviewer", "author", "owner_actor", "caller", "sponsor_principal_id",
                   "secret_written_as"}


def _is_identity(name: str) -> bool:
    return bool(IDENTITY_NAME.match(name)) and name not in NOT_IDENTITY


def _routes() -> Iterator[tuple[str, APIRoute]]:
    for route in app.router.routes:
        if isinstance(route, APIRoute):
            for method in sorted(m for m in (route.methods or ()) if m != "HEAD"):
                yield method, route


def _model_fields(annotation: Any, prefix: str = "", depth: int = 0) -> Iterator[str]:
    fields = getattr(annotation, "model_fields", None) or {}
    for key, field in fields.items():
        name = field.alias or key
        yield prefix + name
        if depth < 3:
            yield from _model_fields(field.annotation, prefix + name + ".", depth + 1)


def _declared(route: APIRoute) -> Iterator[tuple[str, str]]:
    """(where, field) for every query parameter and body field (nested) a route declares."""
    for p in route.dependant.query_params:
        yield "query", p.alias or p.name
    for p in route.dependant.body_params:
        yield "body", p.alias or p.name
        yield from (("body", f) for f in _model_fields(p.field_info.annotation))


def _schema_fields(schema: dict, components: dict, prefix: str = "", seen=()) -> Iterator[str]:
    if not isinstance(schema, dict):
        return
    ref = schema.get("$ref")
    if ref:
        name = ref.rsplit("/", 1)[-1]
        if name not in seen:
            yield from _schema_fields(components.get(name, {}), components, prefix, seen + (name,))
        return
    for key, sub in (schema.get("properties") or {}).items():
        yield prefix + key
        yield from _schema_fields(sub, components, prefix + key + ".", seen)
    for key in ("allOf", "anyOf", "oneOf"):
        for sub in schema.get(key) or ():
            yield from _schema_fields(sub, components, prefix, seen)
    if "items" in schema:
        yield from _schema_fields(schema["items"], components, prefix, seen)


def _problem(method: str, path: str, where: str, field: str, route: APIRoute | None) -> str | None:
    leaf = field.rsplit(".", 1)[-1]
    if not _is_identity(leaf):
        return None
    if field in identity_guard.ACTING_FIELDS:
        return None                                  # top-level acting field: replaced centrally
    allowed = ANOTHER_PERSON.get(leaf)
    if leaf == "actor" and where == "query" and route is not None and getattr(
            route.endpoint, "_boss_actor_is_filter", False):
        return None
    if allowed and (method, path) in allowed[1]:
        return None
    return f"{method} {path} {where}.{field}"


def test_no_request_declares_an_acting_identity_outside_the_central_rule():
    """THE SWEEP over every route's declared parameters (the schema-hidden ones too)."""
    problems = sorted({p for method, route in _routes() for where, field in _declared(route)
                       if (p := _problem(method, route.path, where, field, route))})
    assert not problems, ("a request field names who acts; add it to identity_guard.ACTING_FIELDS "
                          "or, if it names ANOTHER person, authorise it in the route and list it "
                          f"in ANOTHER_PERSON with the reason: {problems[:40]}")


def test_the_openapi_contract_declares_no_acting_identity_outside_the_central_rule():
    """THE SAME RULE ON THE PUBLISHED CONTRACT (what clients are told they may send)."""
    schema = app.openapi()
    components = (schema.get("components") or {}).get("schemas") or {}
    by_path = {(m, r.path): r for m, r in _routes()}
    problems = set()
    for path, ops in (schema.get("paths") or {}).items():
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            method = method.upper()
            route = by_path.get((method, path))
            for param in op.get("parameters") or ():
                if param.get("in") == "query":
                    p = _problem(method, path, "query", param["name"], route)
                    problems.add(p) if p else None
            for content in ((op.get("requestBody") or {}).get("content") or {}).values():
                for field in _schema_fields(content.get("schema") or {}, components):
                    p = _problem(method, path, "body", field, route)
                    problems.add(p) if p else None
    assert not problems, sorted(problems)[:40]


def _request_flows(route: APIRoute) -> Iterator[tuple[str, str]]:
    """(argument, source) where a handler hands a request value to an actor-style argument."""
    try:
        source = textwrap.dedent(inspect.getsource(route.endpoint))
    except (OSError, TypeError):
        return
    bodies = {p.name for p in route.dependant.body_params}
    queries = {p.name for p in route.dependant.query_params}
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.keyword) and node.arg in DECISION_KWARGS):
            continue
        value = node.value
        if (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name)
                and value.value.id in bodies and value.attr not in identity_guard.ACTING_FIELDS):
            yield node.arg, f"{value.value.id}.{value.attr}"
        elif (isinstance(value, ast.Name) and value.id in queries
              and value.id not in identity_guard.ACTING_FIELDS):
            yield node.arg, value.id


def test_no_handler_hands_a_request_value_to_an_actor_argument():
    """A request value reaching `actor=`, `approved_by=`, ... is a claim of who acts."""
    found = {(m, r.path, arg, src) for m, r in _routes() for arg, src in _request_flows(r)}
    unproven = sorted(found - set(FLOWS))
    assert not unproven, ("pass the principal's actor (identity_guard.request_actor / the route's "
                          f"_actor helper), or prove the value and list it in FLOWS: {unproven}")
    stale = sorted(set(FLOWS) - found)
    assert not stale, f"FLOWS entries no route has any more (remove them): {stale}"


def test_the_allowlist_names_only_routes_that_exist():
    existing = {(m, r.path) for m, r in _routes()}
    stale = sorted((field, key) for field, (_why, keys) in ANOTHER_PERSON.items()
                   for key in keys if key not in existing)
    assert not stale, stale
    assert all(why.strip() for why, _keys in ANOTHER_PERSON.values())


def test_the_guard_sees_every_acting_field_a_route_declares():
    missed = []
    for method, route in _routes():
        body, query = identity_guard._route_acting_fields(route)  # noqa: SLF001
        for where, field in _declared(route):
            if field not in identity_guard.ACTING_FIELDS:
                continue
            if where == "body" and field not in body:
                missed.append((method, route.path, where, field))
            if (where == "query" and field not in query
                    and not getattr(route.endpoint, "_boss_actor_is_filter", False)):
                missed.append((method, route.path, where, field))
    assert not missed, missed[:20]
    assert any("submitted_by" in identity_guard._route_acting_fields(r)[0]  # noqa: SLF001
               for _m, r in _routes())


# ---- the rule itself, without a database ---------------------------------------------------------

def _route(method: str, path: str) -> APIRoute:
    for m, route in _routes():
        if m == method and route.path == path:
            return route
    raise AssertionError(f"no route {method} {path}")


class _Conn:
    def __init__(self, query: bytes = b"") -> None:
        self.scope = {"query_string": query}
        self.state = SimpleNamespace()


@pytest.fixture
def ctx(monkeypatch):
    from boss_engine.identity import legacy

    noted: list[str] = []
    monkeypatch.setattr(legacy, "note_claimed_actor", lambda _ctx, value, **_k: noted.append(value))
    principal = SimpleNamespace(id="usr_signed_in", legacy_member_ids=(), kind="user",
                                org_id="org_1")
    monkeypatch.setattr(identity_guard, "is_worker_principal", lambda _c: False)
    return SimpleNamespace(principal=principal, noted=noted)


def test_a_claimed_submitter_is_replaced_by_the_principal(ctx):
    body = {"submitted_by": "mallory", "body": "words"}
    identity_guard._bind_actor(_Conn(), _route("POST", "/v1/tasks/{task_id}/voice"), ctx, body)  # noqa: SLF001
    assert body["submitted_by"] == "usr_signed_in"
    assert ctx.noted == ["mallory"]
    assert identity_guard.CLAIMED_OTHER.get() == "mallory"


def test_a_missing_submitter_is_filled_from_the_principal(ctx):
    body = {"body": "words"}
    identity_guard._bind_actor(_Conn(), _route("POST", "/v1/tasks/{task_id}/voice"), ctx, body)  # noqa: SLF001
    assert body["submitted_by"] == "usr_signed_in"
    assert ctx.noted == []


def test_a_claimed_actor_in_body_and_query_is_replaced(ctx):
    from urllib.parse import parse_qsl

    route = next(r for _m, r in _routes()
                 if identity_guard._route_acting_fields(r)[1] == {"actor"})  # noqa: SLF001
    conn = _Conn(b"actor=mallory&x=1")
    body = {"actor": "eve"}
    identity_guard._bind_actor(conn, route, ctx, body)  # noqa: SLF001
    assert body["actor"] == "usr_signed_in"
    assert dict(parse_qsl(conn.scope["query_string"].decode()))["actor"] == "usr_signed_in"
    assert dict(parse_qsl(conn.scope["query_string"].decode()))["x"] == "1"
