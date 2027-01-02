"""The Project experience API (BOSSAPP-913 / 914): docs/product/PROJECT_EXPERIENCE_CONTRACT.md.

GET  /v1/projects/summary                         §1  the Projects list (cards)
GET  /v1/projects/{id}/overview                   §2  the Overview tab
GET  /v1/projects/{id}/work?state=&q=             §3  the Work tab
GET  /v1/projects/{id}/runs?status=&wf=&q=        the Runs tab: run history and the last good run
GET  /v1/projects/{id}/work/{work}/story          §3  one piece of work, step by step (drawer 05b)
POST /v1/projects/{id}/work                       §3  new work, through THE start door
GET  /v1/projects/{id}/work/plan?kind=&workflow_key=&detail=  §3  Helm's plan: strip, estimates, options
POST /v1/projects/{id}/work/understand            §3  Helm's understanding: the brief, one turn
POST /v1/projects/{id}/work/staffing              §3  the start card's agents: who, why, swaps (T5)
POST /v1/projects/{id}/plan                       §6  New work › Add to Next (nothing starts)
GET  /v1/projects/{id}/knowledge                  §4  Repo & knowledge
GET  /v1/projects/{id}/deployments                §5  Deployments
GET  /v1/projects/{id}/captain                    §7  the captain and squad
POST /v1/projects/{id}/captain                    §7  change the captain (owner/admin)
GET  /v1/projects/{id}/onboarding                 §8  the onboarding agent's record
POST /v1/projects/{id}/onboarding/start           §8  start (or show) onboarding
POST /v1/projects/{id}/onboarding/backlog/accept §8  accept proposed backlog onto Roadmap › Next
GET  /v1/projects/{id}/onboarding/deploy-target   §8  what "Use for staging" will make
POST /v1/projects/{id}/onboarding/deploy-target   §8  make it in place (step-up), the row turns green
GET  /v1/projects/{id}/hosts/{host}/free-port         the port a new target there would get
GET  /v1/projects/{id}/plan                       §6  the Roadmap's Now · Next · Later lanes
POST /v1/projects/{id}/plan/{item}                §6  move an accepted item (Next ↔ Later, order)
POST /v1/projects/onboarding/execute                  the worker's leased onboarding job
GET  /v1/jump?q=&project_id=                      §9  ⌘K
GET  /v1/projects/{id}/settings                   §11 Project › Settings (sections + actions)
GET  /v1/projects/{id}/demo-logins                §11 demo users per environment (names only)
GET  /v1/projects/{id}/demo-logins/reveal?env=    §11 the passwords: owner/admin + step-up
GET  /v1/projects/{id}/health                     §12 the Health tab

Reads are one round trip per tab and scoped like every project read (project:read). Every write
goes through a path that already exists (the start door, the jobs queue) except the captain
choice, which is new state.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from boss_engine.config import get_settings
from boss_engine.db import begin, get_engine
from boss_engine.identity import P, Scope, authenticated, permit
from boss_engine.services.project_experience.add_project import MAX_DIRECTIVE

router = APIRouter(tags=["projects"])
_settings = get_settings()
_engine = get_engine(_settings)


def _missing(error: LookupError) -> HTTPException:
    return HTTPException(status_code=404, detail=str(error) or "Not found.")


def _require_project(connection, project_id: str) -> None:
    from boss_engine.services.project_experience.common import require_project

    try:
        require_project(connection, project_id)
    except LookupError as error:
        raise _missing(error) from None


def _actor(request: Request) -> str:
    from apps.api.app import identity_guard
    from apps.api.app.main import current_api_principal

    ctx = identity_guard.request_auth(request)
    if ctx is not None:
        return identity_guard.actor_for(ctx)
    return current_api_principal.get() or "operator"


def _legacy_bar(connection, project_id: str, permission: str) -> None:
    """Pre-identity installs (shadow mode): the legacy membership bar, as the archive and start
    routes keep it. Under enforce, @permit has decided already."""
    from apps.api.app import identity_guard
    from apps.api.app.main import (current_api_principal, current_transport_authenticated,
                                   require_project_actor)

    principal = current_api_principal.get()
    if not identity_guard.identity_enforced() and principal and current_transport_authenticated.get():
        require_project_actor(connection, project_id, principal, permission)


# ── §1 the Projects list ────────────────────────────────────────────────────────────────────

@router.get("/v1/projects/summary")
@authenticated(note="Lists only the projects visible_project_rows says the caller may read "
                    "(project:read per project), the same answer as GET /v1/projects.")
def projects_summary(request: Request, include_archived: bool = False) -> dict[str, Any]:
    from apps.api.app.main import visible_project_rows
    from boss_engine.services.project_experience import overview

    from boss_engine.bootstrap import INTERNAL_PROJECT_TYPES

    # An internal project (Operation Vigil's repo-less Operations project, BOSSAPP-1675/1678) is
    # where Vigil keeps its tasks, not a project a person opens: no card, no rail row. But its
    # DECISIONS need a person (a health skill waits for approval there), so it is returned apart,
    # as `internal_items`, for the approval counts and Approvals' "also waiting" (re-test #549).
    visible = visible_project_rows(request, include_archived=include_archived)
    rows = [r for r in visible if str(r.get("project_type") or "app") not in INTERNAL_PROJECT_TYPES]
    internal_rows = [r for r in visible if str(r.get("project_type") or "app") in INTERNAL_PROJECT_TYPES]
    with begin(_engine) as connection:
        from boss_engine.services.project_experience.cards import live_work

        # What moves now, read ONCE for the cards and their extras (it was read twice).
        live = live_work(connection, [str(r["id"]) for r in rows])
        # The install's untouched bootstrap project is not "a project" (00a-02/13/34): the
        # rail, Projects and first run never list it.
        items = [i for i in overview.summary(connection, [str(r["id"]) for r in rows], live=live)
                 if not i.get("placeholder")]
        internal_type = {str(r["id"]): str(r.get("project_type") or "") for r in internal_rows}
        internal_items = [{**i, "internal": True, "project_type": internal_type[i["id"]]}
                          for i in overview.summary(connection, list(internal_type))]
        # Screen 02's card facts (ring, status lines, crew, caps): cards.extras, batched.
        from boss_engine.services.project_experience import cards

        more = cards.extras(connection, [i["id"] for i in items], live=live)
    for item in items:
        item.update(more.get(item["id"], {}))
    caps = [i["week_cap_usd"] for i in items if i.get("week_cap_usd") and not i.get("archived")]
    first_run = not any(i.get("repo") for i in items)
    return {"items": items, "first_run": first_run,
            "week_cap_usd": round(sum(caps), 2) if caps else None,
            "first_run_href": "?area=projects&first_run=1" if first_run else None,
            "internal_items": internal_items}


# ── §2 Overview, §3 Work, §4 Knowledge, §5 Deployments, §12 Health ──────────────────────────

@router.get("/v1/projects/{project_id}/overview")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_overview(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import overview

    with begin(_engine) as connection:
        try:
            return overview.view(connection, project_id)
        except LookupError as error:
            raise _missing(error) from None


@router.get("/v1/projects/{project_id}/work")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_work(project_id: str, state: Optional[str] = None, q: Optional[str] = None
                 ) -> dict[str, Any]:
    from boss_engine.services.project_experience import work

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return work.view(connection, project_id, state=state or None, q=q or None)


@router.get("/v1/projects/{project_id}/runs")
@permit(P.WORKFLOW_RUN_READ, scope=Scope.project(path="project_id"))
def project_runs(project_id: str, status: Optional[str] = Query(default=None, max_length=20),
                 wf: Optional[str] = Query(default=None, max_length=200),
                 q: Optional[str] = Query(default=None, max_length=200),
                 limit: int = Query(default=60, ge=0, le=200)) -> dict[str, Any]:
    """THE PROJECT'S RUNS (BOSSAPP-1575): run history newest first, filtered by bucket
    (running · waiting · done · failed · stopped), workflow and words, with counts and the
    last good run. A run on a work item the viewer may not read is left out. `limit=0` answers
    only whether the project page's switch is on (`enabled`)."""
    from boss_engine.services.project_experience import overview, runs

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        if limit == 0:
            return runs.view(connection, project_id, limit=0, enabled=overview.page_v2())

        def hidden(ids):
            from apps.api.app.main import _hidden_work_items

            return _hidden_work_items(connection, project_id, list(ids))

        try:
            return runs.view(connection, project_id, status=status or None, wf=wf or None,
                             q=q or None, limit=limit, hidden=hidden,
                             enabled=overview.page_v2())
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None


@router.get("/v1/projects/{project_id}/work/plan")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_work_plan(project_id: str, kind: str = "feature",
                      workflow_key: Optional[str] = None, detail: bool = False,
                      app: Optional[str] = None, new_app: bool = False) -> dict[str, Any]:
    """Helm's plan for new work (screen 05): the workflow Start would run for this kind (or the
    one picked with "change"), its real steps as a strip, time and cost from this project's own
    history, and the workflows "change" offers. `detail` (the New work modal): the workflow's
    steps, each option's steps and estimate, and the issue / target / tell defaults. `app` (an
    "+ Add a feature" door, AR-20): `anchor` says which app's branch and change Start builds
    onto, or `anchor_error` why that app is not one of this project's."""
    from boss_engine.services.project_experience import new_work

    kind = (kind or "feature").strip().lower()
    if kind not in new_work.KINDS:
        raise HTTPException(status_code=422, detail={
            "error": "bad_kind", "message": "kind is feature, bug or ticket."})
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            out = new_work.plan(connection, project_id, kind, workflow_key or None,
                                detail=detail)
        except LookupError as error:
            raise HTTPException(status_code=422, detail={
                "error": "unknown_workflow", "message": str(error)}) from None
        out["app_choices"] = new_work.app_choices(connection, project_id)
        try:
            out["anchor"] = new_work.work_anchor(connection, project_id, app, new_app=new_app)
        except (LookupError, ValueError) as error:
            out["anchor"] = None
            out["anchor_error"] = str(error)
        return out


@router.get("/v1/projects/{project_id}/work/{work_id}/story")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_work_story(project_id: str, work_id: str) -> dict[str, Any]:
    """The work drawer (screen 05b): each station in words with its proof link, the run's
    number, duration, preview and cost split."""
    from boss_engine.services.project_experience import work_story

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            return work_story.story(connection, project_id, work_id)
        except LookupError as error:
            raise _missing(error) from None


@router.get("/v1/projects/{project_id}/builds/{run_id}/explained")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_build_explained(project_id: str, run_id: str) -> dict[str, Any]:
    """The build page's "What was discussed / What was built": the panel's decisions and the
    build's outputs in a few bullets (explained.for_build), stored once the build completed."""
    from boss_engine.services.project_experience import explained

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            return explained.for_build(connection, project_id, run_id)
        except LookupError as error:
            raise _missing(error) from None


class UnderstandBody(BaseModel):
    kind: str = Field("feature", description="feature | bug | ticket")
    text: str = Field("", description="The person's words, as typed (an issue link is read).")
    #: The conversation so far, oldest first: [{from: "you"|"helm", text, ask?}].
    chat: list[dict[str, Any]] = Field(default_factory=list)
    #: The card as the person sees it now (their own edits included).
    brief: Optional[dict[str, Any]] = None
    #: A Rewrite's direction ("smaller first step").
    hint: str = ""
    #: The modal's draft id: the turn's transcript is kept on its own thread.
    draft: str = ""
    workflow_key: Optional[str] = None


#: Helm's reads (re-walk 5, Q-2): a small pool of their own, so a read past its bound finishes in
#: the background without holding the request, and a burst of them cannot take the API's threads.
from concurrent.futures import ThreadPoolExecutor as _Pool

_HELM_READS = _Pool(max_workers=6, thread_name_prefix="helm-read")
#: How long past the bound the request waits for a read that is finishing (its commit, its JSON).
_HELM_GRACE_S = 0.5


@router.post("/v1/projects/{project_id}/work/understand")
@permit(P.ASSISTANT_CHAT, scope=Scope.project(path="project_id"))
def project_work_understand(project_id: str, payload: UnderstandBody,
                            request: Request) -> dict[str, Any]:
    """HELM'S UNDERSTANDING (the New work modal): one turn through the one agent pipeline that
    returns the brief — title, what changes, area from the code graph, done when, risk, Helm's
    additions marked — updated from the whole conversation, plus what Helm says and the one
    question it may ask. No model, or no time: `status: no_model`, and Start uses the words."""
    import re as _re

    from boss_engine.services.project_experience import new_work, understanding

    kind = (payload.kind or "feature").strip().lower()
    if kind not in new_work.KINDS:
        raise HTTPException(status_code=422, detail={
            "error": "bad_kind", "message": "kind is feature, bug or ticket."})
    draft = _re.sub(r"[^A-Za-z0-9_-]", "", payload.draft or "")[:40]
    from boss_engine.services import chat_turns

    # NEVER A TRANSACTION ACROSS THE MODEL'S 15-40 s (re-walk 2, N-4): what the turn wrote before
    # the model is asked (an agent's acting events hold the org's audit lock) is committed first,
    # so a start card's read, a sign-in or any audited write in the org never waits on Helm.
    from apps.api.app.request_metrics import left_of, request_age_s

    actor = _actor(request)
    chat = [m for m in payload.chat if isinstance(m, dict)][-24:]

    def read() -> dict[str, Any]:
        # A read that waited in the queue past its bound has already been answered `no_model`;
        # it never takes a DB connection for work nobody will read (review of #512).
        if left_of(understanding.READ_SECONDS) <= 0:
            return understanding.out_of_time(chat, seconds=request_age_s())
        with _engine.connect() as connection:
            _require_project(connection, project_id)
            workflows = new_work.options(connection, project_id, kind)
            # THE 15 S BOUND RUNS FROM THE REQUEST'S ARRIVAL (re-walk 4, Q-2): the queue for a
            # worker, the identity check and the reads above spend it too.
            with chat_turns.committing_before_model_calls(connection):
                out = understanding.understand(
                    connection, _settings, project_id, actor=actor, kind=kind,
                    words=payload.text or "", chat=chat,
                    brief=payload.brief, hint=payload.hint or "", draft=draft,
                    workflows=workflows, seconds=left_of(understanding.READ_SECONDS))
            connection.commit()
            return out

    # A HARD BOUND, WHATEVER INSIDE IGNORES IT (re-walk 5, Q-2: `no_model` after 23.4 s against
    # 15). The model call is cut by call_deadline, but the turn's own DB work is not: a write that
    # queues behind another turn's lock on the org's audit row or the draft's thread, a slow
    # commit, an adapter that overruns its timeout. The read runs on its own connection in a
    # worker; the person gets the answer when it is ready, or `no_model` at the bound — and the
    # worker finishes (and commits) on its own.
    import contextvars
    from concurrent.futures import TimeoutError as _Late

    job = _HELM_READS.submit(contextvars.copy_context().run, read)
    try:
        return job.result(timeout=left_of(understanding.READ_SECONDS) + _HELM_GRACE_S)
    except _Late:
        return understanding.out_of_time(chat, seconds=request_age_s())


#: THE BRIEF'S LIMIT (AR-21) is the directive's (add_project.MAX_DIRECTIVE): longer words are
#: refused with a 422 that says so, never cut. The console's New work box reads the same number
#: (apps/web/lib/new-work.ts MAX_BRIEF_CHARS; a test keeps the two equal).
_MAX_BRIEF = MAX_DIRECTIVE


class NewWorkBody(BaseModel):
    kind: str = Field("feature", description="feature | bug | ticket")
    text: str = Field(..., max_length=_MAX_BRIEF, description="What to do, in the person's words.")
    #: THE APP IT BUILDS ONTO (AR-20): an "+ Add a feature" door's `app` (a build's run id or
    #: the app's key). Start then continues that app's lineage — its branch, its open PR — as
    #: the start door's `extends_run_id`; a name that is no app of this project is refused.
    app: Optional[str] = None
    #: "Create a new app": never built onto an existing one.
    new_app: bool = False
    #: Nothing named: build onto the project's only app, or ask which (the New work modal
    #: sends it). Unset, nothing named stays a fresh build, as it always was for every caller.
    infer_app: bool = False
    #: THE PROFILE THE PERSON PICKED (BOSSAPP-1334): lean | balanced | strict, the build runs on
    #: it (run input `profile`, bound to the build step). Empty: the project's default.
    profile: Optional[str] = None
    #: THE QUALITY BAR FOR THIS RUN (BOSSAPP-1362, New work's Quality chip): prototype |
    #: standard | production. Empty: the project's. The start door checks it: below the
    #: project's bar needs settings:update.
    quality_bar: Optional[str] = None
    title: Optional[str] = None
    #: Where the suggestion came from (an onboarding candidate's ref, a roadmap item).
    source_ref: Optional[str] = None
    #: The issue it came from (GitHub / Plane), kept on the run for the row's #12 chip.
    source_url: Optional[str] = None
    #: "change" on Helm's plan: another active product workflow of this project.
    workflow_key: Optional[str] = None
    #: The named workflow's own declared inputs, as values (a card for "run api_onboarding" sends
    #: them here rather than burying them in the words). Used only with `workflow_key`; the run's
    #: own title / directive / repository are never replaced by them.
    inputs: Optional[dict[str, Any]] = None
    #: The console's readiness sheet: start although these are missing (the start door's own).
    start_anyway: Optional[list[str]] = None
    accept: Optional[list[str]] = None
    dedupe_key: Optional[str] = None
    #: Helm's understanding as confirmed (the New work modal): it becomes the run's directive
    #: (the work's spec), and its `done_when` the build's acceptance criteria (the PR checklist).
    brief: Optional[dict[str, Any]] = None
    #: The criteria on their own (a planned item started later carries them this way).
    acceptance_criteria: Optional[list[str]] = None
    priority: Optional[str] = None
    #: Who else to tell (an email or a channel), for the workflow's notify step.
    notify_channel: Optional[str] = None
    #: The Issue chip: {"mode": "create"} files the work in the project's tracker first.
    issue: Optional[dict[str, Any]] = None
    #: THE START CARD'S SWAPS (BOSSAPP-1568): {step_id: role_key}, this run only. Checked here
    #: (start_card_staffing.start_agents: on duty, the step's kind of work, Passport, whoever
    #: builds never checks) and recorded with what they move as input.step_agents; 422 refused.
    step_agents: Optional[dict[str, str]] = None


def _brief_fields(payload: "NewWorkBody", said: str) -> dict[str, Any]:
    """The directive, title and criteria a confirmed brief gives the run (else the words)."""
    from boss_engine.services.project_experience import understanding

    brief = payload.brief if isinstance(payload.brief, dict) else None
    from boss_engine.services.project_experience.add_project import (MAX_DIRECTIVE,
                                                                     MAX_DONE_WHEN_CHARS)

    # Whole criteria and a whole brief (BOSSAPP-1212): only the quoted words are trimmed.
    criteria = [" ".join(str(c).split())[:MAX_DONE_WHEN_CHARS] for c in
                ((brief or {}).get("done_when") or payload.acceptance_criteria or [])
                if str(c or "").strip()][:12]
    out: dict[str, Any] = {"directive": understanding.directive(said, brief)[:MAX_DIRECTIVE]}
    if criteria:
        out["acceptance_criteria"] = criteria
    if brief and str(brief.get("title") or "").strip():
        out["title"] = " ".join(str(brief["title"]).split())[:80]
    prio = (payload.priority or "").strip().lower()
    if prio in understanding.PRIORITIES:
        out["priority"] = prio
    if (payload.notify_channel or "").strip():
        out["notify_channel"] = " ".join(payload.notify_channel.split())[:200]
    return out


def _title_of(text_in: str, fallback: str) -> str:
    """THE SHORT TITLE stored when work is created (titles.shorten): a name like "Add SLA
    timers to tickets", never the brief's first 80 characters cut mid-sentence. The run, its
    build and its pull request all carry it; the brief stays whole in `directive`."""
    from boss_engine.services.project_experience.titles import shorten

    return shorten(text_in or "", 6) or fallback


def _run_words(payload: "NewWorkBody", said: str, kind: str, project_name: str, *,
               link: Optional[str] = None, ticket: Optional[dict[str, Any]] = None
               ) -> tuple[str, dict[str, Any]]:
    """(the run's title, its directive and the brief's fields): ONE derivation for Start and
    the start card, so the card's proposal is the one Start reuses (same prompt, same store)."""
    from boss_engine.services.project_experience import new_work
    from boss_engine.services.project_experience.titles import strip_label

    briefed = _brief_fields(payload, said)
    title = (strip_label(" ".join((payload.title or "").split()))[:80]
             or briefed.pop("title", None)
             or (new_work.ticket_title(said, link, ticket) if kind == "ticket" else None)
             or _title_of(said, project_name))
    briefed.pop("title", None)
    return title, briefed


def _with_inputs(payload: "NewWorkBody", chosen: dict[str, Any],
                 run_input: dict[str, Any]) -> dict[str, Any]:
    """The named workflow's own declared inputs under the run's words (422 for any other)."""
    if not (payload.workflow_key and isinstance(payload.inputs, dict) and payload.inputs):
        return run_input
    # ONLY WHAT THE WORKFLOW DECLARES. A card's inputs are a caller's words: one the
    # version's input_schema does not list (ticket, repository, source_ref, profile,
    # extends_run_id …) would be carried into the run as if BOSS had set it.
    from boss_engine.services.workflows import declared_input_names

    spec = (chosen.get("resolved") or {}).get("spec") or {}
    if isinstance(spec, str):
        import json as _json

        spec = _json.loads(spec or "{}")
    schema = spec.get("input_schema") if isinstance(spec, dict) else {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    allowed = {str(n) for n in props} if isinstance(props, dict) \
        else set(declared_input_names(schema))
    stray = sorted(str(k) for k in payload.inputs if str(k) not in allowed)
    if stray:
        raise HTTPException(status_code=422, detail={
            "error": "undeclared_inputs",
            "message": f"{payload.workflow_key} does not declare: {', '.join(stray)}. "
                       f"It takes: {', '.join(sorted(allowed)) or 'no inputs'}."})
    return {**{str(k): v for k, v in payload.inputs.items()}, **run_input}


def _start_keys(chosen: dict[str, Any]) -> dict[str, str]:
    from boss_engine.services import start_project

    if chosen.get("workflow_key"):
        return {"workflow_key": str(chosen["workflow_key"]), "work_class": ""}
    return {"workflow_key": "",
            "work_class": str(chosen.get("work_class") or start_project.NEW_APP_CLASS)}


def _card_agents(project_id: str, run_input: dict[str, Any], chosen: dict[str, Any],
                 picks: dict[str, Any]) -> dict[str, str]:
    """input.step_agents for the person's swaps, or a 422 that names every refused swap."""
    from boss_engine.services import start_card_staffing

    if not isinstance(picks, dict):
        raise HTTPException(status_code=422, detail={
            "error": "bad_step_agents", "message": "step_agents is {step id: agent key}."})
    try:
        return start_card_staffing.start_agents(
            _engine, _settings, project_id, run_input=run_input, picks=picks,
            **_start_keys(chosen))
    except start_card_staffing.PickRefused as refused:
        raise HTTPException(status_code=422, detail={
            "error": "step_agent_refused", "message": str(refused),
            "refused": refused.refused}) from None


def _may_show(request: Request, permission: str, project_id: str, *,
              step_up_later: bool = False) -> bool:
    """DISPLAY ONLY: should the console SHOW this caller a control that needs `permission` here?
    A read, never a refusal (nothing is recorded), and never the authority for an action: the
    action's own route still decides it (@permit).

    `step_up_later`: a permission held but needing a fresh second factor (agent:publish is
    step_up) counts as held — the step-up is asked when the action is taken, as the console's
    own permission check says (an Admin read `can_add_agents: false` until they had just stepped
    up: walk A-2, 2026-12-07). Only for an interactive SIGN-IN SESSION, the one caller that can
    step up: a personal access token or a run token never can, so for them it stays false.
    Off by default, so a step-up permission passed here is never relaxed by accident."""
    from apps.api.app import identity_guard
    from apps.api.app.routers.identity_access import request_identity
    from boss_engine.identity import authz
    from boss_engine.identity.scope import ResolvedScope

    mode = getattr(request.state, "identity_mode", None) or identity_guard.IDENTITY_MODE.get() or ""
    if mode in ("", "off"):
        return True
    ctx = getattr(request.state, "identity", None) or request_identity(request)
    if ctx is None:
        return mode != "enforce"
    try:
        scope = ResolvedScope.in_project(ctx.principal.org_id, project_id)
        # A QUESTION (nothing audited): it must never wait on the org's audit lock (N-4).
        decided = authz.check(ctx, permission, scope, question=True)
        if decided.allowed:
            return True
        can_step_up = (ctx.session is not None and ctx.credential is None
                       and ctx.run_token is None)
        return bool(step_up_later and can_step_up
                    and decided.reason == authz.DenyReason.STEP_UP_REQUIRED)
    except Exception:  # noqa: BLE001 — unsure is no
        return False


class StaffingBody(NewWorkBody):
    #: The words as typed so far (may be empty: the defaults are shown).
    text: str = Field("", max_length=_MAX_BRIEF)
    #: The console's word that the words are settled (Helm read them, or the box lost focus):
    #: only then may the decision model be asked. Typing sends false: the rule's pick shows.
    judge: bool = True


#: A person's card may ask the model at most once per this many seconds per project; a call
#: inside the window shows what is already judged, or the rule's pick (it never waits).
#: Counted in Postgres (identity_rate_limits), so every API process shares the window
#: (BOSSAPP-1640: no limit is kept in one process's memory).
JUDGE_EVERY_S = 6
JUDGE_BUCKET = "staffing.judge"


def _may_judge_now(actor: str, project_id: str) -> bool:
    from boss_engine.identity import ratelimit

    try:
        with begin(_engine) as connection:
            # Only a judgment that runs counts: someone who keeps typing gets one every window.
            return ratelimit.hit(JUDGE_BUCKET, f"{actor}|{project_id}", limit=1,
                                 window_seconds=JUDGE_EVERY_S, db=connection,
                                 count_denied=False).allowed
    except Exception:  # noqa: BLE001 — an unreadable window: the rule's pick shows, no model call
        return False


def forget_judged() -> None:
    """Every person's window ends now (tests: 'past the per-person window')."""
    from sqlalchemy import text

    with begin(_engine) as connection:
        connection.execute(text("DELETE FROM identity_rate_limits WHERE bucket = :b"),
                           {"b": JUDGE_BUCKET})


@router.post("/v1/projects/{project_id}/work/staffing")
# A read (R5): who BOSS would pick for each step, by the rule or the judgment already kept. It
# never asks the model and writes no row; a caller who may start work asks for the judgment at
# /work/staffing/judge.
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"), readonly_post=True)
def project_work_staffing(project_id: str, payload: StaffingBody,
                          request: Request) -> dict[str, Any]:
    """THE START CARD'S AGENTS (BOSSAPP-1568): who BOSS picks for every step of the work this
    body would start, why, every agent that could take each swappable step (and why the others
    cannot), a weak match's template, and the person's `step_agents` swaps applied — with what
    they move (Preview follows Build; whoever builds never checks) and the swaps refused. Writes
    nothing: the judgment shown is the one already kept (the store Start reads), else the rule's.
    Anyone who may read the project sees the picks."""
    return _staffing_card(project_id, payload, request, judge=False)


@router.post("/v1/projects/{project_id}/work/staffing/judge")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(path="project_id"))
def project_work_staffing_judge(project_id: str, payload: StaffingBody,
                                request: Request) -> dict[str, Any]:
    """THE START CARD'S JUDGMENT: asks the decision model (once, cached per project, version and
    prompt — the store Start reads) for the words this body carries, and answers the card as
    /work/staffing does. A WRITE: the model call's reservation and receipt and the kept
    proposal, so only a caller who may start work asks. It never waits past the card's cap
    (`pending`: read the card again shortly)."""
    return _staffing_card(project_id, payload, request, judge=True)


def _staffing_card(project_id: str, payload: StaffingBody, request: Request, *,
                   judge: bool) -> dict[str, Any]:
    from boss_engine.services import start_card_staffing, start_project
    from boss_engine.services.project_experience import new_work

    kind = (payload.kind or "feature").strip().lower()
    if kind not in new_work.KINDS:
        raise HTTPException(status_code=422, detail={
            "error": "bad_kind", "message": "kind is feature, bug or ticket."})
    said = (payload.text or "").strip()
    with begin(_engine) as connection:
        try:
            page = start_project.view(connection, project_id)
        except LookupError as error:
            raise _missing(error) from None
        try:
            chosen = new_work.choose(connection, project_id, kind, payload.workflow_key or None)
        except LookupError as error:
            raise HTTPException(status_code=422, detail={
                "error": "unknown_workflow", "message": str(error)}) from None
    run_input: dict[str, Any] = {}
    if said:
        link = (payload.source_url or "").strip() or (new_work.ticket_link(said)
                                                      if kind == "ticket" else None)
        title, briefed = _run_words(payload, said, kind, page["name"], link=link)
        run_input = _with_inputs(payload, chosen, {"title": title, "work_kind": kind, **briefed})
    # The judge route is declared workflow:run:start; the read asks only to show the buttons.
    may_start = True if judge else _may_show(request, P.WORKFLOW_RUN_START, project_id)
    judged = judge and bool(said) and payload.judge \
        and _may_judge_now(_actor(request), project_id)
    # THE CARD'S WAIT FOR THE JUDGMENT IS COUNTED FROM THE REQUEST'S ARRIVAL (re-walk 4, N-4):
    # what the queue and the reads above already spent comes off READ_WAIT_SECONDS.
    from apps.api.app.request_metrics import left_of

    out = start_card_staffing.card(
        _engine, _settings, project_id, run_input=run_input,
        picks={str(k): str(v) for k, v in (payload.step_agents or {}).items()},
        may_judge=judged, wait_s=left_of(start_card_staffing.READ_WAIT_SECONDS),
        **_start_keys(chosen))
    if judge and said and payload.judge and not judged \
            and (out.get("model") or {}).get("status") != "decided":
        # Asked again inside the window: the console reads it again shortly (it never waits).
        out["pending"] = True
    out["can_start"] = may_start
    out["can_add_agents"] = _may_show(request, P.AGENT_PUBLISH, project_id,
                                       step_up_later=True)
    if not may_start:
        # G9: whom to ask — the project's owners, who hold workflow:run:start (names only).
        from boss_engine.services.ticket_reach import owner_names

        try:
            with begin(_engine) as connection:
                out["ask"] = owner_names(connection, project_id)
        except Exception:  # noqa: BLE001 — the card still says what is needed
            out["ask"] = []
    return out


@router.post("/v1/projects/{project_id}/work")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(path="project_id"))
def project_new_work(project_id: str, payload: NewWorkBody, request: Request) -> dict[str, Any]:
    """New work through THE start door (start_delivery_workflow), exactly as the project page's
    "What should we add?" box starts it: the project's mapped small-feature workflow (or Minor
    Feature) on its repository, or its new-app default when it has none. Consent, readiness and
    step-up refusals pass through unchanged so the console's existing sheets handle them."""
    from apps.api.app import identity_guard
    from apps.api.app.main import start_delivery_workflow
    from apps.api.app.request_bodies import WorkflowStartBody
    from boss_engine.services import start_project
    from boss_engine.services.project_experience import new_work, work
    from boss_engine.services.project_experience.common import project_href

    kind = (payload.kind or "feature").strip().lower()
    if kind not in ("feature", "bug", "ticket"):
        raise HTTPException(status_code=422, detail={
            "error": "bad_kind", "message": "kind is feature, bug or ticket."})
    said = (payload.text or "").strip()
    if not said:
        raise HTTPException(status_code=422, detail={
            "error": "text_required", "message": "Say what to do."})
    try:
        new_work.chosen_profile(payload.profile)
    except ValueError as error:
        raise HTTPException(status_code=422, detail={
            "error": "bad_profile", "message": str(error)}) from None
    # Before a tracker issue or the start door (BOSSAPP-1161). The image's manifest, not
    # the opt-in enable sentence.
    from boss_engine.services import stacks

    feature_brief = payload.brief if isinstance(payload.brief, dict) else {}
    prose = [said]
    for key in ("title", "problem", "who_uses", "done_when"):
        value = feature_brief.get(key)
        if isinstance(value, str) and value.strip():
            prose.append(value)
        elif isinstance(value, list):
            prose.extend(str(item) for item in value if str(item).strip())
    must = feature_brief.get("must_haves")
    if isinstance(must, list):
        prose.extend(str(item) for item in must if str(item).strip())
    elif isinstance(must, str) and must.strip():
        prose.append(must)
    image_block = stacks.image_stack_block(
        *prose, required_stack=feature_brief.get("required_stack"))
    if image_block:
        raise HTTPException(status_code=409, detail=image_block)
    with begin(_engine) as connection:
        page = None
        try:
            page = start_project.view(connection, project_id)
        except LookupError as error:
            raise _missing(error) from None
        try:
            chosen = new_work.choose(connection, project_id, kind, payload.workflow_key or None)
        except LookupError as error:
            raise HTTPException(status_code=422, detail={
                "error": "unknown_workflow", "message": str(error)}) from None
        # THE APP NAMED BY THE DOOR (AR-20): built onto, or refused — never a fresh build on
        # the default branch under a modal that said it was adding to the app.
        try:
            anchor = new_work.work_anchor(connection, project_id, payload.app,
                                          new_app=payload.new_app, infer=payload.infer_app)
        except ValueError as error:
            raise HTTPException(status_code=422, detail={
                "error": "app_selection_required", "message": str(error)}) from None
        except new_work.AnchorClosed as error:
            raise HTTPException(status_code=409, detail={
                "error": "change_closed", "message": str(error)}) from None
        except LookupError as error:
            raise HTTPException(status_code=404, detail={
                "error": "unknown_app", "message": str(error)}) from None
    if anchor:
        # BUILDING ONTO AN APP CHANGES THAT APP'S BUILD, its branch and its change: the same
        # permission Change it needs on it (code_task:steer), beyond starting work here.
        from apps.api.app.routers.identity_access import require_permission

        require_permission(request, P.CODE_TASK_STEER, project_id, label="new_work.app")
    repo = (page.get("repo") or {}).get("full_name")
    # A TICKET OF A CONNECTED SYSTEM (BOSSAPP-1047) — a Jira/Plane link, or a bare key like
    # LEND-12 of a project the connection knows — is read ONCE, here, before anything starts,
    # and travels as input.ticket (the start door is handed it, so it does not read it again).
    from apps.api.app.main import _ticket_for_start

    ticket, ticket_note = _ticket_for_start(
        project_id, {"directive": said, "source_url": payload.source_url or ""})
    # A TICKET pasted as a link keeps the link (the row's #12 chip); so does work started from an
    # issue the onboarding agent found (`issue:12`) or a roadmap item that carries one.
    link = (payload.source_url or "").strip() or (new_work.ticket_link(said) if kind == "ticket"
                                                  else None)
    if not link and ticket and kind == "ticket":
        link = ticket.get("url") or None
    issue = new_work.issue_of(payload.source_ref, link, repo) or (
        new_work.issue_of_ticket(ticket) if ticket else None)
    title, briefed = _run_words(payload, said, kind, page["name"], link=link, ticket=ticket)
    run_input: dict[str, Any] = _with_inputs(payload, chosen,
                                             {"title": title, "work_kind": kind, **briefed})
    # THE START CARD'S SWAPS, checked BEFORE anything is written (a tracker issue, a run): a
    # refused swap is a 422 that leaves nothing behind.
    card_agents = (_card_agents(project_id, run_input, chosen, payload.step_agents)
                   if payload.step_agents else None)
    # THE ISSUE CHIP's "create": the work is filed in the project's tracker first, so the run,
    # its row and its pull request carry the issue. A tracker that refuses never stops Start.
    issue_error = None
    if not issue and isinstance(payload.issue, dict) and payload.issue.get("mode") == "create":
        with begin(_engine) as connection:
            made = new_work.create_issue(connection, project_id, title=title,
                                         body=briefed["directive"])
        issue = made.get("issue")
        issue_error = made.get("error")
        if issue:
            link = issue["external_url"]
    if repo:
        run_input["repository"] = repo
    if anchor:
        run_input["extends_run_id"] = anchor["run_id"]
        if anchor.get("mode") == "new_change":
            run_input["extends_from_default"] = True
    elif payload.new_app:
        # CREATE A NEW APP, the person's choice: its build starts from the default branch and
        # another app's unmerged branch in the repository never stops it (app_scope).
        run_input["new_app"] = True
    picked_profile = new_work.chosen_profile(payload.profile)
    if picked_profile:
        run_input["profile"] = picked_profile
    if (payload.quality_bar or "").strip():
        # Popped and checked by the start door (start_delivery_workflow), never stored as is.
        run_input["quality_bar"] = payload.quality_bar.strip().lower()
    if payload.source_ref or link:
        run_input["source_ref"] = str(payload.source_ref or link)[:200]
    if issue:
        run_input["source_url"] = str(issue["external_url"])[:500]
    body: dict[str, Any] = {"project_id": project_id, "input": run_input,
                            "actor": identity_guard.request_actor() or None}
    if chosen.get("workflow_key"):
        body["workflow_key"] = chosen["workflow_key"]
    else:
        body["work_class"] = chosen.get("work_class") or start_project.NEW_APP_CLASS
    if payload.start_anyway:
        body["start_anyway"] = list(payload.start_anyway)
    if payload.accept:
        body["accept"] = list(payload.accept)
    if payload.dedupe_key:
        body["dedupe_key"] = payload.dedupe_key
    started = start_delivery_workflow(WorkflowStartBody(**body), ticket=ticket or {},
                                      card_agents=card_agents or None)
    run_id = str(((started or {}).get("run") or {}).get("id") or "")
    with begin(_engine) as connection:
        if run_id and payload.source_ref:
            # Started from a roadmap item (plan.link_started): it leaves Next / Later.
            from boss_engine.services.project_experience import plan

            plan.link_started(connection, project_id, payload.source_ref, run_id)
        found = next((w for w in work.everything(connection, project_id) if w["id"] == run_id), None)
    out = {"work": found, "run_id": run_id or None,
           "href": project_href(project_id, tab="work", drawer=f"run:{run_id}") if run_id else
           project_href(project_id, tab="work"),
           "duplicate": bool(((started or {}).get("run") or {}).get("duplicate"))}
    for key in ("readiness", "precheck", "ignored_input", "extends"):
        if (started or {}).get(key):
            out[key] = started[key]
    if issue:
        out["issue"] = issue
    if issue_error:
        out["issue_error"] = issue_error
    if ticket:
        out["ticket"] = {k: ticket.get(k) for k in ("provider", "connection_id", "key", "url",
                                                    "title", "untrusted")}
    if ticket_note:
        out["ticket_note"] = ticket_note
    return out


@router.get("/v1/projects/{project_id}/knowledge")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_knowledge(project_id: str, scope: Optional[str] = None) -> dict[str, Any]:
    """`scope`: "app" (default — this project's part of a shared repository) or "repo"."""
    from boss_engine.services.project_experience import knowledge

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return knowledge.view(connection, project_id, scope=scope)


@router.get("/v1/projects/{project_id}/deployments")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_deployments(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import deployments

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return deployments.view(connection, project_id)


@router.get("/v1/projects/{project_id}/health")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_health(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import health

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return health.view(connection, project_id)


# ── §7 the captain ──────────────────────────────────────────────────────────────────────────

@router.get("/v1/projects/{project_id}/captain")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_captain(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import captain

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return captain.view(connection, project_id)


class CaptainBody(BaseModel):
    agent_id: str = Field(..., description="An agent id or role key of this project.")


@router.post("/v1/projects/{project_id}/captain")
@permit(P.PROJECT_UPDATE, scope=Scope.project(path="project_id"))
def project_captain_change(project_id: str, payload: CaptainBody, request: Request) -> Any:
    from boss_engine.services.project_experience import captain

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "member_manage")
        try:
            return captain.assign(connection, project_id, payload.agent_id, actor=_actor(request))
        except captain.CaptainRefused as refused:
            return JSONResponse({"error": "not_an_agent", "message": str(refused)},
                                status_code=422)


# ── §8 the onboarding agent ─────────────────────────────────────────────────────────────────

@router.get("/v1/projects/{project_id}/onboarding")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_onboarding(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import onboarding

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return onboarding.view(connection, project_id)


@router.post("/v1/projects/{project_id}/onboarding/start")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(path="project_id"))
def project_onboarding_start(project_id: str, request: Request) -> dict[str, Any]:
    """Start onboarding on demand (also started on project creation and when a repository is
    added). A run still moving is returned as it is."""
    from boss_engine.services.project_experience import onboarding

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "workflow_execute")
        # An archived project answers 409 through the app's ProjectArchived handler.
        return onboarding.start(connection, project_id, trigger="manual", actor=_actor(request))


class BacklogAcceptBody(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=50)
    lane: str = "next"
    titles: dict[str, str] = Field(default_factory=dict)


@router.post("/v1/projects/{project_id}/onboarding/backlog/accept")
@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(path="project_id"))
def project_onboarding_backlog_accept(project_id: str, payload: BacklogAcceptBody,
                                      request: Request) -> dict[str, Any]:
    """Screen 10's "Accept backlog": the chosen candidates, in the order given, go on the
    Roadmap's Next lane as accepted items (planned work). Nothing starts: a build starts only
    when a person starts an item. Idempotent."""
    from boss_engine.services.project_experience import onboarding

    if not payload.ids:
        raise HTTPException(status_code=422, detail={
            "error": "ids_required", "message": "Pick at least one item to accept."})
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            return onboarding.accept_backlog(connection, project_id, list(payload.ids),
                                             actor=_actor(request), lane=payload.lane,
                                             titles=payload.titles)
        except LookupError as error:
            raise _missing(error) from None
        except ValueError as error:
            raise HTTPException(status_code=422, detail={"error": "bad_lane",
                                                         "message": str(error)}) from None


def _refused(error: Exception) -> HTTPException:
    """A StackDeployError / HostNotUsable as {headline, action}: words, never raw JSON."""
    said = error.to_dict() if hasattr(error, "to_dict") else {"headline": str(error), "action": ""}
    return HTTPException(status_code=getattr(error, "status_code", 422), detail={
        "headline": said.get("headline") or str(error), "action": said.get("action") or "",
        "message": " ".join(x for x in (said.get("headline"), said.get("action")) if x)})


@router.get("/v1/projects/{project_id}/onboarding/deploy-target")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_onboarding_deploy_target(project_id: str,
                                     host_id: Optional[str] = None) -> dict[str, Any]:
    """What onboarding's "Use for staging" will make (its confirm sheet): what, where, port,
    manifest. Reads only; the port is the first free one in the host's range."""
    from boss_engine.services.deployment_fleet import HostNotUsable
    from boss_engine.services.project_experience import onboarding

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            return onboarding.staging_proposal(connection, project_id, host_id)
        except LookupError as error:
            raise _missing(error) from None
        except HostNotUsable as error:
            raise _refused(error) from None


class StagingTargetBody(BaseModel):
    host_id: Optional[str] = None
    port: Optional[int] = Field(default=None, ge=1, le=65535)


@router.post("/v1/projects/{project_id}/onboarding/deploy-target")
@permit(P.DEPLOYMENT_TARGET_MANAGE, scope=Scope.project(path="project_id"))
def project_onboarding_deploy_target_use(project_id: str, payload: StagingTargetBody,
                                         request: Request) -> dict[str, Any]:
    """Onboarding's "Use for staging", in place: the staging stack target on the offered host
    (this project's own, or a verified host its organisation shares), then the checklist row is
    done and the run moves on. deployment_target:manage asks for step-up, as Infra's create."""
    from boss_engine.services.deployment_fleet import HostNotUsable
    from boss_engine.services.project_experience import onboarding
    from boss_engine.services.stack_deploy import StackDeployError

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "providerops_manage")
        try:
            return onboarding.use_for_staging(connection, project_id, host_id=payload.host_id,
                                              port=payload.port, actor=_actor(request))
        except LookupError as error:
            raise _missing(error) from None
        except (HostNotUsable, StackDeployError) as error:
            raise _refused(error) from None


@router.get("/v1/projects/{project_id}/hosts/{host_id}/free-port")
@permit(P.HOST_READ, scope=Scope.project(path="project_id"))
def project_host_free_port(project_id: str, host_id: str,
                           app_name: Optional[str] = None) -> dict[str, Any]:
    """The port a new target on this host would get (deployment_fleet.suggest_port): the app's
    earlier port when free, else the first free one in the host's range. Infra's App target
    sheet suggests it."""
    from boss_engine.services.deployment_fleet import HostNotUsable, suggest_port, usable_host

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            host = usable_host(connection, host_id, project_id)
        except HostNotUsable as error:
            raise _refused(error) from None
        return {"host_id": host["id"], "address": host["address"],
                "port": suggest_port(connection, host, project_id=project_id,
                                     app_name=str(app_name or ""))}


# ── §6 the roadmap's plan (Now · Next · Later) ──────────────────────────────────────────────

@router.get("/v1/projects/{project_id}/plan")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_plan(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import plan

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return plan.lanes(connection, project_id)


@router.post("/v1/projects/{project_id}/plan")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(path="project_id"))
def project_plan_add(project_id: str, payload: NewWorkBody, request: Request) -> dict[str, Any]:
    """NEW WORK › ADD TO NEXT: the work goes on Roadmap › Next (ranked by its priority, then by
    Marshal) and nothing starts. The same body as Start; its later Start sends it again."""
    from boss_engine.services.project_experience import new_work, plan

    kind = (payload.kind or "feature").strip().lower()
    if kind not in new_work.KINDS:
        raise HTTPException(status_code=422, detail={
            "error": "bad_kind", "message": "kind is feature, bug or ticket."})
    said = (payload.text or "").strip()
    if not said:
        raise HTTPException(status_code=422, detail={
            "error": "text_required", "message": "Say what to do."})
    briefed = _brief_fields(payload, said)
    link = (payload.source_url or "").strip() or new_work.ticket_link(said)
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        if payload.workflow_key:
            try:
                new_work.choose(connection, project_id, kind, payload.workflow_key)
            except LookupError as error:
                raise HTTPException(status_code=422, detail={
                    "error": "unknown_workflow", "message": str(error)}) from None
        issue_error = None
        if not link and isinstance(payload.issue, dict) and payload.issue.get("mode") == "create":
            made = new_work.create_issue(connection, project_id,
                                         title=briefed.get("title") or _title_of(said, "New work"),
                                         body=briefed["directive"])
            link = (made.get("issue") or {}).get("external_url")
            issue_error = made.get("error")
        out = plan.add(connection, project_id, kind=kind, actor=_actor(request),
                       title=(payload.title or briefed.get("title") or _title_of(said, "")),
                       text_in=briefed["directive"], priority=briefed.get("priority", "normal"),
                       workflow_key=payload.workflow_key or None,
                       acceptance_criteria=briefed.get("acceptance_criteria"),
                       notify_channel=briefed.get("notify_channel"), source_url=link)
    if issue_error:
        out["issue_error"] = issue_error
    return out


class PlanMoveBody(BaseModel):
    lane: str
    before: Optional[str] = None


@router.post("/v1/projects/{project_id}/plan/{item_id}")
@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(path="project_id"))
def project_plan_move(project_id: str, item_id: str, payload: PlanMoveBody,
                      request: Request) -> dict[str, Any]:
    """Move an accepted roadmap item between Next and Later, or reorder it (drag on the Plan)."""
    from boss_engine.services.project_experience import plan

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            return plan.move(connection, project_id, item_id, lane=payload.lane,
                             before=payload.before, actor=_actor(request))
        except LookupError as error:
            raise _missing(error) from None
        except ValueError as error:
            raise HTTPException(status_code=422, detail={"error": "bad_lane",
                                                         "message": str(error)}) from None


class LeasedJobBody(BaseModel):
    job_id: str
    worker_id: str
    lease_token: str


@router.post("/v1/projects/onboarding/execute")
@permit(P.WORKER_LEASE)
def project_onboarding_execute(body: LeasedJobBody) -> dict[str, Any]:
    """The worker hands its leased `project.onboarding` job here: GitHub's credentials, the
    code graph and the dossier are in this container. Fenced by the lease; no model call."""
    from apps.api.app.main import require_worker_principal
    from boss_engine.db import background
    from boss_engine.services.project_experience import onboarding

    require_worker_principal()
    with background():
        return onboarding.execute_job(_engine, _settings, job_id=body.job_id,
                                      worker_id=body.worker_id, lease_token=body.lease_token)


# ── §9 jump ─────────────────────────────────────────────────────────────────────────────────

@router.get("/v1/jump")
@authenticated(note="Searches only the projects visible_project_rows says the caller may read; a "
                    "project_id outside them answers 404.")
def jump(request: Request, q: str = "", project_id: Optional[str] = None) -> dict[str, Any]:
    from apps.api.app.main import visible_project_rows
    from boss_engine.services.project_experience import jump as jump_service

    visible = [str(r["id"]) for r in visible_project_rows(request)]
    if project_id and project_id not in visible:
        raise HTTPException(status_code=404, detail=f"There is no project {project_id}.")
    with begin(_engine) as connection:
        return {"q": q, "project_id": project_id,
                "items": jump_service.search(connection, q=q, project_ids=visible,
                                             project_id=project_id)}


# ── §11 settings and demo logins ────────────────────────────────────────────────────────────

@router.get("/v1/projects/{project_id}/settings")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_settings_view(project_id: str) -> dict[str, Any]:
    from boss_engine.services.project_experience import settings_view

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return settings_view.view(connection, project_id)


@router.get("/v1/projects/{project_id}/demo-logins")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def project_demo_logins(project_id: str) -> dict[str, Any]:
    """Who to sign in as, per environment — names only; the password is behind the reveal."""
    from boss_engine.services.project_experience import demo_logins

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return demo_logins.listing(connection, project_id)


@router.get("/v1/projects/{project_id}/demo-logins/reveal")
@permit(P.SECRET_MANAGE, scope=Scope.project(path="project_id"))
def project_demo_logins_reveal(project_id: str, request: Request,
                               env: str = Query(..., description="preview, staging, …")) -> Any:
    """The demo users' passwords for one environment: owner/admin with a fresh step-up (the
    permission's own rule), only values BOSS generated, never cached, and audited."""
    from apps.api.app.routers.identity_access import request_identity
    from boss_engine.services.project_experience import demo_logins

    ctx = request_identity(request)
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "member_manage")
        org_id = ctx.principal.org_id if ctx is not None else connection.execute(
            _org_sql(), {"p": project_id}).scalar()
        try:
            out = demo_logins.reveal(connection, _settings, org_id=str(org_id),
                                     project_id=project_id, env=env)
        except LookupError as error:
            return JSONResponse({"error": "no_demo_login", "message": str(error)},
                                status_code=404, headers={"Cache-Control": "no-store"})
        demo_logins.record_reveal(connection, project_id, _actor(request), out["env"],
                                  len(out["logins"]))
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/v1/projects/{project_id}/demo-logins/rotate")
@permit(P.SECRET_MANAGE, scope=Scope.project(path="project_id"))
def project_demo_logins_rotate(project_id: str, request: Request,
                               env: str = Query(..., description="preview, staging, …")) -> Any:
    """Settings › Demo logins › Rotate (13-06): a new generated password for one environment.
    The same bar as the reveal (owner/admin, fresh step-up); audited; no value is returned."""
    from apps.api.app.routers.identity_access import request_identity
    from boss_engine.services.project_experience import settings_view

    ctx = request_identity(request)
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "member_manage")
        org_id = ctx.principal.org_id if ctx is not None else connection.execute(
            _org_sql(), {"p": project_id}).scalar()
        try:
            out = settings_view.rotate_demo_logins(connection, _settings, org_id=str(org_id),
                                                   project_id=project_id, env=env,
                                                   actor=_actor(request))
        except LookupError as error:
            return JSONResponse({"error": "no_demo_login", "message": str(error)}, status_code=404)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


class ProjectLevelBody(BaseModel):
    level: str = Field(..., description="A0, A1, A2 or A3")


@router.put("/v1/projects/{project_id}/autonomy")
@permit(P.AUTONOMY_MANAGE, scope=Scope.project(path="project_id"))
def project_autonomy_set(project_id: str, payload: ProjectLevelBody, request: Request) -> Any:
    """Settings › Autonomy & budget › Level (13-20): this project's level for every task class
    (each within what its catalogue allows), recorded like any level change."""
    from boss_engine.services.project_experience import settings_view

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "role_review")
        try:
            return settings_view.set_project_level(connection, project_id,
                                                   payload.level.strip().upper(),
                                                   actor=_actor(request))
        except ValueError as error:
            return JSONResponse({"error": "bad_level", "message": str(error)}, status_code=422)


class RouteBody(BaseModel):
    contact_point_ids: list[str] = Field(default_factory=list)


@router.put("/v1/projects/{project_id}/notification-routes/{event}")
@permit(P.OBSERVABILITY_MANAGE, scope=Scope.project(path="project_id"))
def project_notification_route_set(project_id: str, event: str, payload: RouteBody,
                                   request: Request) -> Any:
    """Settings › Notifications (13-26…13-28): route Needs you, Incidents or PR ready to this
    project's contact points."""
    from boss_engine.services.project_experience import notify_routes

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        _legacy_bar(connection, project_id, "providerops_manage")
        try:
            return notify_routes.set_route(connection, project_id, event,
                                           payload.contact_point_ids, actor=_actor(request))
        except ValueError as error:
            return JSONResponse({"error": "bad_event", "message": str(error)}, status_code=422)
        except LookupError as error:
            return JSONResponse({"error": "unknown_contact_point", "message": str(error)},
                                status_code=422)


def _org_sql():
    from sqlalchemy import text

    return text("SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                "WHERE p.id = :p")
