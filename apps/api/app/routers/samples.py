"""SAMPLE PROJECTS, SET UP FROM THE CONSOLE (BOSSAPP-1592; services/sample_projects.py).

GET  /v1/samples                                  the gallery: every sample, the org's project for it
POST /v1/samples/{key}/setup                      set it up: rows run on the server (job)
GET  /v1/samples/{key}/setup                      the setup's rows (live, or read from what exists)
POST /v1/samples/{key}/setup/rows/{row}/retry     a row's fix: retry | port | connect | skip | standin
GET  /v1/samples/{key}/try                        the Done screen: partner files, gateway, approvers
POST /v1/samples/{key}/reset                      Reset to start: repo and stand-in files as shipped

Try it starts a run through the one start door: POST /v1/delivery-workflows/start with
`sample_input` (partner-bad | partner-corrected | partner-unsafe).

Setting up needs project:create (a step-up, as New project); each row then checks its own
permission at the new project through the same PDP as its route (repository:manage,
workflow:install, deployment_target:manage + deployment:production, approval_rule:manage). A row
the person may not do is marked "Owner sets this" and the setup finishes.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.config import get_settings
from boss_engine.db import begin, get_engine
from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["projects"])
_settings = get_settings()
_engine = get_engine(_settings)

_KEY = r"^[a-z0-9][a-z0-9-]{0,40}$"


class GatewayChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str = Field(default="standin", pattern=r"^(standin|connect|none)$")
    base_url: Optional[str] = Field(default=None, max_length=500)
    reload_path: Optional[str] = Field(default=None, max_length=200)
    health_path: Optional[str] = Field(default=None, max_length=200)
    directory: Optional[str] = Field(default=None, max_length=500)
    #: A verified Fleet host the folder is on (none: a folder on the install machine).
    host_id: Optional[str] = Field(default=None, max_length=120)
    ports: Optional[dict[str, int]] = None


class SetupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: A key the console chooses so it can read the rows before this answers (in memory, per org).
    setup_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{6,64}$")
    gateway: Optional[GatewayChoice] = None
    #: The org's vacant CEO/CAO approval seats: "me" names the person (the default), "keep"
    #: leaves every seat as it is (an org-wide change the person may decline).
    approvers: Optional[str] = Field(default=None, pattern=r"^(me|keep)$")
    #: The project open now: the org's "BOSS samples" switch is read through it.
    project_id: Optional[str] = Field(default=None, max_length=120)
    #: Answer when the setup is done (the onboarding journey, a script); the console polls.
    wait: bool = False
    #: A pre-identity install's caller (ignored under identity: the signed-in person acts).
    actor: Optional[str] = Field(default=None, max_length=120)


class RetryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: str = Field(default="retry", pattern=r"^(retry|port|connect|skip|standin)$")
    #: A stand-in's port: BOSS's own range only.
    port: Optional[int] = Field(default=None, ge=18000, le=18999)
    gateway: Optional[GatewayChoice] = None
    wait: bool = False
    actor: Optional[str] = Field(default=None, max_length=120)


class ResetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: Optional[str] = Field(default=None, max_length=120)


def _refused(error: Exception) -> JSONResponse:
    body = error.body() if hasattr(error, "body") else {"error": "refused", "message": str(error)}
    return JSONResponse(body, status_code=int(getattr(error, "status", 422) or 422))


def _context(request: Request, legacy_actor: Optional[str] = None,
             project_id: Optional[str] = None):
    from apps.api.app import identity_guard
    from apps.api.app.routers.identity_access import require_permission
    from boss_engine.services.sample_projects import Context

    ctx = identity_guard.request_auth(request)
    if ctx is not None:
        actor, principal, org = identity_guard.actor_for(ctx), str(ctx.principal.id), str(ctx.principal.org_id)
    else:
        actor, principal, org = (legacy_actor or "operator"), None, str(_settings.default_org_id)

    def check(permission: str, project_id: Optional[str]) -> None:
        require_permission(None, permission, project_id, label="sample setup")

    return Context(settings=_settings, engine=_engine, auth=ctx, actor=actor,
                   principal_id=principal, org_id=org, check=check, project_id=project_id)


def _key_ok(key: str) -> None:
    import re

    from boss_engine.services.sample_projects import SampleError

    if not re.fullmatch(_KEY, key or ""):
        raise SampleError(404, "unknown_sample", "BOSS has no such sample.")


@router.get("/v1/samples")
@permit(P.TEMPLATE_READ, scope=Scope.org())
def list_samples(request: Request, project_id: Optional[str] = None) -> Any:
    """`project_id`: the project open now, through which the org's "BOSS samples" switch is
    read (only a project of the caller's own organization counts)."""
    from boss_engine.services import sample_projects

    ctx = _context(request, project_id=project_id)
    with begin(_engine) as connection:
        listed = sample_projects.catalogue(connection, _settings, ctx.org_id, ctx.project_id)
    # A sample project the caller may not read is not described to them.
    for item in listed["items"]:
        have = item.get("existing")
        if have and not sample_projects._holds(ctx, P.PROJECT_READ.value, have["project_id"]) \
                and ctx.auth is not None:  # noqa: SLF001
            item["existing"], item["setup"] = None, None
    return listed


@router.get("/v1/samples/{sample_key}/connect-options")
@permit(P.TEMPLATE_READ, scope=Scope.org())
def sample_connect_options(sample_key: str, request: Request, project_id: Optional[str] = None,
                           base_url: Optional[str] = None, reload_path: Optional[str] = None,
                           health_path: Optional[str] = None, directory: Optional[str] = None,
                           host_id: Optional[str] = None) -> Any:
    """Connect your gateway, before anything is saved: the folders and Fleet hosts the tenant
    files may go to, and — given a base URL and reload path — whether BOSS may call that reload
    URL, with the exact .env line when it may not. Reads only; probes nothing.

    `project_id` is the SAMPLE project being set up (none before it exists). Everything here —
    deploy roots, host addresses, the plan — is for a person who holds deployment_target:manage
    there (org-wide before the project exists); anyone else is refused 403."""
    from boss_engine.services import sample_projects

    try:
        _key_ok(sample_key)
        sample_projects.get(sample_key)
        ctx = _context(request, project_id=project_id)
        with begin(_engine) as connection:
            if project_id:
                found = sample_projects.existing_project(connection, ctx.org_id, sample_key)
                if found is None or found["project_id"] != project_id:
                    raise sample_projects.SampleError(
                        422, "not_this_sample", "project_id is this sample's own project.")
            out = sample_projects.connect_options(connection, _settings, ctx, ctx.project_id,
                                                  method=request.method)
            if base_url:
                out["plan"] = sample_projects.connect_plan(connection, _settings, ctx.project_id, {
                    "base_url": base_url[:500], "reload_path": (reload_path or "")[:200],
                    "health_path": (health_path or "")[:200], "directory": (directory or "")[:500],
                    "host_id": (host_id or "")[:120]})
        return out
    except sample_projects.SampleError as error:
        return _refused(error)


@router.post("/v1/samples/{sample_key}/setup")
@permit(P.PROJECT_CREATE, scope=Scope.org())
def setup_sample(sample_key: str, request: Request, payload: SetupBody) -> Any:
    from boss_engine.services import sample_projects

    try:
        _key_ok(sample_key)
        ctx = _context(request, payload.actor, payload.project_id)
        options: dict[str, Any] = (
            {"gateway": payload.gateway.model_dump(exclude_none=True)} if payload.gateway else {})
        if payload.approvers:
            options["approvers"] = payload.approvers
        return sample_projects.start_setup(ctx, sample_key, job_id=payload.setup_id,
                                           options=options, wait=payload.wait)
    except sample_projects.SampleError as error:
        return _refused(error)


@router.get("/v1/samples/{sample_key}/setup")
@permit(P.TEMPLATE_READ, scope=Scope.org())
def sample_setup_status(sample_key: str, request: Request) -> Any:
    from boss_engine.services import sample_projects

    try:
        _key_ok(sample_key)
        sample_projects.get(sample_key)
        ctx = _context(request)
        with begin(_engine) as connection:
            view = sample_projects.setup_view(connection, _settings, ctx.org_id, sample_key)
        if view is None:
            raise sample_projects.SampleError(404, "not_set_up", "This sample is not set up yet.")
        if view.get("project_id"):
            ctx.check(P.PROJECT_READ.value, view["project_id"])
        return view
    except sample_projects.SampleError as error:
        return _refused(error)


@router.post("/v1/samples/{sample_key}/setup/rows/{row_key}/retry")
@permit(P.PROJECT_CREATE, scope=Scope.org())
def retry_sample_row(sample_key: str, row_key: str, request: Request, payload: RetryBody) -> Any:
    from boss_engine.services import sample_projects

    try:
        _key_ok(sample_key)
        ctx = _context(request, payload.actor)
        connect = payload.gateway.model_dump(exclude_none=True) if payload.gateway else None
        return sample_projects.retry_row(ctx, sample_key, row_key, choice=payload.choice,
                                         port=payload.port, connect=connect, wait=payload.wait)
    except sample_projects.SampleError as error:
        return _refused(error)


@router.get("/v1/samples/{sample_key}/try")
@permit(P.TEMPLATE_READ, scope=Scope.org())
def sample_try(sample_key: str, request: Request) -> Any:
    from boss_engine.services import sample_projects

    try:
        _key_ok(sample_key)
        ctx = _context(request)
        with begin(_engine) as connection:
            found = sample_projects.existing_project(connection, ctx.org_id, sample_key)
            if found is not None:
                ctx.check(P.PROJECT_READ.value, found["project_id"])
            return sample_projects.try_view(connection, _settings, ctx.org_id, ctx.principal_id,
                                            sample_key)
    except sample_projects.SampleError as error:
        return _refused(error)


@router.post("/v1/samples/{sample_key}/reset")
@permit(P.PROJECT_CREATE, scope=Scope.org())
def reset_sample(sample_key: str, request: Request, payload: ResetBody) -> Any:
    from boss_engine.services import sample_projects

    try:
        _key_ok(sample_key)
        return sample_projects.reset(_context(request, payload.actor), sample_key)
    except sample_projects.SampleError as error:
        return _refused(error)
