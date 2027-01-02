"""ADD A PROJECT v2: the one screen's API (docs/product/wireframes/project-experience/
new-project-v2; services/project_experience/add_project.py).

POST /v1/projects/{id}/add-project/understand   Helm's understanding of the words (one agent turn)
POST /v1/projects/{id}/add-project/connectors   the connectors a confirmed brief calls for
GET  /v1/projects/{id}/add-project/preview      what BOSS will do: workflows, captain, staging, dots
GET  /v1/projects/{id}/add-project/repo/{repo}  what Helm found in a registry repository
GET  /v1/projects/{id}/add-project/started      the new project's first view (seed, stations, Now)
POST /v1/add-project                            Create and start, in ONE transaction

`{id}` is the project open now: the org's registry, hosts, installed workflows and the model
route are read through it, exactly as the old sheet and New build read them.

CREATE AND START IS CHECKED WHOLE, THEN COMMITTED. Phase 1 is ONE transaction: the project,
its repositories (or folder), captain, crew, components, the staging target, the connectors' test
keys and the seed — and, before it commits, every check the start would make: the start door's
own readiness gate (workflow_readiness.refuse_unless_ready on the new project's workflow
version, with the person's Start anyway) and, for connectors, the template plan's dry run
(stack, secrets, egress, conflicts). A refusal anywhere rolls ALL of it back and names its step,
so "Start anyway" or a fix retries from nothing. Phase 2 starts it (the start door, or the
template apply/compose path) in its own transaction: the start mints the run's agent passports
on their own connection, which cannot see an uncommitted project. A refusal only the start can
make (a consent grant, a pre-check) keeps the project and answers `retry.project_id`; the same
call with `project_id` starts it, never a second project. Each step's permission is checked at
the new project, in the transaction that does it.

READING CREATES NOTHING, SO IT NEVER ASKS FOR A STEP-UP. Understand and connectors are one model
turn each: they need `assistant:chat` on the project open now (the permission New work's own
understand route uses: never a viewer, model spend governed by the turn's own budget gate in the
agent pipeline), and preview needs `project:read`. Only Create and start needs `project:create`,
the step-up permission: a lapsed passkey must never block a person reading their own words.
"""
from __future__ import annotations

import concurrent.futures
import json
import re
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from boss_engine.config import get_settings
from boss_engine.db import begin, get_engine
from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["projects"])
_settings = get_settings()
_engine = get_engine(_settings)
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="add-project")
#: The wait past the turn's own deadline before the person is told to continue.
_SLACK_S = 10.0


def _require_project(connection, project_id: str) -> None:
    from boss_engine.services.project_experience.common import require_project

    try:
        require_project(connection, project_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error) or "Not found.") from None


def _actor(request: Request) -> str:
    from .project_experience import _actor as actor_of

    return actor_of(request)


def _org(connection, project_id: str) -> str:
    from boss_engine.multirepo.common import org_of_project

    return str(org_of_project(connection, project_id) or _settings.default_org_id)


def _catalogue(connection, org_id: str) -> list[dict[str, Any]]:
    from boss_engine.templates import service

    try:
        with connection.begin_nested():
            cards = service.list_templates(connection, org_id, kind="connector")
    except Exception:  # noqa: BLE001 — no catalogue: no connector suggestions
        return []
    # The catalogue as Helm is offered it: key, name, what it adds, which stacks.
    return [{"key": c.get("template_key") or c.get("key"), "name": c.get("name"),
             "summary": c.get("summary"), "stacks": c.get("stacks") or []}
            for c in cards if c.get("status") == "active" and (c.get("template_key") or c.get("key"))]


def _stacks() -> list[dict[str, Any]]:
    from boss_engine.services import stacks

    caps = stacks.capabilities()
    return [{"id": a.get("id"), "label": a.get("label"), "ready": a.get("ready", True)}
            for a in caps.get("adapters") or [] if a.get("id")]


# ── Helm's understanding ────────────────────────────────────────────────────────────────────

class UnderstandBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    words: str = Field(..., max_length=8000)
    hint: Optional[str] = Field(default=None, max_length=300)
    previous: Optional[dict[str, Any]] = None
    #: Lines the person edited by hand: kept as written through a rewrite.
    pinned: Optional[dict[str, Any]] = None


def _understand(project_id: str, payload: UnderstandBody, actor: str,
                ticket: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    from boss_engine.services.project_experience import add_project

    with begin(_engine) as connection:
        catalogue = _catalogue(connection, _org(connection, project_id))
        flows = add_project.workflows(connection, project_id, for_a_new_project=True)
        return add_project.understand(
            connection, _settings, project_id, words=payload.words, hint=payload.hint or "",
            previous=payload.previous, pinned=payload.pinned, catalogue=catalogue,
            stacks=_stacks(), workflows=flows, actor=actor, ticket=ticket)


def _linked_ticket(project_id: str, words: str) -> tuple[Optional[dict[str, Any]], Optional[dict]]:
    """THE TICKET THE WORDS LINK TO (BOSSAPP-1334): a link or key of a connected ticket system,
    read through the same resolver as a start (ticket_intake.resolve_for_start), as the person
    asking. Read HERE, on the request (its identity), before Helm's turn runs on the pool. One
    that cannot be read is a note, never a failed sheet."""
    from apps.api.app.main import _ticket_for_start

    try:
        return _ticket_for_start(project_id, {"directive": words})
    except HTTPException as error:
        detail = error.detail if isinstance(error.detail, dict) else {"message": str(error.detail)}
        return None, detail
    except Exception:  # noqa: BLE001 — Helm still reads the words
        return None, None


def _within(fn, wait_s: float, words: str) -> dict[str, Any]:
    """Helm's turn, bounded twice: the turn's own deadline (understanding.turn, call_deadline)
    and, should a backend ignore it, this wait — past it the person keeps their words and can
    continue."""
    from boss_engine.services.project_experience import add_project

    job = _POOL.submit(fn)
    try:
        return job.result(timeout=wait_s + _SLACK_S)
    except concurrent.futures.TimeoutError:
        return {"status": "timeout", "brief": add_project.raw_brief(words),
                "picks": {"stack": None, "connectors": [], "workflow": None},
                "message": f"Helm took longer than {int(wait_s)} s. Your words are kept as they "
                           "are; you can continue, or Rewrite to ask again."}
    except Exception as error:  # noqa: BLE001 — Helm's reading is a help, never a failed screen
        import logging

        logging.getLogger(__name__).warning("add-project understanding failed", exc_info=True)
        return {"status": "no_model", "brief": add_project.raw_brief(words),
                "picks": {"stack": None, "connectors": [], "workflow": None},
                "message": f"Helm could not read it now ({type(error).__name__}). Your words are "
                           "kept as they are; you can continue."}


@router.post("/v1/projects/{project_id}/add-project/understand")
@permit(P.ASSISTANT_CHAT, scope=Scope.project(path="project_id"))
def add_project_understand(project_id: str, payload: UnderstandBody,
                           request: Request) -> dict[str, Any]:
    """Helm rewrites the words into a brief and picks the stack, connectors and workflow, with
    the words that led to each. A model turn costs: it is asked by whoever may talk to the project's
    agents (assistant:chat, no step-up: it creates nothing), never by a viewer. status ok | no_model | timeout | empty; never a 5xx for a model
    that is missing or slow."""
    from boss_engine.services.project_experience import add_project

    with begin(_engine) as connection:
        _require_project(connection, project_id)
    actor = _actor(request)
    ticket, note = _linked_ticket(project_id, payload.words)
    out = _within(lambda: _understand(project_id, payload, actor, ticket), add_project.WAIT_S,
                  payload.words)
    # A timeout or a failed turn still shows what the ticket says (with_ticket on the raw words).
    out = add_project.with_ticket(out, ticket, pinned=payload.pinned)
    if note and not ticket:
        out["ticket_note"] = note
    return out


class ConnectorsBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    brief: dict[str, Any]
    words: str = Field(default="", max_length=8000)


@router.post("/v1/projects/{project_id}/add-project/connectors")
@permit(P.ASSISTANT_CHAT, scope=Scope.project(path="project_id"))
def add_project_connectors(project_id: str, payload: ConnectorsBody,
                           request: Request) -> dict[str, Any]:
    """The picks for a brief the person edited by hand (Fix it › Save): the same turn, with
    every line of the brief kept as written, answering only the stack, connectors and workflow."""
    from boss_engine.services.project_experience import add_project

    pinned = {k: v for k, v in payload.brief.items() if k in add_project.BRIEF_FIELDS}
    # The rewrite reads at most MAX_TEXT of words; the pinned brief itself travels whole.
    body = UnderstandBody(words=(payload.words
                                 or add_project.render_brief(payload.brief))[:add_project.MAX_TEXT],
                          pinned=pinned, previous=payload.brief)
    with begin(_engine) as connection:
        _require_project(connection, project_id)
    actor = _actor(request)
    out = _within(lambda: _understand(project_id, body, actor), add_project.WAIT_S, body.words)
    return {"status": out.get("status"), "picks": out.get("picks"), "message": out.get("message")}


# ── what BOSS will do, and what Helm found ─────────────────────────────────────────────────

@router.get("/v1/projects/{project_id}/add-project/preview")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def add_project_preview(project_id: str, mode: str = "idea", app_name: str = "") -> dict[str, Any]:
    """The six boxes' choices in one read: installed workflows (real steps, approvals,
    estimates), the default, captain and crew, staging hosts with a free port, readiness dots."""
    from boss_engine.services.project_experience import add_project

    mode = mode if mode in ("idea", "repo", "folder") else "idea"
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        out = add_project.preview(connection, _settings, project_id, mode=mode,
                                  app_name=app_name[:120])
    owner = getattr(_settings, "target_github_owner", "") or ""
    repo = getattr(_settings, "target_github_repo", "") or ""
    out["default_repository"] = f"{owner}/{repo}" if owner and repo else None
    out["stacks"] = _stacks()
    return out


@router.get("/v1/projects/{project_id}/add-project/name")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def add_project_free_name(project_id: str, name: str = "") -> dict[str, Any]:
    """The name Add project pre-fills: `name` when it is free in this org, else the first free
    "name 2", "name 3" … (bootstrap.free_project_name, the create's own rule; BOSSAPP-946)."""
    from boss_engine.bootstrap import free_project_name

    asked = (name or "").strip()[:120]
    with begin(_engine) as connection:
        _require_project(connection, project_id)
        free = free_project_name(connection, _org(connection, project_id), asked) if asked else ""
    return {"name": asked, "free": free, "taken": bool(asked) and free != asked}


@router.get("/v1/projects/{project_id}/add-project/repo/{repo_id}")
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def add_project_repo(project_id: str, repo_id: str) -> Any:
    """What Helm found: what it is, its main parts, its health, what onboarding will do."""
    from boss_engine.multirepo.common import MultiRepoError
    from boss_engine.services.project_experience import add_project

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        try:
            return add_project.repo_read(connection, project_id, repo_id)
        except (LookupError, MultiRepoError) as error:
            raise HTTPException(status_code=404, detail={
                "error": "repo_not_found", "message": str(error) or "No such repository."}) from None


@router.get("/v1/projects/{project_id}/add-project/started")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def add_project_started(project_id: str) -> dict[str, Any]:
    """The new project's first view (c-after-create): what was confirmed, the first run's
    stations and the Now line. {seed: null} for a project made another way."""
    from boss_engine.services.project_experience import add_project

    with begin(_engine) as connection:
        _require_project(connection, project_id)
        return add_project.started(connection, project_id)


# ── Create and start: its progress, step by step ───────────────────────────────────────────

#: A progress token the console makes per press (a random id): anything else is ignored.
_PROGRESS_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

#: What a person sees while Create and start runs, in the order its steps run. Each is written
#: when its step STARTS (on its own short connection: phase 1 is one transaction, and nothing in
#: it is visible until it commits), so the console can say what is happening now.
PROGRESS_WORDS = {
    "checking": "Checking your choices…",
    "project": "Creating the project…",
    "repository": "Setting up the repo…",
    "team": "Setting up the team…",
    "ready": "Checking it can run…",
    "github": "Making the GitHub repo…",
    "agents": "Asking the agents…",
    "done": "Done · opening…",
}


def _progress_token(body: "CreateAndStartBody") -> Optional[str]:
    token = (body.progress_token or "").strip()
    return token if _PROGRESS_TOKEN.match(token) else None


def _progress(token: Optional[str], actor: str, key: str) -> None:
    """THE STEP CREATE AND START IS ON, kept where any API instance can read it (stateless: a
    row, never process memory), with when it began, so the console shows real progress and the
    step a slow create spent its time on is on record. Never fails the create."""
    if not token:
        return
    from sqlalchemy import text

    step = {"key": key, "label": PROGRESS_WORDS.get(key, key), "at": _now_iso()}
    try:
        with begin(_engine) as db:
            if key == "checking":
                db.execute(text("DELETE FROM add_project_progress "
                                "WHERE updated_at < now() - interval '1 day'"))
            db.execute(text(
                "INSERT INTO add_project_progress (token, actor, steps) "
                "VALUES (:t, :a, CAST(:s AS JSONB)) ON CONFLICT (token) DO UPDATE SET "
                "steps = add_project_progress.steps || EXCLUDED.steps, updated_at = now() "
                "WHERE add_project_progress.actor = EXCLUDED.actor"),
                {"t": token, "a": actor, "s": json.dumps([step])})
            if key == "done":
                # THE PROFILE OF EVERY CREATE, in the log: seconds per step (keys are BOSS's own
                # constants), so a slow create names its slow step without a reproduction.
                kept = db.execute(text("SELECT steps FROM add_project_progress WHERE token = :t"),
                                  {"t": token}).scalar()
                took = step_seconds([x for x in (kept or []) if isinstance(x, dict)])
                import logging

                logging.getLogger(__name__).info(
                    "add_project.create_steps %s total=%.1fs",
                    " ".join(f"{k}={v:.1f}s" for k, v in took.items()), sum(took.values()))
    except Exception:  # noqa: BLE001 — progress is a help; the create's own answer stands
        import logging

        logging.getLogger(__name__).warning("could not record a create step (%s)", key)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def step_seconds(steps: list[dict[str, Any]], finished_at: Optional[str] = None
                 ) -> dict[str, float]:
    """How long each step took: from its start to the next step's start (the last one to
    `finished_at`, when given). The slow step of a create is read from here."""
    from datetime import datetime

    out: dict[str, float] = {}
    times = [datetime.fromisoformat(str(s["at"])) for s in steps]
    if finished_at:
        times.append(datetime.fromisoformat(finished_at))
    for i, s in enumerate(steps):
        if i + 1 < len(times):
            out[str(s["key"])] = round((times[i + 1] - times[i]).total_seconds(), 3)
    return out


@router.get("/v1/projects/{project_id}/add-project/progress")
@permit(P.PROJECT_READ, scope=Scope.project(path="project_id"))
def add_project_progress(project_id: str, request: Request, token: str = "") -> dict[str, Any]:
    """The steps of the caller's own Create and start so far (the one its console named with
    `progress_token`), newest last: {steps: [{key, label, at}], now: label|null}."""
    from sqlalchemy import text

    token = token.strip()
    if not _PROGRESS_TOKEN.match(token):
        return {"steps": [], "now": None}
    with begin(_engine) as db:
        _require_project(db, project_id)
        steps = db.execute(text(
            "SELECT steps FROM add_project_progress WHERE token = :t AND actor = :a"),
            {"t": token, "a": _actor(request)}).scalar()
    steps = [s for s in (steps if isinstance(steps, list) else json.loads(steps or "[]"))
             if isinstance(s, dict)]
    return {"steps": steps, "now": steps[-1]["label"] if steps else None}


# ── Create and start ────────────────────────────────────────────────────────────────────────

class FolderIn(BaseModel):
    host_id: str = Field(..., max_length=120)
    path: str = Field(..., max_length=500)
    #: BOSSAPP-923: bring the folder's code into a repository BOSS keeps on this machine (its git
    #: history kept when it has one). False keeps the folder read-only on its server, as before —
    #: the way a folder with a GitHub remote stays on GitHub.
    import_code: bool = False
    keep_history: bool = True


class LocalFolderIn(BaseModel):
    """A folder on THIS machine, inside the install's import directory (BOSS_LOCAL_IMPORT_ROOT)."""
    path: str = Field(..., max_length=500)
    keep_history: bool = True


class NewRepoIn(BaseModel):
    """BOSSAPP-917: a new GitHub repository BOSS makes for the app, at Create and start."""
    owner: str = Field(..., max_length=39)
    repo: str = Field(..., max_length=100)
    private: bool = True


class StagingIn(BaseModel):
    host_id: str = Field(..., max_length=120)
    port: Optional[int] = Field(default=None, ge=1, le=65535)


#: The most a fit hint may weigh (3 entries of key, score, 4 missing names and a sentence fit in
#: well under it). Past it, Create answers 422 rather than read it.
MAX_FIT_CHARS = 8000


class CreateAndStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: The console's id for this press, so it can read the steps as they run (…/add-project/progress).
    progress_token: Optional[str] = Field(default=None, max_length=64)
    #: The project open now: its registry, hosts and workflows were read for the picks.
    context_project_id: str = Field(..., max_length=120)
    kind: str = Field("idea", description="idea | repo | folder")
    name: str = Field(..., min_length=1, max_length=120)
    words: str = Field(default="", max_length=8000)
    brief: Optional[dict[str, Any]] = None
    #: A repository's lines under it: a note to Helm (onboarding, Marshal's first pick).
    note: Optional[str] = Field(default=None, max_length=2000)
    repo_ids: list[str] = Field(default_factory=list, max_length=6)
    folder: Optional[FolderIn] = None
    #: BOSSAPP-918: where a new app's code lives — "github" (a picked repository) or "local" (a
    #: git repository BOSS keeps on this machine, publishable to GitHub later).
    code_location: Optional[str] = Field(default=None, max_length=10)
    #: BOSSAPP-923: import a folder on this machine as the project's local repository.
    local_folder: Optional[LocalFolderIn] = None
    #: BOSSAPP-917: "New GitHub repo, made by BOSS". The app's code starts in a repository on this
    #: machine (its first commit), which is then published to this new GitHub repository — made
    #: when the PERSON presses Create (creating a repository in an org is a person's decision).
    #: A refusal (no Administration permission, a personal account) leaves the project local,
    #: said in words; Publish to GitHub finishes it later.
    new_repo: Optional[NewRepoIn] = None
    captain: Optional[str] = Field(default=None, max_length=120)
    crew: Optional[list[str]] = Field(default=None, max_length=20)
    #: The stack adapter id (Stack box) and the language connectors are applied for.
    stack: Optional[str] = Field(default=None, max_length=60)
    stack_language: Optional[str] = Field(default=None, max_length=20)
    connectors: list[str] = Field(default_factory=list, max_length=6)
    #: Test keys a connector needs (write-only; never echoed): {SECRET_NAME: value}.
    connector_secrets: dict[str, str] = Field(default_factory=dict, repr=False)
    #: The hosts the connectors' app talks to, as the person allowed them (the templates' own
    #: consent: apply / compose refuse `egress_not_accepted` without it).
    accept_egress: list[str] = Field(default_factory=list, max_length=40)
    workflow_key: Optional[str] = Field(default=None, max_length=120)
    #: THE FIT CHECK HELM MADE (BOSSAPP-1570): understand's `picks.fit`, sent back so the project's
    #: seed and its first run record it. A HINT ONLY (add_project.fit_from_hint): its scored
    #: entries are filtered to runnable workflows and the verdict is decided again server side;
    #: nothing else in it is stored. Bounded (_fit_bounded). Optional: an older console sends none.
    fit: Optional[dict[str, Any]] = None

    @field_validator("fit")
    @classmethod
    def _fit_bounded(cls, value: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if value is not None and len(json.dumps(value, default=str)) > MAX_FIT_CHARS:
            raise ValueError(f"fit is longer than {MAX_FIT_CHARS} characters")
        return value
    #: THE PROFILE THE PERSON PICKED (BOSSAPP-1334): lean | balanced | strict, carried in the run
    #: input to the build step. Empty: the project's default.
    profile: Optional[str] = Field(default=None, max_length=20)
    #: THE TICKET THE BRIEF WAS WRITTEN FROM (BOSSAPP-1334): {key, url}, so the run records where it
    #: came from even when the brief or the directive no longer quotes the link. Carried as the
    #: run's source_ref / source_url (the start door reads the ticket from them; never refuses).
    ticket_ref: Optional[dict[str, str]] = None
    #: The workflow's own start form, Who to tell (notify_channel) and anything it declared.
    inputs: dict[str, Any] = Field(default_factory=dict)
    notify_when: list[str] = Field(default_factory=list, max_length=6)
    audience: Optional[str] = Field(default=None, max_length=400)
    done_when: list[str] = Field(default_factory=list, max_length=12)
    read_first: list[str] = Field(default_factory=list, max_length=12)
    talks_to: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    staging: Optional[StagingIn] = None
    map_rules: bool = False
    start_anyway: list[str] = Field(default_factory=list, max_length=20)
    dedupe_key: Optional[str] = Field(default=None, max_length=200)
    #: A retry of phase 2 only: the project an earlier call made whose start was refused.
    project_id: Optional[str] = Field(default=None, max_length=120)
    #: A repository already in a project of this org is refused (open that project, or add work
    #: to it); a second project on the same code only with this, set by the sheet's deliberate
    #: "Make a separate project anyway".
    allow_shared_repo: bool = False


class Refused(Exception):
    def __init__(self, step: str, status: int, body: dict[str, Any]):
        super().__init__(body.get("message") or step)
        self.step, self.status, self.body = step, status, body


def _need(request: Request, permission: str, step: str, project_id: Optional[str] = None) -> None:
    """A step's own permission, checked BEFORE anything is written and outside any transaction
    (a check audits its denials on its own connection; inside the create's transaction, which
    holds the audit chain's lock after `project.created`, that wait would never end). A project
    that does not exist yet is the caller's org: what they hold org-wide is what they hold on
    it. The same PDP and mode rule as identity_access.require_permission."""
    from boss_engine.identity import authz
    from boss_engine.identity.scope import ResolvedScope

    from .. import identity_guard

    mode = getattr(request.state, "identity_mode", None) or identity_guard.IDENTITY_MODE.get() or ""
    if mode == "off":
        return
    ctx = getattr(request.state, "identity", None) or identity_guard.REQUEST_IDENTITY.get()
    if ctx is None:
        if mode == "enforce":
            raise Refused(step, 401, {"error": "unauthenticated", "message": "Sign in first."})
        return
    from boss_engine.identity.permissions_gen import PERMISSION_META

    org = ctx.principal.org_id
    # An org-wide permission (template:read) is held for the org, never "at a project": checked
    # at the project it was refused ORG_ONLY_AT_PROJECT, so Start anyway on a project this flow
    # had already made (retry.project_id) answered "You may not apply connectors".
    org_wide = getattr(PERMISSION_META.get(permission), "scope", "") == "org"
    scope = (ResolvedScope.in_project(org, project_id) if project_id and not org_wide
             else ResolvedScope.org_level(org))
    decision = authz.check(ctx, permission, scope)
    if not decision.allowed and mode == "enforce":
        body = dict(decision.error_body())
        body["message"] = body.get("message") or f"You may not {step.replace('_', ' ')} ({permission})."
        raise Refused(step, decision.status, body)


def _people_only(request: Request, what: str) -> None:
    """A person's decision (BOSSAPP-917: creating a GitHub repository): an agent's or a service's
    credential is refused, in words — the same rule as Publish (routers/local_projects.py)."""
    from apps.api.app import identity_guard

    ctx = identity_guard.request_auth(request)
    if ctx is None:
        return
    from boss_engine.identity.legacy import is_bridge_principal

    if not getattr(ctx, "is_human_session", False) or is_bridge_principal(ctx.principal.id):
        raise Refused("github", 403, {"error": "people_only", "message":
                                      f"{what} is a person's decision: sign in and do it from "
                                      "the console."})


def _needs(body: "CreateAndStartBody", kind: str) -> list[tuple[str, str]]:
    """Every permission this Create and start will use, in the order its steps run."""
    out = []
    if body.repo_ids:
        out.append((P.REPOSITORY_MANAGE.value, "add_the_repository"))
    if body.folder is not None:
        out.append((P.PROJECT_UPDATE.value, "add_the_folder"))
    # A NEW APP'S OWN EMPTY REPOSITORY on this machine is part of making the project (project:create,
    # checked by the route): nothing existing is changed, nothing leaves the machine. Bringing code
    # in (a folder imported) and making a GitHub repository in someone's account manage
    # repositories, with their step-up (first-run walk 2027-01-01: "Confirm it's you" stopped a
    # solo owner's local Create and start).
    if body.local_folder is not None or body.new_repo is not None or (
            body.folder is not None and body.folder.import_code):
        out.append((P.REPOSITORY_MANAGE.value, "keep_the_code_locally"))
    if body.captain and body.captain != "engineering_captain":
        out.append((P.PROJECT_UPDATE.value, "set_the_captain"))
    if body.crew:
        out.append((P.WORK_ITEM_MANAGE.value, "set_the_crew"))
    if body.staging is not None and body.repo_ids:
        out.append((P.DEPLOYMENT_TARGET_MANAGE.value, "make_the_staging_target"))
    if kind == "idea" and body.connectors:
        out.append((P.TEMPLATE_READ.value, "apply_connectors"))
        if body.connector_secrets:
            out.append((P.APP_SECRET_WRITE.value, "set_test_keys"))
    out.append((P.WORKFLOW_RUN_START.value, "start_the_plan" if kind == "idea" else "start_onboarding"))
    return out


#: A refusal code said in words, for a refusal that brought no sentence of its own (BOSSAPP-1334:
#: closing the consent sheet showed the raw "consent_required").
_CODE_WORDS = {
    "consent_required": ("Made, not started: the agents need your consent first. Press Create and "
                         "start to give it, or Start on the project page later."),
}


def _words_of(exc: HTTPException) -> dict[str, Any]:
    """The refusal as the sheet shows it: its own sentence, never a bare code."""
    d = exc.detail
    if isinstance(d, dict):
        out = dict(d)
        said = str(d.get("message") or d.get("summary") or "").strip()
        if not said or not re.search(r"\s", said):
            code = str(d.get("error") or said or "").strip()
            said = _CODE_WORDS.get(code) or (code.replace("_", " ").capitalize() if code else "")
        out["message"] = said
        return out
    said = str(d or "")
    return {"message": _CODE_WORDS.get(said, said)}


def _run_input(body: CreateAndStartBody, brief: dict[str, Any], repo: Optional[str]
               ) -> dict[str, Any]:
    from boss_engine.services.project_experience import add_project

    extra = ""
    if body.audience:
        extra += f"\n\nWho it is for: {body.audience.strip()}"
    if body.stack:
        extra += f"\n\nStack: {body.stack}."
    named_now = [str(t.get("name") or "").strip() for t in body.talks_to
                 if not (t.get("provider_app_key") and t.get("alias"))]
    reserve = len(extra) + (len(", ".join(n for n in named_now if n)) + 20 if any(named_now) else 0)
    directive = (add_project.render_brief(brief, body.words, reserve=reserve) if brief
                 else body.words.strip()) + extra
    criteria = [c.strip() for c in body.done_when if c.strip()]
    if brief.get("done_when"):
        criteria = [str(brief["done_when"]), *criteria]
    links = [l.strip() for l in body.read_first if l.strip().lower().startswith(("http://", "https://"))]
    run_input: dict[str, Any] = {k: v for k, v in body.inputs.items()
                                 if v not in (None, "") and k not in ("directive", "title")}
    # MAX_DIRECTIVE, not 8000: the rendered brief keeps every must-have and its done-when whole
    # (BOSSAPP-1212); only the person's quoted words are trimmed to fit it.
    run_input.update({"title": (brief.get("title") or body.name)[:80],
                      "directive": directive[:add_project.MAX_DIRECTIVE]})
    if criteria:
        run_input["acceptance_criteria"] = criteria[:12]
    if links:
        run_input["reference_links"] = links
    if repo:
        run_input["repository"] = repo
    from boss_engine.services.project_experience.new_work import chosen_profile

    picked = chosen_profile(body.profile)       # validated in _create_and_start
    if picked:
        run_input["profile"] = picked
    ref = body.ticket_ref or {}
    key = str(ref.get("key") or "").strip()[:200]
    url = str(ref.get("url") or "").strip()[:500]
    if key:
        run_input.setdefault("source_ref", key)
    if url.lower().startswith(("https://", "http://")):
        run_input.setdefault("source_url", url)
    # TALKS TO (More detail): an app of THIS project, named by its key and an alias, is an app
    # link the start requests; anything else ("Xero API", typed as words) is what the app calls,
    # said in the directive. Sending words as app_links refused the whole create ("an alias is
    # A-Z, 0-9 and _…", walk 2026-11-08).
    links = [t for t in body.talks_to if t.get("provider_app_key") and t.get("alias")]
    named = [str(t.get("name") or "").strip() for t in body.talks_to if t not in links]
    if links:
        run_input["app_links"] = links
    if any(named):
        run_input["directive"] = (run_input["directive"] + "\n\nIt talks to: "
                                  + ", ".join(n for n in named if n) + ".")[:add_project.MAX_DIRECTIVE]
    return run_input


@router.post("/v1/add-project")
@permit(P.PROJECT_CREATE, scope=Scope.org())
def add_project_create_and_start(request: Request, payload: CreateAndStartBody) -> Any:
    """Create and start (⌘↵): one transaction; a refusal names its step and leaves nothing."""
    try:
        return _create_and_start(request, payload)
    except Refused as refused:
        return JSONResponse({**refused.body, "step": refused.step,
                             "created": False}, status_code=refused.status)


def _confirmed_brief(body: CreateAndStartBody) -> dict[str, Any]:
    from boss_engine.services.project_experience import add_project

    if not body.brief:
        return {}
    brief = add_project.shape_brief(body.brief, words=body.words)
    # The confirmed brief, kept whole: answers to open questions and Helm's marks included.
    given = [o for o in body.brief.get("open_questions") or [] if isinstance(o, dict)]
    brief["open_questions"] = [{**q, "answer": next((o.get("answer") for o in given
                                                     if o.get("question") == q["question"]), None)}
                               for q in brief["open_questions"]]
    brief["added"] = [a for a in body.brief.get("added") or [] if isinstance(a, str)][:20]
    return brief


def _version_of(db, pid: str, workflow_key: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(workflow_key, active version id) Create and start will run on the new project: the
    picked one, else its new-app default (start_project.how_to_start, the start door's own)."""
    from sqlalchemy import text

    from boss_engine.services import start_project

    key = workflow_key or start_project.how_to_start(db, pid, has_repo=False).get("resolved_key")
    if not key:
        return None, None
    version = db.execute(text(
        "SELECT active_version_id FROM workflow_definitions WHERE project_id = :p AND "
        "workflow_key = :k AND status = 'active'"), {"p": pid, "k": key}).scalar()
    if version is None and workflow_key:
        raise Refused("workflow", 422, {"error": "unknown_workflow",
                                        "message": f"No active workflow {workflow_key!r} to run."})
    return str(key), (str(version) if version else None)


def _refuse_a_repo_in_use(db, org_id: str, repo_ids: list[str]) -> None:
    """ONE REPOSITORY, ONE PROJECT, unless the person says otherwise (operator, 2026-11-08: "what
    if we choose same repo again, will it create new or open the already imported one?"). A repo
    already bound to a project is refused before anything is written, naming the project: open it
    or add work to it. Two projects on one repo is two sets of agents opening PRs on the same
    code, so it takes `allow_shared_repo`."""
    from boss_engine.multirepo import registry

    for repo_id in repo_ids:
        try:
            row = registry.get_row(db, org_id, repo_id)
        except Exception:  # noqa: BLE001 — an unknown repo is refused by its own step below
            continue
        using = registry.projects_using(db, org_id, str(row["full_name"]))
        if not using:
            continue
        names = [u["name"] for u in using]
        said = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
        raise Refused("repository", 409, {
            "error": "repo_in_use", "repository": str(row["full_name"]), "projects": using,
            "message": (f"{row['full_name']} is already in {said}. Open {names[0]}, or add work to it; "
                        "a second project on the same code needs “Make a separate project anyway”.")})


def _create_and_start(request: Request, body: CreateAndStartBody) -> dict[str, Any]:  # noqa: C901
    from apps.api.app import identity_guard, main
    from boss_engine.multirepo import components, project_repos, registry
    from boss_engine.multirepo.common import MultiRepoError
    from boss_engine.services import agent_assignment, workflow_readiness
    from boss_engine.services import projects as project_service
    from boss_engine.services.project_experience import add_project, captain, onboarding
    from boss_engine.services.project_experience.common import project_href

    kind = body.kind if body.kind in ("idea", "repo", "folder") else None
    if kind is None:
        raise Refused("input", 422, {"error": "bad_kind", "message": "kind is idea, repo or folder."})
    from boss_engine.services.project_experience.new_work import chosen_profile

    try:
        chosen_profile(body.profile)
    except ValueError as error:
        raise Refused("input", 422, {"error": "bad_profile", "message": str(error)}) from None
    if kind == "idea" and not (body.words.strip() or (body.brief or {}).get("title")):
        raise Refused("input", 422, {"error": "words_required", "message": "Say what it should do."})
    if kind == "repo" and not body.repo_ids:
        raise Refused("input", 422, {"error": "repo_required", "message": "Pick a repository."})
    if kind == "folder" and body.folder is None and body.local_folder is None:
        raise Refused("input", 422, {"error": "folder_required", "message": "Give a folder on a host."})
    if body.code_location not in (None, "", "github", "local"):
        raise Refused("input", 422, {"error": "bad_code_location",
                                     "message": "Code location is github or local."})
    if body.new_repo is not None and (kind != "idea" or body.local_folder is not None
                                      or body.folder is not None):
        raise Refused("input", 422, {"error": "new_repo_for_a_new_app", "message":
                                     "A new GitHub repository is for a new app."})
    if body.new_repo is not None:
        _people_only(request, "Creating a GitHub repository")
    local_code = body.code_location == "local" or body.local_folder is not None or \
        body.new_repo is not None or bool(body.folder is not None and body.folder.import_code)
    if local_code and body.repo_ids:
        raise Refused("input", 422, {"error": "local_and_repo", "message":
                                     "Keep the code locally or pick a repository, not both."})
    actor = _actor(request)
    token = _progress_token(body)
    _progress(token, actor, "checking")
    ctx = identity_guard.request_auth(request)
    for permission, step in _needs(body, kind):
        _need(request, permission, step, body.project_id or None)
    brief = _confirmed_brief(body)
    # Before the project row and before phase 2 starts a run (BOSSAPP-1161). Start anyway
    # does not skip this: the image either has the language or it does not.
    from boss_engine.services import stacks

    image_block = stacks.image_stack_block(
        body.words,
        add_project.render_brief(brief) if brief else "",
        f"Stack: {body.stack}." if body.stack else "",
        body.stack_language or "",
        required_stack=brief.get("required_stack"),
    )
    if image_block:
        raise Refused("stack", 409, image_block)
    steps: list[dict[str, Any]] = []
    run_input: dict[str, Any] = {}
    staged = None

    if body.project_id:
        # PHASE 2 AGAIN: a project this flow made whose start was refused. Never a second one.
        with begin(_engine) as db:
            _require_project(db, body.project_id)
            seed = add_project.seed_of(db, body.project_id)
            if not seed or seed.get("created_by") != actor:
                raise Refused("project", 409, {"error": "not_a_new_project", "message":
                                               "That project was not made here; start work on "
                                               "it from its Work tab."})
            org_id = _org(db, body.project_id)
            repos = [{"full_name": r} for r in (seed.get("picks") or {}).get("repos") or []]
        pid = body.project_id
        if kind == "idea":
            run_input = _run_input(body, brief, repos[0]["full_name"] if len(repos) == 1 else None)
    else:
        # ── PHASE 1: everything, checked, in ONE transaction ─────────────────────────────────
        _progress(token, actor, "project")
        with begin(_engine) as db:
            _require_project(db, body.context_project_id)
            org_id = _org(db, body.context_project_id)
            if not body.allow_shared_repo:
                _refuse_a_repo_in_use(db, org_id, body.repo_ids)
            project_type = "knowledge_graph" if body.map_rules and kind != "idea" else "app"
            try:
                created = project_service.create(
                    db, _settings, auth=ctx, name=body.name.strip(), slug=None,
                    description=(brief.get("problem") or body.words.strip())[:2000] or None,
                    actor=actor, principal=main.current_api_principal.get(),
                    entitlements=main.entitlements, members=main.members, specpack=main.specpack,
                    project_type=project_type)
            except project_service.ProjectExists as clash:
                raise Refused("project", 409, {
                    "error": "project_exists", "project_id": clash.project_id,
                    "message": f"A project called {body.name.strip()} exists. Choose another name."}) from None
            except ValueError as error:
                raise Refused("project", 422, {"error": "bad_project", "message": str(error)}) from None
            pid = str(created["project_id"])
            steps.append({"key": "project", "ok": True, "label": "Project created"})

            # where the code lives: repositories, or a folder on a host
            if body.repo_ids or local_code or body.folder is not None:
                _progress(token, actor, "repository")
            repos: list[dict[str, Any]] = []
            for repo_id in body.repo_ids:
                try:
                    row = registry.get_row(db, org_id, repo_id)
                    if row.get("allowed") is False:
                        raise MultiRepoError(409, "repo_not_allowed",
                                             f"{row['full_name']} is not allowed for BOSS yet: "
                                             "allow it in Setup.")
                    project_repos.put(db, _settings, pid, repo_id, actor=actor)
                except MultiRepoError as error:
                    raise Refused("repository", error.status or 409, {
                        **error.body(), "fix_href": "?area=setup&focus=repository"}) from None
                except LookupError as error:
                    raise Refused("repository", 404, {"error": "repo_not_found",
                                                      "message": str(error)}) from None
                repos.append({"id": repo_id, "full_name": str(row["full_name"])})
            if repos:
                steps.append({"key": "repository", "ok": True, "label": "Repository added"
                              if len(repos) == 1 else f"{len(repos)} repositories added"})
            # LOCAL CODE (BOSSAPP-918/923): a new repository on this machine, or a folder's code
            # imported into one (from this machine's import directory, or over ssh from a host).
            if local_code:
                from boss_engine.services import local_projects

                try:
                    if body.local_folder is not None:
                        bound = local_projects.import_code(
                            db, _settings, pid, name=body.name.strip(), actor=actor,
                            path=body.local_folder.path, keep_history=body.local_folder.keep_history)
                    elif body.folder is not None and body.folder.import_code:
                        bound = local_projects.import_code(
                            db, _settings, pid, name=body.name.strip(), actor=actor,
                            path=body.folder.path, host_id=body.folder.host_id,
                            keep_history=body.folder.keep_history)
                    else:
                        bound = local_projects.create_for_project(
                            db, _settings, pid, name=body.name.strip(), actor=actor,
                            title=(brief.get("title") or body.name).strip(),
                            description=(brief.get("problem") or body.words.strip())[:500])
                except local_projects.LocalProjectError as error:
                    raise Refused("local_repository", error.status, error.body()) from None
                repos.append({"id": bound["binding_id"], "full_name": str(bound["full_name"])})
                steps.append({"key": "repository", "ok": True,
                              "label": "Code kept on this machine" if not bound.get("history")
                              else ("Code imported with its history" if bound["history"] == "kept"
                                    else "Code imported")})
            if body.folder is not None and not body.folder.import_code:
                from boss_engine.services.project_experience import host_folder

                try:
                    facts = host_folder.probe(db, _settings, pid, body.folder.host_id,
                                              body.folder.path)
                    host_folder.register(db, pid, body.folder.host_id, body.folder.path, facts,
                                         actor=actor)
                except host_folder.FolderError as error:
                    raise Refused("folder", 422, {"error": "folder_refused",
                                                  "message": str(error)}) from None
                steps.append({"key": "folder", "ok": True, "label": "Folder recorded"})

            # captain and crew
            _progress(token, actor, "team")
            if body.captain and body.captain != "engineering_captain":
                try:
                    captain.assign(db, pid, body.captain, actor=actor)
                except captain.CaptainRefused as error:
                    raise Refused("captain", 422, {"error": "not_an_agent",
                                                   "message": str(error)}) from None
                steps.append({"key": "captain", "ok": True, "label": "Captain set"})
            if body.crew:
                done = agent_assignment.set_team(db, project_id=pid, role_keys=body.crew,
                                                 actor=actor)
                if not done.get("ok"):
                    raise Refused("crew", 422, {"error": "crew_refused", "message": str(
                        done.get("error") or "The crew was refused.")})
                steps.append({"key": "crew", "ok": True, "label": "Crew set"})

            # several repositories: the app's components, mapped (suggested, in build order)
            layout = None
            if kind == "idea" and len(repos) > 1:
                try:
                    suggested = components.suggest(db, pid, [project_repos.binding_for(db, pid, r["id"])
                                                             for r in repos])
                    rows = [{"name": c["name"], "binding_id": c["binding_id"],
                             "path": c.get("path") or "/", "kind": c.get("kind") or "code",
                             "depends_on": c.get("depends_on") or []}
                            for c in suggested.get("components") or []]
                    components.put(db, pid, components.app_key_of(body.name), rows,
                                   app_name=body.name.strip(), actor=actor)
                except MultiRepoError as error:
                    raise Refused("components", error.status or 422, error.body()) from None
                layout = {"mode": "multi", "app_name": body.name.strip()}
                steps.append({"key": "components", "ok": True, "label": "Components mapped"})

            # staging, on a verified host with a free port (it deploys the repository)
            if body.staging is not None and repos:
                from boss_engine.services.deployment_fleet import HostNotUsable
                from boss_engine.services.stack_deploy import StackDeployError

                try:
                    staged = onboarding.use_for_staging(db, pid, host_id=body.staging.host_id,
                                                        port=body.staging.port, actor=actor)
                except (HostNotUsable, StackDeployError, LookupError) as error:
                    said = error.to_dict() if hasattr(error, "to_dict") else {"headline": str(error)}
                    raise Refused("staging", getattr(error, "status_code", 422) or 422, {
                        "error": "staging_refused", "message": " ".join(
                            x for x in (said.get("headline"), said.get("action")) if x)
                        or str(error)}) from None
                staged.pop("onboarding", None)
                steps.append({"key": "staging", "ok": True,
                              "label": f"Staging on {staged.get('host')} :{staged.get('port')}"})

            # the seed: what the person confirmed, read by the PRD meeting and onboarding
            picks = {"captain": body.captain or "engineering_captain", "crew": body.crew or [],
                     "stack": body.stack, "connectors": body.connectors,
                     "workflow_key": body.workflow_key, "repos": [r["full_name"] for r in repos],
                     "folder": body.folder.model_dump() if body.folder else None,
                     "staging": ({**body.staging.model_dump(), "made": bool(staged)}
                                 if body.staging else None),
                     "notify": {"channel": body.inputs.get("notify_channel") or None,
                                "when": body.notify_when},
                     "audience": body.audience, "done_when": body.done_when,
                     "read_first": body.read_first, "map_rules": body.map_rules,
                     "note": (body.note or "").strip() or None,
                     # THE FIT CHECK (BOSSAPP-1570): reuse / fork / design, for the metrics.
                     "fit": _fit_record(db, pid, body),
                     # THE START, KEPT (BOSSAPP-946): the start only follows the commit (a
                     # consent names the project it is for), so an unanswered consent or a
                     # reload must not strand the project — the project page's Start sends
                     # this again (POST …/add-project/start). No secrets: those are stored.
                     "start_request": _start_request(body)}
            add_project.save_seed(db, pid, kind=kind, words=body.words, brief=brief, picks=picks,
                                  actor=actor)
            # NO STANDARD FITS (BOSSAPP-1571): a fork or a design meeting starts in the
            # background — DB writes only here, its model calls run as the meeting's own job,
            # never in this transaction. The best standard still starts now; the designed
            # workflow waits for a person. Never fails the create.
            if isinstance(picks.get("fit"), dict):
                from boss_engine.services import workflow_design

                designing = workflow_design.begin_for_project(
                    db, _settings, pid, fit=picks["fit"], actor=actor,
                    brief=body.words.strip() or (add_project.render_brief(brief) if brief else ""))
                if designing:
                    steps.append({"key": "design", "ok": True,
                                  "label": "Designing a workflow" if designing["mode"] ==
                                  "design" else "Adding the missing steps to a copy"})

            if kind == "idea":
                # EVERY CHECK THE START MAKES, before anything commits: its readiness gate on the
                # new project (with Start anyway), and the connectors' dry run.
                _progress(token, actor, "ready")
                run_input = _run_input(body, brief, repos[0]["full_name"] if len(repos) == 1 else None)
                if layout:
                    run_input["repo_layout"] = layout
                if body.connectors:
                    _connectors_checked(request, db, body, pid, org_id, run_input, actor)
                else:
                    _key, version = _version_of(db, pid, body.workflow_key)
                    if version:
                        try:
                            workflow_readiness.refuse_unless_ready(
                                db, _settings, pid, version_id=version, input_data=run_input,
                                start_anyway=body.start_anyway)
                        except workflow_readiness.WorkflowNotReadyError as error:
                            raise Refused("start", 409, {
                                "error": "not_ready", "message": str(error),
                                "readiness": error.readiness}) from None

    # ── THE NEW GITHUB REPOSITORY (BOSSAPP-917): made now, the first commit published to it, the
    #    project switched to it. Idempotent (a retry finds it published); a refusal keeps the
    #    project local and comes back in words for the Publish sheet.
    published: Optional[dict[str, Any]] = None
    if body.new_repo is not None:
        from boss_engine.services import local_publish

        _progress(token, actor, "github")
        try:
            with begin(_engine) as db:
                done = local_publish.publish(db, _settings, pid, owner=body.new_repo.owner.strip(),
                                             repo=body.new_repo.repo.strip(),
                                             private=body.new_repo.private, create=True, actor=actor)
            published = {"ok": True, **done}
            steps.append({"key": "github", "ok": True, "label": f"GitHub repo {done['full_name']}"})
            if run_input.get("repository"):
                run_input["repository"] = done["full_name"]
        except local_publish.PublishError as error:
            published = {"ok": False, **error.body(), "owner": body.new_repo.owner,
                         "repo": body.new_repo.repo, "private": body.new_repo.private}
            steps.append({"key": "github", "ok": False, "label": str(error)})

    # ── PHASE 2: start it ───────────────────────────────────────────────────────────────────
    started: dict[str, Any] = {}
    _progress(token, actor, "agents")
    if kind != "idea":
        with begin(_engine) as db:
            view = onboarding.start(db, pid, trigger="created", actor=actor)
        started = {"onboarding": {"run_id": view.get("run_id"), "state": view.get("state")}}
        steps.append({"key": "onboarding", "ok": True, "label": "Onboarding started"})
        href = project_href(pid, tab="onboarding")
    else:
        try:
            started = _start(request, body, pid, org_id, run_input, actor)
        except HTTPException as exc:
            # Only the start could refuse this (a consent grant, a pre-check): the project is
            # kept, and the same call with retry.project_id starts it — or, after a cancel or a
            # reload, the project page's one Start (POST …/add-project/start).
            said = _words_of(exc)
            _note_refused_start(pid, said)
            return JSONResponse({**said, "step": "start", "created": True, "project_id": pid,
                                 "retry": {"project_id": pid}, "steps": steps},
                                status_code=exc.status_code)
        except Refused as refused:
            _note_refused_start(pid, refused.body)
            return JSONResponse({**refused.body, "step": refused.step, "created": True,
                                 "project_id": pid, "retry": {"project_id": pid},
                                 "steps": steps}, status_code=refused.status)
        _note_refused_start(pid, None)
        _record_fit_on_run(pid, started.get("run_id"), body, actor)
        steps.append({"key": "start", "ok": True, "label": "Planning started"})
        href = project_href(pid, tab="overview")
    _progress(token, actor, "done")
    return {"created": True, "project_id": pid, "name": body.name.strip(), "kind": kind,
            "href": href, "steps": steps, "started": started, "staging": staged,
            "publish": published}


def _fit_record(db, pid: str, body: CreateAndStartBody) -> Optional[dict[str, Any]]:
    """The fit check Create keeps, decided again on the server from the console's hint (never
    the hint's own verdict), or None. Never fails the create."""
    from boss_engine.services.project_experience import add_project

    try:
        with db.begin_nested():
            return add_project.fit_from_hint(db, _settings, pid, body.fit,
                                             workflow_key=body.workflow_key)
    except Exception:  # noqa: BLE001 — a record is a help; Create never depends on it
        return None


def _record_fit_on_run(pid: str, run_id: Optional[str], body: CreateAndStartBody,
                       actor: str) -> None:
    """THE FIT ON THE RUN (BOSSAPP-1570): `workflow.fit_checked` on the first run's history — the
    record the seed holds (decided server side) with the verdict, the word, what runs and the
    note (why a closest standard runs). Never fails the create."""
    if not run_id:
        return
    try:
        from boss_engine.services.core import emit_event
        from boss_engine.services.project_experience import add_project

        with begin(_engine) as db:
            # What the SERVER kept on the seed, never the request body.
            record = ((add_project.seed_of(db, pid) or {}).get("picks") or {}).get("fit")
            if not isinstance(record, dict):
                return
            emit_event(db, pid, "workflow.fit_checked", actor, "workflow_run", str(run_id),
                       {"message": record.get("note") or
                        f"{record.get('label') or 'Fit checked'}: {record.get('runs')}",
                        **record})
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning("could not record the fit check on run %s", run_id)


#: What a kept start leaves out: what made the project (phase 1 ran it), and every secret.
_NOT_REPLAYED = {"connector_secrets", "project_id", "repo_ids", "folder", "local_folder",
                 "new_repo", "staging", "allow_shared_repo"}


def _start_request(body: CreateAndStartBody) -> dict[str, Any]:
    """The Create-and-start request as the project page's Start sends it again (phase 2 only)."""
    return body.model_dump(mode="json", exclude=_NOT_REPLAYED)


def _note_refused_start(pid: str, said: Optional[dict[str, Any]]) -> None:
    """Why the start did not happen (the project page says it), or cleared once it did."""
    from sqlalchemy import text

    try:
        with begin(_engine) as db:
            if said is None:
                db.execute(text("UPDATE project_seeds SET picks = picks - 'start_refused' "
                                "WHERE project_id = :p AND picks ? 'start_refused'"), {"p": pid})
            else:
                db.execute(text(
                    "UPDATE project_seeds SET picks = jsonb_set(picks, '{start_refused}', "
                    "CAST(:r AS JSONB)), updated_at = now() WHERE project_id = :p"),
                    {"p": pid, "r": json.dumps({
                        "error": str(said.get("error") or "")[:80] or None,
                        "message": str(said.get("message") or "")[:300] or None})})
    except Exception:  # noqa: BLE001 — the words are a help; the start's own answer stands
        import logging

        logging.getLogger(__name__).warning("could not note the refused start of %s", pid)


class ResumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_anyway: list[str] = Field(default_factory=list, max_length=20)


@router.post("/v1/projects/{project_id}/add-project/start")
@permit(P.WORKFLOW_RUN_START, scope=Scope.project(path="project_id"))
def add_project_resume(project_id: str, request: Request, payload: ResumeBody) -> Any:
    """START A PROJECT ADD PROJECT MADE BUT DID NOT START (BOSSAPP-946): the consent sheet was
    cancelled or never answered, or the page reloaded. The kept start is sent again as phase 2
    of Create and start — never a second project; a consent still owed answers 409
    consent_required again, for the page's consent sheet."""
    from boss_engine.services.project_experience import add_project

    with begin(_engine) as db:
        _require_project(db, project_id)
        seed = add_project.seed_of(db, project_id)
        started = add_project.started(db, project_id) if seed else {}
    kept = ((seed or {}).get("picks") or {}).get("start_request")
    if not seed or seed.get("kind") != "idea" or not isinstance(kept, dict):
        return JSONResponse({"error": "nothing_to_start", "created": False, "message":
                             "This project has no start kept to send: start work from its "
                             "Work tab."}, status_code=409)
    if started.get("run"):
        return {"created": True, "project_id": project_id, "already": True,
                "started": {"run_id": started["run"]["id"]}}
    body = CreateAndStartBody(**{**kept, "project_id": project_id,
                                 "start_anyway": list(dict.fromkeys(
                                     [*(kept.get("start_anyway") or []),
                                      *payload.start_anyway]))})
    try:
        return _create_and_start(request, body)
    except Refused as refused:
        return JSONResponse({**refused.body, "step": refused.step, "created": True,
                             "project_id": project_id}, status_code=refused.status)


def _connector_plan_body(body: CreateAndStartBody, pid: str, run_input: dict[str, Any]) -> dict:
    stack = (body.stack_language or "").strip()
    if not stack:
        raise Refused("connectors", 422, {"error": "stack_required",
                                          "message": "Pick a stack for the connectors."})
    return {"project_id": pid, "new_app": {"name": body.name.strip()}, "stack": stack,
            "note": run_input.get("directive") or body.words,
            "workflow_key": body.workflow_key or None,
            **({"accept_egress": list(body.accept_egress)} if body.accept_egress else {}),
            "start_anyway": body.start_anyway or None, "dedupe_key": body.dedupe_key or None}


def _connectors_checked(request: Request, db, body: CreateAndStartBody, pid: str, org_id: str,
                        run_input: dict[str, Any], actor: str) -> None:
    """Phase 1 for connectors: their test keys written (write-only), then the template plan's
    dry run (stack, secrets, egress, conflicts) — exactly what apply / compose check first."""
    from apps.api.app import identity_guard
    from boss_engine.multirepo import components
    from boss_engine.templates import apply as apply_service
    from boss_engine.templates import compose as compose_service
    from boss_engine.templates import secrets as secrets_service
    from boss_engine.templates import service
    from boss_engine.templates.service import TemplateError

    ctx = identity_guard.request_auth(request)
    actor_id = ctx.principal.id if ctx is not None else actor
    data = _connector_plan_body(body, pid, run_input)
    try:
        if body.connector_secrets:
            manifests = [service.manifest_of(service.get_row(db, org_id, ref))
                         for ref in body.connectors]
            app_key = components.app_key_of(body.name.strip())
            for name, value in body.connector_secrets.items():
                spec = secrets_service.declared_secret(manifests, name)
                if spec is None or not str(value or "").strip():
                    continue
                for env in ("build", "preview"):
                    secrets_service.put(db, org_id=org_id, project_id=pid, app_key=app_key,
                                        name=name, env=env, mode="test", value=str(value),
                                        actor_id=actor_id, spec=spec, may_live=False)
        if len(body.connectors) == 1:
            apply_service.plan(db, org_id=org_id, project_id=pid, template_ref=body.connectors[0],
                               body=data, actor_id=actor_id, write=False)
        else:
            compose_service.plan(db, org_id=org_id, project_id=pid,
                                 template_refs=list(body.connectors), body=data,
                                 actor_id=actor_id, write=False)
    except TemplateError as exc:
        raise Refused("connectors", exc.status, {**exc.body}) from None


def _start(request: Request, body: CreateAndStartBody, pid: str, org_id: str,
           run_input: dict[str, Any], actor: str) -> dict[str, Any]:
    """Phase 2 for an idea: the start door, or (connectors) the template apply / compose path
    New build used — one connector alone, two to six as ONE build."""
    from apps.api.app import identity_guard, main
    from apps.api.app.request_bodies import WorkflowStartBody
    from boss_engine.templates import apply as apply_service
    from boss_engine.templates import compose as compose_service
    from boss_engine.templates.service import TemplateError

    who = identity_guard.request_actor() or None
    if not body.connectors:
        # Settled before the transaction below: no model is asked while it is open.
        from boss_engine.services.step_staffing import settle_for_start

        staffing = settle_for_start(_engine, main.settings, pid, run_input=run_input,
                                    workflow_key=body.workflow_key or "",
                                    work_class="" if body.workflow_key else "project.new")
        with begin(_engine) as db:
            out = main.start_delivery_workflow(WorkflowStartBody(
                project_id=pid, actor=who,
                **({"workflow_key": body.workflow_key} if body.workflow_key
                   else {"work_class": "project.new"}),
                input=run_input, start_anyway=body.start_anyway or None,
                dedupe_key=body.dedupe_key or f"add-project:{pid}"), connection_in=db,
                staffing=staffing)
        run = (out or {}).get("run") or {}
        return {"run_id": run.get("id"), **{k: out[k] for k in ("readiness", "precheck",
                                                                "ignored_input") if out.get(k)}}
    ctx = identity_guard.request_auth(request)
    actor_id = ctx.principal.id if ctx is not None else actor
    data = _connector_plan_body(body, pid, run_input)
    try:
        with begin(_engine) as db:
            if len(body.connectors) == 1:
                plan = apply_service.plan(db, org_id=org_id, project_id=pid,
                                          template_ref=body.connectors[0], body=data,
                                          actor_id=actor_id)
                dedupe = body.dedupe_key or f"template:{plan['application_id']}"
            else:
                plan = compose_service.plan(db, org_id=org_id, project_id=pid,
                                            template_refs=list(body.connectors), body=data,
                                            actor_id=actor_id)
                dedupe = body.dedupe_key or ("template-compose:"
                                             f"{plan['run_input']['template']['application_id']}")
            merged = {**plan["run_input"], **{k: v for k, v in run_input.items()
                                              if k not in plan["run_input"]}}
            out = main.start_delivery_workflow(WorkflowStartBody(
                project_id=pid, actor=who, workflow_key=plan["workflow_key"], input=merged,
                dedupe_key=dedupe, start_anyway=body.start_anyway or None,
                allow_unsupported_stack=True), connection_in=db)
            run = (out or {}).get("run") or {}
            if len(body.connectors) == 1:
                apply_service.record(db, plan, project_id=pid, workflow_run_id=run.get("id"),
                                     actor_id=actor_id)
            else:
                compose_service.record(db, plan, org_id=org_id, project_id=pid,
                                       workflow_run_id=run.get("id"), actor_id=actor_id)
    except TemplateError as exc:
        raise Refused("connectors", exc.status, {**exc.body}) from None
    return {"run_id": run.get("id"), "connectors": list(body.connectors)}
