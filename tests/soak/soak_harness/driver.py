"""Builds and previews through BOSS's real API, on the scripted engine.

THE PROJECT. One project (`--project`, default `soak-harness`) whose code is kept LOCALLY
(POST /v1/projects/{id}/local-repo): a bare repository on the install, so a build's branch and
change set never reach GitHub. Created once, reused by every later run.

A BUILD. POST /v1/code-tasks with `model_config {"default": "scripted"}`: the install's scripted
conformance engine (BOSS_SCRIPTED_ENGINE=1 on every service that runs builds or agent turns:
api, worker, build-runner, runner; tests/soak/compose.scripted.yml, `soak.py enable`)
plays the fixture BOSS_SCRIPTED_FIXTURE names — the complex-retail monorepo of
tests/e2e/fixtures/complex-retail (the complex-app gate's app) — with no model call and no spend.
Profile `balanced` at risk tier 1, as the complex-app gate builds it: every reviewer seat, no
plan-approval gate to park an unattended run.

THE OUTCOME of every build is one `build` row in the timeline: status, last phase, failure class
(BOSS's own: recoverable / terminal / needs_human / infra), seconds, and the harness's class:

  ok          completed
  infra       BOSS said failure_class=infra, or the build died provisioning / of a platform error
  lost        the run vanished, regressed to an earlier stage after a restart, or never finished
              within --build-timeout
  product     failed / blocked for the app's own reasons (a gate it did not pass)
  parked      waiting on a person (a decision, a grant): the soak cannot answer it
  cancelled   cancelled
  harness     the harness could not start it (an API error; the start's status is recorded)

CONSENT (#642). The owners of a project consent to the agents working on it: a start that no
grant covers answers `409 consent_required` with the agents, permissions, projects and
repositories it needs. The harness signs in as the install's local owner, so for ITS OWN soak
project it answers that request the way the console's one-click consent card does ("Allow for N
days", POST /v1/identity/me/delegations, built from the 409 body alone) and sends the same start
again. Once per project, never per build (a standing grant covers the rest), logged as a
`harness` `consent` row; only ever from the owner session, never with a key or as anyone else.

REPAIR CONTINUATIONS (soak 2026-12-30, run 4). A build that fails its checks hands its work to
a repair attempt and ends `blocked` ("this attempt failed its checks; the repair continued in
crun_…"). That attempt is not the build's outcome: the driver follows the chain to its terminal
attempt and classes the build by THAT one (`final_run_id`, `chain`), and the preview cycler
previews the final completed attempt. Where the next attempt is comes from the API's structured
`continued_in` (GET /v1/code-tasks/{id}), else the run's `finalize_ctx.review_repair_next_run`;
the error's words are read only when neither is there (an older install).

THE FIRST MERGE (soak 2026-12-30, run 3). On a fresh install the first build's app waits,
unmerged, on its change; every later build that names no app is refused (AR-54,
build_checkout: reason_code `app_missing`) and says which merge card to approve
(`finalize_ctx.waits_on_merge.merge_card`). A person approves that card; so does the harness, as
the local owner (the same session and rules as consent: owner session only, the soak's own
project only, once per card), and records a `harness` `merge_card` row. The refused build is
`parked` (it waited on a person), never `infra`.

STOPPING EARLY. A start that fails the same way ABORT_AFTER times in a row will fail every time:
the harness records an `aborted` row with the reason and stops, rather than retry for the whole
window (the first live soak, 2026-12-30, sent 59 starts that all answered 409).
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Optional

from . import guard as guard_mod
from .api import Api, ApiDown
from .sampler import now

TERMINAL = {"completed", "failed", "blocked", "cancelled", "succeeded", "error"}
PARKED_PHASES = {"awaiting_grant", "awaiting_plan_approval", "awaiting_decision",
                 "awaiting_approval", "needs_human"}
#: The pipeline's stages in order: a phase seen EARLIER after a restart is work redone (lost).
PHASE_ORDER = ["queued", "provisioning", "standards", "spec", "plan", "design", "review_plan",
               "write_tests", "implement", "run_tests", "repair", "quality", "review_panel",
               "review_code", "security_check", "consistency_check", "acceptance_check",
               "check_tests", "finalize", "open_pr", "app_start", "done"]
INFRA_HINTS = ("pipeline_exception", "sandbox_error", "missing_git", "worker lost", "lease",
               "OOM", "Killed", "connection refused", "database is not reachable")

INSTRUCTIONS = (
    "Build Lumen Market, an npm-workspaces monorepo with three packages: apps/api (a Node "
    "API on PostgreSQL with numbered migrations in db/migrations and seed data in "
    "db/seed), apps/web (a Next.js storefront that renders the catalogue at /) and "
    "packages/shared (formatPrice, used by both). Unit tests under node --test against "
    "the build's PostgreSQL; browser tests under Playwright in e2e/. A root "
    "boss.preview.command migrates, seeds, starts the API and then the storefront on $PORT.")
CRITERIA = ["GET /api/products answers the seeded catalogue from PostgreSQL",
            "apps/web renders the catalogue at / from the API",
            "packages/shared formatPrice is used by the API",
            "a root boss.preview.command starts the storefront on $PORT"]


#: Identical start failures in a row after which the soak stops with the reason.
ABORT_AFTER = 3
#: The most attempts one build's repair chain is followed through.
CHAIN_CAP = 12
#: An older install's words for a continuation ("the repair continued in crun_…").
_CONTINUED_WORDS = re.compile(r"continued in (crun_[0-9A-Za-z]+)")


def next_attempt(run: Optional[dict[str, Any]]) -> str:
    """The attempt a terminal run's repair continued in, or "". Pure. Structured first: the API's
    `continued_in` (the furthest attempt it knows: `last_run_id`, else `run_id`), then the run's
    own `finalize_ctx.review_repair_next_run`; the error's words only when neither is there."""
    if not isinstance(run, dict):
        return ""
    cont = run.get("continued_in")
    if isinstance(cont, dict):
        nxt = str(cont.get("last_run_id") or cont.get("run_id") or "")
        if nxt:
            return nxt
    fctx = run.get("finalize_ctx") if isinstance(run.get("finalize_ctx"), dict) else {}
    nxt = str(fctx.get("review_repair_next_run") or "").strip()
    if nxt:
        return nxt
    if "continued_in" in run or str(run.get("status") or "") not in ("blocked", "failed",
                                                                        "repairing"):
        return ""                   # the API answered the question: no continuation
    found = _CONTINUED_WORDS.search(str(run.get("error") or ""))
    return found.group(1) if found else ""


def merge_card_of(run: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The merge card a build refused as `app_missing` names (build_checkout.merge_card), else
    None. Pure."""
    if not isinstance(run, dict):
        return None
    fctx = run.get("finalize_ctx") if isinstance(run.get("finalize_ctx"), dict) else {}
    if str(fctx.get("reason_code") or "") != "app_missing":
        return None
    card = (fctx.get("waits_on_merge") or {}).get("merge_card") \
        if isinstance(fctx.get("waits_on_merge"), dict) else None
    return card if isinstance(card, dict) and card.get("decision_id") else None


def consent_ask(status: int, body: Any) -> Optional[dict[str, Any]]:
    """The consent request of a 409 start (flat, or under `detail` / `consent`), else None. Pure."""
    if status != 409 or not isinstance(body, dict):
        return None
    for k in ("detail", "consent"):
        inner = body.get(k)
        if isinstance(inner, dict) and inner.get("error") == "consent_required":
            return inner
    return body if body.get("error") == "consent_required" else None


def consent_grant(ask: dict[str, Any]) -> dict[str, Any]:
    """The grant the console's consent card creates for "Allow for N days" (apps/web
    lib/identity/consent.ts grantBodyFor), from the 409 body alone. Pure. Raises ValueError when
    the body cannot make one (no agents, or no standing choice and no max_days)."""
    agents = [str(a["id"]) for a in ask.get("agents") or [] if isinstance(a, dict) and a.get("id")]
    if not agents:
        raise ValueError("the consent request names no agents")
    standing = [d for d in ask.get("durations") or []
                if isinstance(d, dict) and d.get("kind") == "standing"]
    days = next((d.get("days") for d in standing if isinstance(d.get("days"), int)), None)
    if days is None and isinstance(ask.get("max_days"), int) and ask["max_days"] >= 1:
        days = 1                                    # the shortest standing grant the policy allows
    if not days:
        raise ValueError("the consent request offers no standing duration")
    grant: dict[str, Any] = {"agents": list(dict.fromkeys(agents)),
                             "permissions": [str(p) for p in ask.get("permissions") or []],
                             "projects": [str(p) for p in ask.get("projects") or []],
                             "kind": "standing", "days": int(days),
                             "purpose": str(ask.get("task") or "soak builds")[:200]}
    github, local = ask.get("github") or {}, ask.get("local") or {}
    if isinstance(github, dict) and github.get("repos"):
        grant["github"] = {"repos": list(github["repos"]), **(github.get("permissions") or {})}
    if isinstance(local, dict) and local.get("repos"):
        grant["local"] = {"repos": list(local["repos"])}
    return grant


def failure_key(status: Any, body: Any) -> str:
    """What makes two failed starts "the same": the status and the API's error code. Pure."""
    code = ""
    if isinstance(body, dict):
        inner = body.get("detail") if isinstance(body.get("detail"), dict) else body
        code = str(inner.get("error") or inner.get("code") or "")
    return f"{status}:{code}"


def phase_rank(phase: Optional[str]) -> int:
    try:
        return PHASE_ORDER.index(str(phase or ""))
    except ValueError:
        return -1


def classify(run: Optional[dict[str, Any]], *, timed_out: bool = False,
             regressed: bool = False) -> str:
    """The harness's failure class for one finished (or abandoned) build. Pure."""
    if run is None or regressed:
        return "lost"
    status = str(run.get("status") or "")
    phase = str(run.get("phase") or "")
    if timed_out:
        return "parked" if phase in PARKED_PHASES else "lost"
    if status in ("completed", "succeeded"):
        return "ok"
    if status == "cancelled":
        return "cancelled"
    fctx = run.get("finalize_ctx") or {}
    if merge_card_of(run) is not None:
        return "parked"             # it waits on a person's merge of the first app (AR-54)
    fclass = str(fctx.get("failure_class") or (run.get("state") or {}).get("failure_class") or "")
    if fclass == "infra":
        return "infra"
    if fclass == "needs_human" or phase in PARKED_PHASES:
        return "parked"
    err = str(run.get("error") or "")
    if phase == "provisioning" or any(h.lower() in err.lower() for h in INFRA_HINTS):
        return "infra"
    return "product"


class Driver:
    def __init__(self, api: Api, record: Callable[[dict[str, Any]], None], *,
                 prefix: Optional[str] = None, project: str = "soak-harness", concurrency: int = 2,
                 build_timeout: float = 45 * 60, poll: float = 15.0, open_pr: bool = True,
                 guard: Optional[Callable[[], dict[str, Any]]] = None):
        self.api, self.record = api, record
        #: The install whose build-executing containers (api, worker, build-runner, runner) must
        #: all run the scripted engine, with no model credential reachable, before EVERY build
        #: (None: the caller vouches, as the self-tests do). A container recreated without the
        #: overlay mid-soak would otherwise send the next build to the install's paid engine.
        self.prefix = prefix
        if guard is None and prefix is not None:
            plan = guard_mod.plan(None)
            guard = lambda: guard_mod.check(prefix, plan)  # noqa: E731
        self.guard = guard
        self.project, self.concurrency = project, concurrency
        self.build_timeout, self.poll, self.open_pr = build_timeout, poll, open_pr
        self.repo_owner = self.repo_name = ""
        self.stop = threading.Event()
        self.inflight: dict[str, dict[str, Any]] = {}
        self.started = 0
        #: project -> the grant id the owner gave for it (once per project).
        self.consented: dict[str, str] = {}
        self.consent_tried: set[str] = set()
        #: The merge cards the owner approved (AR-54's first merge), once each.
        self.cards_approved: set[str] = set()
        self._streak: tuple[str, int] = ("", 0)
        self.abort_after = ABORT_AFTER
        #: Seconds between a failed start and the next try.
        self.start_backoff = 30.0
        #: Why the soak stopped early (None while it runs).
        self.aborted: Optional[str] = None

    # -- the project ----------------------------------------------------------------------------
    def ensure_project(self) -> dict[str, Any]:
        status, body = self.api.get("/v1/projects")
        ids = {p.get("id") for p in (body or {}).get("items") or []} if isinstance(body, dict) else set()
        if status != 200:
            raise RuntimeError(f"list projects: {status}")
        if self.project not in ids:
            status, body = self.api.post("/v1/projects", {
                "name": "Soak harness", "slug": self.project,
                "description": "Phase 0 soak: scripted builds and previews (tests/soak)."})
            if status not in (200, 201, 409):
                raise RuntimeError(f"create project {self.project}: {status} {str(body)[:300]}")
        status, repo = self.api.get(f"/v1/projects/{self.project}/local-repo")
        if not (status == 200 and isinstance(repo, dict) and repo.get("local")):
            status, repo = self.api.post(f"/v1/projects/{self.project}/local-repo",
                                         {"name": "lumen-market"})
            if status not in (200, 201) or not isinstance(repo, dict):
                raise RuntimeError(f"local repo for {self.project}: {status} {str(repo)[:300]}")
        full = str(repo.get("full_name") or "")
        self.repo_owner, _, self.repo_name = full.partition("/")
        if not (self.repo_owner and self.repo_name):
            raise RuntimeError(f"local repo for {self.project} has no full_name: {str(repo)[:300]}")
        return {"project": self.project, "repo": full}

    # -- one build ------------------------------------------------------------------------------
    def start_build(self, tag: str = "soak") -> Optional[str]:
        if self.guard is not None:
            verdict = self.guard()
            if not verdict["ok"]:
                self.record({"kind": "build", "at": now(), "tag": tag, "class": "harness",
                             "detail": "refused: a build-executing container is off the scripted "
                                       "engine or can reach a model (no build may reach a paid "
                                       "model): " + "; ".join(verdict["problems"])[:600]})
                self.stop.set()
                return None
        body = {"project_id": self.project, "title": f"Lumen Market store ({tag})",
                "instructions": INSTRUCTIONS, "acceptance_criteria": CRITERIA,
                "test_commands": ["npm test"], "owner": self.repo_owner, "repo": self.repo_name,
                "base_branch": "main", "finalize_ctx": {"app_name": "lumen", "soak": tag},
                "model_config": {"default": "scripted"}, "open_pr": self.open_pr,
                "profile": "balanced", "risk_tier": 1, "actor": self.api.principal or None}
        t0 = time.monotonic()
        try:
            status, resp = self.api.post("/v1/code-tasks", body, timeout=120)
            ask = consent_ask(status, resp)
            if ask is not None and self.project not in self.consent_tried:
                self.consent_tried.add(self.project)        # once per project, given or refused
                refusal = self.consent(ask)
                if refusal is None:
                    status, resp = self.api.post("/v1/code-tasks", body, timeout=120)
                else:
                    status, resp = status, {**ask, "harness": refusal}
        except ApiDown as exc:
            self.record({"kind": "build", "at": now(), "tag": tag, "class": "harness",
                         "detail": f"start: {exc}"})
            self._failed("api_down", f"start: {exc}")
            return None
        run_id = resp.get("run_id") if isinstance(resp, dict) else None
        if status not in (200, 201) or not run_id:
            detail = f"start {status}: {str(resp)[:300]}"
            self.record({"kind": "build", "at": now(), "tag": tag, "class": "harness",
                         "detail": detail})
            self._failed(failure_key(status, resp), detail)
            return None
        self._streak = ("", 0)
        self.started += 1
        self.inflight[run_id] = {"run_id": run_id, "tag": tag, "t0": t0, "started_at": now(),
                                 "max_rank": -1, "phases": [], "regressed": False,
                                 "current": run_id, "chain": [run_id]}
        self.record({"kind": "build_started", "at": now(), "run_id": run_id, "tag": tag})
        return run_id

    def consent(self, ask: dict[str, Any]) -> Optional[str]:
        """Give the owner's consent for this soak project, as the console's one-click card does.
        None when given (a `consent` row is recorded), else why not (the start stays refused)."""
        mode = getattr(self.api, "mode", None)
        if mode != "owner-session":
            # Never a consent filled with a key or as anyone but the signed-in local owner.
            return f"consent needs the local owner's session; this harness runs as {mode or 'unknown'}"
        projects = [str(p) for p in ask.get("projects") or []]
        if projects and projects != [self.project]:
            return f"the consent request names {projects}, not the soak project {self.project}"
        try:
            grant = consent_grant(ask)
        except ValueError as exc:
            return f"cannot consent from the 409 alone: {exc}"
        grant["projects"] = [self.project]
        status, out = self.api.post("/v1/identity/me/delegations", grant)
        grant_id = str((out or {}).get("id") or "") if isinstance(out, dict) else ""
        if status not in (200, 201) or not grant_id:
            return f"consent refused {status}: {str(out)[:200]}"
        self.consented[self.project] = grant_id
        self.record({"kind": "harness", "at": now(), "event": "consent", "project": self.project,
                     "grant_id": grant_id, "principal": self.api.principal, "days": grant["days"],
                     "agents": [a.get("name") or a.get("id") for a in ask.get("agents") or []
                                if isinstance(a, dict)],
                     "permissions": grant["permissions"],
                     "repos": (grant.get("local") or {}).get("repos", [])
                     + (grant.get("github") or {}).get("repos", []),
                     "detail": f"the local owner consented for {grant['days']} days to "
                               f"{len(grant['agents'])} agents on {self.project}"})
        return None

    def approve_merge_card(self, card: dict[str, Any], *, refused: str) -> Optional[str]:
        """Approve the merge card a refused build names, as its owner does in the console: the
        local owner's session only, the soak's own project only, once per card. None when
        approved (a `merge_card` row is recorded), else why not (recorded too)."""
        decision_id = str(card.get("decision_id") or "")
        if not decision_id or decision_id in self.cards_approved:
            return None if decision_id else "the refusal names no merge card"
        self.cards_approved.add(decision_id)        # once per card, approved or refused
        row: dict[str, Any] = {"kind": "harness", "at": now(), "event": "merge_card",
                               "decision_id": decision_id, "refused_run": refused,
                               "built_by": card.get("run_id"),
                               "change": card.get("pull_request_url")}
        mode = getattr(self.api, "mode", None)
        why: Optional[str] = None
        if mode != "owner-session":
            why = f"a merge card is approved by the local owner's session; this harness runs as {mode or 'unknown'}"
        elif str(card.get("project_id") or self.project) != self.project:
            why = f"the merge card is in {card.get('project_id')}, not the soak project {self.project}"
        else:
            try:
                status, out = self.api.post(f"/v1/decisions/{decision_id}/approve", {
                    "actor": self.api.principal or None,
                    "note": "soak: merge the first build's app so later builds build on it"})
            except ApiDown as exc:
                status, out = 0, str(exc)
            if status not in (200, 201, 202):
                why = f"approve refused {status}: {str(out)[:200]}"
        row["detail"] = why or (f"the local owner approved {card.get('label') or 'the merge'} "
                                f"({decision_id}) that {refused} was waiting on")
        row["approved"] = why is None
        self.record(row)
        return why

    def _failed(self, key: str, detail: str) -> None:
        """Count identical start failures in a row; ABORT_AFTER of them stop the soak."""
        same, n = self._streak
        n = n + 1 if key == same else 1
        self._streak = (key, n)
        if n >= self.abort_after and self.aborted is None:
            self.aborted = (f"{n} builds in a row could not start ({key}); stopping the soak: "
                            f"{detail[:400]}")
            self.record({"kind": "harness", "at": now(), "event": "aborted",
                         "detail": self.aborted})
            self.stop.set()

    def fetch(self, run_id: str) -> tuple[int, Optional[dict[str, Any]]]:
        status, run = self.api.get(f"/v1/code-tasks/{run_id}")
        return status, run if isinstance(run, dict) else None

    def poll_once(self) -> list[dict[str, Any]]:
        """Advance every in-flight build; returns the outcome rows of those that finished."""
        done = []
        for run_id, b in list(self.inflight.items()):
            current = b.get("current") or run_id
            try:
                status, run = self.fetch(current)
            except ApiDown:
                continue                    # the API is restarting: ask again next poll
            if status == 404:
                done.append(self._finish(b, None))
                continue
            if run is None:
                continue
            handed = str(run.get("status")) in TERMINAL or (
                str(run.get("status")) == "repairing" and str(run.get("phase")) == "done")
            nxt = next_attempt(run) if handed else ""
            chain = b.setdefault("chain", [run_id])
            if nxt and nxt not in chain and len(chain) < CHAIN_CAP:
                # ITS REPAIR CONTINUED: follow the chain; this attempt is not the outcome.
                chain.append(nxt)
                b["current"] = nxt
                b["max_rank"] = -1          # a new attempt walks the stages again
                continue
            phase = str(run.get("phase") or "")
            rank = phase_rank(phase)
            if phase and (not b["phases"] or b["phases"][-1] != phase):
                b["phases"].append(phase)
            if 0 <= rank < b["max_rank"] and str(run.get("status")) not in TERMINAL:
                # A restart that sent the build back to an earlier stage threw work away.
                b["regressed"] = b["regressed"] or rank <= phase_rank("provisioning")
            b["max_rank"] = max(b["max_rank"], rank)
            if str(run.get("status")) in TERMINAL:
                done.append(self._finish(b, run))
            elif time.monotonic() - b["t0"] > self.build_timeout:
                done.append(self._finish(b, run, timed_out=True))
        return done

    def _finish(self, b: dict[str, Any], run: Optional[dict[str, Any]], *,
                timed_out: bool = False) -> dict[str, Any]:
        self.inflight.pop(b["run_id"], None)
        fctx = (run or {}).get("finalize_ctx") or {}
        card = merge_card_of(run)
        if card is not None:
            self.approve_merge_card(card, refused=str((run or {}).get("id") or b["run_id"]))
        chain = list(b.get("chain") or [b["run_id"]])
        row = {"kind": "build", "at": now(), "run_id": b["run_id"], "tag": b["tag"],
               "final_run_id": str((run or {}).get("id") or chain[-1]), "chain": chain,
               "status": (run or {}).get("status"), "phase": (run or {}).get("phase"),
               "failure_class": fctx.get("failure_class"), "reason_code": fctx.get("reason_code"),
               "error": str((run or {}).get("error") or "")[:300],
               "seconds": round(time.monotonic() - b["t0"], 1), "phases": b["phases"][-30:],
               "timed_out": timed_out, "regressed": b["regressed"],
               "class": classify(run, timed_out=timed_out, regressed=b["regressed"])}
        self.record(row)
        return row

    def cancel_all(self) -> None:
        for run_id in list(self.inflight):
            try:
                self.api.post(f"/v1/code-tasks/{run_id}/cancel",
                              {"actor": self.api.principal, "reason": "soak ended"})
            except ApiDown:
                pass

    # -- the loop -------------------------------------------------------------------------------
    def loop(self, deadline: float) -> None:
        """Keep `concurrency` builds in flight until the deadline, then let them finish."""
        n = 0
        while not self.stop.is_set():
            if self.api.auth_lost:
                self.record({"kind": "harness", "at": now(), "event": "auth_lost"})
                break
            while time.monotonic() < deadline and len(self.inflight) < self.concurrency:
                n += 1
                if not self.start_build(tag=f"soak-{n}"):
                    self.stop.wait(self.start_backoff)  # recorded; do not spin
                    break
            self.poll_once()
            if time.monotonic() >= deadline and not self.inflight:
                break
            self.stop.wait(self.poll)

    def wait(self, run_id: str, *, timeout: float, until: Callable[[dict[str, Any]], bool]
             ) -> Optional[dict[str, Any]]:
        """Poll one run until `until(run)` (or it is terminal); None on timeout."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                status, run = self.fetch(run_id)
            except ApiDown:
                time.sleep(3)
                continue
            if run is not None and (until(run) or str(run.get("status")) in TERMINAL):
                return run
            time.sleep(5)
        return None


class PreviewCycler:
    """One preview at a time, cycled for the whole soak: start it from the newest completed build,
    wait for it to serve, hold it, stop it, start the next."""

    def __init__(self, api: Api, driver: Driver, record: Callable[[dict[str, Any]], None], *,
                 hold: float = 120.0, start_timeout: float = 600.0, ttl_minutes: int = 20):
        self.api, self.driver, self.record = api, driver, record
        self.hold, self.start_timeout, self.ttl = hold, start_timeout, ttl_minutes
        self.stop = threading.Event()
        self.completed: list[str] = []

    def note(self, outcome: dict[str, Any]) -> None:
        """Queue a completed build for a preview: its FINAL attempt (a repair chain's last run),
        which holds the code that passed, never the blocked attempt it started as."""
        if outcome.get("class") == "ok":
            self.completed.append(str(outcome.get("final_run_id") or outcome["run_id"]))

    def cycle_once(self, run_id: str) -> dict[str, Any]:
        t0 = time.monotonic()
        row: dict[str, Any] = {"kind": "preview", "at": now(), "run_id": run_id}
        try:
            status, body = self.api.post(f"/v1/code-tasks/{run_id}/preview",
                                         {"actor": self.api.principal, "mode": "auto",
                                          "ttl_minutes": self.ttl}, timeout=120)
        except ApiDown as exc:
            row.update({"class": "harness", "detail": str(exc)})
            self.record(row)
            return row
        pid = (body or {}).get("id") or (body or {}).get("preview_id") if isinstance(body, dict) else None
        if status not in (200, 201, 202) or not pid:
            row.update({"class": "harness", "detail": f"start {status}: {str(body)[:300]}"})
            self.record(row)
            return row
        row["preview_id"] = pid
        state = "starting"
        end = time.monotonic() + self.start_timeout
        while time.monotonic() < end and not self.stop.is_set():
            try:
                s, p = self.api.get(f"/v1/previews/{pid}")
            except ApiDown:
                time.sleep(5)
                continue
            state = str((p or {}).get("status") or "") if isinstance(p, dict) else ""
            if state not in ("starting", "queued", "building", ""):
                break
            time.sleep(5)
        row["ready_seconds"] = round(time.monotonic() - t0, 1)
        row["status"] = state
        if state == "running":
            self.stop.wait(self.hold)
            try:
                s, p = self.api.get(f"/v1/previews/{pid}")
                row["status_after_hold"] = (p or {}).get("status") if isinstance(p, dict) else None
                row["health"] = (p or {}).get("health") if isinstance(p, dict) else None
            except ApiDown:
                row["status_after_hold"] = "api_down"
        try:
            s, _ = self.api.post(f"/v1/previews/{pid}/stop", {"actor": self.api.principal})
            row["stopped"] = s in (200, 201, 202, 204)
        except ApiDown:
            row["stopped"] = False
        ok = state == "running" and row.get("status_after_hold") in ("running", None)
        row["class"] = "ok" if ok else ("infra" if state in ("failed", "error", "crashed") else "product")
        row["seconds"] = round(time.monotonic() - t0, 1)
        self.record(row)
        return row

    def loop(self, deadline: float) -> None:
        while not self.stop.is_set() and time.monotonic() < deadline:
            if not self.completed:
                self.stop.wait(20)
                continue
            self.cycle_once(self.completed[-1])
            self.stop.wait(5)
