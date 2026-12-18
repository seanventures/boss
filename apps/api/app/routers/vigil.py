"""Operation Vigil's API, /v1/vigil (BOSSAPP-1675, S1 foundation; epic BOSSAPP-1670).

  regions     GET/POST /regions, PATCH/DELETE /regions/{key}, POST /regions/discover,
              POST /regions/resolve (a task's selector → regions in run order, with counts)
  groups      GET/POST /groups, PATCH/DELETE /groups/{name}, POST /groups/apply-rules,
              GET /groups/samples (editable sample rules and neutral sample fleets)
  settings    GET /settings (effective + the org's own), PUT /settings, GET /settings/history,
              GET /settings/registry (what every knob means, in words)
  runs        GET /runs (the index), GET /runs/{run_id}, GET /runs/{run_id}/manifest,
              GET /runs/{run_id}/files/{path} (streamed by the API after the permission check:
              no store path, no presigned URL ever reaches the browser),
              PUT /runs/{run_id}/legal-hold (admin, audited)
  store       GET /store/health (write, read back and delete a probe)
  operations  POST /operations-project (the org's repo-less Operations project), GET
              /getting-started (the empty state: project, demo fleet, what is set up), POST
              /demo-fleet (make the project if needed and load the demo fleet, on the worker)
  reports     GET /reports/{run_id}/versions, GET /reports/{run_id}/{fmt}[?version=N]
  S5 agents   POST /runs/{run_id}/problems/{problem_id}/investigate (root cause on demand, on the
              root-cause engine and model from settings), POST .../fix (a BOSS code task on the
              owning repository, the root-cause card as its brief), POST /runs/{run_id}/feedback
              (confirm / not an anomaly / wrong cause: tunes the series, teaches the graph)
  health      GET /health-skills, GET /health-skills/{key} (document + versions), GET
              /health-skills/schema, GET /health-skills/demo, POST /health-skills/draft ("Draft
              with BOSS": the skill-author agent writes it), POST /health-skills/import (a file),
              POST /health-skills/from-repo (skill_sources), POST /health-skills/validate (live
              data, writes nothing). Every way in ends as a diff a person approves.

What the runs hold (metric aggregates, findings, reports, root-cause notes) is read from the
Vigil store, never from Postgres. Every route declares its permission:
  vigil:read         the catalogue, settings and the run INDEX (ids, status, counts, expiry);
  run_content:read   a run's manifest and files (owner, admin, operator; never viewer or auditor);
  vigil:manage       catalogue and settings changes;  vigil:legal_hold  holds (step-up, audited).
Restricted region groups, and a run whose scope includes one (vigil_runs.restricted), also need
vigil:restricted_read, checked in the handler. THAT CHECK HOLDS ONLY WITH IDENTITY ON: a request
with no verified caller (an install running with identity off) is answered as the route's own
permit decided, like every other in-handler permission check (identity/run_content.py).
Stateless: every worker process reads the same database and the same store.
"""
from __future__ import annotations

import mimetypes
import re
from typing import Any, Callable, Optional, Union

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit


class RegionBody(BaseModel):
    #: An IANA timezone name (e.g. Europe/Dublin): detection's local time for seasonality/DST.
    timezone: Optional[str] = None
    key: str
    display_name: Optional[str] = None
    tier: Optional[int] = None
    status: Optional[str] = None
    traffic_weight: Optional[float] = None
    groups: Optional[list[str]] = None
    labels: Optional[dict[str, Any]] = None


class RegionPatch(BaseModel):
    #: An IANA timezone name (e.g. Europe/Dublin): detection's local time for seasonality/DST.
    timezone: Optional[str] = None
    display_name: Optional[str] = None
    tier: Optional[int] = None
    status: Optional[str] = None
    traffic_weight: Optional[float] = None
    groups: Optional[list[str]] = None
    labels: Optional[dict[str, Any]] = None
    manual_fields: Optional[list[str]] = None


class DiscoverBody(BaseModel):
    #: The label's values: strings, or {key, display_name?, labels?}. The sources slice adds
    #: server-side sources (Prometheus/Grafana label_values) behind the same call.
    values: list[Any] = Field(default_factory=list)
    #: Where NEW regions go: {"group": name} | {"holding": true} | {"new_group": name}; by
    #: default a new group "Discovered <date>". Never a catch-all rule the person did not pick.
    into: Optional[dict[str, Any]] = None
    #: Say what would happen (new and known keys, the destination) and write nothing.
    preview: bool = False


class SelectorBody(BaseModel):
    selector: dict[str, Any] = Field(default_factory=dict)


class GroupBody(BaseModel):
    #: An IANA timezone name (e.g. Europe/Dublin): detection's local time for seasonality/DST.
    timezone: Optional[str] = None
    name: str
    tier: Optional[int] = None
    restricted: bool = False
    rule: Optional[dict[str, Any]] = None
    sort: int = 0


class GroupPatch(BaseModel):
    #: An IANA timezone name (e.g. Europe/Dublin): detection's local time for seasonality/DST.
    timezone: Optional[str] = None
    tier: Optional[int] = None
    restricted: Optional[bool] = None
    rule: Optional[dict[str, Any]] = None
    sort: Optional[int] = None


class SettingsBody(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)
    #: The version the editor read; a save over a newer one is refused (409). Required on PUT
    #: (428 without it); not used on create.
    expected_version: Optional[int] = None


class DetectDatasourcesBody(BaseModel):
    server_id: str = Field(min_length=1, max_length=200)
    profile: str = Field(default="grafana_mcp", max_length=128)


class SourcePatchBody(BaseModel):
    """PATCH /sources/{id}: only what is sent changes. ``kind`` may be sent, but only unchanged."""
    name: Optional[str] = None
    kind: Optional[str] = None
    config: Optional[dict[str, Any]] = None
    secret_ref: Optional[str] = None


class SourceBody(BaseModel):
    name: str
    kind: str
    config: dict[str, Any] = Field(default_factory=dict)
    #: A stored secret reference (sr_…); never the credential itself.
    secret_ref: Optional[str] = None


#: The largest dashboard import the API reads (#554 review): a Grafana export is far smaller; a
#: larger body is refused with 413 BEFORE it is parsed (Content-Length, else a bounded read).
MAX_IMPORT_BYTES = 5 * 1024 * 1024


class CappedImportRoute(APIRoute):
    """A route whose body is refused over MAX_IMPORT_BYTES before FastAPI parses it."""

    def get_route_handler(self):  # noqa: ANN201 — Starlette's handler type
        handler = super().get_route_handler()

        async def capped(request: Request):  # noqa: ANN202
            too_big = JSONResponse(status_code=413, content={
                "detail": f"The dashboard is too large to import (over {MAX_IMPORT_BYTES // (1024 * 1024)} MB). "
                          "Export just the dashboard JSON, without its library panels' data."})
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_IMPORT_BYTES:
                return too_big
            chunks: list[bytes] = []
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_IMPORT_BYTES:
                    return too_big
                chunks.append(chunk)
            request._body = b"".join(chunks)  # noqa: SLF001 — Starlette's cached body, read once
            return await handler(request)

        return capped


def _capped_post(router: APIRouter, path: str, **kw: Any):
    """`@router.post` for a route whose body is capped (CappedImportRoute), through add_api_route."""
    def register(fn):  # noqa: ANN001, ANN202
        router.add_api_route(path, fn, methods=["POST"], route_class_override=CappedImportRoute, **kw)
        return fn
    return register


class SignalSetImportBody(BaseModel):
    name: Optional[str] = None
    #: The dashboard JSON (an export or the API envelope), or a Grafana source + URL/uid.
    dashboard: Optional[dict[str, Any]] = None
    source_id: Optional[str] = None
    url: Optional[str] = None
    #: Grafana unified alert rules (an export, the provisioning list or the ruler map); a
    #: Grafana source is also asked for them where its token can read them.
    alert_rules: Optional[Any] = None


class SourceTestBody(BaseModel):
    #: The test window: epoch seconds or ISO date-times; default the hour before now; at most
    #: 24 hours.
    start: Optional[Union[int, float, str]] = None
    end: Optional[Union[int, float, str]] = None


class SignalSetReimportBody(BaseModel):
    dashboard: Optional[dict[str, Any]] = None
    url: Optional[str] = None
    apply: bool = False


class SourceDiscoverBody(BaseModel):
    source_id: str
    label: str = "region"
    match: Optional[str] = None
    exclude: list[str] = Field(default_factory=list)
    into: Optional[dict[str, Any]] = None
    preview: bool = False


class TaskBody(BaseModel):
    definition: dict[str, Any] = Field(default_factory=dict)
    #: The version the editor read; a save over a newer one is refused (409).
    expected_version: Optional[int] = None


class SignalPatch(BaseModel):
    kind: Optional[str] = None
    direction: Optional[str] = None
    #: "control", "data", or null to clear it.
    plane: Optional[str] = None
    #: {sev2, sev3, direction: up|down, persistence: seconds}, or null to clear it.
    threshold: Optional[dict[str, Any]] = None


class PeriodBody(BaseModel):
    #: {start?, end}: epoch seconds or ISO date-times. Run now without one covers the latest period.
    period: Optional[dict[str, Any]] = None
    sample: Optional[int] = Field(default=None, ge=1, le=50)
    #: A dry run's preview regions, picked by the person (region keys in the task's scope).
    regions: Optional[list[str]] = Field(default=None, max_length=10)


class FeedbackBody(BaseModel):
    target: str = Field(pattern="^(finding|problem)$")
    id: str = Field(min_length=1, max_length=200)
    verdict: str = Field(pattern="^(confirm|not_anomaly|wrong_cause)$")
    reason: Optional[str] = Field(default=None, pattern="^(expected|maintenance|data_issue)$")
    every: Optional[str] = Field(default=None, pattern="^(day|week)$")
    correction: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=500)


class DemoFleetBody(BaseModel):
    weeks: int = Field(default=5, ge=1, le=8)


class FixBody(BaseModel):
    repo: str = Field(default="", max_length=200)
    project: str = Field(default="", max_length=200)


class SkillDraftBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    brief: str = Field(default="", max_length=4000)
    services: list[str] = Field(default_factory=list)
    signal_set_id: str = ""
    source_id: str = ""
    #: The live check covers the 4 weeks before this time (epoch s or ISO); default now.
    as_of: Optional[Any] = None


class SkillImportBody(BaseModel):
    #: The file's text: YAML, or markdown holding one ```yaml fence.
    text: str = Field(min_length=1, max_length=200_000)
    signal_set_id: str = ""
    source_id: str = ""
    #: The live check covers the 4 weeks before this time (epoch s or ISO); default now.
    as_of: Optional[Any] = None


class SkillRepoBody(BaseModel):
    kind: str = "github"
    locator: str = Field(min_length=3, max_length=500)
    ref: str = ""
    signal_set_id: str = ""
    source_id: str = ""
    #: The live check covers the 4 weeks before this time (epoch s or ISO); default now.
    as_of: Optional[Any] = None


class SkillValidateBody(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    signal_set_id: str = ""
    source_id: str = ""
    #: The live check covers the 4 weeks before this time (epoch s or ISO); default now.
    as_of: Optional[Any] = None


class LegalHoldBody(BaseModel):
    on: bool
    reason: str = Field(default="", max_length=500)


#: Content types the file route answers with; anything else is a download.
_TYPES = {".json": "application/json", ".jsonl": "application/x-ndjson",
          ".html": "text/html; charset=utf-8", ".md": "text/markdown; charset=utf-8",
          ".xml": "application/xml", ".parquet": "application/vnd.apache.parquet",
          ".svg": "image/svg+xml", ".csv": "text/csv; charset=utf-8"}


def build_vigil_router(*, engine, settings: Callable[[], Any]) -> APIRouter:
    from boss_engine.vigil import (engines, operations, regions, runs, settings_store,
                                   sources_config, tasks)
    from boss_engine.vigil.store import (BadKey, NotFound, StoreError, read_manifest,
                                         store_from_settings)
    from boss_engine.vigil.store import join as store_join

    router = APIRouter(prefix="/v1/vigil", tags=["vigil"])

    # ── who is asking ───────────────────────────────────────────────────────────────────────
    def _ctx(request: Request) -> Any:
        from boss_engine.identity import authn

        from ..identity_guard import request_auth

        try:
            return request_auth(request)
        except authn.AuthnError as exc:
            raise HTTPException(status_code=exc.status, detail={
                "error": exc.code, "message": "authentication refused"}) from exc

    def _org(request: Request) -> str:
        ctx = _ctx(request)
        if ctx is not None:
            return str(ctx.principal.org_id)
        return str(settings().default_org_id)

    def _who(request: Request) -> str:
        ctx = _ctx(request)
        return str(ctx.principal.id) if ctx is not None else "operator"

    def _restricted_ok(request: Request, connection: Any, org_id: str) -> bool:
        """May this caller see restricted region groups? Same rule as run content: no verified
        caller (identity off) means the route's own permit decided; shadow mode never refuses."""
        ctx = _ctx(request)
        if ctx is None:
            return True
        from boss_engine.identity import authz
        from boss_engine.identity.scope import ResolvedScope

        if authz.check(ctx, P.VIGIL_RESTRICTED_READ.value, ResolvedScope.org_level(org_id),
                       db=connection).allowed:
            return True
        return str(getattr(settings(), "authz_mode", "") or "").strip().lower() == "shadow"

    def _allowed(request: Request, permission: Any) -> bool:
        """May this caller do `permission` org-wide? Identity off means the permit decided."""
        ctx = _ctx(request)
        if ctx is None:
            return True
        from boss_engine.identity import authz
        from boss_engine.identity.scope import ResolvedScope

        with begin(engine) as c:
            return bool(authz.check(ctx, permission.value, ResolvedScope.org_level(_org(request)),
                                    db=c).allowed)

    def _redacted(text: Any) -> str:
        """A source's own error text (Grafana's), redacted before it reaches the caller."""
        from boss_engine.vigil.redact import line

        return line(str(text or ""))[:500]

    def _fail(error: Exception):
        if isinstance(error, settings_store.VersionConflict):
            raise HTTPException(status_code=409, detail=str(error)) from error
        if isinstance(error, (regions.RegionError, runs.RunError, tasks.TaskError,
                              sources_config.SourceConfigError)):
            raise HTTPException(status_code=error.status, detail=str(error)) from error
        if isinstance(error, settings_store.SettingsError):
            raise HTTPException(status_code=422, detail=str(error)) from error
        if isinstance(error, BadKey):
            raise HTTPException(status_code=400, detail=str(error)) from error
        if isinstance(error, NotFound):
            raise HTTPException(status_code=404, detail=str(error)) from error
        if isinstance(error, StoreError):
            raise HTTPException(status_code=503, detail=str(error)) from error
        from boss_engine.vigil import feedback as _fb
        from boss_engine.vigil import rootcause as _rc
        from boss_engine.vigil import skills as _sk

        if isinstance(error, (_fb.FeedbackError, _rc.RootCauseError)):
            raise HTTPException(status_code=error.status, detail=str(error)) from error
        if isinstance(error, _sk.SkillError):
            raise HTTPException(status_code=error.status, detail={
                "message": str(error), "problems": error.problems}) from error
        raise error

    # ── regions ─────────────────────────────────────────────────────────────────────────────
    @router.get("/regions")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_regions(request: Request, include_retired: bool = True) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            see = _restricted_ok(request, c, org)
            return {"regions": regions.list_regions(c, org, may_see_restricted=see,
                                                    include_retired=include_retired)}

    @router.post("/regions", status_code=201)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def create_region(request: Request, body: RegionBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                if body.groups and not _restricted_ok(request, c, org):
                    hidden = {g["name"] for g in regions.list_groups(c, org,
                                                                     may_see_restricted=True)
                              if g["restricted"]}
                    if hidden & set(body.groups):
                        raise regions.RegionError("no such group", 404)
                return {"region": regions.create_region(c, org, body.model_dump(
                    exclude_none=True))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.patch("/regions/{key}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def update_region(request: Request, key: str, body: RegionPatch) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                see = _restricted_ok(request, c, org)
                if body.groups and not see:
                    hidden = {g["name"] for g in regions.list_groups(c, org,
                                                                     may_see_restricted=True)
                              if g["restricted"]}
                    if hidden & set(body.groups):
                        raise regions.RegionError("no such group", 404)
                done = regions.update_region(c, org, key, body.model_dump(exclude_unset=True),
                                             may_see_restricted=see)
        except Exception as error:  # noqa: BLE001
            _fail(error)
        if done is None:
            raise HTTPException(status_code=404, detail="no such region")
        return {"region": done}

    @router.delete("/regions/{key}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def delete_region(request: Request, key: str) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            gone = regions.delete_region(c, org, key,
                                         may_see_restricted=_restricted_ok(request, c, org))
        if not gone:
            raise HTTPException(status_code=404, detail="no such region")
        return {"deleted": key}

    @router.post("/regions/discover")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def discover_regions(request: Request, body: DiscoverBody) -> dict[str, Any]:
        org = _org(request)
        if not body.values:
            raise HTTPException(status_code=422, detail="give the label's values to discover")
        try:
            with begin(engine) as c:
                return regions.discover(c, org, lambda: body.values, into=body.into,
                                        preview=body.preview,
                                        see=_restricted_ok(request, c, org))
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/regions/resolve")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def resolve_regions(request: Request, body: SelectorBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return regions.resolve_selector(c, org, body.selector,
                                                may_see_restricted=_restricted_ok(request, c, org))
        except Exception as error:  # noqa: BLE001
            _fail(error)

    # ── groups and rules ────────────────────────────────────────────────────────────────────
    @router.get("/groups")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_groups(request: Request) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            return {"groups": regions.list_groups(
                c, org, may_see_restricted=_restricted_ok(request, c, org))}

    @router.get("/groups/samples")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def group_samples() -> dict[str, Any]:
        """Starting points for fleets, all editable: sample rules (by traffic rank, launch age,
        compliance attribute, geography prefix, explicit list) and the neutral sample fleets
        (Highest traffic, Newest regions, Restricted, All other regions). Nothing is created
        until a person adds it with POST /groups."""
        return regions.samples()

    @router.post("/groups", status_code=201)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def create_group(request: Request, body: GroupBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                if body.restricted and not _restricted_ok(request, c, org):
                    raise HTTPException(status_code=403, detail="making a restricted group "
                                        "needs vigil:restricted_read")
                return {"group": regions.create_group(c, org, body.model_dump())}
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.patch("/groups/{name}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def update_group(request: Request, name: str, body: GroupPatch) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                see = _restricted_ok(request, c, org)
                if body.restricted and not see:
                    raise HTTPException(status_code=403, detail="making a restricted group "
                                        "needs vigil:restricted_read")
                done = regions.update_group(c, org, name, body.model_dump(exclude_unset=True),
                                            may_see_restricted=see)
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)
        if done is None:
            raise HTTPException(status_code=404, detail="no such group")
        return {"group": done}

    @router.delete("/groups/{name}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def delete_group(request: Request, name: str) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            gone = regions.delete_group(c, org, name,
                                        may_see_restricted=_restricted_ok(request, c, org))
        if not gone:
            raise HTTPException(status_code=404, detail="no such group")
        return {"deleted": name}

    @router.post("/groups/apply-rules")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def apply_rules(request: Request) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            done = regions.apply_rules(c, org)
            if not _restricted_ok(request, c, org):
                visible = {r["key"] for r in regions.list_regions(c, org,
                                                                  may_see_restricted=False)}
                done = {"changed": len([k for k in done["regions"] if k in visible]),
                        "regions": [k for k in done["regions"] if k in visible]}
            return done

    # ── settings ────────────────────────────────────────────────────────────────────────────
    @router.get("/settings")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def get_settings_(request: Request) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                own = settings_store.get_org(c, org)
                return {"effective": settings_store.effective(c, org), "org": own,
                        "defaults": settings_store.defaults()}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.put("/settings")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def put_settings(request: Request, body: SettingsBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                saved = settings_store.put_org(c, org, body.settings, actor=_who(request),
                                               expected_version=body.expected_version)
                return {"org": saved, "effective": settings_store.effective(c, org)}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.get("/settings/history")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def settings_history(request: Request, limit: int = 50) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            return {"history": settings_store.history(c, org, limit=limit)}

    @router.get("/settings/registry")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def settings_registry() -> dict[str, Any]:
        """What every setting means, in plain words (the Settings screen renders it)."""
        from boss_engine.vigil import settings_docs

        return settings_docs.registry()

    # ── runs (the index) and their files (the store) ────────────────────────────────────────
    @router.get("/runs")
    @permit(P.VIGIL_READ, scope=Scope.project_or_org(query="project_id"))
    def list_runs(request: Request, project_id: Optional[str] = None,
                  task_id: Optional[str] = None, status: Optional[str] = None,
                  include_deleted: bool = True, limit: int = 100) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                see = _restricted_ok(request, c, org)
                return {"runs": runs.list_runs(c, org, project_id=project_id, task_id=task_id,
                                               status=status, include_deleted=include_deleted,
                                               include_restricted=see, limit=limit)}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    def _run_row(run_id: str) -> dict[str, Any]:
        with begin(engine) as c:
            row = runs.row(c, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="no such run")
        return row

    @router.get("/runs/{run_id}")
    @permit(P.VIGIL_READ, scope=Scope.of("vigil_run", path="run_id"))
    def get_run(request: Request, run_id: str) -> dict[str, Any]:
        with begin(engine) as c:
            found = runs.get(c, run_id)
            if found is not None and found["restricted"] and not _restricted_ok(
                    request, c, str(found["org_id"])):
                found = None          # as for the manifest: a restricted run is not there
        if found is None:
            raise HTTPException(status_code=404, detail="no such run")
        return {"run": found}

    def _manifest(row: dict[str, Any]):
        store, prefix = runs.folder_of(settings(), row)
        return store, prefix, read_manifest(store, prefix)

    def _content_row(request: Request, run_id: str) -> dict[str, Any]:
        """The run's index row, when this caller may open its content: a run whose scope
        includes a restricted region group also needs vigil:restricted_read (404 otherwise, as
        for a restricted region)."""
        row = _run_row(run_id)
        if row.get("restricted"):
            with begin(engine) as c:
                if not _restricted_ok(request, c, str(row["org_id"])):
                    raise HTTPException(status_code=404, detail="no such run")
        return row

    def _audit_read(request: Request, row: dict[str, Any], path: str, size: int) -> None:
        """Every opening of a run's content is audited (run_content:read's promise):
        `vigil.content.read` in the org's security log with the run, the path and the size,
        never the content. Written before anything is sent: a read that cannot be audited is
        refused (the transaction fails with it)."""
        from boss_engine.identity import audit

        ctx = _ctx(request)
        fields = dict(target_type="vigil_run", target_id=str(row["run_id"]),
                      permission=P.RUN_CONTENT_READ.value,
                      scope=f"project:{row['project_id']}",
                      details={"run_id": str(row["run_id"]), "path": path, "bytes": int(size),
                               "task_id": row["task_id"], "project_id": row["project_id"],
                               "restricted": bool(row.get("restricted"))})
        with begin(engine) as c:
            if ctx is not None:
                event = audit.SecurityEvent.from_context(ctx, "vigil.content.read",
                                                         audit.Outcome.SUCCESS, **fields)
            else:
                event = audit.SecurityEvent(org_id=str(row["org_id"]),
                                            event_type="vigil.content.read",
                                            outcome=audit.Outcome.SUCCESS, **fields)
            audit.record(event, db=c)

    @router.get("/runs/{run_id}/manifest")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def get_manifest(request: Request, run_id: str) -> dict[str, Any]:
        row = _content_row(request, run_id)
        try:
            _store, _prefix, manifest = _manifest(row)
        except NotFound:
            raise HTTPException(status_code=409, detail="the run's folder is not sealed yet "
                                "(no manifest)") from None
        except Exception as error:  # noqa: BLE001
            _fail(error)
        _audit_read(request, row, "manifest.json", manifest.bytes)
        return {"manifest": manifest.as_dict()}

    @router.post("/tasks/{task_id}/schedule/authority")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def renew_task_authority(request: Request, task_id: str) -> dict[str, Any]:
        """"Renew authority": link the caller's narrowest standing grant that covers Vigil's agents
        to the task's schedule (audited as vigil.schedule.grant_linked), replacing an ended or
        missing one. 409 with the words to fix it when no grant of the caller covers them."""
        from boss_engine.vigil import tasks as vt

        org = _org(request)
        try:
            with begin(engine) as c:
                return {"authority": vt.renew_schedule_authority(c, org, task_id)}
        except vt.TaskError as error:
            raise HTTPException(status_code=error.status, detail=str(error)) from None
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.get("/runs/{run_id}/log")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def get_run_log(request: Request, run_id: str,
                    after: Optional[str] = Query(None, max_length=40_000),
                    limit: int = Query(2000, ge=1, le=5000),
                    before: Optional[int] = Query(None, ge=0)) -> dict[str, Any]:
        """The run's live log (vigil/runlog.py): the lines every step wrote to the run's folder
        (log/<shard>/*.jsonl), merged by time. ``after`` is the ``cursor`` of the previous answer
        (each writer's last chunk already returned; none on the first read, which returns the
        newest ``limit`` lines): no clock is involved, so a late chunk is never lost. Lines can carry findings
        and values, so this is run content: run_content:read, the restricted check, and the read
        audit, once per session (a panel polls every two seconds; the audit is not a poll log)."""
        from boss_engine.vigil import runlog

        row = _content_row(request, run_id)
        try:
            store, prefix = runs.folder_of(settings(), row)
            got = runlog.read(store, prefix, after=after, limit=int(limit), before=before)
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)
        _audit_log_once(request, row, sum(len(str(x.get("msg") or "")) for x in got["lines"]))
        status = str(row.get("status") or "")
        return {"run_id": run_id, "status": status, "running": status == "running",
                "cursor": got["cursor"], "truncated": got["truncated"], "lines": got["lines"]}

    def _audit_log_once(request: Request, row: dict[str, Any], size: int) -> None:
        """Audit the first read of a run's log in a session (or, without a session, by the same
        caller within 12 hours; with identity off, once per run per 12 hours from callers with
        no identity, never suppressed by someone else's read): the audit says who opened the
        run's content, and a panel that polls must not write a row every two seconds. The check
        reads the audit itself (no process state: the API is stateless across workers)."""
        from sqlalchemy import text as _sql

        ctx = _ctx(request)
        session = getattr(getattr(ctx, "session", None), "id", None) if ctx is not None else None
        actor = getattr(getattr(ctx, "principal", None), "id", None) if ctx is not None else None
        with begin(engine) as c:
            # Plain = / IS NULL (not IS NOT DISTINCT FROM): the (org, actor, ts) index serves it.
            who = "actor_principal_id = :a" if actor is not None else "actor_principal_id IS NULL"
            sess = "session_ref = :s" if session is not None else "session_ref IS NULL"
            seen = c.execute(_sql(
                "SELECT 1 FROM identity_security_events WHERE org_id = :o AND " + who + " "
                "AND ts > now() - interval '12 hours' AND event_type = 'vigil.content.read' "
                "AND target_id = :r AND details->>'path' = 'log' AND " + sess + " LIMIT 1"),
                {"o": str(row["org_id"]), "a": actor, "r": str(row["run_id"]),
                 "s": session}).first()
        if seen is None:
            _audit_read(request, row, "log", size)

    @router.get("/runs/{run_id}/files/{path:path}")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def get_file(request: Request, run_id: str, path: str):
        return _stream(request, run_id, path)

    def _stream(request: Request, run_id: str, path: str):
        """One file of a sealed run folder, streamed after the route's permission check (and the
        restricted-content check of _content_row)."""
        row = _content_row(request, run_id)
        try:
            store, prefix, manifest = _manifest(row)
            entry = manifest.entry(path)
            if entry is None:
                raise HTTPException(status_code=404, detail="no such file in this run")
            key = store_join(prefix, entry["path"])
            if store.size(key) != int(entry["bytes"]):
                # Truncated or replaced since the run sealed it: refuse, never stream it.
                raise HTTPException(status_code=409, detail={
                    "error": "vigil_file_damaged",
                    "message": "the stored file does not match the run's manifest (size); it "
                               "was truncated or changed and is not served"})
            _audit_read(request, row, entry["path"], int(entry["bytes"]))
            stream = _exact(store.get(key), int(entry["bytes"]))
        except HTTPException:
            raise
        except NotFound:
            raise HTTPException(status_code=404, detail="no such file in this run") from None
        except Exception as error:  # noqa: BLE001
            _fail(error)
        name = entry["path"].rsplit("/", 1)[-1]
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        media = _TYPES.get(ext) or mimetypes.types_map.get(ext) or "application/octet-stream"
        # Only a versioned report may open its evidence links in a new browser tab.
        sandbox = ("sandbox allow-popups allow-popups-to-escape-sandbox"
                   if re.fullmatch(r"report/v[1-9][0-9]*\.html", entry["path"]) else "sandbox")
        headers = {
            "Content-Length": str(entry["bytes"]),
            "X-Vigil-Sha256": entry["sha256"],
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            # A report opened from the API's origin runs nothing: sandboxed, no scripts.
            "Content-Security-Policy": f"{sandbox}; default-src 'none'; style-src 'unsafe-inline'; "
                                       "img-src data:",
            "Content-Disposition": f'inline; filename="{name}"',
        }
        return StreamingResponse(stream, media_type=media, headers=headers)

    def _exact(chunks, expected: int):
        """Stream exactly `expected` bytes: a file that changes while it streams ends the response
        with an error (the client sees a short body against Content-Length), never extra bytes."""
        sent = 0
        for block in chunks:
            if sent + len(block) > expected:
                raise StoreError("the stored file grew while it was read")
            sent += len(block)
            yield block
        if sent != expected:
            raise StoreError("the stored file was truncated while it was read")

    @router.put("/runs/{run_id}/legal-hold")
    @permit(P.VIGIL_LEGAL_HOLD, scope=Scope.org())
    def legal_hold(request: Request, run_id: str, body: LegalHoldBody) -> dict[str, Any]:
        from boss_engine.services.core import emit_event

        org = _org(request)
        ctx = _ctx(request)
        actor = _who(request)
        try:
            with begin(engine) as c:
                done = runs.set_legal_hold(c, run_id, org_id=org, on=body.on)
                if done is None:
                    raise HTTPException(status_code=404, detail="no such run")
                what = {"run_id": run_id, "task_id": done["task_id"], "on": body.on,
                        "reason": body.reason[:500], "expires_at": done["expires_at"]}
                emit_event(c, done["project_id"],
                           "vigil.legal_hold.set" if body.on else "vigil.legal_hold.released",
                           actor, "vigil_run", run_id, what)
                if ctx is not None:
                    from boss_engine.identity import audit

                    audit.record(audit.SecurityEvent.from_context(
                        ctx, "vigil.legal_hold.set" if body.on else "vigil.legal_hold.released",
                        audit.Outcome.SUCCESS, target_type="vigil_run", target_id=run_id,
                        permission=P.VIGIL_LEGAL_HOLD.value, scope=f"org:{org}",
                        details={"task_id": done["task_id"], "on": body.on}), db=c)
                return {"run": done}
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    # ── engines (the validator's and root-cause agent's, BUILD decision 8) ─────────────────
    @router.get("/engines")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_engines(request: Request) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            ops = operations.find(c, org)
            return {"engines": engines.catalogue(connection=c, app_settings=settings(),
                                                 project_id=(ops or {}).get("project_id")
                                                 or "")}

    # ── metric sources (configuration; credentials only as secret references) ───────────────
    @router.get("/sources")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_sources(request: Request) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            return {"sources": sources_config.list_sources(c, org)}

    @router.get("/sources/profiles")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def source_profiles() -> dict[str, Any]:
        """The metric profiles an MCP source may use: the built-ins (standard, grafana_mcp)
        and any installed ``boss.vigil.metric_profiles`` entry points."""
        from boss_engine.vigil.sources.governed_mcp import BUILT_IN, installed_profiles

        words = {"standard": "Standard (the connector's own query tool)",
                 "grafana_mcp": "Grafana MCP (grafana/mcp-grafana, a Prometheus datasource)"}
        return {"profiles": [{"name": n, "label": words.get(n, n), "built_in": n in BUILT_IN,
                              "needs_datasource": n == "grafana_mcp"}
                             for n in installed_profiles()]}

    @router.post("/sources/detect-datasources")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def detect_datasources(request: Request, body: DetectDatasourcesBody) -> dict[str, Any]:
        """The Prometheus datasources the MCP server can read (its list_datasources tool, as
        the signed-in person), the Grafana default first. Saves nothing."""
        from boss_engine.vigil.sources.base import SourceError

        org = _org(request)
        try:
            with begin(engine) as c:
                return sources_config.detect_datasources(c, settings(), org,
                                                         server_id=body.server_id,
                                                         profile=body.profile)
        except SourceError as error:
            raise HTTPException(status_code=502, detail=_redacted(error.message)) from None
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/sources/{source_id}/test")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def test_source(request: Request, source_id: str,
                    body: Optional[SourceTestBody] = None) -> dict[str, Any]:
        """One read-only range query (the first signal imported from this source, else
        count(up)) over the hour before ``end`` (default now), or the ``start``-``end`` window
        (at most 24 h): how many series and points came back. Writes nothing to the
        catalogue."""
        from boss_engine.vigil.sources.base import SourceError

        org = _org(request)
        try:
            with begin(engine) as c:
                return sources_config.test_source(c, settings(), org, source_id,
                                                  start=body.start if body else None,
                                                  end=body.end if body else None)
        except SourceError as error:
            raise HTTPException(status_code=502, detail=_redacted(error.message)) from None
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/sources", status_code=201)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def create_source(request: Request, body: SourceBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                if body.kind == "mcp":
                    operations.ensure(c, settings(), org, actor=_who(request))
                return {"source": sources_config.create(c, org, body.model_dump(),
                                                        actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.patch("/sources/{source_id}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def update_source(request: Request, source_id: str, body: SourcePatchBody) -> dict[str, Any]:
        """Edit a source in place: name, config (checked as on create, profile and
        profile_options included) and secret reference. The kind cannot change."""
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"source": sources_config.update(
                    c, org, source_id, body.model_dump(exclude_unset=True), actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/sources/{source_id}/archive")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def archive_source(request: Request, source_id: str) -> dict[str, Any]:
        """Archive a source: the tasks that read it keep it (and say so); no new task can pick it."""
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"source": sources_config.set_archived(c, org, source_id, True,
                                                              actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/sources/{source_id}/restore")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def restore_source(request: Request, source_id: str) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"source": sources_config.set_archived(c, org, source_id, False,
                                                              actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.delete("/sources/{source_id}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def delete_source(request: Request, source_id: str) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                gone = sources_config.delete(c, org, source_id)
        except Exception as error:  # noqa: BLE001
            _fail(error)
        if not gone:
            raise HTTPException(status_code=404, detail="no such source")
        return {"deleted": source_id}

    @router.post("/regions/discover-from-source")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def discover_from_source(request: Request, body: SourceDiscoverBody) -> dict[str, Any]:
        from boss_engine.vigil.sources.base import SourceError

        org = _org(request)
        try:
            with begin(engine) as c:
                return tasks.discover_regions(c, settings(), org, body.source_id,
                                              label=body.label, match=body.match,
                                              exclude=tuple(body.exclude), into=body.into,
                                              preview=body.preview,
                                              see=_restricted_ok(request, c, org))
        except SourceError as error:
            raise HTTPException(status_code=502, detail=error.message) from None
        except Exception as error:  # noqa: BLE001
            _fail(error)

    # ── signal sets (imported Grafana dashboards) ───────────────────────────────────────────
    @router.get("/signal-sets")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_signal_sets(request: Request) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            return {"signal_sets": tasks.list_signal_sets(c, org)}

    @router.get("/signal-sets/{set_id}")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def get_signal_set(request: Request, set_id: str) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            found = tasks.get_signal_set(c, org, set_id)
        if found is None:
            raise HTTPException(status_code=404, detail="no such signal set")
        return {"signal_set": found}

    @_capped_post(router, "/signal-sets/import", status_code=201)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def import_signal_set(request: Request, body: SignalSetImportBody) -> dict[str, Any]:
        from boss_engine.vigil.sources.base import SourceError

        org = _org(request)
        try:
            if body.source_id:
                # Existing sources may have been registered before tool discovery or review.
                # Commit provisioning before contacting the external dashboard.
                with begin(engine) as c:
                    source = sources_config.get(c, org, body.source_id)
                    if source and source["kind"] == "mcp":
                        sources_config.prepare_validator(c, org, source["config"])
            with begin(engine) as c:
                return {"signal_set": tasks.import_signal_set(
                    c, settings(), org, actor=_who(request), name=body.name,
                    dashboard=body.dashboard, source_id=body.source_id, url=body.url,
                    alert_rules=body.alert_rules)}
        except SourceError as error:
            raise HTTPException(status_code=502, detail=error.message) from None
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @_capped_post(router, "/signal-sets/{set_id}/reimport")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def reimport_signal_set(request: Request, set_id: str,
                            body: SignalSetReimportBody) -> dict[str, Any]:
        from boss_engine.vigil.sources.base import SourceError

        org = _org(request)
        try:
            with begin(engine) as c:
                return {"diff": tasks.reimport_signal_set(
                    c, settings(), org, set_id, actor=_who(request), dashboard=body.dashboard,
                    url=body.url, apply=body.apply)}
        except SourceError as error:
            raise HTTPException(status_code=502, detail=error.message) from None
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.patch("/signal-sets/{set_id}/signals/{signal_id}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def patch_signal(request: Request, set_id: str, signal_id: str,
                     body: SignalPatch) -> dict[str, Any]:
        """Correct an imported signal's kind, direction or plane, or set its Sev2/Sev3
        threshold; the set takes a new version."""
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"signal_set": tasks.patch_signal(
                    c, org, set_id, signal_id, body.model_dump(exclude_unset=True),
                    actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    # ── tasks ───────────────────────────────────────────────────────────────────────────────
    @router.get("/tasks")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_tasks(request: Request, include_archived: bool = False) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            return {"tasks": tasks.list_tasks(c, org, include_archived=include_archived,
                                              may_see_restricted=_restricted_ok(request, c, org))}

    @router.post("/tasks", status_code=201)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def create_task(request: Request, body: TaskBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"task": tasks.create_task(c, settings(), org, body.definition,
                                                  actor=_who(request),
                                                  see=_restricted_ok(request, c, org))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    def _task_or_404(c: Any, org: str, task_id: str) -> dict[str, Any]:
        found = tasks.get_task(c, org, task_id)
        if found is None:
            raise HTTPException(status_code=404, detail="no such task")
        return found

    @router.get("/tasks/{task_id}")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def get_task(request: Request, task_id: str) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            return {"task": _task_or_404(c, org, task_id)}

    @router.put("/tasks/{task_id}")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def update_task(request: Request, task_id: str, body: TaskBody) -> dict[str, Any]:
        org = _org(request)
        if body.expected_version is None:
            # A save always names the version it was read at, so it never overwrites a newer
            # one unseen (#565 review). GET /tasks/{id} gives it as `version`.
            raise HTTPException(status_code=428, detail="expected_version is required: send the "
                                "task's version as you read it (GET /v1/vigil/tasks/{id} → version)")
        try:
            with begin(engine) as c:
                return {"task": tasks.update_task(c, org, task_id, body.definition,
                                                  actor=_who(request),
                                                  expected_version=body.expected_version,
                                                  see=_restricted_ok(request, c, org))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.get("/tasks/{task_id}/versions")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def task_versions(request: Request, task_id: str) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"versions": tasks.versions(c, org, task_id)}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/tasks/{task_id}/versions/{version}/restore")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def restore_task_version(request: Request, task_id: str, version: int) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"task": tasks.restore_version(c, org, task_id, version,
                                                      actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/tasks/{task_id}/pause")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def pause_task(request: Request, task_id: str) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"task": tasks.set_paused(c, org, task_id, True, actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/tasks/{task_id}/archive")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def archive_task(request: Request, task_id: str) -> dict[str, Any]:
        """Archive a task: its schedule stops, it leaves the task list and Getting started; its
        runs and reports stay."""
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"task": tasks.set_archived(c, org, task_id, True, actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/tasks/{task_id}/restore")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def restore_task(request: Request, task_id: str) -> dict[str, Any]:
        """Restore an archived task, paused: a person resumes it on purpose."""
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"task": tasks.set_archived(c, org, task_id, False, actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/tasks/{task_id}/resume")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def resume_task(request: Request, task_id: str) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"task": tasks.set_paused(c, org, task_id, False, actor=_who(request))}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    def _start(request: Request, task_id: str, trigger: str, body: PeriodBody) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                return {"run": tasks.start(c, settings(), org, task_id, actor=_who(request),
                                           trigger=trigger, period=body.period,
                                           sample=body.sample,
                                           regions=body.regions if trigger == "dry_run" else None)}
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/tasks/{task_id}/run", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def run_task_now(request: Request, task_id: str, body: PeriodBody) -> dict[str, Any]:
        return _start(request, task_id, "run_now", body)

    @router.post("/tasks/{task_id}/rerun", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def rerun_task_period(request: Request, task_id: str, body: PeriodBody) -> dict[str, Any]:
        """Idempotent on (task, period, definition version): asked twice, one run, which takes
        the period's next report version."""
        return _start(request, task_id, "rerun", body)

    @router.post("/tasks/{task_id}/dry-run", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def dry_run_task(request: Request, task_id: str, body: PeriodBody) -> dict[str, Any]:
        return _start(request, task_id, "dry_run", body)

    @router.get("/tasks/{task_id}/runs")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def task_runs(request: Request, task_id: str, limit: int = 50) -> dict[str, Any]:
        org = _org(request)
        with begin(engine) as c:
            _task_or_404(c, org, task_id)
            return {"runs": tasks.task_runs(c, org, task_id, limit=limit,
                                            may_see_restricted=_restricted_ok(request, c, org))}

    @router.get("/tasks/{task_id}/runs/{workflow_run_id}/pipeline")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def task_run_pipeline(request: Request, task_id: str, workflow_run_id: str
                          ) -> dict[str, Any]:
        """The run view while it runs: per-step status, duration, tokens and cost, and one lane
        per region, from the workflow's step rows and the run index (never the unsealed
        folder). A restricted run is 404 for a caller without vigil:restricted_read."""
        org = _org(request)
        with begin(engine) as c:
            got = tasks.pipeline_view(c, org, task_id, workflow_run_id,
                                      may_see_restricted=_restricted_ok(request, c, org),
                                      app_settings=settings())
        if got is None:
            raise HTTPException(status_code=404, detail="no such run of this task")
        return {"pipeline": got}

    @router.get("/tasks/{task_id}/reports")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def task_reports(request: Request, task_id: str, period_start: Optional[str] = None,
                     period_end: Optional[str] = None,
                     include_dry_runs: bool = False) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                _task_or_404(c, org, task_id)
                return {"reports": tasks.reports(
                    c, org, task_id, period_start=period_start, period_end=period_end,
                    include_dry=include_dry_runs,
                    may_see_restricted=_restricted_ok(request, c, org))}
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    #: A report's formats, by the name the console asks for.
    _REPORT_FORMATS = {"json": "json", "html": "html", "markdown": "md",
                       "confluence": "confluence.xml"}

    _VERSION_FILE = re.compile(r"^report/v([1-9][0-9]{0,3})\.(json|html|md|confluence\.xml)$")
    _EXT_FORMAT = {ext: fmt for fmt, ext in _REPORT_FORMATS.items()}

    @router.get("/reports/{run_id}/versions")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def report_versions(request: Request, run_id: str) -> dict[str, Any]:
        """Every report version the run holds (v1 when it rendered, v2 after root cause, one
        more per on-demand investigation), newest first, each with its formats and the URL
        that serves it (GET /reports/{run_id}/{fmt}?version=N)."""
        row = _content_row(request, run_id)
        try:
            _store, _prefix, manifest = _manifest(row)
        except Exception as error:  # noqa: BLE001
            _fail(error)
        found: dict[int, dict[str, Any]] = {}
        for f in manifest.files:
            m = _VERSION_FILE.match(f["path"])
            if m is None:
                continue
            v = int(m.group(1))
            fmt = _EXT_FORMAT[m.group(2)]
            item = found.setdefault(v, {"version": v, "formats": {}})
            item["formats"][fmt] = {"bytes": int(f["bytes"]),
                                    "url": f"/v1/vigil/reports/{run_id}/{fmt}?version={v}"}
        current = int(row["version"])
        out = [{**found[v], "current": v == current} for v in sorted(found, reverse=True)]
        return {"run_id": run_id, "current": current, "versions": out}

    @router.get("/reports/{run_id}/{fmt}")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def get_report(request: Request, run_id: str, fmt: str, version: Optional[int] = None):
        """The run's report in one format: its current version, or ``?version=N`` for an earlier
        one (GET /reports/{run_id}/versions lists them), streamed from the store after the
        permission check, exactly as the run's file route streams it."""
        ext = _REPORT_FORMATS.get(fmt)
        if ext is None:
            raise HTTPException(status_code=404, detail="a report is json, html, markdown or "
                                "confluence")
        row = _run_row(run_id)
        if version is not None and not 1 <= int(version) <= int(row["version"]):
            raise HTTPException(status_code=404, detail=f"this run has report versions 1 to "
                                f"{int(row['version'])}")
        return _stream(request, run_id, f"report/v{int(version or row['version'])}.{ext}")

    # ── S5: root cause, fixes and feedback ──────────────────────────────────────────────────
    @router.post("/runs/{run_id}/problems/{problem_id}/investigate", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def investigate_problem(request: Request, run_id: str, problem_id: str) -> dict[str, Any]:
        """STARTS a root cause for one problem on the worker (any severity), on the root-cause
        engine and model set now, and answers 202 at once with the agent run to poll
        (GET .../root-cause?agent_run_id=). When it finds a cause the report is re-rendered as
        the period's next version."""
        from boss_engine.vigil import rootcause

        org = _org(request)
        # The read-time restricted check, as for reading the run's content (a restricted run
        # this caller may not open is not there: 404).
        if str(_content_row(request, run_id).get("org_id")) != org:
            raise HTTPException(status_code=404, detail="no such run")
        try:
            with begin(engine) as c:
                return rootcause.on_demand(c, settings(), org, run_id, problem_id,
                                           actor=_who(request))
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.get("/runs/{run_id}/problems/{problem_id}/root-cause")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def problem_root_cause(request: Request, run_id: str, problem_id: str,
                           agent_run_id: str = "") -> dict[str, Any]:
        """The card the report shows, every attempt (newest first, with its status, reason,
        engine, model, cost and agent run) and, with ``agent_run_id``, where that Investigate
        stands (running, or done). Read-only."""
        from boss_engine.vigil import rootcause

        org = _org(request)
        _content_row(request, run_id)
        try:
            with begin(engine) as c:
                return rootcause.investigation(c, settings(), org, run_id, problem_id,
                                               agent_run_id)
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/runs/{run_id}/problems/{problem_id}/fix")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def create_fix(request: Request, run_id: str, problem_id: str,
                   body: FixBody) -> dict[str, Any]:
        """"Create fix": a BOSS code task on the owning repository, the root-cause card as its
        brief (a governed build: sandbox, tests, review, a pull request a person merges)."""
        from boss_engine.vigil import rootcause

        org = _org(request)
        try:
            with begin(engine) as c:
                return rootcause.create_fix(c, settings(), org, run_id, problem_id,
                                            actor=_who(request), repo=body.repo,
                                            project=body.project)
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/runs/{run_id}/feedback")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def give_feedback(request: Request, run_id: str, body: FeedbackBody) -> dict[str, Any]:
        """Confirm, "not an anomaly" (tunes that series in Vigil settings) or "wrong cause" on
        a finding or problem; a confirmed cause is written to the knowledge graph. Audited."""
        from boss_engine.vigil import feedback

        org = _org(request)
        try:
            with begin(engine) as c:
                return feedback.give(c, settings(), org, run_id, actor=_who(request),
                                     target=body.target, target_id=body.id,
                                     verdict=body.verdict, reason=body.reason,
                                     correction=body.correction, note=body.note,
                                     every=body.every)
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    # ── S5: health skills (kind health_model) ──────────────────────────────────────────────
    def _as_of(value: Any) -> Optional[int]:
        from boss_engine.vigil.changes import _ts

        if value in (None, ""):
            return None
        got = _ts(value)
        if got is None:
            raise HTTPException(status_code=422, detail="as_of: epoch seconds or an ISO time")
        return got

    def _job_answer(got: dict[str, Any]) -> dict[str, Any]:
        """202's body: the job to poll, and the proposal when it was made at once."""
        return {"job": got, "proposal": got.get("proposal")}

    def _ops_project(c: Any, org: str) -> str:
        found = operations.find(c, org)
        if found is None:
            raise HTTPException(status_code=404, detail="the org has no Operations project")
        return found["project_id"]

    @router.get("/health-skills")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def list_health_skills(request: Request) -> dict[str, Any]:
        from boss_engine.vigil import skills as hs

        org = _org(request)
        with begin(engine) as c:
            found = operations.find(c, org)
            return {"skills": hs.list_skills(c, found["project_id"]) if found else []}

    @router.get("/health-skills/schema")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def health_skill_schema() -> dict[str, Any]:
        from boss_engine.vigil import skills as hs

        doc = hs.__doc__ or ""
        return {"kind": hs.KIND, "schema": hs.SCHEMA,
                "documentation": doc[doc.find("THE SCHEMA"):doc.find("NO CREDENTIALS")].strip()}

    @router.get("/health-skills/demo")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def health_skill_demo() -> dict[str, Any]:
        from boss_engine.vigil import skills as hs

        return {"text": hs.demo_skill_text()}

    @router.get("/health-skills/jobs")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def recent_health_skill_jobs(request: Request) -> dict[str, Any]:
        """The newest Draft with BOSS / import / repo jobs and how each ended (running,
        proposed, or failed with why). Read-only."""
        from boss_engine.vigil import operations as ops_mod
        from boss_engine.vigil import skills as hs

        org = _org(request)
        with begin(engine) as c:
            found = ops_mod.find(c, org)
            if found is None:
                return {"jobs": []}
            # Read-only: jobs left without an outcome are settled by the leased retention pass
            # (vigil/store/retention.tick -> skills.sweep_all_stale), never by a GET.
            return {"jobs": hs.recent_jobs(c, found["project_id"])}

    @router.get("/health-skills/{skill_key}")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def get_health_skill(request: Request, skill_key: str) -> dict[str, Any]:
        from boss_engine.services import skill_versions
        from boss_engine.vigil import skills as hs

        org = _org(request)
        try:
            with begin(engine) as c:
                pid = _ops_project(c, org)
                model = hs.resolve(c, pid, {"skill_key": skill_key})
                versions = skill_versions.list_versions(c, pid, skill_key)
                return {"skill": model, "versions": [
                    {k: v.get(k) for k in ("version_no", "author_kind", "author_id",
                                           "source_note", "created_at")} for v in versions]}
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.get("/agent-runs/{agent_run_id}")
    @permit(P.RUN_CONTENT_READ, scope=Scope.org())
    def vigil_agent_run(request: Request, agent_run_id: str) -> dict[str, Any]:
        """One Vigil agent run (validator, root cause, skill author) as the console shows it:
        status, how it ended, its turns (each tool call and result, trimmed), its answer and
        its cost. Only Vigil's own runs in the org's Operations project. Read-only.

        Its turns carry run content (log samples, tickets, changes, metric points), so it is
        run content: run_content:read, and the Vigil run it belongs to must be one this caller
        may open (the read-time restricted check), and the opening is audited. A skill author's
        run belongs to no Vigil run; it needs vigil:manage (who drafts skills)."""
        import json as _json

        from boss_engine.vigil import jobs

        missing = HTTPException(status_code=404, detail="no such Vigil agent run")
        org = _org(request)
        with begin(engine) as c:
            project = _ops_project(c, org)
            who = jobs.owner(c, project, agent_run_id)
        if who is None:
            raise missing
        row: Optional[dict[str, Any]] = None
        if who["kind"] == "skill":
            if not _allowed(request, P.VIGIL_MANAGE):
                raise missing
        else:
            row = _content_row(request, who["vigil_run_id"])
            if str(row.get("org_id")) != org:
                raise missing
        with begin(engine) as c:
            got = jobs.run_view(c, project, agent_run_id)
        if got is None:
            raise missing
        if row is not None:
            _audit_read(request, row, f"agent-runs/{agent_run_id}",
                        len(_json.dumps(got, default=str)))
        return {"agent_run": got}

    @router.get("/health-skills/jobs/{agent_run_id}")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def health_skill_job(request: Request, agent_run_id: str) -> dict[str, Any]:
        """Where a Draft with BOSS / import / repo job stands: running (the skill-author agent
        is on the worker), proposed (with the proposal: the diff a person approves, live
        checks, the agent's review and cost), or failed (with why). Read-only."""
        from boss_engine.vigil import skills as hs

        org = _org(request)
        try:
            with begin(engine) as c:
                return {"job": hs.job_status(c, _ops_project(c, org), agent_run_id)}
        except HTTPException:
            raise
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/health-skills/draft", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def draft_health_skill(request: Request, body: SkillDraftBody) -> dict[str, Any]:
        """"Draft with BOSS": the vigil-skill-author agent writes the skill from the org's own
        dashboards, metrics, repos and logs; BOSS validates it against live data; it waits as a
        diff for a person to approve."""
        from boss_engine.vigil import skills as hs

        org = _org(request)
        try:
            with begin(engine) as c:
                return _job_answer(hs.draft_with_boss(
                    c, settings(), org, actor=_who(request), brief=body.brief, name=body.name,
                    services=body.services, signal_set_id=body.signal_set_id,
                    source_id=body.source_id, now=_as_of(body.as_of)))
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/health-skills/import", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def import_health_skill(request: Request, body: SkillImportBody) -> dict[str, Any]:
        from boss_engine.vigil import skills as hs

        org = _org(request)
        try:
            with begin(engine) as c:
                return _job_answer(hs.import_text(
                    c, settings(), org, actor=_who(request), text=body.text,
                    signal_set_id=body.signal_set_id, source_id=body.source_id,
                    now=_as_of(body.as_of)))
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/health-skills/from-repo", status_code=202)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def health_skill_from_repo(request: Request, body: SkillRepoBody) -> dict[str, Any]:
        from boss_engine.vigil import skills as hs

        org = _org(request)
        try:
            with begin(engine) as c:
                return _job_answer(hs.from_repo(
                    c, settings(), org, actor=_who(request), kind=body.kind,
                    locator=body.locator, ref=body.ref, signal_set_id=body.signal_set_id,
                    source_id=body.source_id, now=_as_of(body.as_of)))
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/health-skills/validate")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def validate_health_skill(request: Request, body: SkillValidateBody) -> dict[str, Any]:
        """Schema, no-secrets and (with a source) live-data checks; writes nothing."""
        from boss_engine.vigil import skills as hs

        org = _org(request)
        try:
            doc = hs.normalise(hs.parse(body.text))
        except hs.SkillError as error:
            return {"ok": False, "problems": error.problems, "live": None}
        # The SAME checks as Propose (N-5): schema, secrets AND substance; the live check on
        # by default, against the named source else the task's or org's.
        problems = hs.validate(doc) + hs.substance_problems(doc)
        live = None
        if not hs.secret_problems(doc):
            with begin(engine) as c:
                source_id, sset = body.source_id, body.signal_set_id
                if not source_id:
                    source_id, found = hs.default_source(c, org, hs.skill_key_for(
                        str(doc.get("name") or "")))
                    sset = sset or found
                if source_id:
                    live = hs.validate_live(c, settings(), org, doc, source_id=source_id,
                                            signal_set_id=sset, now=_as_of(body.as_of))
        return {"ok": not problems and (live is None or bool(live.get("ok"))),
                "problems": problems, "live": live}

    @router.get("/runs/{run_id}/confluence/{consent_id}")
    @permit(P.RUN_CONTENT_READ, scope=Scope.of("vigil_run", path="run_id"))
    def confluence_publish_view(request: Request, run_id: str, consent_id: str
                                ) -> dict[str, Any]:
        """The approver's view of a pending Confluence publish of this run's report: the diff,
        rendered now from the store against the page as it is, or ``report_expired``. The
        consent and the decision hold a reference only (vigil/publish.py)."""
        from boss_engine.vigil import publish

        _content_row(request, run_id)
        with begin(engine) as c:
            got = publish.view(c, settings(), consent_id, run_id=run_id)
        if got is None:
            raise HTTPException(status_code=404, detail="no such publish of this run")
        return {"publish": got}

    # ── the store and the Operations project ────────────────────────────────────────────────
    @router.get("/store/health")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def store_health() -> dict[str, Any]:
        try:
            store = store_from_settings(settings())
        except StoreError as error:
            return {"ok": False, "error": str(error)}
        return store.health()

    @router.post("/operations-project")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def operations_project(request: Request) -> dict[str, Any]:
        org = _org(request)
        try:
            with begin(engine) as c:
                project = operations.ensure(c, settings(), org, actor=_who(request))
                # Set up Operations is the connector set-up's explicit write: its read agents.
                operations.prepare_read_agents(c, org, actor=_who(request))
                return {"project": project}
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    # ── getting started (the console's empty state) ─────────────────────────────────────────
    @router.get("/getting-started")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def getting_started(request: Request) -> dict[str, Any]:
        """What a first visit needs: the Operations project (or none yet), whether the demo
        fleet is loaded (and its load run), how many regions, sources, signal sets and tasks
        exist, and whether this caller may set things up (vigil:manage)."""
        org = _org(request)
        with begin(engine) as c:
            got = operations.getting_started(c, org)
        got["can_manage"] = _allowed(request, P.VIGIL_MANAGE)
        return got

    # ── the built-in sample task (BOSSAPP-1689) ─────────────────────────────────────────────
    @router.get("/sample-task")
    @permit(P.VIGIL_READ, scope=Scope.org())
    def sample_task() -> dict[str, Any]:
        """"Sample: weekly health from a dashboard", read-only: its task definition, trigger,
        workflow and steps, and what its report shows on the demo fleet."""
        from boss_engine.vigil import sample

        return {"sample": sample.describe()}

    @router.post("/sample-task/use", status_code=201)
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def use_sample_task(request: Request) -> dict[str, Any]:
        """Make a real task from the sample, adding only what the org lacks (the neutral
        groups, the demo regions, a floor source, the demo signal set). Asked again, the live
        task made from it is returned (``created: false``)."""
        from boss_engine.vigil import sample

        org = _org(request)
        try:
            with begin(engine) as c:
                return sample.use(c, settings(), org, actor=_who(request))
        except Exception as error:  # noqa: BLE001
            _fail(error)

    @router.post("/demo-fleet")
    @permit(P.VIGIL_MANAGE, scope=Scope.org())
    def load_demo_fleet(request: Request, body: DemoFleetBody) -> dict[str, Any]:
        """Make the Operations project if there is none and load the demo fleet into it (the
        ``vigil_demo_fleet`` workflow, run by the worker; about two minutes). A load already
        under way is returned rather than started twice."""
        org = _org(request)
        try:
            with begin(engine) as c:
                return operations.load_demo_fleet(c, settings(), org, actor=_who(request),
                                                  weeks=body.weeks)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    return router
