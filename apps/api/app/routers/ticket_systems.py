"""Ticket systems (BOSSAPP-1047, Phase B1): connections, browse and read, import and start.

The API design is TICKET_API.md §1–§3; the domain logic is ``services/ticket_intake`` over the
Phase A connector contract, and these routes stay thin.

WHO MAY DO WHAT
  integration:read     list connections, browse projects/epics/tickets, resolve references,
                       read the pick-up inbox
  integration:manage   connect (test first, the token to the vault), re-test, change settings,
                       disconnect — and, for a mapping onto another BOSS project, the same
                       permission AT that project (checked per mapping)
  work_tracker:write   (delegable) import tickets as work items and start work from one; the
                       start also needs workflow_run:start, checked by the handler

A CONNECTION IS A PROJECT'S ROW (``work_tracker_providers.id``): a mapping onto another BOSS
project fans out to a mirror row there (see ticket_intake), so every id here is confined to its
project like any other object. Errors are typed: ``{"detail": {"error", "message"}}`` with
``auth_failed`` (424), ``not_found`` (404), ``rate_limited`` (429), ``host_not_allowed`` /
``capability_not_supported`` / ``invalid_ref`` / ``invalid_settings`` (422), ``conflict`` (409),
``upstream_error`` (502).
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.connectors.tickets import STATUS_CATEGORIES, TICKET_TYPES, TicketRef
from boss_engine.identity import P, Scope, permit
from boss_engine.services import ticket_intake as intake
from boss_engine.services import ticket_reach as reach

from ..db import begin, get_engine
from ..request_bodies import TicketSystemUpdateBody

router = APIRouter(tags=["ticket-systems"])


# ---- bodies ---------------------------------------------------------------------------------

class TicketConnectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=40)
    base_url: str = Field(default="", max_length=500)
    fields: dict[str, Any] = Field(default_factory=dict, description="The connector's non-secret "
                                   "auth fields (catalog `auth_fields`), e.g. email, project_key.")
    secrets: dict[str, str] = Field(default_factory=dict, description="Write-only: the token. "
                                    "Tested first, then stored in the secret backend; never "
                                    "returned (the response carries last4 and a fingerprint).")
    settings: Optional[dict[str, Any]] = Field(default=None, description="Optional initial "
                                               "settings, as PATCH takes them.")
    actor: Optional[str] = None


class TicketActorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: Optional[str] = None


class TicketImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=300, description="A key (KAN-12) or the ticket's URL.")
    with_children: bool = False


class TicketImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: A connection of THIS project (a body id is confined to the project). For an org-level
    #: connection added from another project, name its ``provider`` instead (ticket_reach).
    connection_id: Optional[str] = Field(default=None, min_length=1, max_length=200)
    provider: Optional[str] = Field(default=None, min_length=1, max_length=40,
                                    description="The ticket system (jira, plane, ...) when the "
                                                "connection was added from another project")
    items: list[TicketImportItem] = Field(min_length=1, max_length=50)
    actor: Optional[str] = None


class TicketStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: Optional[str] = Field(default=None, max_length=200)
    workflow_key: Optional[str] = Field(default=None, max_length=120, description="Default: from "
                                        "the ticket type — epic → major_feature, story/task → "
                                        "minor_feature, bug → fast_fix.")
    start_anyway: Optional[list[str]] = None
    accept: Optional[list[str]] = None
    dedupe_key: Optional[str] = Field(default=None, max_length=200)
    actor: Optional[str] = None
    #: THE PROFILE THE PERSON PICKED (BOSSAPP-1334): lean | balanced | strict, carried in the run
    #: input to the build step, as New work's own start does. Empty: the project's default.
    profile: Optional[str] = Field(default=None, max_length=20)
    #: The quality bar for this run (prototype | standard | production); checked by the start
    #: door (below the project's bar needs settings:update).
    quality_bar: Optional[str] = Field(default=None, max_length=20)


# ---- helpers --------------------------------------------------------------------------------

def _settings():
    from boss_engine.config import get_settings

    return get_settings()


def _engine():
    return get_engine()


def _refuse(error: BaseException, row: Any = None) -> HTTPException:
    typed = intake.explain(error, label=intake.label_of(row) if row else "the ticket system")
    return HTTPException(status_code=typed.status, detail=_with_can_manage(typed.body()))


def _may_manage(project_id: str) -> bool:
    """May the caller manage integrations in ``project_id`` (a connection's home)? Decides
    whether the console offers "Share it" or "Ask an owner". Not enforced (legacy mode): yes,
    as the manage routes themselves would allow it."""
    from boss_engine.identity import viewer

    said = viewer.may(project_id, P.INTEGRATION_MANAGE.value)
    return True if said is None else bool(said)


def _with_can_manage(body: dict) -> dict:
    """A ``not_shared`` refusal says whether the caller may share it themselves."""
    if body.get("error") == "not_shared":
        # A home the caller cannot read is unnamed (""): they cannot manage it either.
        home = str(body.get("home_project") or "")
        body["can_manage"] = bool(home) and _may_manage(home)
    return body


def _person() -> Optional[str]:
    """The signed-in person (usr_...), whose own ticket-system sign-in a call may carry."""
    from .. import identity_guard

    ctx = identity_guard.REQUEST_IDENTITY.get()
    principal = getattr(ctx, "principal", None)
    kind = getattr(getattr(principal, "kind", None), "value", None)
    return str(principal.id) if principal is not None and kind == "user" else None


def _reader(connection, project_id: str) -> None:
    from apps.api.app.main import require_project_reader

    require_project_reader(connection, project_id)


def _manager(connection, project_id: str, actor: Optional[str]) -> str:
    from apps.api.app.main import require_project_write_actor

    return require_project_write_actor(connection, project_id, actor, "integration_manage")


def _writer(connection, project_id: str, actor: Optional[str]) -> str:
    from apps.api.app.main import require_project_write_actor

    return require_project_write_actor(connection, project_id, actor, "task_create")


def _also(permission: str, project_id: str, label: str) -> None:
    from .identity_access import require_permission

    require_permission(None, permission, project_id, label=label)


def _row(connection, connection_id: str) -> dict:
    try:
        return intake.get_row(connection, connection_id)
    except intake.TicketApiError as error:
        raise _refuse(error) from None


def _call(row: dict, fn):
    try:
        return fn()
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001 — every connector failure is a typed refusal
        raise _refuse(error, row) from None


# ---- §1 connections -------------------------------------------------------------------------

@router.get("/v1/ticket-systems/catalog")
@permit(P.INTEGRATION_READ, scope=Scope.org())
def ticket_system_catalog() -> dict:
    """The connectors BOSS has: label, icon, auth fields, capabilities."""
    return {"items": intake.catalog()}


@router.get("/v1/ticket-systems")
@permit(P.INTEGRATION_READ, scope=Scope.project(query="project_id"))
def list_ticket_systems(project_id: str,
                        scope: str = Query("all", pattern="^(all|project)$")) -> dict:
    """The project's connections, each with its status, mappings and settings: its own, then
    (``scope=all``, the default) every org-level connection made from another project of the
    org, marked ``reach: "org"`` with its ``home_project`` — connected once, usable everywhere."""
    with begin(_engine()) as connection:
        _reader(connection, project_id)
        listed = intake.list_connections(connection, project_id, scope=scope)
        name = reach.project_name(connection, project_id)
    for view in listed:
        home = (view.get("home_project") or {}).get("id") if view.get("home_project") \
            else view.get("project_id")
        view["can_manage"] = _may_manage(str(home)) if home else False
    return {"project_id": project_id, "project_name": name, "scope": scope, "connections": listed}


@router.get("/v1/ticket-systems/org")
@permit(P.INTEGRATION_READ, scope=Scope.project(query="project_id"))
def list_org_ticket_systems(project_id: str) -> dict:
    """Setup › Ticket systems › All (operator, 2026-11-15: "show the jira irrespective of the
    project … this is the global setting"): EVERY ticket-system connection of the org of
    ``project_id``, whatever project it was added from — provider, site, the account BOSS acts as
    (whose token), shared or not, mappings, status, its home project and that project's owners —
    each with ``usable_here`` (for the project filter) and ``can_manage`` (integration:manage at
    its home: share, settings, test, disconnect). Anyone who may read this project's ticket
    systems may see the org's list; never a token, and the token's last4, fingerprint and OAuth
    app only to those who manage the connection. A home project the caller cannot read stays
    hidden: "another project", the org's Owners, no account, no mappings onto it, no counts
    (ticket_intake.org_view)."""
    with begin(_engine()) as connection:
        _reader(connection, project_id)
        listed = intake.list_org_connections(connection, project_id)
    for view in listed:
        view["can_manage"] = bool(view["project_id"]) and _may_manage(str(view["project_id"]))
        if not view["can_manage"]:
            for secretish in ("last4", "fingerprint", "oauth_app"):
                view[secretish] = None
    return {"project_id": project_id, "connections": listed}


@router.post("/v1/ticket-systems", status_code=201)
@permit(P.INTEGRATION_MANAGE, scope=Scope.project(body="project_id"))
def connect_ticket_system(payload: TicketConnectBody) -> dict:
    """Connect a ticket system: TEST FIRST (nothing is stored when the test fails), then the
    token goes to the secret backend and the row keeps its reference. Reconnecting without a
    token keeps the stored one."""
    settings = _settings()
    try:
        adapter, config, token = intake.prepare(payload.provider, base_url=payload.base_url,
                                                fields=payload.fields, secrets=payload.secrets)
    except intake.TicketApiError as error:
        raise _refuse(error) from None
    with begin(_engine()) as connection:
        actor = _manager(connection, payload.project_id, payload.actor)
        if not token:
            existing = [r for r in intake.project_rows(connection, payload.project_id,
                                                       include_disconnected=True)
                        if r["provider_key"] == adapter.provider_key
                        and r["configuration"].get("secret_ref_id")]
            if existing:
                if not intake.keep_stored_token_for(adapter, existing[0]["configuration"],
                                                    config):
                    raise _refuse(intake.TicketApiError(
                        "invalid_request", "A stored token is only sent to the site it was "
                        f"saved for. Paste the {adapter.manifest.label} token for the new site."))
                token = intake.stored_token(connection, settings, existing[0])
    if not token:
        raise _refuse(intake.TicketApiError("invalid_request", f"{adapter.manifest.label} needs "
                                                               "its token to connect."))
    try:
        outcome = intake.run_test(adapter, {**config, "api_token": token})
    except intake.TicketApiError as error:
        raise _refuse(error) from None
    with begin(_engine()) as connection:
        row = intake.store(connection, settings, project_id=payload.project_id, adapter=adapter,
                           configuration=config, token=token, outcome=outcome, actor=actor)
        if payload.settings:
            try:
                merged = intake.merge_settings(row["configuration"], payload.settings)
            except intake.TicketApiError as error:
                raise _refuse(error) from None
            intake.update_settings_row(connection, row["id"], merged)
            row = intake.get_row(connection, row["id"])
            intake.sync_mirrors(connection, settings, row, actor=actor,
                                may_manage=lambda p: _also("integration:manage", p,
                                                           "ticket_mapping"))
    keys, keys_error = _refresh_keys(row["id"])
    with begin(_engine()) as connection:
        out = intake.serialize(connection, intake.get_row(connection, row["id"]))
    return {"connection": out, "test": _test_view(outcome, adapter),
            **({"project_keys_error": keys_error} if keys_error else {})}


def _refresh_keys(connection_id: str) -> tuple[list[str], Optional[dict]]:
    """Plane bare keys need the system's project keys: filled from list_projects on connect and
    test. Best effort — a connection that cannot list projects is still connected."""
    try:
        with begin(_engine()) as connection:
            row = intake.get_row(connection, connection_id)
            return intake.refresh_project_keys(connection, row, person_id=_person()), None
    except Exception as error:  # noqa: BLE001
        return [], intake.explain(error).body()


def _test_view(outcome: dict, adapter: Any) -> dict:
    return {"ok": bool(outcome.get("ok")), "account": outcome.get("account"),
            "message": outcome.get("message"),
            "capabilities": dict(adapter.ticket_capabilities)}


@router.post("/v1/ticket-systems/{connection_id}/test")
@permit(P.INTEGRATION_MANAGE, scope=Scope.of("work_tracker_provider", path="connection_id"))
def test_ticket_system(connection_id: str, payload: Optional[TicketActorBody] = None) -> dict:
    """Re-test: who BOSS is there, and what it can do. Refreshes the known project keys."""
    with begin(_engine()) as connection:
        row = _row(connection, connection_id)
        actor = _manager(connection, row["project_id"], (payload or TicketActorBody()).actor)
        adapter = intake.adapter_for(str(row["provider_key"]))
        conn = _call(row, lambda: intake.ticket_connection(connection, row, person_id=_person()))
        config = _call(row, conn.resolved_configuration)
    try:
        outcome = intake.run_test(adapter, config)
    except intake.TicketApiError as error:
        raise _refuse(error, row) from None
    del config  # the token was for that one call
    keys, keys_error = _refresh_keys(connection_id)
    with begin(_engine()) as connection:
        from sqlalchemy import text

        if outcome.get("account"):
            connection.execute(text(
                "UPDATE work_tracker_providers SET configuration = configuration || "
                "jsonb_build_object('acts_as', CAST(:a AS TEXT)), updated_at = now() "
                "WHERE id = :i"), {"a": str(outcome["account"]), "i": connection_id})
        from boss_engine.services.core import emit_event

        emit_event(connection, row["project_id"], "ticket_system.tested", actor,
                   "work_tracker_provider", connection_id, {"ok": True})
        out = intake.serialize(connection, intake.get_row(connection, connection_id))
    return {"connection": out, "test": {**_test_view(outcome, adapter), "project_keys": keys},
            **({"project_keys_error": keys_error} if keys_error else {})}


@router.patch("/v1/ticket-systems/{connection_id}")
@permit(P.INTEGRATION_MANAGE, scope=Scope.of("work_tracker_provider", path="connection_id"))
def update_ticket_system(connection_id: str,
                         payload: TicketSystemUpdateBody = Body(..., description=(
                             "Any of: mappings [{external_project, boss_project_id, default}], "
                             "write_back {comment, transition, link_pr}, status_map {todo, "
                             "doing, review, done}, pickup {label, mode: ask|auto_start}, "
                             "inbound {mode: webhook|poll|off, poll_minutes}, oauth_app "
                             "{client_id, client_secret} (write-only secret). Merged with what "
                             "is stored."))) -> dict:
    """Change settings. Only what is named changes. A mapping onto another BOSS project needs
    integration:manage there too, and gives that project a mirror of this connection."""
    payload = payload.payload()  # the dict it always read (documented fields)
    body = dict(payload or {})
    actor_claim = body.pop("actor", None)
    oauth_app = body.pop("oauth_app", None)
    settings = _settings()
    with begin(_engine()) as connection:
        row = _row(connection, connection_id)
        actor = _manager(connection, row["project_id"], actor_claim)
        home_id = row["configuration"].get("mirror_of")
        if home_id:
            raise _refuse(intake.TicketApiError(
                "conflict", "This connection is managed from the project it was connected in. "
                            "Change its settings there.", status=409,
                managed_from=str(home_id)), row)
        try:
            if oauth_app is not None:
                # Settings › Client ID / Client secret (setup guide Part 2): the connection's own
                # OAuth app for "Connect with Atlassian". The secret goes to the secret backend.
                intake.set_oauth_app(connection, settings, row, oauth_app, actor=actor)
                row = intake.get_row(connection, connection_id)
            merged = intake.merge_settings(row["configuration"], body)
            if "mappings" in body:
                # Never drop a mapping the caller could not see, and leave none without the
                # right to manage the project it leaves (the Settings drawer saves the whole list).
                merged["mappings"] = intake.guard_mappings(
                    intake._stored_settings(row["configuration"]).get("mappings") or [],
                    merged.get("mappings") or [], may_see=reach.may_see_project,
                    may_manage=lambda p: _also("integration:manage", p, "ticket_mapping"))
            stored = {(str(m.get("external_project") or "").upper(), str(m.get("boss_project_id") or ""))
                      for m in intake._stored_settings(row["configuration"]).get("mappings") or []}
            for mapping in merged.get("mappings") or []:
                # A NEW mapping onto another project needs integration:manage there; one that
                # was already stored (kept as it was) does not.
                if mapping["boss_project_id"] != row["project_id"] and \
                        (mapping["external_project"].upper(), mapping["boss_project_id"]) not in stored:
                    _also("integration:manage", mapping["boss_project_id"], "ticket_mapping")
            intake.update_settings_row(connection, connection_id, merged)
            row = intake.get_row(connection, connection_id)
            mirrors = intake.sync_mirrors(
                connection, settings, row, actor=actor,
                may_manage=lambda p: _also("integration:manage", p, "ticket_mapping"))
        except intake.TicketApiError as error:
            raise _refuse(error, row) from None
        from boss_engine.services.core import emit_event

        emit_event(connection, row["project_id"], "ticket_system.settings_changed", actor,
                   "work_tracker_provider", connection_id,
                   {"changed": sorted(body) + (["oauth_app"] if oauth_app is not None else [])})
        return {"connection": intake.serialize(connection, intake.get_row(connection,
                                                                          connection_id)),
                "mirrors": mirrors}


@router.delete("/v1/ticket-systems/{connection_id}")
@permit(P.INTEGRATION_MANAGE, scope=Scope.of("work_tracker_provider", path="connection_id"))
def disconnect_ticket_system(connection_id: str, actor: Optional[str] = None) -> dict:
    """Disconnect. Work items keep their bindings, with sync paused."""
    with begin(_engine()) as connection:
        row = _row(connection, connection_id)
        who = _manager(connection, row["project_id"], actor)
        done = intake.disconnect(connection, row, who)
        return {"connection": intake.serialize(connection, intake.get_row(connection,
                                                                          connection_id)),
                **done}


# ---- §2 browse and read ---------------------------------------------------------------------

def _browse(connection_id: str, fn):
    """Run one read against the connection (inside a short transaction: the credential resolves
    server-side) and mark the tickets BOSS already has."""
    with begin(_engine()) as connection:
        row = _row(connection, connection_id)
        _reader(connection, row["project_id"])
        adapter = intake.adapter_for(str(row["provider_key"]))
        conn = _call(row, lambda: intake.ticket_connection(connection, row, person_id=_person()))
        found = _call(row, lambda: fn(adapter, conn))
        marks = intake.in_boss_map(connection, intake.family_ids(connection, row))
        return row, found, marks


@router.get("/v1/ticket-systems/{connection_id}/projects")
@permit(P.INTEGRATION_READ, scope=Scope.of("work_tracker_provider", path="connection_id"))
def ticket_system_projects(connection_id: str, q: Optional[str] = None) -> dict:
    row, found, _ = _browse(connection_id, lambda a, c: a.list_projects(c, q or None))
    return {"connection_id": connection_id, "projects": [
        {"key": p.key, "name": p.name, "id": p.id, "url": p.url, "open_count": p.open_count,
         "epic_count": p.epic_count} for p in found]}


@router.get("/v1/ticket-systems/{connection_id}/projects/{project_key}/epics")
@permit(P.INTEGRATION_READ, scope=Scope.of("work_tracker_provider", path="connection_id"))
def ticket_system_epics(connection_id: str, project_key: str) -> dict:
    row, found, marks = _browse(connection_id, lambda a, c: a.list_epics(c, project_key))
    return {"connection_id": connection_id, "project": project_key,
            "tickets": intake.mark(found, marks)}


@router.get("/v1/ticket-systems/{connection_id}/projects/{project_key}/unparented")
@permit(P.INTEGRATION_READ, scope=Scope.of("work_tracker_provider", path="connection_id"))
def ticket_system_unparented(connection_id: str, project_key: str) -> dict:
    row, found, marks = _browse(connection_id, lambda a, c: a.list_unparented(c, project_key))
    return {"connection_id": connection_id, "project": project_key,
            "tickets": intake.mark(found, marks)}


@router.get("/v1/ticket-systems/{connection_id}/tickets/{key}")
@permit(P.INTEGRATION_READ, scope=Scope.of("work_tracker_provider", path="connection_id"))
def ticket_system_ticket(connection_id: str, key: str) -> dict:
    row, found, marks = _browse(connection_id, lambda a, c: [a.get_ticket(c, key)])
    return {"connection_id": connection_id, "ticket": intake.mark(found, marks, full=True)[0]}


@router.get("/v1/ticket-systems/{connection_id}/tickets/{key}/children")
@permit(P.INTEGRATION_READ, scope=Scope.of("work_tracker_provider", path="connection_id"))
def ticket_system_children(connection_id: str, key: str) -> dict:
    row, found, marks = _browse(connection_id, lambda a, c: a.list_children(c, key))
    return {"connection_id": connection_id, "parent": key, "tickets": intake.mark(found, marks)}


@router.get("/v1/ticket-systems/{connection_id}/search")
@permit(P.INTEGRATION_READ, scope=Scope.of("work_tracker_provider", path="connection_id"))
def ticket_system_search(connection_id: str, q: str = "", project: Optional[str] = None,
                         status: Optional[str] = None, type: Optional[str] = None,
                         assignee: Optional[str] = None,
                         limit: int = Query(50, ge=1, le=200)) -> dict:
    """Search. ``status`` is a category (todo, doing, review, done) or ``open``; ``type`` one of
    bug, story, task, epic. Only these filters reach the connector (never raw query text)."""
    filters: dict[str, Any] = {}
    if status:
        if status == "open":
            filters["open_only"] = True
        elif status in STATUS_CATEGORIES:
            filters["status_category"] = status
        else:
            raise _refuse(intake.TicketApiError("invalid_request", "status is todo, doing, "
                                                                   "review, done or open."))
    if type:
        if type not in TICKET_TYPES or type == "other":
            raise _refuse(intake.TicketApiError("invalid_request", "type is bug, story, task or "
                                                                   "epic."))
        filters["type"] = type
    if assignee:
        filters["assignee"] = assignee[:200]
    row, found, marks = _browse(connection_id, lambda a, c: a.search(
        c, q[:500], project or None, filters, limit=limit))
    return {"connection_id": connection_id, "tickets": intake.mark(found, marks)}


@router.get("/v1/tickets/resolve")
@permit(P.INTEGRATION_READ, scope=Scope.project(query="project_id"))
def resolve_tickets(project_id: str, text: str = Query(..., max_length=20_000)) -> dict:
    """Ticket keys and links in any text, across the project's connections → previews. A key is
    recognised only for a project a connection knows (``UTF-8`` is never a ticket)."""
    with begin(_engine()) as connection:
        _reader(connection, project_id)
        try:
            resolved = intake.resolve_text(connection, project_id, text, person_id=_person())
        except intake.TicketApiError as error:
            raise _refuse(error) from None
    resolved["errors"] = [_with_can_manage(dict(e)) for e in resolved.get("errors") or []]
    return {"project_id": project_id, **resolved}


# ---- §3 import and start --------------------------------------------------------------------

@router.post("/v1/projects/{project_id}/tickets/import")
@permit(P.WORK_TRACKER_WRITE, scope=Scope.project(path="project_id"))
def import_tickets(project_id: str, payload: TicketImportBody) -> dict:
    """Tickets → work items + bindings, status Ready (``todo``). An epic ``with_children`` brings
    its children as items under it. A ticket already in BOSS is not imported again."""
    settings = _settings()
    with begin(_engine()) as connection:
        actor = _writer(connection, project_id, payload.actor)
        try:
            # Its own connection, or an org-level one homed in another project (ticket_reach).
            row = _import_row(connection, project_id, payload)
        except intake.TicketApiError as error:
            raise _refuse(error) from None
        items = _call(row, lambda: intake.read_for_import(connection, row, payload.items,
                                                          person_id=_person(),
                                                          project_id=project_id, reader=actor))
    with begin(_engine()) as connection:
        try:
            here = reach.project_row_for(
                connection, settings, project_id, row, actor=actor,
                may_manage=lambda p: _also("integration:manage", p, "ticket_import_link"))
        except intake.TicketApiError as error:
            raise _refuse(error, row) from None
        done = intake.import_tickets(connection, settings, project_id=project_id, row=here,
                                     items=items, actor=actor)
    return {"project_id": project_id, "connection_id": here["id"], **done}


def _import_row(connection, project_id: str, payload: TicketImportBody) -> dict:
    if payload.connection_id:
        return reach.reachable_row(connection, project_id, payload.connection_id)
    from boss_engine.services import ticket_sync

    wanted = str(payload.provider or "").strip().lower()
    if not wanted:
        raise intake.TicketApiError("invalid_request", "Name the connection (connection_id) or "
                                                       "the ticket system (provider).")
    row = ticket_sync._intake_row(connection, project_id, provider=wanted)
    if row is None:
        why = reach.nothing_reachable(connection, project_id, provider=wanted)
        if why["error"] == "not_shared":
            raise intake.TicketApiError("not_shared", why["message"], status=403)
        raise intake.TicketApiError("not_found", f"No connected {intake.label_of(wanted)} is "
                                                 "reachable from this project.", status=404)
    return row


@router.get("/v1/projects/{project_id}/tickets/waiting")
@permit(P.INTEGRATION_READ, scope=Scope.project(path="project_id"))
def waiting_tickets(project_id: str, limit: int = Query(50, ge=1, le=200)) -> dict:
    """The pick-up inbox: open tickets with the connection's pickup label, not yet in BOSS."""
    with begin(_engine()) as connection:
        _reader(connection, project_id)
        return intake.waiting(connection, project_id, person_id=_person(), limit=limit)


@router.post("/v1/work-items/{work_item_id}/start-from-ticket")
@permit(P.WORK_TRACKER_WRITE, scope=Scope.of("work_item", path="work_item_id"))
def start_from_ticket(work_item_id: str, payload: Optional[TicketStartBody] = None) -> dict:
    """Start the work an imported ticket became, on the workflow its type calls for (or the one
    named). The ticket is read fresh from its system, so the run starts from what it says NOW,
    and it travels as ``input.ticket``. Also needs workflow_run:start.

    (Not ``POST /v1/work-items/{id}/start``: that route already exists — a policy-aware start by
    workflow version, permission work_item:manage — and keeps its contract.)"""
    from sqlalchemy import text

    from apps.api.app.main import start_delivery_workflow
    from apps.api.app.request_bodies import WorkflowStartBody
    from boss_engine.services.project_experience.new_work import chosen_profile

    body = payload or TicketStartBody()
    try:
        picked_profile = chosen_profile(body.profile)
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"error": "bad_profile",
                                                     "message": str(error)}) from None
    with begin(_engine()) as connection:
        item = connection.execute(text(
            "SELECT id, project_id, title FROM work_items WHERE id = :i"),
            {"i": work_item_id}).mappings().first()
        if item is None or (body.project_id and item["project_id"] != body.project_id):
            raise HTTPException(status_code=404, detail={"error": "not_found",
                                                         "message": "No such work item."})
        project_id = str(item["project_id"])
        actor = _writer(connection, project_id, body.actor)
        _also("workflow_run:start", project_id, "ticket_start")
        binding = intake.binding_of_item(connection, project_id, work_item_id)
        if binding is None:
            raise HTTPException(status_code=409, detail={
                "error": "conflict", "message": "This work item did not come from a ticket."})
        row = _row(connection, str(binding["provider_id"]))
        ref = TicketRef(str(row["provider_key"]), key=binding.get("external_key"),
                        id=binding.get("external_issue_id"), url=binding.get("external_url"))
        try:
            ticket = intake.fetch(connection, row, ref, person_id=_person())
        except intake.TicketApiError as error:
            raise _refuse(error, row) from None
        try:
            plan = intake.start_plan(connection, row, ticket, project_id=project_id,
                                     work_item_id=work_item_id, workflow_key=body.workflow_key)
        except intake.TicketApiError as error:
            raise _refuse(error, row) from None
        info, wanted, note = plan["ticket"], plan["workflow_key"], plan["note"]
    run_input = dict(plan["input"])
    if picked_profile:
        run_input["profile"] = picked_profile
    if (body.quality_bar or "").strip():
        run_input["quality_bar"] = body.quality_bar.strip().lower()
    start: dict[str, Any] = {"project_id": project_id, "workflow_key": wanted,
                             "input": run_input, "actor": actor}
    for name in ("start_anyway", "accept", "dedupe_key"):
        if getattr(body, name):
            start[name] = getattr(body, name)
    started = start_delivery_workflow(WorkflowStartBody(**start), ticket=info)
    return {"work_item_id": work_item_id, "workflow_key": wanted, "ticket": {
        k: info[k] for k in ("provider", "connection_id", "key", "url", "title", "type",
                             "untrusted")},
        **({"note": note} if note else {}), **started}
