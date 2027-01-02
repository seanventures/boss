"""Durable coding-agent task — the pipeline that turns a task spec into a real,
tested, gated pull request.

It composes the pieces built for this feature with the *existing* software-factory
back half:

    reserve budget
      -> EphemeralSandbox.provision (clone the repo)
      -> CodeAgent.run            (edit files + iterate against tests in the sandbox)
      -> BOSS re-runs the tests   (authoritative pass/fail)
      -> propose_pull_request     (commits the diff, opens a receipted PR,
                                   creates the review_pull_request merge gate,
                                   settles the budget)            <-- reused
      -> teardown sandbox

Durability model (see code_task_runs DDL): the sandbox working tree is
filesystem-ephemeral, so the whole pipeline runs inside ONE `code.task` job.
Crash-resumability is provided by the job lease-reclaim (a crash re-runs the
attempt) plus the PR receipt dedupe (dedupe_key=code:task:<run_id>), which makes
re-opening the PR a no-op. If the run already recorded a PR url, the handler is a
no-op (idempotent).
"""
from __future__ import annotations

import json
import re
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Mapping, Optional

from ..config import Settings
from ..ports import get_engine_ports, sql
from .code_agent import CodeTaskSpec, RepoContext, make_code_agent
from . import build_budget as _build_budget
from .run_payload import lean_finalize_ctx
from .run_terminal import on_status_written
from .jobs import JOB_PRIORITY_BACKGROUND, JOB_PRIORITY_REQUESTED
from .core import emit_event
from .core import emit_event, make_id
from .github_app_adapter import GitHubNotConnected
from .iac_verify import is_iac_task
from .llm_telemetry import clear_llm_context, record_llm_call, set_llm_context
from .agent_acts import pr_trailers as _pr_trailers
from .sandbox import SandboxError
from .sandbox_provider import make_sandbox_provider
from . import lineage_sandbox
from . import lineage_cap as _lineage_cap
from . import build_base_branch as _build_base
from .software_factory import SoftwareFactoryService

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
#  Persistence helpers                                                        #
# --------------------------------------------------------------------------- #
def _engine_ports():
    ports = get_engine_ports()
    if ports is None:
        raise RuntimeError(
            "engine ports are not configured; configure EnginePorts at startup"
        )
    return ports


def _transaction(engine):
    ports = get_engine_ports()
    if ports is not None:
        return ports.persistence.transaction(engine)
    # No composition root has run (a unit test calling a service function directly against a
    # real SQLAlchemy engine/connection, as the app's own entrypoints never do). Fall back to
    # using what was handed in rather than refusing outright — the caller already has a real
    # engine/connection, which is all a transaction needs. `engine.begin()` works whether
    # `engine` is actually an Engine or an already-open Connection (a nested transaction).
    #
    # This fallback cannot be removed in favour of the composition root here: the engine test
    # path has NO SQL-backed persistence port (apps.api.app.adapters_postgres is not importable;
    # the only default, InMemoryPersistence, yields the in-memory store rather than a SQL
    # connection). The FROZEN steer tests
    # (test_steer_follows_work_and_merged_pr_skips_followup.py,
    # test_steer_carries_applied_guidance_and_followup_skips_already_merged_content.py) call
    # take_pending_guidance / late_steer_response with a bare SQLAlchemy engine and no
    # EnginePorts configured and then `c.execute(text(...))` on the yielded connection, so
    # requiring the port makes them raise "engine ports are not configured".
    return engine.begin()


def _row_to_run(r) -> dict:
    def _j(v):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except Exception:
                return {}
        return v or {}

    return {
        "id": r["id"], "project_id": r["project_id"], "task_id": r["task_id"],
        "status": r["status"], "phase": r["phase"], "title": r["title"],
        "spec": _j(r["spec"]), "state": _j(r["state"]), "usage": _j(r["usage"]),
        "finalize_ctx": _j(r["finalize_ctx"]), "reservation_id": r["reservation_id"],
        # Whether the build's files are sealed (build_files.files_of reads them on demand).
        "finalize_files_meta": _j(_get(r, "finalize_files_meta")) or None,
        "pull_request_url": r["pull_request_url"], "pull_request_number": r["pull_request_number"],
        "decision_id": r["decision_id"], "error": r["error"],
        # When it started and last moved (factory spec §6.4): additive, for every reader.
        "created_at": _iso_or_none(_get(r, "created_at")),
        "updated_at": _iso_or_none(_get(r, "updated_at")),
    }


def _get(r, key):
    try:
        return r.get(key) if hasattr(r, "get") else r[key]
    except (KeyError, IndexError):
        return None


def _iso_or_none(value):
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def load_code_task_run(connection, run_id: str) -> Optional[dict]:
    if hasattr(connection, "get_run"):
        return connection.get_run(run_id)
    r = connection.execute(
        sql("SELECT id, project_id, task_id, status, phase, title, spec, state, usage, "
             "finalize_ctx, finalize_files_meta, reservation_id, pull_request_url, "
             "pull_request_number, decision_id, error, created_at, updated_at "
             "FROM code_task_runs WHERE id = :id"),
        {"id": run_id},
    ).mappings().first()
    return _row_to_run(r) if r else None


#: Title prefixes BOSS gives its OWN maintenance runs. Kept beside the query, because the
#: console filters on the same list and the two drifting apart is the bug this exists to
#: prevent.
#:
#: Deployment-specific prefixes come from the environment rather than being written here. One
#: operator's platform runs "<platform> profile check" against itself, and hardcoding that name
#: in the engine would couple the OSS package to a single deployment -- which the port rules
#: forbid, and rightly: the next operator's housekeeping is called something else.
_DEFAULT_INTERNAL_PREFIXES = ("captain:", "quality improve pass")


def _internal_run_prefixes() -> tuple[str, ...]:
    import os

    extra = tuple(
        p.strip().lower()
        for p in (os.environ.get("BOSS_INTERNAL_RUN_PREFIXES") or "").split(",")
        if p.strip()
    )
    return _DEFAULT_INTERNAL_PREFIXES + extra


INTERNAL_RUN_PREFIXES = _internal_run_prefixes()


def list_code_task_runs(connection, project_id: str, limit: int = 50,
                        *, exclude_internal: bool = False) -> list[dict]:
    """Newest runs for a project, optionally without BOSS's own housekeeping.

    WHY THE FILTER BELONGS HERE AND NOT IN THE CONSOLE
    --------------------------------------------------
    The console fetches N newest and then drops internal runs, so a burst of housekeeping does
    not just add noise -- it consumes the entire window. This has now happened twice. The limit
    was raised 50 -> 200 in August for exactly this reason, and today 200 of the 200 newest runs
    were "Captain: QUALITY IMPROVE PASS", so the Factory rendered an empty grid under a heading
    that said "200 code tasks". Every app the operator had built was still there, just older
    than the window.

    Raising the limit again does not fix it; it only moves it, and this response is already
    1.41 MB at 200. Filtering before the LIMIT means the window holds real work by construction.

    A list row never carries the builds' files (run_payload.lean_finalize_ctx, BOSSAPP-1506):
    with them this read moved 23.8 MB per poll on the laptop install, 1.26 MB without.
    """
    if hasattr(connection, "list_runs"):
        return connection.list_runs(project_id, limit)
    where = "project_id = :p"
    params: dict = {"p": project_id, "lim": int(limit)}
    if exclude_internal:
        # Matched case-insensitively at the START of the title, the same shape the console has
        # always used, so the two agree about what "internal" means.
        clauses = []
        for i, prefix in enumerate(_internal_run_prefixes()):
            clauses.append(f"lower(coalesce(title, '')) NOT LIKE :pre{i}")
            params[f"pre{i}"] = f"{prefix}%"
        where += " AND " + " AND ".join(clauses)
    rows = connection.execute(
        sql("SELECT id, project_id, task_id, status, phase, title, spec, state, usage, "
            + lean_finalize_ctx() + ", reservation_id, pull_request_url, pull_request_number, "
            "decision_id, error, created_at, updated_at "
            f"FROM code_task_runs WHERE {where} ORDER BY created_at DESC LIMIT :lim"),
        params,
    ).mappings().all()
    return [_row_to_run(r) for r in rows]


def is_internal_run(run: dict) -> bool:
    """BOSS's own housekeeping build (the Captain's quality passes): same prefixes as the list."""
    title = str((run or {}).get("title") or "").lower()
    return any(title.startswith(p) for p in _internal_run_prefixes())


def list_internal_code_task_runs(connection, project_id: str, limit: int = 10) -> list[dict]:
    """The newest of BOSS's own builds. Kept OUT of the main window (they used to fill it) and
    read here on their own, so the Factory can still give them a home: they are builds."""
    if hasattr(connection, "list_runs"):
        return [r for r in connection.list_runs(project_id, limit * 4) if is_internal_run(r)][:limit]
    params: dict = {"p": project_id, "lim": int(limit)}
    clauses = []
    for i, prefix in enumerate(_internal_run_prefixes()):
        clauses.append(f"lower(coalesce(title, '')) LIKE :pre{i}")
        params[f"pre{i}"] = f"{prefix}%"
    rows = connection.execute(
        sql("SELECT id, project_id, task_id, status, phase, title, spec, state, usage, "
            + lean_finalize_ctx() + ", reservation_id, pull_request_url, pull_request_number, "
            "decision_id, error, created_at, updated_at "
            f"FROM code_task_runs WHERE project_id = :p AND ({' OR '.join(clauses)}) "
            "ORDER BY created_at DESC LIMIT :lim"),
        params,
    ).mappings().all()
    return [_row_to_run(r) for r in rows]


def count_code_task_runs(
    connection, project_id: str, *, exclude_internal: bool = False
) -> int:
    """How many runs there ACTUALLY are, under the same filter as the list.

    A window with no total behind it cannot tell "these are all of them" from "these are the
    first 200 of 244", and the console has been reporting the first as though it were the
    second. Counting is cheap — it reads no payload columns, which is what made the list
    expensive in the first place.

    Built from the same `where` construction as the list on purpose: a count that disagrees
    with its own list is worse than no count.
    """
    if hasattr(connection, "list_runs"):          # the in-memory test double has no SQL
        return len(connection.list_runs(project_id, 10_000))
    where = "project_id = :p"
    params: dict = {"p": project_id}
    if exclude_internal:
        clauses = []
        for i, prefix in enumerate(_internal_run_prefixes()):
            clauses.append(f"lower(coalesce(title, '')) NOT LIKE :pre{i}")
            params[f"pre{i}"] = f"{prefix}%"
        where += " AND " + " AND ".join(clauses)
    return int(connection.execute(
        sql(f"SELECT count(*) FROM code_task_runs WHERE {where}"), params
    ).scalar() or 0)


_DEPLOYABILITY_NOTE = (
    "\n\nDEPLOYABILITY (required for any network service): bind the host from the HOST env var "
    "(default 0.0.0.0) and the port from the PORT env var, with sensible fallbacks. Do NOT hardcode "
    "127.0.0.1 or a fixed port for the running server — it must run in a container / behind a proxy. "
    "(Unit tests may still bind loopback + an ephemeral port.) Binding 0.0.0.0 here is expected for a "
    "containerized internal tool behind the platform proxy — it is not a vulnerability."
)


def _allowed_sandbox_commands(settings) -> set[str]:
    # THE ONE READING of the allowlist (sandbox.allowed_executables): an entry the sandbox drops
    # is not promised here either.
    from .sandbox import allowed_executables

    return set(allowed_executables(settings))


def preflight_test_commands(settings, test_commands) -> list[str]:
    """Return the test commands the sandbox WILL reject, before a run is created.

    The sandbox enforces an executable allowlist but nothing ever told the caller (or the
    coding agent) what is on it, so a command like `[ -f x ] && npm test` was accepted at
    creation, ran the whole expensive pipeline, and only died at validation time. Catching
    it here turns a multi-dollar failure into an instant, free, actionable error.
    """
    import shlex

    allowed = _allowed_sandbox_commands(settings)
    if not allowed:
        return []
    rejected: list[str] = []
    for cmd in test_commands or []:
        try:
            parts = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        except ValueError:  # unbalanced quotes — let the sandbox be the judge
            continue
        if not parts:
            continue
        executable = parts[0]
        candidate = executable[2:] if executable.startswith("./") else executable
        if "/" in candidate or "\\" in candidate or candidate not in allowed:
            rejected.append(executable)
    return rejected


#: "· retry 2" describes the attempt, not the work.
_RETRY_SUFFIX = re.compile(r"\s*·\s*retry\s*\d+\s*$", re.I)


def work_fingerprint(*, project_id: str, owner: str, repo: str, base_branch: str,
                    title: str, instructions: str) -> str:
    """A stable identity for "this exact piece of work in this exact place".

    Hashed from the inputs a caller controls, BEFORE the engine decorates them, so the same
    request always produces the same fingerprint. Whitespace-normalised because a form and an
    API client disagree about trailing newlines and neither means a different task.
    """
    import hashlib

    # IDENTIFY THE WORK, NOT THE REQUEST TEXT.
    #
    # This hashed the title and instructions verbatim, and every retry mutates BOTH by design:
    # the title gains "· retry N" and the instructions gain an ITERATION FEEDBACK block. So a
    # retry could never collide with its own original — the exact case the guard exists for.
    #
    # Observed: the autopilot retried a build at 19:14 while an operator restarted the same
    # build at 19:16. Two full budgeted pipelines for one app, at two priorities, neither aware
    # of the other, both queued behind an auto-repair nobody asked for.
    stable_title = _RETRY_SUFFIX.sub("", " ".join(title.split()))
    stable_instr = instructions
    for marker in _APPENDED_BLOCKS:
        stable_instr = stable_instr.split(marker)[0]
    parts = [project_id, owner, repo, base_branch or "", stable_title,
             " ".join(stable_instr.split())]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


#: Blocks the engine APPENDS to a brief while a lineage runs. They describe the attempt, not
#: the work, so they must not change the work's identity.
_APPENDED_BLOCKS = (
    "\n\n=== ITERATION FEEDBACK",
    "\n\n=== OPERATOR STEERING",
)


def active_same_app(connection, project_id: str, repo: str, title: str,
                    exclude: Optional[str] = None) -> Optional[str]:
    """An in-flight run building the SAME APP in the same repo, if there is one.

    The fingerprint above is exact: change one sentence of the brief and it is, correctly, a
    different fingerprint. That is too strict to be the only guard. Two runs building "Shorty"
    in one repo at the same time is wrong however the briefs are worded — the second cannot
    produce anything the first is not already producing, and both cost a full pipeline.

    Compares the app NAME, so "Shorty — self-hosted URL shortener" and
    "Shorty — self-hosted URL shortener · retry 2" are recognised as one app.
    """
    from .naming import project_name

    wanted, _blurb, _label = project_name(title)
    if not wanted or wanted == "Untitled app":
        return None

    rows: list = []
    if hasattr(connection, "execute"):
        try:
            rows = connection.execute(
                sql("SELECT id, title FROM code_task_runs "
                    "WHERE project_id = :p AND status IN ('running', 'queued') "
                    "  AND spec->>'repo' = :r AND id <> :x "
                    "ORDER BY created_at ASC LIMIT 40"),
                {"p": project_id, "r": repo, "x": exclude or ""}).mappings().all()
        except RuntimeError:
            # See active_duplicate: a store can define execute() and still be unable to run
            # SQL. Ask the port rather than letting the guard take down the retry it guards.
            rows = _in_flight_via_port(project_id, repo=repo)
    else:
        rows = _in_flight_via_port(project_id, repo=repo)

    # SAME RULE AS IDENTITY. Comparing with casefold() alone treated punctuation as meaning,
    # so "Incident Timeline Builder." and "Incident-Timeline Builder" were different apps to
    # this guard — it did not refuse the second build, and the console then showed the one
    # product as two projects with two PRs and two bills. A definition good enough to group a
    # card has to be the definition that blocks the duplicate.
    from .naming import identity_key

    for row in rows:
        if exclude and str(row["id"]) == exclude:
            continue
        other, _b, _l = project_name(str(row["title"] or ""))
        if identity_key(other) and identity_key(other) == identity_key(wanted):
            return row["id"]
    return None


def _in_flight_via_port(project_id: str, *, repo: Optional[str] = None) -> list[dict]:
    """In-flight runs for a project, from a store that cannot run SQL.

    Returns [] when the store cannot answer. An unanswerable duplicate check must not block
    legitimate work: a second run is a lesser harm than no runs at all.
    """
    try:
        runs = _engine_ports().persistence.list_runs(project_id, limit=200)
    except Exception:
        return []
    out = [
        r for r in runs
        if str(r.get("status")) in ("running", "queued")
        and (repo is None or (r.get("spec") or {}).get("repo") == repo)
    ]
    # Oldest first, matching the SQL: the run to keep is the one already underway.
    out.sort(key=lambda r: str(r.get("created_at") or ""))
    return out


def active_duplicate(connection, project_id: str, fingerprint: str,
                     exclude: Optional[str] = None,
                     lineage_root: Optional[str] = None) -> Optional[str]:
    """The id of an identical run that is STILL IN FLIGHT, if there is one.

    In flight only. Running the same task again after it finished is a legitimate act — that
    is what the Launch button on a finished card is for. What is never intended is the same
    work started twice while the first is still going: nothing can come of the second that the
    first was not already producing, and each one is a full budgeted pipeline.
    """
    if not hasattr(connection, "execute"):
        return _active_duplicate_via_port(project_id, fingerprint, exclude, lineage_root)
    try:
        # ``lineage_root``: only a run of that lineage (the root itself, or one whose
        # root_run_id names it) is this request's duplicate (in_flight_same_work).
        row = connection.execute(
            sql("SELECT id FROM code_task_runs "
                "WHERE project_id = :p AND status IN ('running', 'queued') "
                "  AND spec->>'work_fingerprint' = :fp AND id <> :x "
                "  AND (CAST(:root AS TEXT) IS NULL OR id = :root "
                "       OR finalize_ctx->>'root_run_id' = :root) "
                "ORDER BY created_at ASC LIMIT 1"),
            {"p": project_id, "fp": fingerprint, "x": exclude or "",
             "root": lineage_root or None}).first()
    except RuntimeError:
        # HAVING `execute` IS NOT THE SAME AS BEING ABLE TO RUN SQL.
        #
        # The OSS in-memory adapter defines execute() and raises from it, so the hasattr guard
        # above let this through and every retry died with "raw SQL is unavailable" — the
        # duplicate CHECK took down the thing it was protecting.
        #
        # Falling back to the port keeps the protection working there rather than switching it
        # off, which matters: without it the OSS path would happily start the same pipeline
        # twice, and each one is a full budget.
        return _active_duplicate_via_port(project_id, fingerprint, exclude, lineage_root)
    return row[0] if row else None


def _active_duplicate_via_port(project_id: str, fingerprint: str,
                               exclude: Optional[str] = None,
                               lineage_root: Optional[str] = None) -> Optional[str]:
    """The same question, asked of a store that cannot run SQL.

    Returns None when the store cannot answer at all — an unanswerable duplicate check must not
    block legitimate work, and a second run is a lesser harm than no runs.
    """
    matching = [
        r for r in _in_flight_via_port(project_id)
        if (r.get("spec") or {}).get("work_fingerprint") == fingerprint
        and not (exclude and str(r.get("id")) == exclude)
        and (not lineage_root or str(r.get("id")) == lineage_root
             or str((r.get("finalize_ctx") or {}).get("root_run_id") or "") == lineage_root)
    ]
    return str(matching[0].get("id")) if matching else None


def in_flight_same_work(connection, project_id: str, *, fingerprint: Optional[str],
                        repo: Optional[str], title: Optional[str],
                        exclude: Optional[str] = None,
                        lineage_root: Optional[str] = None) -> Optional[str]:
    """THE ONE "SAME WORK" RULE: an in-flight run doing this work, if there is one.

    The exact work fingerprint first, then the same app in the same repo. start_code_task
    dedupes onto what this returns, and run_liveness.superseded_by asks the same question —
    they used two rules, so the shepherd retried crun_37f4ccef every two minutes while each
    retry was deduped onto the live crun_247435e1 (17 retries + 17 duplicate_suppressed in half
    an hour): the start said "that work is running", supersession said "nothing newer exists".

    ``lineage_root``: the request CONTINUES a lineage (a retry, a follow-up, a repair: it has a
    parent run). Its duplicate is then only an in-flight run of THE SAME LINEAGE with THE SAME
    work fingerprint — never another lineage's run, and never by app name. crun_ef2252c5's retry
    (build E, 2026-10-27) was "deduped" onto crun_6ddf545b, build L's follow-up: both titles are
    "Follow-up: checks failing — …", so the app-name rule read both as the app "Checks Failing",
    and E's retry was dropped while the tool reported it queued under L's run id.
    """
    if lineage_root:
        return (active_duplicate(connection, project_id, fingerprint, exclude,
                                 lineage_root=lineage_root) if fingerprint else None)
    existing = active_duplicate(connection, project_id, fingerprint, exclude) if fingerprint else None
    if not existing and repo and title:
        # Second, coarser guard. The fingerprint is exact by design — reword one sentence
        # and it is correctly a different fingerprint — which makes it too strict to be the
        # ONLY check. Two runs building the same app in one repo at the same time is wrong
        # however the briefs are worded.
        existing = active_same_app(connection, project_id, repo, title, exclude)
    return existing


# Simulated fixture: create→persist→read without a model, reservation, job, or PR.
# This is NOT a sealed factory path. It exists so Community GA can prove the
# code-task API fail-closes cleanly without spending tokens. Real workers ignore
# status='simulated' (WIP counts only status='running').
SIMULATED_FIXTURE_STATUS = "simulated"
SIMULATED_FIXTURE_PHASE = "fixture"


def is_simulated_run(run: Optional[dict]) -> bool:
    if not isinstance(run, dict):
        return False
    spec = run.get("spec") or {}
    return bool(run.get("status") == SIMULATED_FIXTURE_STATUS or spec.get("simulated"))


def _will_start_outer_run(fctx: Optional[dict]) -> bool:
    """Does this build start its project's OUTER workflow run (a new piece of work), or is it more
    work inside a run that already exists? One rule, read where the person is asked for consent
    (so the one consent covers that workflow) and where the run is started.

    `root_run_id` is deliberately NOT a continuation: a web-app build mints one for the scaffold
    branch before any task exists, so the FIRST task of a new app carries one."""
    fctx = fctx or {}
    _chose_a_workflow = bool(fctx.get("workflow_version_id"))
    # A LANE OF A MULTI-REPO CHANGE (change_set_id) is governed by its change set.
    _continuation = ("is_followup", "parent_run_id", "deferred_from_run", "qa_benchmark", "change_set_id")
    governed = bool(fctx.get("workflow_run_id")) or (
        not _chose_a_workflow and bool((fctx.get("origin") or {}).get("workflow_run_id")))
    return (not governed) and (_chose_a_workflow or (
        not any(fctx.get(k) for k in _continuation)
        # Slice 1 of a decomposition IS the project; slices 2..N are the rest of the same one.
        and int(fctx.get("decomposition_index") or 1) <= 1
    ))


def _governing_workflow(connection: Any, project_id: str, task_id: Optional[str],
                        chosen_id: Optional[str]) -> Optional[dict]:
    """The workflow a build's outer run follows: the one the person picked, else the mapping."""
    from .workflows import workflow_by_version, workflow_for_code_task

    governing = None
    if chosen_id:
        governing = workflow_by_version(connection, project_id, str(chosen_id))
    if not governing:
        governing = workflow_for_code_task(connection, project_id=project_id, task_id=task_id)
    return governing or None


def _delivery_workflow_needs(connection: Any, project_id: str, task_id: Optional[str],
                             fctx: Optional[dict], repos: list[str]) -> tuple[list[str], frozenset, list[str]]:
    """(agent roles, permissions, repositories) the build's delivery workflow will use, so the ONE
    consent the person gives at the start names them (operator, 2026-11-19: starting the
    workflow never needs its own approval). Only agents this project has: a role with no agent
    would make identity not apply at all (consent._agents). Empty when nothing resolves."""
    from boss_engine.identity import consent as _consent
    from boss_engine.identity import runs as _identity_runs
    from .workflows import delivery_workflow_spec

    try:
        with _savepoint(connection):
            governing = _governing_workflow(connection, project_id, task_id,
                                            (fctx or {}).get("workflow_version_id"))
            if not governing or not governing.get("version_id"):
                return [], frozenset(), []
            spec = delivery_workflow_spec(connection, project_id, str(governing["version_id"]))
            if not spec:
                return [], frozenset(), []
            roles, perms, wf_repos = _consent.workflow_needs(
                connection, project_id, spec, {"repository": repos[0]} if repos else {})
            roles = [r for r in roles if _identity_runs.agent_for_role(connection, project_id, r)]
            return roles, perms, list(wf_repos)
    except Exception:  # noqa: BLE001 — the build's own consent still stands; the run says the rest
        logger.warning("delivery workflow needs not read for %s", project_id, exc_info=True)
        return [], frozenset(), []


def _carry_plan_scope(connection, run_finalize: dict, instructions: Any = "") -> None:
    """Set finalize_ctx.planned_components / instructed_removals from the parent run (its own
    carried list, its design's work packages and plan) and the person's brief. Never raises."""
    from . import build_coverage

    try:
        parent_id = str(run_finalize.get("parent_run_id") or run_finalize.get("deferred_from_run")
                        or "").strip()
        parent = None
        if parent_id and connection is not None and hasattr(connection, "execute") \
                and not hasattr(connection, "get_run"):
            with connection.begin_nested():
                parent = connection.execute(sql(
                    "SELECT finalize_ctx, state FROM code_task_runs WHERE id = :r"),
                    {"r": parent_id}).mappings().first()
        pf = _json_obj((parent or {}).get("finalize_ctx")) if parent else {}
        ps = _json_obj((parent or {}).get("state")) if parent else {}
        design = ps.get("design") if isinstance(ps.get("design"), dict) else None
        pd = pf.get("parent_design") if isinstance(pf.get("parent_design"), dict) else {}
        planned = build_coverage.planned_components(
            design, carried=list(run_finalize.get(build_coverage.KEY) or [])
            + list(pf.get(build_coverage.KEY) or []),
            extra_text=str((pd or {}).get("plan") or ""))
        removals = list(run_finalize.get(build_coverage.REMOVALS_KEY) or [])
        for r in list(pf.get(build_coverage.REMOVALS_KEY) or []):
            if r not in removals:
                removals.append(r)
        if not run_finalize.get("instructions_are_findings"):
            from .input_fidelity import person_brief

            # The PERSON'S brief only: never the findings an iteration appends to it (an
            # operator's retry note adds its removals in retry_code_task).
            brief = str(instructions or "").split("\n\n=== ITERATION FEEDBACK")[0]
            # A BRIEF THAT NAMES THE PACKAGES IT BUILDS IS THE PLAN where no design stage runs
            # (risk tier < 2, no light plan): "an npm-workspaces monorepo with apps/api, apps/web
            # and packages/shared" built with apps/api alone reached its PR with no plan_complete
            # judgement at all (complex_app, G20).
            for c in build_coverage.components_in_text(person_brief(brief)):
                if c not in planned:
                    planned.append(c)
            for r in build_coverage.removal_targets(person_brief(brief)):
                if r not in removals:
                    removals.append(r)
        if planned:
            run_finalize[build_coverage.KEY] = planned[:20]
        if removals:
            run_finalize[build_coverage.REMOVALS_KEY] = removals[:20]
    except Exception:  # noqa: BLE001 — a scope that cannot be carried never blocks the start
        logger.debug("plan scope not carried", exc_info=True)


def _json_obj(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value or "{}")
        except ValueError:
            return {}
    return dict(value) if isinstance(value, dict) else {}


def start_code_task(
    connection, *, project_id: str, task_id: Optional[str], title: str,
    instructions: str, acceptance_criteria: list[str], test_commands: list[str],
    owner: str, repo: str, base_branch: Optional[str], finalize_ctx: Optional[dict],
    jobs, profile: Optional[str] = None, risk_tier: Optional[int] = None,
    model_config: Optional[dict] = None, open_pr: Optional[bool] = None,
    repair_retries: Optional[int] = None, review_panel_size: Optional[int] = None,
    substrate: Optional[str] = None, repo_host: Optional[str] = None,
    allow_duplicate: bool = False, simulated: bool = False,
    supersedes: Optional[str] = None,
    job_priority: Optional[int] = None,
    reference_links: Optional[list[str]] = None,
    role_key: Optional[str] = None,
    automatic_retry: bool = False,
    continuation: bool = False,
    outcome: Optional[dict] = None,
    run_after_seconds: int = 0,
    remediate: Optional[dict] = None,
    person_initiated: bool = False,
) -> str:
    """Create the durable run row and enqueue the single `code.task` job.

    ``outcome``: when given, filled with ``{"created": bool, "run_id": str}`` — whether THIS
    call made a run or returned the in-flight one doing the same work. An automatic caller (the
    shepherd's retry) must not count a dedupe hit as a new attempt.

    ``automatic_retry``: BOSS itself is starting this attempt (retry_code_task(automatic=True)).
    It runs under the parent's carried grant or is not started at all (RetryNeedsPerson).

    ``continuation``: BOSS itself continues the lineage of ``finalize_ctx["parent_run_id"]`` (a
    "Follow-up: checks failing" / deferred-findings task). Like an automatic retry it acts under
    the lineage's ORIGINAL person and grant while that grant still covers the builder — whoever
    is calling in (the worker's key) is not the one asking. When nothing covers it, it is still
    created (it is the tracked fix) and blocks naming the missing grant (``authority_gap``).

    ``person_initiated``: a PERSON asked for this start (pressed "Fix these" on a re-check card,
    say), even when it is a ``continuation`` of a lineage. It is never refused because the
    lineage's workflow run has ended: only work BOSS starts on its own is (PR #436 review).

    ``role_key`` runs the task AS that agent: its held MCP servers reach the harness
    (code_task_mcp). It must name an agent of this project.

    ``simulated=True`` is the no-spend fixture: persist a clearly labeled run with
    fixture evidence and do **not** enqueue a job, reserve budget, or call a model.
    ``open_pr=True`` with ``simulated=True`` fail-closes.

    Refuses to start work that is ALREADY RUNNING, returning the in-flight run instead.

    This is prevention, not detection, and the difference is the whole point. The Task
    Shepherd only sweeps runs that have already FAILED, and its `DUPLICATE_EXECUTION` class
    means a lease reassigned mid-run — not the same task submitted twice. So seven identical
    healthy benchmark runs presented nothing for anything to react to, and sat there queued,
    each one a full budgeted pipeline that could produce nothing the first was not already
    producing. Detecting that after the fact only tells you what you have already spent.

    Deliberately scoped to IN-FLIGHT work: relaunching a finished task is a legitimate act,
    and `allow_duplicate=True` exists for a caller that genuinely wants two at once (a
    bake-off comparing two runs of one spec).
    """
    if simulated and open_pr is True:
        raise ValueError(
            "simulated=true cannot open a PR (fail-closed; fixture has no sandbox or model)"
        )
    from . import projects_archive

    projects_archive.refuse_new_work(connection, project_id, "new code tasks")
    # NOTHING STARTS AFTER A TERMINAL RUN: BOSS never continues work for a workflow run that
    # has ended (rejected, cancelled, completed; a follow-up also after failed).
    refuse_after_ended_workflow_run(connection, finalize_ctx, continuation=continuation,
                                    automatic_retry=automatic_retry,
                                    person_initiated=person_initiated)
    settings = getattr(jobs, "settings", None)
    if settings is not None:
        bad = preflight_test_commands(settings, test_commands)
        if bad:
            allowed = ", ".join(sorted(_allowed_sandbox_commands(settings)))
            raise ValueError(
                "test_commands use executables the sandbox will reject: "
                + ", ".join(repr(b) for b in bad)
                + ". Shell builtins and operators (`[`, `test`, `&&`, pipes) are NOT "
                "available — give each test command as a single allowlisted executable "
                "with arguments. Allowed: " + allowed
            )
    # Hash the work, not the boilerplate. A relaunch passes back instructions that already
    # carry the deployability note while the original was hashed before it was added — so the
    # same work produced two different fingerprints and looked like two different tasks.
    from .naming import stable_app_id

    # Stamp the app identity NOW. Doing it only on retry is what split one app into four
    # cards; a run started fresh is precisely the case lineage cannot cover.
    fctx = dict(finalize_ctx or {})
    if not fctx.get("app_id"):
        derived = stable_app_id(project_id, repo, title)
        if derived:
            fctx["app_id"] = derived
    finalize_ctx = fctx

    # NO BRANCH GIVEN STAYS NONE: the pipeline resolves it (build_base_branch) — the project's
    # bound branch, else the host default. A "main" written here shadowed the project's branch.
    base_branch = str(base_branch or "").strip() or None
    fingerprint = work_fingerprint(project_id=project_id, owner=owner, repo=repo,
                                   base_branch=base_branch, title=title,
                                   instructions=instructions.replace(_DEPLOYABILITY_NOTE, ""))
    if not allow_duplicate:
        # A NEXT ATTEMPT IS NOT A DUPLICATE OF THE ATTEMPT IT REPLACES. A review-repair round
        # starts its child from INSIDE the parent's pipeline, while the parent is still
        # `running`; without `supersedes` the child was deduped onto its own parent
        # (code_task.duplicate_suppressed on crun_f18bdf2db6144534ac27), the parent went to
        # `repairing` with no child, and the build stopped for good.
        # A CONTINUATION'S DUPLICATE IS IN ITS OWN LINEAGE (in_flight_same_work): a retry or a
        # follow-up (it has a parent run) is never "deduped" onto another lineage's run.
        _fc = finalize_ctx or {}
        _lineage = (str(_fc.get("root_run_id") or _fc.get("parent_run_id") or "").strip() or None
                    if str(_fc.get("parent_run_id") or "").strip() else None)
        existing = in_flight_same_work(connection, project_id, fingerprint=fingerprint,
                                       repo=repo, title=title, exclude=supersedes,
                                       lineage_root=_lineage)
        if existing:
            # Idempotent, not an error: the caller wanted this work running, and it is.
            # Raising would make an impatient second click look like a broken button, which
            # is what produced the duplicates in the first place.
            try:
                emit_event(connection, project_id, "code_task.duplicate_suppressed",
                           "code_task_service", "code_task_run", existing,
                           {"title": title, "fingerprint": fingerprint})
            except Exception:  # noqa: BLE001 — never fail a start over its own audit trail
                pass
            if outcome is not None:
                outcome.update({"created": False, "run_id": existing})
            return existing

    run_id = make_id("crun")
    spec = {
        "work_fingerprint": fingerprint,
        # Append the note ONCE. Relaunching a task sends back the instructions as stored —
        # note included — and appending unconditionally added a second copy, then a third:
        # 1987 chars became 2447 became 2907, the same boilerplate repeated. Worse, it moved
        # the fingerprint every time, so duplicate detection never matched and three identical
        # runs started from three presses of one button.
        "instructions": (instructions if _DEPLOYABILITY_NOTE.strip() in instructions
                         else instructions + _DEPLOYABILITY_NOTE),
        "acceptance_criteria": acceptance_criteria or [],
        "test_commands": test_commands or [],
        # Material the operator said to build AGAINST — an API doc, a repo whose conventions to
        # follow. Kept on the spec rather than glued onto the instructions so it survives a
        # relaunch intact and does not move the work fingerprint.
        "reference_links": [str(link) for link in (reference_links or []) if str(link).strip()],
        "owner": owner, "repo": repo, "base_branch": base_branch,
    }
    if settings is not None:
        # Enforce-AND-inform: the sandbox allowlist used to be enforced silently, so the
        # coding agent had to guess and kept authoring commands that were rejected at
        # validation time. Carry it on the spec so the stage prompts can state it.
        spec["allowed_test_executables"] = sorted(_allowed_sandbox_commands(settings))
    role = str(role_key or "").strip().lower()
    if role:
        known = connection.execute(
            sql("SELECT 1 FROM roles WHERE project_id = :p AND role_key = :r"),
            {"p": project_id, "r": role}).first()
        if not known:
            raise ValueError(f"no agent {role!r} on this project to run this task as.")
        spec["role_key"] = role
    # RETIRED MANAGERS BLOCK DELEGATION (BOSSAPP-885): an agent whose chain of command passes
    # through a retired manager starts no NEW work until it is reassigned. A retry, a repair round
    # or a continuation is the running work finishing, so it is never refused here.
    if not (automatic_retry or continuation or supersedes
            or str((finalize_ctx or {}).get("parent_run_id") or "").strip()):
        from boss_engine.identity import runs as _chain_runs
        from . import org_chain

        org_chain.refuse_if_under_retired(
            connection, project_id, _chain_runs.resolved_builder({"role_key": role}, finalize_ctx))
    # JUST-IN-TIME CONSENT (IDENTITY.md §7.3): a person starting a build whose grants do not cover
    # the builder answers 409 consent_required BEFORE anything is written; the covering grant is
    # stamped on the build's job so the run executes as "<agent> for <person>" under it.
    identity_acting = None
    authority_gap: list[str] = []
    if not simulated:
        from boss_engine.identity import consent as _consent

        from boss_engine.identity import runs as _identity_runs

        builder = _identity_runs.resolved_builder({"role_key": role}, finalize_ctx)
        parent_run = str((finalize_ctx or {}).get("parent_run_id") or "").strip()
        if parent_run:
            # A retry keeps the grant its parent ran under (never the re-enqueuer's identity);
            # so does a continuation BOSS starts for the lineage (a follow-up): crun_97784316
            # (2026-10-27) was a "Follow-up: checks failing" started from the worker's key, which
            # the caller check refused, so a 30-day grant the person gave was never consulted.
            _wf = str((finalize_ctx or {}).get("workflow_run_id") or "") or None
            if continuation and not _wf:
                _wf = _parent_workflow_run(connection, parent_run)
            identity_acting = _consent.carry_retry_authority(
                connection, parent_run_id=parent_run, new_run_id=run_id, project_id=project_id,
                role_keys=[builder], permissions=_consent.code_task_permissions(
                    _consent_repos(owner, repo, repo_host), repo_host),
                repos=_consent_repos(owner, repo, repo_host), by_boss=automatic_retry or continuation,
                workflow_run_id=_wf, gap=authority_gap, same_build=automatic_retry)
        if automatic_retry and identity_acting is None:
            # NOT STARTED rather than started to be refused: no person's grant covers this
            # attempt, so identity would block it the moment it ran (crun_da5f6f72: "No one's
            # authority covers this build"). Nothing is written; a person retries it.
            raise RetryNeedsPerson(
                "BOSS did not retry this build by itself: no person's grant covers another "
                "attempt (the grant it ran under has ended or was for that build only). "
                "Press Retry to run it again under your own consent.")
    if not simulated and identity_acting is None:
        from boss_engine.identity import consent as _consent

        _repos = list(_consent_repos(owner, repo, repo_host))
        _roles, _perms, _covers = [builder], set(_consent.code_task_permissions(_repos, repo_host)), None
        from boss_engine.identity import lineage as _start_lineage

        _ctx = _start_lineage.current_context()
        if _will_start_outer_run(finalize_ctx) and _ctx is not None and _ctx.is_human_session:
            # A person at the console (Easy Mode, a template, Try a sample, New work). A key or an
            # MCP client keeps today's ask (the builder): it cannot see a sheet, and a standing
            # grant it already holds must not stop covering its builds.
            # ONE CONSENT FOR THE WHOLE DELIVERY WORKFLOW: the build, and every step of the
            # workflow run it starts below (tests, review, preview, staging deploy, smoke,
            # monitoring) — the outer run inherits this grant and never asks on its own.
            _wf_roles, _wf_perms, _wf_repos = _delivery_workflow_needs(
                connection, project_id, task_id, finalize_ctx, _repos)
            if _wf_roles:
                _roles += [r for r in _wf_roles if r not in _roles]
                _perms |= set(_wf_perms)
                _repos += [r for r in _wf_repos if r not in _repos]
                _covers = _consent.DELIVERY_COVERS
        identity_acting = _consent.require_authority(
            org_id=None, project_id=project_id, role_keys=_roles,
            permissions=frozenset(_perms), repos=_repos,
            task=title, run_id=f"run_ct:{run_id}", db=connection, covers=_covers)
    if substrate:  # per-run substrate override (retry fallback: microvm infra-failure -> local)
        spec["substrate"] = substrate
    if repo_host:  # BOSS-267: per-task SCM provider (github default; bitbucket, ...)
        spec["repo_host"] = repo_host
    # A withdrawn profile is downgraded HERE, at the one place every caller funnels through —
    # the benchmark endpoint, the console, the relaunch button, an agent over MCP. Doing it per
    # caller would mean finding them all again when the profile is re-enabled.
    if profile:
        from .pipeline_profile_service import usable_profile

        effective, substitution = usable_profile(profile, settings)
        if substitution:
            spec["profile_substitution"] = substitution
            logging.getLogger(__name__).info(
                "code_task.profile_downgraded run=%s %s", run_id, substitution)
        profile = effective
    if profile:  # per-task cost/rigor override (else the project setting applies)
        spec["profile"] = profile
    if isinstance(risk_tier, int):
        spec["risk_tier"] = risk_tier
    if model_config:  # VAG B2: per-run (engine, model) routing — see route_for_step
        spec["model_config"] = model_config
    if isinstance(repair_retries, int):  # VAG Phase 3: per-run repair-loop budget override
        spec["repair_retries"] = repair_retries
    if isinstance(remediate, dict) and str(remediate.get("input") or "").strip():
        # A REMEDIATION (input_fidelity): its input, output, answer files and validator.
        # `content` / `original_path` / `start_from`: the run STARTED FROM A FILE
        # (start_from_file) — the original, fixed in place at the target.
        spec["remediate"] = {k: remediate[k] for k in ("input", "output", "answer_files",
                                                       "validator", "content", "original_path",
                                                       "start_from", "content_sha256")
                             if remediate.get(k)}
    bench =(finalize_ctx or {}).get("qa_benchmark") if isinstance((finalize_ctx or {}).get("qa_benchmark"), dict) else {}
    if bench.get("app_root"):
        spec["app_root"] = bench["app_root"]
    if bench.get("project_kind"):
        spec["project_kind"] = bench["project_kind"]
    # A LINEAGE'S DECLARED STACK TRAVELS WITH IT (Northgate, BOSSAPP-1230), as the structured
    # required_stack the gate and BOSS's Node hardening read (verification_target
    # .required_app_stack) — exactly as the acceptance gate holds the lineage to it.
    #  * A FOLLOW-UP (is_followup / deferred_from_run): its instructions are only the findings it
    #    fixes, so the lineage's stack always wins; a finding line such as "Stack: Python is
    #    wrong here" never re-declares the app.
    #  * Any other lineage child (a repair, a decomposed slice) is stamped only when it declares
    #    NOTHING itself: a Next.js slice (`Stack: node/next`), `Stack: TypeScript` or
    #    `Stack: api=go, web=node` keeps its own declaration.
    _fctx = finalize_ctx or {}
    lineage_root = str(_fctx.get("root_run_id") or _fctx.get("deferred_from_run") or "").strip()
    if lineage_root:
        from . import verification_target as _vt
        from .acceptance_gate import required_stack as _declared

        followup = bool(_fctx.get("is_followup") or _fctx.get("deferred_from_run"))
        if followup or not any(r.get("hard") for r in _declared(spec)):
            stack = _vt.lineage_required_stack(connection, lineage_root)
            if stack:
                spec["required_stack"] = [{"language": stack, "from": "lineage"}]
    if isinstance(review_panel_size, int):  # VAG Phase 1 (#9): per-run refute-panel size override
        spec["review_panel_size"] = review_panel_size
    if open_pr is False:  # eval/bake-off runs: verify via the gate, do not open a PR
        spec["open_pr"] = False
    if simulated:
        spec["simulated"] = True
        spec["open_pr"] = False
        # Never persist a live model route on a fixture — it looks like spend happened.
        spec.pop("model_config", None)
    run_status = SIMULATED_FIXTURE_STATUS if simulated else "running"
    run_phase = SIMULATED_FIXTURE_PHASE if simulated else "queued"
    run_state = (
        {
            "simulated": True,
            "summary": "Simulated fixture — no sandbox, no model, no PR, no job.",
            "tests_passed": None,
            "diff_summary": "",
            "evidence": {
                "kind": "factory_fixture",
                "llm_called": False,
                "budget_reserved": False,
                "job_enqueued": False,
                "reason": (
                    "POST /v1/code-tasks simulated=true seals create→persist→read "
                    "without spend. This is not a sealed factory path."
                ),
            },
        }
        if simulated
        else {}
    )
    run_usage = {"cost_usd_micros": 0, "simulated": True, "model": None} if simulated else {}
    run_finalize = dict(finalize_ctx or {})
    run_finalize.pop("authority_gap", None)   # only ever BOSS's own finding, never the caller's
    if simulated:
        run_finalize["simulated"] = True
        run_finalize["fixture"] = True
    if not simulated:
        # THE APPROVED PLAN FOLLOWS THE WORK (build_coverage, G20): every retry, follow-up and
        # extend of a lineage is held to the packages its plan listed, and to the files a person
        # said to remove — a follow-up "scoped to the findings" never drops a planned package.
        _carry_plan_scope(connection, run_finalize, instructions)
    if identity_acting is None and authority_gap:
        # Read back by the refusal (authority_refusal_words): the blocked follow-up or BOSS's
        # retry (an agent under the install key) names the grant that is missing rather than
        # the generic "started by BOSS itself (or a key)". A person's own call never gets here
        # without a grant: it is asked to consent first.
        run_finalize["authority_gap"] = authority_gap[-1]
    # WHICH WORKFLOW GOVERNS THIS, recorded at creation.
    #
    # The workflow runtime and the coding pipeline were built as separate systems. The console
    # could show 54 workflow definitions and a list of runs with no way to say that either had
    # anything to do with the other, because a run had nowhere to record it.
    #
    # Written into finalize_ctx rather than a new column: additive, no migration, and the same
    # place app_id / origin / execution_substrate already live, so the API returns it and the
    # console reads it with no plumbing. A real foreign key is the better long-term shape — it
    # is what makes "every run of this workflow" a cheap query — and this does not preclude it.
    #
    # Resolution failing is the NORMAL state until a project maps one, so it is never fatal.
    # IS THIS A NEW PROJECT, or more work on an existing one?
    #
    # Only a first-generation run gets an outer workflow. A follow-up, a retry, a deferred
    # findings task or one slice of a decomposition is work INSIDE a project that already has
    # its own run — giving each of them a fresh nine-step pipeline would convene a panel per
    # retry and ask for an approval per slice.
    #
    # `root_run_id` is deliberately NOT in this list, though it names a lineage. A web-app build
    # mints one for the scaffold branch before any task exists (`root = make_id("crun")` in
    # prd_decomposition) — so the FIRST task of a brand new app carries a root_run_id, and
    # treating that as "continuation" would have silently skipped an outer run for the panel
    # path, which is the main way projects are started.
    # AN EXPLICIT CHOICE OVERRIDES ALL OF THIS. "Add to this project" lets the operator pick
    # the path the change should follow, and a picker whose choice is then ignored is worse
    # than no picker. Choosing one makes the change a piece of work with its own outer run;
    # choosing nothing leaves a follow-up as what it was, work inside the project's existing
    # run.
    # A task created BY a workflow step already belongs to that run. Starting another would
    # nest a pipeline inside a step of the pipeline that made it, and each would wait on the
    # other's build.
    # THE GOVERNING RUN MAY ARRIVE INSIDE `origin`.
    #
    # `create_code_task` sets `workflow_run_id` at the top level, because a workflow STEP made
    # the task. A project born from a panel does not go through that tool: approving the
    # spec_review gate launches the build directly, and what it can carry is `origin` — the
    # panel, the decision, and now the run that approval belonged to. Reading both is what makes
    # the guard cover the path projects are actually started on, rather than only the one a tool
    # happens to use. Lifted to the top level so everything downstream — the adopt bookkeeping,
    # the console's "which run governs this" — sees it in the one place it has always looked.
    _chose_a_workflow = bool(run_finalize.get("workflow_version_id"))
    # A WORKFLOW PICKED FOR THIS CHANGE IS NOT OVERRULED BY THE ONE THE PROJECT CAME FROM. A
    # change to a panel-born project carries that panel's run in `origin`; lifting it made the
    # change "already governed", so the workflow the operator had just picked was recorded and
    # never started — the change ran inline under a choice that said otherwise.
    if not run_finalize.get("workflow_run_id") and not _chose_a_workflow:
        _from_origin = (run_finalize.get("origin") or {}).get("workflow_run_id")
        if _from_origin:
            run_finalize["workflow_run_id"] = str(_from_origin)
    _already_governed = bool(run_finalize.get("workflow_run_id"))
    # A LANE OF A MULTI-REPO CHANGE (multirepo/change_sets.py) is governed by its change set:
    # never an outer workflow run of its own per repository.
    _is_new_project = (not _already_governed) and _will_start_outer_run(run_finalize)

    try:
        from .workflows import workflow_by_version, workflow_for_code_task

        # AN EXPLICIT CHOICE WINS. The caller may name a workflow version — the picker on the
        # New project form does — and the person starting the work saying which path it should
        # follow outranks any mapping resolved on their behalf. Falls through to resolution if
        # the id names nothing in this project, rather than silently recording a choice that
        # was not honoured.
        governing = None
        chosen_id = run_finalize.pop("workflow_version_id", None)
        if chosen_id:
            governing = workflow_by_version(connection, project_id, str(chosen_id))
        if not governing:
            governing = workflow_for_code_task(
                connection, project_id=project_id, task_id=task_id)
        if governing:
            run_finalize["workflow"] = governing
    except Exception:  # noqa: BLE001 — an unmapped task must still run
        pass
    # AN EXPERIMENT'S ARM, chosen here — the one door every build goes through — and only when
    # the operator started an experiment that targets this agent or workflow. It can only set
    # the harness or the review rounds (experiments.ARM_KNOBS); an explicit pin on this build
    # wins and the build is not enrolled. Never fatal: an experiment must not stop real work.
    if not simulated and not hasattr(connection, "save_run"):
        try:
            from .experiments import apply_arm

            with connection.begin_nested():
                apply_arm(connection, project_id=project_id, run_id=run_id, spec=spec,
                          finalize_ctx=run_finalize)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).warning("experiment arm not applied to %s", run_id,
                                                exc_info=True)
    if not simulated:
        # PRE-WORK COST ESTIMATE (G10): what this build is likely to cost per stage, from the
        # cost ledger (else the static pricing table), stored on the run BEFORE any model call
        # and judged against the budgets' own semantics — a hard stop the expected cost would
        # pass refuses a FRESH start here, in words (cost_estimates.EstimateRefused), before
        # anything is written; a warn threshold crossed is recorded, never a refusal.
        from . import cost_estimates as _cost_estimates

        _estimate = _cost_estimates.on_code_task_create(
            connection, settings, project_id, title=title, instructions=instructions,
            workflow_key=str((run_finalize.get("workflow") or {}).get("workflow_key") or "") or None,
            fresh_start=not (automatic_retry or continuation or supersedes
                             or str(run_finalize.get("parent_run_id") or "").strip()))
        if _estimate:
            run_finalize["cost_estimate"] = _estimate
    if hasattr(connection, "save_run"):
        connection.save_run(
            run_id,
            {
                "project_id": project_id,
                "task_id": task_id,
                "status": run_status,
                "phase": run_phase,
                "title": title,
                "spec": spec,
                "state": run_state,
                "usage": run_usage,
                "finalize_ctx": run_finalize,
                "reservation_id": None,
                "pull_request_url": None,
                "pull_request_number": None,
                "decision_id": None,
                "error": None,
            },
        )
    else:
        # A BUILD'S FILES (an inherited design) are sealed at rest with run data encryption on:
        # held out of the INSERT and written once the row exists (build_files).
        from .build_files import hold_out, put as put_build_files

        run_finalize, held_files = hold_out(run_finalize)
        connection.execute(
            sql(
                """
                INSERT INTO code_task_runs (
                    id, project_id, task_id, status, phase, title, spec,
                    state, usage, finalize_ctx
                )
                VALUES (
                    :id, :p, :t, :status, :phase, :title,
                    CAST(:spec AS JSONB), CAST(:state AS JSONB),
                    CAST(:usage AS JSONB), CAST(:fc AS JSONB)
                )
                """
            ),
            {
                "id": run_id,
                "p": project_id,
                "t": task_id,
                "status": run_status,
                "phase": run_phase,
                "title": title,
                "spec": json.dumps(spec),
                "state": json.dumps(run_state),
                "usage": json.dumps(run_usage),
                "fc": json.dumps(run_finalize),
            },
        )
        if held_files:
            put_build_files(connection, run_id, held_files, project_id=project_id)
        # THE BUILD'S WORK ITEM (BOSSAPP-830): started for an item it joins it; a workflow's
        # build, a retry or a repair child joins the item of the work that spawned it; a direct
        # build gets its own. Never fails the start (work_items.link_run).
        from . import work_items

        work_items.link_run(
            connection, kind="code_task", run_id=run_id, project_id=project_id, title=title,
            explicit_id=str(run_finalize.get("work_item_id") or "") or None,
            inherit=[("workflow_run", run_finalize.get("workflow_run_id")),
                     ("code_task", run_finalize.get("parent_run_id")),
                     ("code_task", supersedes)],
            actor="boss")
    _carry_parent = str(run_finalize.get("parent_run_id") or "").strip()
    if _carry_parent and not simulated:
        # STEERS FOLLOW THE WORK. A repair child / retry / follow-up is WHERE the parent's
        # unread guidance must land — the parent is about to stop reading it forever.
        try:
            from .governed_code_task_service import carry_pending_guidance

            carry_pending_guidance(connection, parent_run_id=_carry_parent, child_run_id=run_id)
        except Exception:  # noqa: BLE001 — a carry failure must never block the new run
            logger.exception("pending guidance not carried from %s to %s", _carry_parent, run_id)
    if outcome is not None:
        outcome.update({"created": True, "run_id": run_id})
    if simulated:
        emit_event(
            connection,
            project_id,
            "code_task.simulated_fixture",
            "boss",
            "code_task_run",
            run_id,
            {
                "task_id": task_id,
                "title": title,
                "repo": f"{owner}/{repo}",
                "llm_called": False,
                "budget_reserved": False,
                "job_enqueued": False,
            },
        )
        return run_id
    # Work an operator asked for runs at REQUESTED. Work the system decided to do on its own
    # — a shepherd retry — must not queue ahead of a person, so the caller passes BACKGROUND.
    # A caller that says nothing is a person (JOB_PRIORITY_REQUESTED) unless what it recorded
    # says the system started it — a captain pass, a swarm build — or continues such work
    # (work_provenance): those are BACKGROUND whoever forgot to say so.
    from .work_provenance import code_task_job_priority
    from boss_engine.identity import lineage as _identity_lineage

    _ambient = _identity_lineage.current()
    _wf_run = str(run_finalize.get("workflow_run_id") or "")
    if identity_acting is None and _wf_run and (
            _ambient is None
            or (_ambient.chain and str(_ambient.run_id or "").startswith(f"run_wf:{_wf_run}"))):
        # A build a workflow step started (in the worker, or inside the step's own delegated run):
        # it acts for the person under the grant recorded on that workflow run — never under the
        # worker's own identity, and never as a child of the step's run token, which lives only
        # while the step's call does and only in the process that minted it (the build runs later,
        # elsewhere: it was refused `parent_run_not_live`, R2 #3). The grant names the builder
        # (the workflow consent asked for it), and the build's run is <workflow run>/ct:<task>.
        from boss_engine.identity import consent as _consent

        _wf_acting = _consent.acting_for_workflow_run(connection, _wf_run)
        if _wf_acting is not None and (_ambient is None or _ambient.principal_id == _wf_acting.principal_id):
            identity_acting = _wf_acting
    with (_identity_lineage.acting(identity_acting) if identity_acting is not None
          else _identity_lineage.nullcontext()):
        jobs.create_job(connection, project_id=project_id, task_id=task_id,
                        kind="code.task",
                        priority=code_task_job_priority(connection, run_finalize, job_priority),
                        payload={"run_id": run_id},
                        # NOT BEFORE, IN THE SAME WRITE AS THE JOB (stranger test r6): a backoff
                        # written after the job was queued let the worker take it at once.
                        **({"run_after_seconds": int(run_after_seconds)}
                           if run_after_seconds and run_after_seconds > 0 else {}))
    emit_event(connection, project_id, "code_task.started", "boss", "code_task_run", run_id,
               {"task_id": task_id, "title": title, "repo": f"{owner}/{repo}"})

    # THE OUTER WORKFLOW RUN, started HERE rather than at the API endpoint.
    #
    # Not every project is created through POST /v1/code-tasks. Approving a PRD calls
    # start_web_app_build / start_decomposed_build directly, so a project born the ordinary way
    # — convene a panel, approve, build — got no outer run at all, and the Workflows page stayed
    # empty while a project ran. This function is the one door every path goes through.
    #
    # Adoption, not repetition: the run carries the ids of the work this project ALREADY has, so
    # `build` waits on this code task instead of starting a second one, and — when the project
    # came from a panel — `meeting` waits on that panel instead of convening another.
    if _is_new_project:
        # UNDER THE BUILD'S OWN AUTHORITY, and never a second consent. Started outside it, a build
        # asked for with an API key (or by MCP or an agent) gave its outer run no recorded
        # authority, so every later step that acts on the branch ran bare as the worker and was
        # refused (boss-1: 18 launch-readiness / More tests attempts in ten days). Started under it
        # but asked for its own consent, a person's Easy Mode build was refused `consent_required`
        # for scope workflow_run and the refusal was swallowed: the build ran with no workflow, so
        # its deploy, smoke test and monitoring never happened (2026-11-19). The run now INHERITS
        # the grant the build runs under (consent.inherit_build_authority).
        start_delivery_workflow(
            connection, project_id=project_id, task_id=task_id, run_id=run_id, title=title,
            instructions=instructions, acceptance_criteria=acceptance_criteria,
            test_commands=test_commands, repo=repo, finalize_ctx=run_finalize,
            identity_acting=identity_acting)

        # AND SOMEBODY LEADS IT.
        #
        # The Engineering Captain existed, appeared on the org chart, and did nothing: the
        # swarm that puts it in charge — PRD, QA, UX, certification panel — was bound only for
        # official benchmark runs. So every ordinary project was built by an implementer with
        # nobody above it, and the captain was a name on a chart.
        #
        # Behind a knob, because leading a project costs agent turns: a team that wants builds
        # unled sets captain_leads_projects to 0 and gets exactly today's behaviour.
        try:
            from .project_settings import effective as _effective_setting

            if int(_effective_setting(
                    connection, project_id, getattr(jobs, "settings", None),
                    "captain_leads_projects") or 0):
                from .agent_process import bind_captain_swarm

                bind_captain_swarm(
                    connection,
                    settings=jobs.settings,
                    project_id=project_id,
                    actor="boss",
                    prd=instructions,
                    title=f"Captain swarm — {title}"[:200],
                    attach_run_id=run_id,
                    official=False,
                )
        except Exception as exc:  # noqa: BLE001 — an unled build is better than no build
            logger.warning("could not put a captain on %s: %s", run_id, exc)
    return run_id


WORKFLOW_NOT_STARTED_ACTION = "start_delivery_workflow"


def _savepoint(connection: Any) -> Any:
    """A failure inside must not abort the build's own transaction (Postgres would refuse every
    later statement of the start). A persistence without savepoints just runs the block."""
    import contextlib

    nested = getattr(connection, "begin_nested", None)
    return nested() if callable(nested) else contextlib.nullcontext()


def start_delivery_workflow(
    connection: Any, *, project_id: str, task_id: Optional[str], run_id: str, title: str,
    instructions: str, acceptance_criteria: Any = None, test_commands: Any = None,
    repo: Optional[str] = None, finalize_ctx: Optional[dict] = None, identity_acting: Any = None,
    raise_card: bool = True,
) -> Optional[dict]:
    """Start (or attach) the OUTER workflow run of the build `run_id`, adopting that build.

    Every path a person starts work on (Easy Mode, a template, Try a sample, New work, a PRD's
    approval) comes here. The run inherits the authority the build was started under, so it
    never asks for its own consent. If it still cannot start, that is NEVER only a log line: the
    build records why (`finalize_ctx.workflow_start_error`), an event says so, and the person
    gets one card — "Start <app>'s delivery workflow" — whose approval starts it (the same call).

    Returns the started run, or None (no workflow resolves for the project, or it did not start)."""
    from boss_engine.identity import consent as _consent
    from boss_engine.identity import lineage as _identity_lineage
    from .workflows import start_project_run

    fctx = finalize_ctx if finalize_ctx is not None else {}
    origin = fctx.get("origin") or {}
    started = None
    error: Optional[str] = None
    consent_needed = False
    try:
        with _savepoint(connection):
            with (_identity_lineage.acting(identity_acting) if identity_acting is not None
                  else _identity_lineage.nullcontext()):
                started = start_project_run(
                    connection,
                    project_id=project_id,
                    actor="boss",
                    title=title,
                    directive=instructions,
                    # THE SAME WORKFLOW THE TASK RECORDS (resolved once, at creation: the picker,
                    # then any mapping — Easy Mode's own — then the default). Resolving it again
                    # here would let the project page name one workflow and the run follow another.
                    workflow_version_id=(fctx.get("workflow") or {}).get("version_id"),
                    extra_input={
                        "acceptance_criteria": acceptance_criteria,
                        "test_commands": test_commands,
                        "repository": repo,
                        "adopt_code_task_run_id": run_id,
                        "adopt_meeting_run_id": origin.get("meeting_run_id"),
                        "adopt_discovery_run_id": origin.get("discovery_run_id"),
                        "adopt_decision_id": origin.get("decision_id"),
                        # A DIRECT CHANGE (POST /v1/code-tasks, no workflow picked): its outer
                        # run ends when that change merges or closes (workflow_capability_runner.
                        # _direct_change_ended), never building past it.
                        **({"direct_change": True} if fctx.get("direct_change") else {}),
                    },
                    inherit_authority=identity_acting,
                )
    except (_consent.ConsentRequired, _consent.AuthorityLost) as exc:
        consent_needed = True
        error = "it needs your OK to act for you" if isinstance(exc, _consent.ConsentRequired) \
            else "the authority it would run under has ended"
    except Exception as exc:  # noqa: BLE001 — the build keeps running; the person is told below
        error = (str(exc) or type(exc).__name__)[:300]
    if started:
        connection.execute(
            sql("UPDATE code_task_runs SET finalize_ctx = "
                "(COALESCE(finalize_ctx,'{}'::jsonb) - 'workflow_start_error') || "
                "jsonb_build_object('workflow_run_id', CAST(:w AS text)) WHERE id = :r"),
            {"w": started.get("id"), "r": run_id},
        )
        fctx["workflow_run_id"] = started.get("id")
        return started
    if error is None:
        return None                              # no workflow for this project: nothing to start
    logger.warning("the delivery workflow of %s did not start: %s", run_id, error)
    _workflow_not_started(connection, project_id=project_id, task_id=task_id, run_id=run_id,
                          title=title, error=error, consent_needed=consent_needed,
                          raise_card=raise_card)
    return None


def _workflow_not_started(connection: Any, *, project_id: str, task_id: Optional[str], run_id: str,
                          title: str, error: str, consent_needed: bool, raise_card: bool) -> None:
    """Said, not swallowed: on the build, as an event, and as ONE open card per build."""
    from .core import create_blocking_decision, now_utc
    from .decision_actions import OPEN_STATUSES

    try:
        with _savepoint(connection):
            app = title or "this app"
            question = (f"BOSS needs your OK to run {app}'s delivery workflow" if consent_needed
                        else f"{app}'s delivery workflow did not start")
            decision_id = None
            if raise_card:
                decision_id = connection.execute(sql(
                    "SELECT id FROM decisions WHERE project_id = :p AND status = ANY(:s) "
                    "AND recommendation->>'action' = :a AND recommendation->>'run_id' = :r LIMIT 1"),
                    {"p": project_id, "s": sorted(OPEN_STATUSES), "a": WORKFLOW_NOT_STARTED_ACTION,
                     "r": run_id}).scalar()
                if not decision_id:
                    decision_id = create_blocking_decision(
                        connection, project_id, task_id, question,
                        {"action": WORKFLOW_NOT_STARTED_ACTION, "run_id": run_id,
                         "summary": (f"The build is running, but the workflow that carries it "
                                     f"through tests, review, preview, deploy and monitoring did "
                                     f"not start: {error}. Approve to start it now."),
                         "why": error},
                        {}, "delivery_workflow_not_started", risk_tier=1)
            connection.execute(
                sql("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) || "
                    "jsonb_build_object('workflow_start_error', CAST(:e AS jsonb)) WHERE id = :r"),
                {"e": json.dumps({"reason": error, "consent_needed": consent_needed,
                                  "decision_id": decision_id, "at": now_utc().isoformat()}),
                 "r": run_id})
            emit_event(connection, project_id, "code_task.workflow_not_started", "boss",
                       "code_task_run", run_id, {"reason": error, "decision_id": decision_id,
                                                  "consent_needed": consent_needed})
    except Exception:  # noqa: BLE001 — the build must still start; the warning above stands
        logger.exception("could not record that the delivery workflow of %s did not start", run_id)


def attach_delivery_workflow(connection: Any, run_id: str, *, raise_card: bool = False) -> Optional[dict]:
    """RECOVERY: give a build that ran without its outer workflow run one now (the card's
    approval; any later pass that finds such a build). Adopts the build as it is, under the
    authority it was started under. None when it already has one or none can be started."""
    from boss_engine.identity import runs as _identity_runs

    row = connection.execute(sql(
        "SELECT project_id, task_id, title, spec, finalize_ctx FROM code_task_runs WHERE id = :r"),
        {"r": run_id}).mappings().first()
    if row is None:
        return None
    fctx = dict(row["finalize_ctx"] or {})
    if fctx.get("workflow_run_id"):
        return None
    spec = dict(row["spec"] or {})
    return start_delivery_workflow(
        connection, project_id=str(row["project_id"]), task_id=row["task_id"], run_id=run_id,
        title=str(row["title"] or spec.get("title") or ""),
        instructions=str(spec.get("instructions") or row["title"] or ""),
        acceptance_criteria=spec.get("acceptance_criteria"),
        test_commands=spec.get("test_commands"), repo=spec.get("repo"), finalize_ctx=fctx,
        identity_acting=_identity_runs.original_build_authority(connection, run_id),
        raise_card=raise_card)


def work_branch_for(run: dict) -> str:
    """The branch a run's code lives on — the branch further work must build on.

    Attempts in a lineage share ONE branch derived from the root run, so this is the single
    answer to "where is this app's code", and every caller that needs it should ask here rather
    than re-deriving the naming rule.
    """
    fctx = run.get("finalize_ctx") or {}
    root = fctx.get("root_run_id") or run["id"]
    return f"boss/code/{root}"


#: What every change to an existing app is held to, whoever wrote the rest of its criteria.
EXISTING_TESTS_CRITERION = (
    "Everything that worked before still works: the app's existing tests still pass."
)


def with_existing_tests_criterion(criteria: Optional[list]) -> list[str]:
    """`criteria`, plus the existing-tests promise unless one of them already makes it.

    A brief written for a feature names what the feature must do and nothing about what it
    must not break; on an app someone already uses, that second half is the larger promise.
    """
    out = [str(c) for c in (criteria or []) if str(c).strip()]
    # The composer's own wording ("Everything that worked before still works") is the same
    # promise; saying it twice reads as two checks.
    if not any(re.search(r"existing\s+(?:\w+\s+)?tests?|worked before still works", c, re.I)
               for c in out):
        out.append(EXISTING_TESTS_CRITERION)
    return out


def title_for_change(parent: Optional[dict], change: Any) -> str:
    """"<App>: <first line of the change>" — a change named for itself, in its app's name.

    The Factory names an app from its newest build's title, so a change titled only for itself
    would rename the app on screen; one titled "<previous title> · retry 1" said nothing about
    what changed and read as a failed build being run again.
    """
    first = next((line.strip() for line in str(change or "").splitlines() if line.strip()), "")
    first = first[:100].rstrip()
    app = ""
    if parent:
        from .factory_view import app_name

        app = app_name(parent)
    if not app or app == "Untitled app":
        return first or "Change"
    if first.lower().startswith(app.lower()):
        return first
    return f"{app}: {first or 'a change'}"


def change_request(instructions: str, *, title: Optional[str] = None,
                   criteria: Optional[list] = None, actor: str = "operator",
                   replaces: Optional[list] = None) -> dict:
    """A person's change request as a follow-up carries it (finalize_ctx.change_request):
    acceptance.contract.apply_change_request adds its must-haves to the lineage's contract."""
    return {"id": make_id("chg"), "text": str(instructions), "title": title or "",
            "criteria": [str(c) for c in (criteria or []) if str(c).strip()],
            "requested_by": actor,
            "replaces": [str(x) for x in (replaces or []) if str(x).strip()]}


#: A follow-up still on its way: a second identical request joins it instead of queuing another.
FOLLOWUP_IN_FLIGHT = ("queued", "running", "repairing", "waiting_for_github", "waiting_on_person",
                      "waiting_on_environment")


def followup_brief_key(instructions: Any) -> str:
    """The identity of a follow-up's brief: its words, whitespace-normalised."""
    import hashlib

    words = " ".join(str(instructions or "").split())
    return hashlib.sha256(words.encode()).hexdigest()[:24]


def start_followup_task(
    connection, *, parent_run_id: str, instructions: str, jobs,
    title: Optional[str] = None, acceptance_criteria: Optional[list] = None,
    test_commands: Optional[list] = None, profile: Optional[str] = None,
    actor: str = "operator", engine: Optional[str] = None,
    review_panel_size: Optional[int] = None,
    is_person_request: bool = False, replaces: Optional[list] = None,
    reference_links: Optional[list[str]] = None,
    workflow_run_id: Optional[str] = None,
    finalize_extra: Optional[dict] = None,
    release_base_sha: Optional[str] = None,
    new_change: bool = False,
) -> dict:
    """Continue work on an app that already exists, from the run that built it.

    ``new_change``: the app's change (its lineage's PR) was MERGED, so its code is on the
    default branch. The change is a NEW lineage of the same app (same ``app_id``, its own
    branch and PR) cut from the default branch — pushing onto the merged branch would reopen
    history the person already accepted.

    ``release_base_sha``: this change targets a release (an incident's fix) and is built on a
    branch of its own cut from that serving commit — never on the app's lineage branch, whose
    open PR may carry other runs' unreleased commits (release_scope).

    ``workflow_run_id`` names the workflow run that governs this change when a workflow step
    started it, so no second outer run is opened for it; ``finalize_extra`` carries what that
    step records about itself (``origin``, ``agent``) over whatever the parent had.

    BOSS could already do this for itself: when a review deferred a finding, it spawned a task
    on the shipped branch with the parent's repo, profile and lineage. It could not be ASKED to.
    An operator wanting "this app should save to a database instead of React state" had no path
    to it -- the console only offered "run this task again", which rebuilds the same thing.

    What that cost is worth stating plainly, because it is the normal case and not an edge:
    someone had to find the app's branch among ninety-nine of them, identify it by matching
    strings from the built bundle against the source, and hand-write `base_branch` into an API
    payload. Nobody outside this repository could have done it. Yet almost all real software
    work is changing software that already exists.

    Lineage is why this belongs here rather than in a caller: the follow-up shares the parent's
    root, so the preview knows which app it is (a follow-up spawned as its own root once
    previewed a different application entirely), and the clone starts from the branch holding
    the code being changed rather than from base.
    """
    run = load_code_task_run(connection, parent_run_id)
    if run is None:
        raise ValueError(f"code task run not found: {parent_run_id}")
    if is_simulated_run(run):
        raise ValueError(
            "cannot follow up a simulated fixture run; create a real code-task instead"
        )
    spec = run.get("spec") or {}
    fctx = run.get("finalize_ctx") or {}
    parent_title = run.get("title") or "this app"
    root = fctx.get("root_run_id") or run["id"]
    child_fctx = {
        "root_run_id": root,
        "parent_run_id": parent_run_id,
        "is_followup": True,
        "requested_by": actor,
    }
    if new_change:
        # THE FIRST BUILD OF A NEW LINEAGE of the same app (its run id is its root, so its own
        # branch and PR). NOT a follow-up: a follow-up is held to its lineage's builds' items
        # (acceptance_gate.items_spec), skips the deferred-findings follow-up and is stamped as
        # one — a new change after a merge is held to its OWN brief, like any first build. Only
        # which app it is (app_id) and which merged change it follows (after_merged_run_id).
        child_fctx = {"requested_by": actor, "after_merged_run_id": root,
                      "app_id": fctx.get("app_id") or fctx.get("root_run_id") or parent_run_id}
    # Where the outcome BEGAN, carried forward. root_run_id says which attempts are the same
    # work; origin says which panel or dossier it came from. A follow-up that keeps the first
    # and drops the second becomes an orphan on screen -- one app reading as several, which is
    # the state this linkage exists to remove.
    if fctx.get("origin") and not new_change:
        child_fctx["origin"] = fctx["origin"]
    # WHICH APP this is. Assigned once and inherited by every retry and follow-up, so all the
    # attempts at one app group together — and a deliberate rebuild from scratch, which starts
    # a NEW app_id, correctly does not. Grouping on the title instead was a heuristic that got
    # this exact case wrong: a fresh build of the same app folded into the old one, because a
    # name is not an identity.
    child_fctx["app_id"] = fctx.get("app_id") or fctx.get("root_run_id") or parent_run_id
    # Official canaries must stay official across follow-up. Dropping
    # qa_benchmark made /report 404 and broke the 5/5 lineage.
    # (A new change after a merge carries none of the lineage's marks: see above.)
    if fctx.get("official") and not new_change:
        child_fctx["official"] = True
    bench = fctx.get("qa_benchmark") if not new_change else None
    if isinstance(bench, dict) and bench:
        try:
            from .benchmark_apps import hydrate_official_benchmark

            child_fctx["qa_benchmark"] = hydrate_official_benchmark(bench)
        except Exception:  # noqa: BLE001 — catalog miss must not drop lineage
            child_fctx["qa_benchmark"] = dict(bench)
    parent_design = (run.get("state") or {}).get("design") if not new_change else None
    if isinstance(parent_design, dict) and str(parent_design.get("plan") or "").strip():
        # A NEW CHANGE PLANS ITSELF. Inheriting the parent's design makes the build skip its
        # standards, spec, plan and plan review (code_task.design_resumed) and implement the
        # PARENT's plan: HelpDesk AI's "a polished, vivid look, a dashboard, a dark mode"
        # (crun_c54a6f0fad234f02b63e) resumed the ticket-tags build's plan and changed one route.
        # The parent's plan stays as reference for the new plan; it is resumed only for an
        # official benchmark follow-up, whose fixed plan must survive (qa_benchmark / official).
        if child_fctx.get("qa_benchmark") or child_fctx.get("official"):
            child_fctx["inherited_design"] = dict(parent_design)
        else:
            child_fctx["parent_design"] = {"plan": str(parent_design.get("plan") or "")[:12000]}
    # THE STEP THAT STARTED THIS, over the parent's. The parent's `origin` may name the workflow
    # run that built the app first; left in place, start_code_task would lift it and file this
    # change under a run that finished long ago instead of the one that asked for it.
    for k, v in (finalize_extra or {}).items():
        if v:
            child_fctx[k] = v
    if workflow_run_id:
        child_fctx["workflow_run_id"] = str(workflow_run_id)
    base_branch = work_branch_for(run)
    if new_change:
        root_run = load_code_task_run(connection, root) or run
        first_base = str((root_run.get("spec") or {}).get("base_branch") or "").strip()
        base_branch = None if (not first_base or first_base.startswith("boss/code/")) \
            else first_base
    if release_base_sha:
        from . import release_scope

        rb = release_scope.release_branch(str(workflow_run_id or make_id("rel")),
                                          release_base_sha)
        child_fctx[release_scope.FCTX_KEY] = rb
        base_branch = rb["branch"]
    model_config = spec.get("model_config")
    engine_name = str(engine or "").strip().lower()
    if engine_name:
        from .spend_cap_failover import OFFICIAL_ENGINES, pin_engine_model_config

        if engine_name not in OFFICIAL_ENGINES:
            raise ValueError(
                f"unknown engine: {engine_name!r} (expected openai|native|claude_code)"
            )
        model_config = pin_engine_model_config(engine_name, model_config)
        if isinstance(child_fctx.get("qa_benchmark"), dict):
            child_fctx["qa_benchmark"]["engine"] = engine_name
    # A PERSON'S NEW REQUEST ADDS ITS OWN MUST-HAVES (BOSSAPP-1322): "Add CSV export" is held to
    # the export, not only to the lineage's frozen contract (acceptance.contract.
    # apply_change_request, at the build's acceptance check). Only callers that carry a
    # person's request say so (`is_person_request`: New work, Change it, extend, a feature
    # PRD); a review fix, a multi-repo send-back or a findings follow-up never does. A request
    # only ADDS; `replaces` (item ids a person picked) goes through contract.revise.
    if replaces and not is_person_request:
        raise ValueError("only a person's request may replace contract items")
    if is_person_request and str(instructions or "").strip():
        child_fctx["change_request"] = change_request(
            instructions, title=title, criteria=acceptance_criteria, actor=actor,
            replaces=replaces)

    # ONE FOLLOW-UP PER BRIEF IN FLIGHT (review #224): a second press of "Let BOSS fix these",
    # another tab, or a retried request queued a second paid build with the very same brief.
    # The same parent and the same words while one is still queued or running returns that one.
    brief = followup_brief_key(instructions)
    child_fctx["followup_brief"] = brief
    live = None
    if connection is not None and getattr(getattr(connection, "dialect", None), "name", "") \
            == "postgresql":
        # Two presses at once: the second waits for the first's row, then finds it.
        connection.execute(sql("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                           {"k": f"followup:{parent_run_id}:{brief}"})
        in_flight = ", ".join(f"'{s_}'" for s_ in FOLLOWUP_IN_FLIGHT)
        live = connection.execute(sql(
            "SELECT id FROM code_task_runs WHERE project_id = :p "
            "AND finalize_ctx->>'parent_run_id' = :r AND finalize_ctx->>'followup_brief' = :b "
            f"AND status IN ({in_flight}) ORDER BY created_at DESC LIMIT 1"),
            {"p": run["project_id"], "r": parent_run_id, "b": brief}).scalar()
    if live:
        return {"run_id": str(live), "root_run_id": root, "base_branch": base_branch,
                "owner": spec.get("owner"), "repo": spec.get("repo"),
                "process_run_id": None, "existing": True}

    run_id = start_code_task(
        connection,
        project_id=run["project_id"],
        task_id=run.get("task_id"),
        title=(title or f"Change to {parent_title}")[:160],
        instructions=(
            "Continue work on an EXISTING application. Its code is already on this branch: "
            "read it first and build on top of it.\n\n"
            "Do not rebuild the app or restructure it, and do not change how it looks unless "
            "the requested change asks for that. Change what is asked for and leave the rest as "
            "it is -- someone is already using this.\n\n"
            f"REQUESTED CHANGE:\n{instructions}"),
        # A CHANGE TO AN APP SOMEONE USES keeps its existing tests passing, whoever wrote the
        # rest of the criteria — enforced here, where every follow-up path converges (a workflow
        # build step, an approved panel's PRD, extend_code_task), so no caller can drop it.
        acceptance_criteria=with_existing_tests_criterion(acceptance_criteria or [
            "The requested change works in the running app.",
            "Existing behaviour and appearance are unchanged except where the change requires it.",
            "Existing tests still pass.",
        ]),
        test_commands=test_commands or spec.get("test_commands") or [],
        owner=spec.get("owner"), repo=spec.get("repo"),
        # THE point of this function: start from the app's own branch, not from base (or,
        # for a release fix, from the serving commit on a branch of its own).
        base_branch=base_branch,
        finalize_ctx=child_fctx,
        jobs=jobs, profile=profile or spec.get("profile"),
        risk_tier=int(spec.get("risk_tier") or 1),
        model_config=model_config,
        repair_retries=spec.get("repair_retries"),
        review_panel_size=review_panel_size if isinstance(review_panel_size, int)
        else spec.get("review_panel_size"),
        reference_links=reference_links or None,
    )
    official = bool(child_fctx.get("official") or child_fctx.get("qa_benchmark"))
    swarm = None
    try:
        from .agent_process import bind_captain_swarm

        settings = getattr(jobs, "settings", None)
        if settings is not None:
            swarm = bind_captain_swarm(
                connection,
                settings=settings,
                project_id=run["project_id"],
                actor=actor,
                prd=instructions,
                title=f"Captain swarm — {title or parent_title}",
                attach_run_id=run_id,
                official=official,
                engine=engine_name or None,
                review_panel_size=(
                    review_panel_size if isinstance(review_panel_size, int)
                    else (5 if official else None)
                ),
                qa_benchmark=child_fctx.get("qa_benchmark")
                if isinstance(child_fctx.get("qa_benchmark"), dict) else None,
            )
    except Exception:  # noqa: BLE001 — swarm bind must not drop the factory job
        swarm = None
    return {"run_id": run_id, "root_run_id": root,
            "base_branch": base_branch,
            "owner": spec.get("owner"), "repo": spec.get("repo"),
            "process_run_id": (swarm or {}).get("id") if isinstance(swarm, dict) else None}


def _is_system_failure(error) -> bool:
    """Thin re-export so the retry can classify without importing the whole pipeline."""
    from .governed_code_task_service import is_system_failure
    return is_system_failure(error)


def carries_design(design: Any, *, fresh: bool, prior_error: Any) -> bool:
    """Does a retry inherit its parent's design (and so skip the design chain)?

    A repair does whenever a real plan exists. A FRESH build (the parent kept no files) does
    only when the parent died of a platform failure (is_system_failure): its design was never
    judged, and redoing it is minutes of the same thinking (G18: an API worker killed after 5
    minutes of design, and the retry was "a fresh, full build"). After a code verdict a fresh
    build designs again."""
    if not (isinstance(design, dict) and str(design.get("plan") or "").strip()):
        return False
    return (not fresh) or _is_system_failure(prior_error)


def _resume_stages_after_steer(
    completed_stages: list, *, stage_hashes: dict, brief_text: str, steer_notes: list,
) -> list:
    """A retry starts at the first stage `lineage_sandbox.stage_needs_rerun` says is stale.

    A carried stage is kept as resumable only while nothing new has been said about scope
    since it last passed; the first stage whose input hash moved, and everything after it,
    is dropped so the retry re-runs from there instead of resuming past stale work.
    """
    kept: list = []
    for stage in completed_stages:
        if lineage_sandbox.stage_needs_rerun(
            recorded_hash=stage_hashes.get(stage), brief_text=brief_text,
            steer_notes=steer_notes,
        ):
            break
        kept.append(stage)
    return kept


def _prior_failing_gates(fctx_prev: dict, state: dict) -> list[str]:
    """Which gates the previous attempt failed — from whichever path recorded them.

    Three different code paths write this under three different keys, and a retry that reads
    only one of them silently falls back to "re-run everything":
      - `failing_gates`           — a run parked at awaiting_gate_override
      - `advisory_failing_gates`  — an advisory run that shipped its PR with findings (the
                                    normal case now that lean/balanced never block)
      - `dissent.unresolved_gates`— repair rounds spent, shipped with dissent recorded
    """
    for src in (fctx_prev.get("failing_gates"),
                fctx_prev.get("advisory_failing_gates"),
                (fctx_prev.get("unresolved_dissent") or {}).get("unresolved_gates"),
                (state.get("unresolved_dissent") or {}).get("unresolved_gates")):
        if isinstance(src, list) and src:
            return [str(g) for g in src]
    return []


def _carry_open_comments(fctx_prev: dict) -> list:
    """The unresolved review comments from the previous attempt, for the next one."""
    return [c for c in (fctx_prev.get("review_comments") or [])
            if isinstance(c, dict) and (c.get("status") or "open") == "open"]


class CancelRefused(ValueError):
    """The run already ended: there is nothing left to stop."""


TERMINAL_RUN_STATUSES = ("completed", "failed", "cancelled", "simulated")


def cancel_run(connection, run_id: str, project_id: str, *, actor: str,
               reason: str = "") -> dict:
    """STOP A BUILD: the run AND its queued job together (cancelling one leaves a zombie that
    shows as running forever), its open stage acts closed as skipped, and who stopped it at
    which phase recorded on the run so every surface says `Stopped by <actor>`.

    INSTANT, WHATEVER THE WORKER IS DOING (factory test D1). The worker holds the run row while
    it checks; a Stop that waited on that lock spun for 30s+ and said nothing. So the request is
    recorded first in its own row (code_task_stop_requests), which every reader overlays
    (`overlay_stop_requests`), and the run is finalized at once only when its rows are free
    (NOWAIT). When they are not, the answer is `stopping` and the worker honours the request at
    its next stage boundary (`honour_stop_request`).

    The one path for the console (POST /v1/code-tasks/{id}/cancel) and MCP cancel_code_task.
    Raises LookupError when there is no such run in the project, CancelRefused when it ended."""
    row = connection.execute(
        sql("SELECT id, status, phase FROM code_task_runs WHERE id=:id AND project_id=:p"),
        {"id": run_id, "p": project_id},
    ).mappings().first()
    if row is None:
        raise LookupError(f"no code task run {run_id}")
    if row["status"] in TERMINAL_RUN_STATUSES:
        raise CancelRefused(f"run is already terminal: {row['status']}")
    from .people_names import who as _who

    reason = (reason or "").strip() or f"Stopped by {_who(actor, connection)}"
    recorded = connection.execute(
        sql("INSERT INTO code_task_stop_requests (run_id, project_id, actor, reason, phase) "
            "VALUES (:id, :p, :a, :r, :ph) ON CONFLICT (run_id) DO NOTHING RETURNING run_id"),
        {"id": run_id, "p": project_id, "a": actor, "r": reason[:2000],
         "ph": row.get("phase") or ""},
    ).scalar()
    if not recorded:
        raise CancelRefused("this build is already stopping")
    # A PERSON STOPPING A BUILD an ambient agent started takes its work item over (autonomous
    # agents, design §4 L4): the agent loses its lease and does not start it again.
    from .ambient.person_actions import on_run_cancelled

    on_run_cancelled(connection, project_id=project_id, run_id=run_id, actor=actor,
                     kind="code_task")
    try:
        with connection.begin_nested():
            # Take the rows only if nobody holds them; never queue behind the worker. The
            # job rows first, then the run row: the one order (_finalize_cancel).
            connection.execute(sql(_LIVE_JOBS_OF_RUN + " FOR UPDATE NOWAIT"),
                               {"p": project_id, "pat": f"%{run_id}%"})
            connection.execute(sql("SELECT id FROM code_task_runs WHERE id=:id FOR UPDATE NOWAIT"),
                               {"id": run_id})
            return _finalize_cancel(connection, run_id, project_id, actor=actor, reason=reason,
                                    phase=row.get("phase"))
    except Exception as exc:  # noqa: BLE001 — the driver's lock error (55P03), nothing else
        if not _lock_not_available(exc):
            raise
    emit_event(connection, project_id, "code_task.stop_requested", actor, "code_task_run",
               run_id, {"reason": reason, "phase": row.get("phase")})
    return {"ok": True, "run_id": run_id, "status": "stopping", "stopped_by": actor,
            "jobs_cancelled": [], "reason": reason}


def _lock_not_available(exc: Exception) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return code == "55P03" or "lock not available" in str(exc).lower()


#: The run's live jobs, selected the way every other writer of a build takes them.
_LIVE_JOBS_OF_RUN = ("SELECT id FROM jobs WHERE project_id=:p AND payload::text LIKE :pat "
                     "AND status NOT IN ('succeeded','cancelled','deadlettered','failed') "
                     "ORDER BY id")


def _finalize_cancel(connection, run_id: str, project_id: str, *, actor: str, reason: str,
                     phase: Optional[str]) -> dict:
    """ONE LOCK ORDER: THE JOB ROW, THEN THE RUN ROW. The worker's heartbeat, completion and
    reclaim lock the job first and then touch the run; a stop that updated the run first and
    the job second deadlocked with them (crun_72980ef5, 2027-01-02: every honour failed with
    DeadlockDetected, the run stayed `running`, its job kept the one build slot, and each lease
    reclaim started the stopped build again). So the jobs are locked first, in id order."""
    stamp = datetime.now(timezone.utc).isoformat()
    jobs = connection.execute(
        sql(_LIVE_JOBS_OF_RUN + " FOR UPDATE"),
        {"p": project_id, "pat": f"%{run_id}%"},
    ).mappings().all()
    connection.execute(
        sql("UPDATE code_task_runs SET status='cancelled', error=:e, updated_at=now(), "
            "finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
            "'cancelled_by', CAST(:a AS text), 'cancelled_at', CAST(:t AS text), "
            "'cancelled_phase', CAST(:ph AS text)) "
            "WHERE id=:id AND project_id=:p AND status NOT IN "
            "('completed','failed','cancelled','simulated')"),
        {"id": run_id, "e": reason[:2000], "p": project_id, "a": actor, "t": stamp,
         "ph": phase or ""},
    )
    on_status_written(connection, run_id)
    # A STOPPED BUILD TAKES ITS PLAN QUESTION WITH IT. The plan gate no longer times out (it
    # holds its build), so a build stopped at its plan must close the question itself, or
    # "Approve the plan?" would wait in Needs you for a build that is gone.
    try:
        with connection.begin_nested():
            from .run_decisions import _withdraw_with_note

            for row in connection.execute(
                sql("SELECT d.id FROM decisions d JOIN code_task_runs c ON c.decision_id = d.id "
                    "WHERE c.id = :id AND d.recommendation->>'action' = 'resume_code_task'"),
                {"id": run_id},
            ).mappings().all():
                _withdraw_with_note(connection, str(row["id"]), project_id,
                                    "Withdrawn: the build was stopped before its plan was approved",
                                    actor=actor, why={"code_task_run_id": run_id})
    except Exception:  # noqa: BLE001 — the stop stands even if the question can't be closed
        logger.warning("could not withdraw the plan question of %s", run_id, exc_info=True)
    for j in jobs:
        connection.execute(
            sql("UPDATE jobs SET status='cancelled', updated_at=now() "
                "WHERE id=:id AND project_id=:p"),
            {"id": j["id"], "p": project_id},
        )
    try:
        from . import agent_acts

        with connection.begin_nested():
            agent_acts.close_code_task(connection, run_id)
    except Exception:  # noqa: BLE001 — the stop stands even if the ledger can't say so
        logger.warning("could not close the acts of cancelled run %s", run_id, exc_info=True)
    try:
        with connection.begin_nested():
            connection.execute(
                sql("UPDATE code_task_stop_requests SET honoured_at = now() "
                    "WHERE run_id = :id AND honoured_at IS NULL"), {"id": run_id})
    except Exception:  # noqa: BLE001 — an older schema without the table still stops
        pass
    emit_event(connection, project_id, "code_task.cancelled", actor, "code_task_run",
               run_id, {"reason": reason, "phase": phase,
                        "jobs_cancelled": [j["id"] for j in jobs]})
    return {"ok": True, "run_id": run_id, "status": "cancelled", "stopped_by": actor,
            "jobs_cancelled": [j["id"] for j in jobs], "reason": reason}


def pending_stop(connection, run_id: str) -> Optional[dict]:
    """The stop somebody asked for that the run has not taken yet, or None."""
    if hasattr(connection, "get_run"):
        return None
    try:
        with connection.begin_nested():
            row = connection.execute(
                sql("SELECT run_id, project_id, actor, reason, phase, requested_at "
                    "FROM code_task_stop_requests WHERE run_id = :id AND honoured_at IS NULL"),
                {"id": run_id}).mappings().first()
    except Exception:  # noqa: BLE001 — no table on an older schema: nothing pending
        return None
    return dict(row) if row else None


def honour_stop_request(connection, run_id: str) -> Optional[dict]:
    """The worker, at a stage boundary with no lock of its own on the run: finish the stop."""
    req = pending_stop(connection, run_id)
    if not req:
        return None
    from .people_names import who as _who

    return _finalize_cancel(connection, run_id, str(req["project_id"]), actor=str(req["actor"]),
                            reason=str(req["reason"] or f"Stopped by {_who(req['actor'], connection)}"),
                            phase=req.get("phase"))


#: A stop the executor honours is tried this many times, each in a fresh transaction.
HONOUR_ATTEMPTS = 5


def honour_stop_durably(engine, run_id: str, *, attempts: int = HONOUR_ATTEMPTS,
                        pause_s: float = 1.0) -> Optional[dict]:
    """THE EXECUTOR HAS STOPPED: MAKE THE STOP THE RUN'S STATUS, OR SAY WHY NOT. A lock
    timeout or a deadlock with the worker's heartbeat is transient: it is tried again, each
    time in its own transaction, with a growing pause. A stop that was swallowed left the run
    `running` and its job holding the build slot until the lease lapsed, and the reclaim then
    ran the stopped build again. Returns the finalized stop, or None when none is pending.
    Raises the last error when every attempt failed (the caller logs it; the request stays
    pending, so the next boundary, delivery or sweep honours it)."""
    import time as _time

    last: Optional[BaseException] = None
    for attempt in range(max(1, attempts)):
        try:
            with _transaction(engine) as c:
                return honour_stop_request(c, run_id)
        except Exception as exc:  # noqa: BLE001 — only lock contention is retried
            if not _lock_contention(exc):
                raise
            last = exc
            logger.warning("stop_honour_contended run_id=%s attempt=%s — %s", run_id,
                           attempt + 1, type(getattr(exc, "orig", exc)).__name__)
            _time.sleep(pause_s * (attempt + 1))
    assert last is not None
    raise last


def _lock_contention(exc: BaseException) -> bool:
    """A lock timeout (55P03) or a deadlock (40P01): the rows were busy, nothing was wrong."""
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    text_ = str(exc).lower()
    return (code in ("55P03", "40P01") or "lock not available" in text_
            or "deadlock detected" in text_ or "lock timeout" in text_)


def overlay_stop_requests(connection, runs: list[dict]) -> list[dict]:
    """Every reader says `Stopped by <actor>` the moment Stop is pressed, not when the worker
    lets go of the run row: a pending request reads as the cancelled run it is becoming.

    A request the build outran (it finished — opened its PR — before the worker reached a
    boundary) is never shown as a stop: the run reads as what it is, and `stop_too_late`
    names who pressed Stop and when, so the cockpit's Story can say it came too late."""
    wanted = [r for r in runs if r and r.get("status") != "cancelled"]
    if not wanted or hasattr(connection, "get_run"):
        return runs
    try:
        with connection.begin_nested():
            rows = connection.execute(
                sql("SELECT run_id, actor, phase, requested_at FROM code_task_stop_requests "
                    "WHERE run_id = ANY(:ids) AND honoured_at IS NULL"),
                {"ids": [str(r["id"]) for r in wanted]}).mappings().all()
    except Exception:  # noqa: BLE001
        return runs
    by_id = {str(r["run_id"]): r for r in rows}
    for run in wanted:
        req = by_id.get(str(run["id"]))
        if not req:
            continue
        at = (req["requested_at"].isoformat() if hasattr(req["requested_at"], "isoformat")
              else str(req["requested_at"]))
        fctx = dict(run.get("finalize_ctx") or {})
        if run.get("status") in TERMINAL_RUN_STATUSES:
            fctx["stop_too_late"] = {"actor": req["actor"], "at": at}
            run["finalize_ctx"] = fctx
            continue
        fctx.setdefault("cancelled_by", req["actor"])
        fctx.setdefault("cancelled_at", at)
        fctx.setdefault("cancelled_phase", req.get("phase") or run.get("phase") or "")
        fctx["stopping"] = True
        run["finalize_ctx"] = fctx
        run["status"] = "cancelled"
        # The run row's own updated_at is held back by the worker's open transaction; the
        # build's elapsed time ends when Stop was pressed.
        run["updated_at"] = req["requested_at"]
    return runs


def _comment_key(c: dict) -> tuple:
    return (c.get("stage"), c.get("path"), c.get("line"), c.get("severity"),
            (c.get("body") or "")[:120])


def review_comments_of(run: dict) -> list[dict]:
    """Every review comment on a build, from the panel and from people, each once.

    Stored comments (recorded as the review happens) first; findings still only in the run's
    evidence (`state`, where the pipeline writes it — never `finalize_ctx.evidence`, which
    nothing writes) are parsed and added when no stored comment already says the same."""
    from .review_comments import parse_findings

    fctx = run.get("finalize_ctx") or {}
    stored = [dict(c) for c in (fctx.get("review_comments") or []) if isinstance(c, dict)]
    seen = {_comment_key(c) for c in stored}
    evidence = run.get("state") or {}
    for stage, key in (("review_code", "review_summary"),
                       ("security_check", "security_summary"),
                       ("consistency_check", "consistency_summary")):
        for parsed in parse_findings(evidence.get(key) or "", stage=stage):
            entry = {"id": None, **parsed.to_dict()}
            if _comment_key(entry) in seen:
                continue
            seen.add(_comment_key(entry))
            stored.append(entry)
    return stored


def resolve_review_comment(connection, run_id: str, project_id: str, comment_id: str, *,
                           status: str, actor: str, note: str = "") -> dict:
    """Mark one stored comment addressed or dismissed. A dismissal is recorded, not erased."""
    status = (status or "").lower()
    if status not in ("addressed", "dismissed"):
        raise ValueError("status must be addressed or dismissed")
    row = connection.execute(
        sql("SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
        {"id": run_id, "p": project_id},
    ).mappings().first()
    if row is None:
        raise LookupError(f"no code task run {run_id}")
    fctx = row["finalize_ctx"] or {}
    if isinstance(fctx, str):
        fctx = json.loads(fctx)
    comments = list(fctx.get("review_comments") or [])
    hit = None
    for entry in comments:
        if entry.get("id") == comment_id:
            entry["status"] = status
            entry["resolved_by"] = actor
            if note:
                entry["resolution_note"] = str(note)[:500]
            hit = entry
    if hit is None:
        raise LookupError(f"no review comment {comment_id} on {run_id}")
    connection.execute(
        sql("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
            "|| jsonb_build_object('review_comments', CAST(:e AS JSONB)), "
            "updated_at=now() WHERE id=:id AND project_id=:p"),
        {"e": json.dumps(comments), "id": run_id, "p": project_id})
    return {"ok": True, "run_id": run_id, "comment_id": comment_id, "status": status}


class RetryRefused(ValueError):
    """A retry that would spend a governed attempt for nothing. The message says what to do."""


#: finalize_ctx key: the attempt number the lineage's retry ceiling counts from.
CEILING_BASE_KEY = "ceiling_base"


class RetryCeilingReached(RetryRefused):
    """The lineage made as many attempts as its caller allows. NOT a dead end: `offer` is the
    next step — continue it as a new build on the same branch, its history carried over."""

    def __init__(self, message: str, *, run_id: str = "", root: str = "", attempts: int = 0):
        super().__init__(message)
        self.run_id, self.root, self.attempts = run_id, root, attempts

    @property
    def offer(self) -> dict:
        return {"action": "continue_as_new",
                "label": "Continue as a new build on this branch",
                "method": "POST", "href": f"/v1/code-tasks/{self.run_id}/retry",
                "body": {"continue_as_new": True, "fix_note": "<what to change, optional>"},
                "branch": f"boss/code/{self.root}" if self.root else None,
                "attempts_so_far": self.attempts,
                "keeps": "the branch, its pull request and the lineage's history"}


def refuse_finished_retry(prev: dict, fix_note: str = "") -> None:
    """Refuse a blind retry of a build that finished cleanly.

    The Factory offered "Retry build" on every run that was not running, completed ones
    included, with a tooltip saying it "resumes from where it failed" — and nothing here
    refused, so one click spent a new governed attempt ($4-15 by this module's own estimate)
    re-doing finished work. A completed run is still retryable when its gates recorded a
    failure (an advisory-gate repair), and extend_code_task passes the change it wants as
    `fix_note`, so both keep working.
    """
    note = str(fix_note or "").strip()
    fctx = prev.get("finalize_ctx") or {}
    merge = fctx.get("merge") if isinstance(fctx, dict) else None
    # A pull request already merged is not a failed build to retry: that click opened a
    # second pull request for the same work (Hello World #237 after #236). A note is a new
    # change after the merge and still goes through.
    if isinstance(merge, dict) and str(merge.get("sha") or "").strip() and not note:
        raise RetryRefused(
            "This build's pull request is already merged, so a retry would open a second "
            "pull request for the same work. To change it after the merge, retry with a "
            "note saying what to change."
        )
    if str(prev.get("status") or "") != "completed" or note:
        return
    # ONE SOURCE FOR THE VERDICT (gate_truth, G22): a completed build with ANY recorded failing
    # gate — its checks-failing PR, its dissent, its advisory findings — is a repair to retry,
    # never "passed its gates".
    from . import gate_truth

    said = gate_truth.passed_words(prev)
    if said is None:
        return
    raise RetryRefused(
        f"This build already completed and {said}, so a retry would spend a new "
        "governed attempt re-doing finished work. To change the app, use 'Change this app' "
        "(extend_code_task); to rebuild anyway, retry with a note saying why."
    )


def extend_title(engine, run_id: str, what: Any) -> Optional[str]:
    """"Follow-up: More tests — <the work's own name>" for an extend that says what it is, or
    None (retry_code_task's own naming) when it says nothing. The "Follow-up: … —" lead is the
    one every surface already strips to group the pass under its build (project_experience.work
    .clean_title, naming.LABELS)."""
    what = " ".join(str(what or "").split())[:60]
    if not what:
        return None
    try:
        with _transaction(engine) as c:
            prev = load_code_task_run(c, run_id) or {}
    except Exception:  # noqa: BLE001 — a missing name is not worth failing the pass for
        prev = {}
    from .project_experience.work import clean_title

    base = clean_title(prev.get("title") or "")
    return (f"Follow-up: {what} — {base}" if base else what)[:160]


class BranchOwned(RetryRefused):
    """Another run of the same lineage is already working on its branch and pull request.

    Not a failure of whoever asked: a wait, until the owner finishes (BOSSAPP-1331). The owner
    travels with it (`tool_result`), so a step that asked through a tool waits on that run
    instead of reading the sentence."""

    def __init__(self, message: str, *, owner_id: str = "") -> None:
        super().__init__(message)
        self.owner_id = owner_id

    @property
    def tool_result(self) -> dict:
        return {"error_kind": "branch_owned", "wait_for_run": self.owner_id}


def lineage_branch_owner(connection, project_id: str, root: str,
                         exclude: tuple[str, ...] = ()) -> Optional[dict]:
    """The run of lineage `root` that is working on its branch right now, or None.

    ONE OWNER PER PULL REQUEST. Every continuation of a lineage (a retry, an extend, More
    tests, a deferred-findings follow-up) works on the one branch `boss/code/<root>` and opens
    or updates the one pull request on it. helpdesk-ai-v3 (2026-11-07): the build's
    deferred-findings follow-up (crun_c45a6960) and the workflow's More tests pass
    (crun_d2316785, then titled "· retry 1") started 25 seconds apart on that branch, both
    pushed to it, and both claimed PR #2 — two merge questions for one PR in Needs you, and a
    deploy of a head neither run's review had seen. `exclude`: the runs that hand the branch
    on (the attempt being continued, a parent finishing)."""
    if not root or connection is None or not hasattr(connection, "execute") \
            or hasattr(connection, "get_run"):
        return None
    try:
        rows = connection.execute(sql(
            "SELECT id, title, pull_request_number FROM code_task_runs WHERE project_id = :p "
            # A build PARKED on the environment (BOSSAPP-1561) still holds its branch.
            "AND status IN ('running', 'waiting_on_environment') "
            "AND (id = :r OR finalize_ctx->>'root_run_id' = :r) "
            "ORDER BY created_at DESC"), {"p": project_id, "r": root}).mappings().all()
    except Exception:  # noqa: BLE001 — an unreadable lineage never blocks the work
        logger.debug("lineage_branch_owner_failed", exc_info=True)
        return None
    for r in rows:
        if str(r["id"]) not in exclude:
            return dict(r)
    return None


def refuse_second_owner(owner: Optional[dict]) -> None:
    """Raise BranchOwned when `owner` (lineage_branch_owner) is already on the branch."""
    if not owner:
        return
    pr = f" (PR #{owner['pull_request_number']})" if owner.get("pull_request_number") else ""
    raise BranchOwned(
        f"{owner['id']} “{str(owner.get('title') or '')[:80]}” is already working on this "
        f"branch{pr}. One run owns a pull request at a time: wait for it to finish, then "
        "continue from it.", owner_id=str(owner["id"]))


#: How many lines of the previous attempt's verify output a retry is shown.
PREVIOUS_FAILURE_LINES = 60


def _recorded_failed_gates(connection, run_id: str) -> list[str]:
    """The gates the quality gate recorded as failed for `run_id`; [] when none or unreadable."""
    if connection is None or hasattr(connection, "get_run") or not hasattr(connection, "execute"):
        return []
    try:
        row = connection.execute(
            sql("SELECT gates_failed FROM quality_gates WHERE code_task_run_id = :r "
                "ORDER BY created_at DESC LIMIT 1"), {"r": run_id}).mappings().first()
    except Exception:  # noqa: BLE001 — a missing gate row must never block a retry
        return []
    gates = (row or {}).get("gates_failed") if row else None
    if isinstance(gates, str):
        try:
            gates = json.loads(gates)
        except ValueError:
            gates = None
    return [str(g) for g in gates] if isinstance(gates, list) else []


def previous_failure_block(prev: dict, gates_failed: Optional[list] = None) -> str:
    """THE PREVIOUS ATTEMPT'S FAILURE, TOLD TO THE NEXT ONE — "" when there is nothing to tell.

    A retry's builder was handed the operator's note and the reviewers' summaries, but not what
    actually failed: which gates, and what the verify run printed. It re-ran blind to the one
    piece of evidence the failure message pointed at. The gates come from the quality gate
    (or whichever path recorded them, `_prior_failing_gates`); the output is the tail of
    state.last_verify_output, redacted — credentials must not travel into a prompt.
    """
    from .redaction import redact_secrets

    state = prev.get("state") or {}
    fctx = prev.get("finalize_ctx") or {}
    gates = [str(g) for g in (gates_failed or []) if str(g).strip()] \
        or _prior_failing_gates(fctx, state)
    verify_output = str(state.get("last_verify_output") or "")
    tail_lines = verify_output.rstrip().splitlines()
    tail = redact_secrets("\n".join(tail_lines[-PREVIOUS_FAILURE_LINES:])).strip()
    if not gates and not tail:
        return ""
    parts = ["## What failed last time (previous attempt)"]
    if gates:
        parts.append("Gates failed: " + ", ".join(gates))
    # STRUCTURED FIRST (BOSSAPP-960): the failing tests and their assertions, parsed from the
    # whole verify output — not only its last 60 lines, where a long traceback routinely pushed
    # the FAILED summary out of view. The raw tail stays below for context.
    from .repair_findings import find as _find_findings, render as _render_findings

    structured = _render_findings(_find_findings(verify_output))
    if structured:
        parts.append("Findings (fix these, each where it points):\n"
                     + redact_secrets(structured))
    if tail:
        parts.append(f"Last {min(len(tail_lines), PREVIOUS_FAILURE_LINES)} lines of the "
                     f"verify output:\n```\n{tail}\n```")
    return "\n".join(parts)


def attempt_kept_work(run: Optional[dict]) -> bool:
    """Whether this attempt left CODE a retry can build onto: files saved on the run (its saved
    workspace, a gate-blocked diff, a held delivery), a push recorded to the lineage branch
    (`work_branch`), a pull request, or a completed build.

    WORK IS FILES, NOT MILESTONES. A completed stage or an approved design used to count, and a
    template build checkpoints nothing (its pushes wait for its gates): crun_ced396a4 had a
    design and four completed stages, kept no file, and its Retry (crun_3933d79d) was told "the
    previous attempt's code is ALREADY PRESENT" on a tree holding none of it."""
    from .build_files import BuildFilesUnavailable
    from .governed_code_task_service import saved_workspace_files

    if run is None:
        return False
    fc = run.get("finalize_ctx") or {}
    try:
        saved = bool(saved_workspace_files(run))
    except BuildFilesUnavailable:
        saved = True      # sealed files exist; they just cannot be opened right now
    return bool(run.get("status") == "completed" or run.get("pull_request_url")
                or fc.get("work_branch") or saved
                # A finished build whose push failed holds its files for redelivery.
                or fc.get("pending_delivery")
                # Before stage commits were recorded: a micro-VM build commits each stage to the
                # branch, unless a template held its pushes.
                or (fc.get("execution_substrate") == "microvm" and fc.get("completed_stages")
                    and not fc.get("template_hold")))


def lineage_kept_work(engine, prev: Optional[dict], run_id: str) -> bool:
    """Whether any attempt of this lineage (back to its root, or to a completed attempt) kept work
    a retry can build onto (`attempt_kept_work`). False: a retry has nothing to repair, and is a
    full build of the same brief."""
    node, node_id = prev, run_id
    for _ in range(12):
        if node is None:
            return False
        if attempt_kept_work(node):
            return True
        node_id = str((node.get("finalize_ctx") or {}).get("parent_run_id") or "")
        if not node_id:
            return False
        with _transaction(engine) as c:
            node = load_code_task_run(c, node_id)
    return True


def resumable_implement_session(load, *, run_id: str, state: dict, seed_from: str,
                                seeded: bool) -> Optional[dict]:
    """The implement session a retry child may RESUME instead of cold-starting (BOSSAPP-1001).

    The session must match the TREE the child starts from: a seeded child starts from
    `seed_from`'s saved workspace, so it carries that attempt's session; an unseeded repair
    builds onto the lineage branch, which holds the newest attempt's work — `run_id`'s own.
    Only a native engine session is worth carrying: a BOSS-issued fallback id names a
    process-local ledger entry the child's worker does not hold (`impl_session.native` False).
    The child still re-checks role, engine, model and capability at the moment it runs
    (governed_code_task_service.carried_implement_session); this is the carry, not the decision.

    Returns ``{"session_id", "engine", "model", "from_run"}`` or None (cold start, as today)."""
    src = seed_from if seeded else run_id
    src_state = state if src == run_id else ((load(src) or {}).get("state") or {})
    rec = src_state.get("impl_session") if isinstance(src_state, dict) else None
    if not isinstance(rec, dict) or rec.get("native") is False:
        return None
    sid = str(rec.get("session_id") or "").strip()
    if not sid:
        return None
    return {"session_id": sid, "engine": str(rec.get("engine") or ""),
            "model": str(rec.get("model") or ""), "from_run": src}


#: How many times BOSS itself retries a held delivery before it is a person's to retry.
AUTO_DELIVERY_RETRIES = 2


def redeliver_code_task(engine, settings: Settings, run_id: str, *, automatic: bool = False) -> dict:
    """Deliver a finished, gated build whose push / pull request failed: push the kept files to
    the lineage branch and open the pull request, from `finalize_ctx.pending_delivery`. The same
    run completes; nothing is re-planned, re-tested, re-built or re-reviewed. `automatic`: BOSS
    asked, so the person's grant for the build must still cover it (RetryNeedsPerson if not)."""
    from ..schemas import FileChange

    with _transaction(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        raise ValueError(f"code task run not found: {run_id}")
    fctx = run.get("finalize_ctx") or {}
    held = fctx.get("pending_delivery") or {}
    if run.get("pull_request_url"):
        return {"status": "completed", "run_id": run_id, "delivery_only": True,
                "pull_request_url": run["pull_request_url"], "already_open": True}
    if not held.get("files"):
        raise ValueError("nothing kept to deliver: retry the build instead.")
    if automatic:
        from boss_engine.identity import consent as _consent
        from boss_engine.identity import runs as _identity_runs

        spec = run.get("spec") or {}
        with _transaction(engine) as c:
            carried = _consent.carry_retry_authority(
                c, parent_run_id=run_id, new_run_id="delivery", project_id=run["project_id"],
                role_keys=[_identity_runs.resolved_builder({"role_key": spec.get("role_key")}, fctx)],
                permissions=_consent.code_task_permissions(
                    _consent_repos(spec.get("owner"), spec.get("repo"), spec.get("repo_host")),
                    spec.get("repo_host")),
                repos=_consent_repos(spec.get("owner"), spec.get("repo"), spec.get("repo_host")),
                by_boss=True, workflow_run_id=str(fctx.get("workflow_run_id") or "") or None)
        if carried is None:
            raise RetryNeedsPerson(
                "BOSS did not retry this delivery by itself: no person's grant covers it any "
                "more. Press Retry to push and open the pull request.")
        with _transaction(engine) as c:
            tried = c.execute(sql(
                "SELECT count(*) FROM events WHERE entity_id = :r AND event_type = "
                "'code_task.delivery_retried' AND data->>'automatic' = 'true'"), {"r": run_id}).scalar()
        if int(tried or 0) >= AUTO_DELIVERY_RETRIES:
            # The same run is retried in place, so no lineage count bounds it: this does.
            raise RetryNeedsPerson(
                f"BOSS already retried this delivery {tried} times by itself and GitHub still "
                "refused it. Press Retry to push and open the pull request.")
    files = [FileChange(path=f["path"], content=f["content"]) for f in held["files"]]
    ports = _engine_ports()
    sf = SoftwareFactoryService(settings, ports=ports)
    project_id = run["project_id"]
    with _transaction(engine) as c:
        reservation = ports.budget.reserve(
            c, project_id, category="code_task",
            amount_usd_micros=_build_budget.reservation_estimate(
                c, settings, project_id, _build_budget.DELIVERY_ESTIMATE_USD_MICROS),
            reason=f"deliver {run_id[:12]}: push and pull request only", expires_in_minutes=15)
        _build_budget.bind(c, run_id, None)
        _set_phase(c, run_id, "opening_pr")
        from . import gate_truth as _gate_truth

        emit_event(c, project_id, "code_task.delivery_retried", "boss", "code_task_run", run_id,
                   {"files": len(files), "automatic": automatic,
                    "why": ("the build " + (_gate_truth.passed_words(run) or "finished its gates")
                            + "; only the push and the pull request run")})
        pr_base = _build_base.pr_base_for_run(c, run, getattr(sf, "github", None))
    proposal = sf.propose_pull_request(
        None, project_id, run.get("task_id"), reservation_id=reservation.get("reservation_id"),
        dedupe_key=f"code:task:{run_id}", title=run["title"],
        branch_name=held.get("branch") or f"boss/code/{fctx.get('root_run_id') or run_id}",
        summary=str(held.get("summary") or ""), files=files,
        created_by_job_id=fctx.get("created_by_job_id"),
        quality_gate_id=held.get("quality_gate_id"), run_id=run_id,
        pr_base=pr_base, db_engine=engine)
    status = proposal.get("status")
    if status not in ("created", "succeeded") and not (
            status == "reused" and proposal.get("pull_request_url")):
        from .governed_code_task_service import delivery_failure_words

        words = delivery_failure_words(str(proposal.get("message") or proposal.get("error") or status))
        with _transaction(engine) as c:
            _set_phase(c, run_id, "done")
            c.execute(sql("UPDATE code_task_runs SET error=:e, updated_at=now() WHERE id=:id"),
                      {"e": words, "id": run_id})
        return {"status": "failed", "run_id": run_id, "delivery_only": True, "error": words}
    with _transaction(engine) as c:
        c.execute(sql(
            "UPDATE code_task_runs SET status='completed', phase='done', pull_request_url=:u, "
            "pull_request_number=:n, decision_id=:d, error=NULL, updated_at=now(), "
            "finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) - 'pending_delivery' WHERE id=:id"),
            {"u": proposal.get("pull_request_url"), "n": proposal.get("pull_request_number"),
             "d": proposal.get("decision_id"), "id": run_id})
        emit_event(c, project_id, "code_task.pr_opened", "boss", "code_task_run", run_id,
                   {"pull_request_url": proposal.get("pull_request_url"),
                    "decision_id": proposal.get("decision_id"),
                    "quality_gate_id": held.get("quality_gate_id"), "delivery_only": True})
    return {"status": "completed", "run_id": run_id, "delivery_only": True,
            "pull_request_url": proposal.get("pull_request_url"),
            "pull_request_number": proposal.get("pull_request_number"),
            "decision_id": proposal.get("decision_id")}


LINEAGE_ATTEMPT_CEILING = 3  # matches shepherd_service.SHEPHERD_MAX_LINEAGE_ATTEMPTS


def _running_boss_commit() -> str:
    from . import step_recovery

    return step_recovery.boss_build()


def _breaker_bypass_state(fctx_prev: dict, current_commit: str) -> tuple[bool, dict[str, int]]:
    """Allow one infra-breaker bypass per lineage per BOSS version, or whenever the running
    BOSS commit differs from the commit that recorded the last infra failure."""
    raw_bypasses = fctx_prev.get("infra_breaker_bypasses") if isinstance(fctx_prev, Mapping) else None
    bypasses: dict[str, int] = {}
    if isinstance(raw_bypasses, Mapping):
        for k, v in raw_bypasses.items():
            try:
                bypasses[str(k)] = 0 if isinstance(v, bool) or v is None else int(v)
            except (TypeError, ValueError, OverflowError):
                bypasses[str(k)] = 0
    last_commit = (
        str(fctx_prev.get("infra_boss_commit") or "").strip()
        if isinstance(fctx_prev, Mapping)
        else ""
    )
    version_changed = bool(last_commit) and last_commit != current_commit
    once_this_version = bypasses.get(current_commit, 0) < 1
    return (version_changed or once_this_version), bypasses


def _within_auto_retry_budget(settings, fctx_prev: dict, automatic: bool) -> bool:
    """BOSS's own platform retry inside its bound (build_auto_retries): the caller
    (_retry_after_infra_failure) already caps the lineage's automatic retries, so the breaker
    below does not refuse the second of them as a "blind" one."""
    if not automatic:
        return False
    from .governed_code_task_service import _auto_retry_limits, auto_retries_made

    return auto_retries_made(fctx_prev) < _auto_retry_limits(settings)[0]


def retry_code_task(
    engine, settings: Settings, jobs, run_id: str, *, fix_note: str = "",
    profile: Optional[str] = None, repair_retries: Optional[int] = None,
    allow_test_retirement: bool = False, job_priority: Optional[int] = None,
    attempt_ceiling: Optional[int] = None, workflow_version_id: str = "",
    title: Optional[str] = None, automatic: bool = False, by_person: bool = False,
    change_request: Optional[dict] = None,
    recheck: bool = False,
    recheck_bar: Optional[str] = None,
    platform_retry: bool = False,
    after_update: bool = False,
    auto_retry_attempt: Optional[int] = None,
    run_after_seconds: int = 0,
    continue_as_new: bool = False,
    fix_queue: Optional[dict] = None,
    stage_budget_minutes: Optional[float] = None,
) -> dict:
    """Resume a failed/blocked code task as a NEW attempt in the same lineage — carrying the prior
    attempt's findings forward as explicit feedback so the agent fixes the identified issues instead
    of regenerating blind. History is preserved: each attempt links to its parent + root run, and
    accumulates the findings it must address.

    `automatic=True`: BOSS ITSELF decided to retry (the one-shot infra retry, the shepherd, an
    autonomous review-repair), not a person. Such a retry
    * runs under the grant the person gave the failed build — same person, same run, never wider
      (identity.consent.carry_retry_authority(by_boss=True)) — or is not started at all;
    * never retries a build that failed before this BOSS started (an upgrade or a restart in
      between): that build is a person's to restart.
    Either refusal raises RetryNeedsPerson, writes nothing, and leaves the build failed with Retry.

    `by_person=True`: a PERSON pressed Retry (a workflow step's Retry, the code task's own).
    That is the explicit "I know, proceed" the infra circuit breaker below waits for, exactly as
    a fix note is: northgate-gateway's build died twice on a BOSS bug fixed since, the person
    retried the step, and the breaker refused it for want of a note — so the step started
    nothing and was dead-lettered (wfr_b4dbf0868f224963b793, 2026-11-16).

    `platform_retry=True` (with automatic): BOSS's bounded retry of a build that died of BOSS's
    own platform error (_retry_after_infra_failure). It is already capped there
    (build_auto_retries), so the infra circuit breaker lets it through within that cap.

    `after_update=True` (with automatic): BOSS restarting, once, a build that a BOSS bug stopped
    before BOSS was UPDATED (build_restart_recovery): it ran older code, so the "failed before
    BOSS last started" refusal does not apply to it."""
    with _transaction(engine) as c:
        prev = load_code_task_run(c, run_id)
        prev_gates_failed = _recorded_failed_gates(c, run_id) if prev is not None else []
        # THE RESTART GUARD IS FOR BUILDS THAT DIED. A build that COMPLETED (it opened its pull
        # request) did not die before a restart: BOSS starting a NEW repair attempt of it — a
        # merge conflict handed to its builder, with the conflict note — is not a blind re-run
        # of crashed work (northgate-gateway #9, crun_2bc5ad4b…, refused 2026-11-21 17:45).
        failed_at = (_failed_at(c, run_id)
                     if (prev is not None and automatic
                         and str(prev.get("status") or "") != "completed") else None)
    if prev is None:
        raise ValueError(f"code task run not found: {run_id}")
    if (automatic and not after_update and failed_at is not None
            and failed_at < PROCESS_STARTED_AT):
        raise RetryNeedsPerson(
            "BOSS did not retry this build by itself: it failed before BOSS last started "
            "(an upgrade or a restart), and a build that died before a restart is only run "
            "again when a person asks. Press Retry to run it again.")
    if (prev.get("finalize_ctx") or {}).get("pending_delivery") and not prev.get("pull_request_url"):
        # ONLY THE DELIVERY FAILED (governed_code_task_service.hold_delivery): retry exactly
        # that — the push and the pull request — never the design, tests, build or review.
        return redeliver_code_task(engine, settings, run_id, automatic=automatic)
    if is_simulated_run(prev):
        raise ValueError(
            "cannot retry a simulated fixture run; create a real code-task instead"
        )
    spec = prev.get("spec") or {}
    state = prev.get("state") or {}
    fctx_prev = prev.get("finalize_ctx") or {}
    # A RETRY OF A RE-CHECK IS A RE-CHECK (#168 review M2): it never turns into a coding attempt.
    recheck = recheck or bool(fctx_prev.get("recheck_only"))
    if recheck and not str(fix_note or "").strip():
        from .change_recheck import NOTE as _RECHECK_NOTE

        fix_note = _RECHECK_NOTE
    attempt = int(fctx_prev.get("attempt", 1)) + 1
    root = fctx_prev.get("root_run_id") or run_id
    refuse_finished_retry(prev, fix_note)
    # ONE OWNER PER PULL REQUEST (lineage_branch_owner): never a second run on the branch.
    with _transaction(engine) as c:
        refuse_second_owner(lineage_branch_owner(c, prev["project_id"], root,
                                                 exclude=(run_id,)))

    # ONE CAP PER LINEAGE (lineage_cap, ENT-REC-52): BOSS's own attempts at a lineage — its
    # repairs, follow-ups, CI repairs, a recovery agent's repair build — stop at CAP, and the
    # next one is a person's. A platform retry (BOSS's own error) and a re-check attempt no
    # code and keep their own bounds.
    if automatic and not platform_retry and not recheck:
        with _transaction(engine) as c:
            # At the cause this build stopped on, against its window's cap.
            _made, _cap = _lineage_cap.standing(c, run_id)
        if _made >= _cap:
            raise RetryNeedsPerson(
                f"{_lineage_cap.words(_made)}. {_lineage_cap.NEXT_STEP}.")

    # ---- Failure-loop guardrails (release blocker fix) -----------------------------------
    # An `infra` failure is NOT the task's fault, so re-running the same task on the same
    # broken substrate is a blind loop. Two mechanisms:
    #   1. Substrate fallback: previous attempt died `infra` on the micro-VM substrate ->
    #      this attempt runs the working stages on the LOCAL substrate (degraded mode, flagged).
    #   2. Circuit breaker: already on local and still failing `infra` repeatedly -> refuse the
    #      blind retry with a diagnosis instead of burning another expensive attempt.
    # A CEILING THE CALLER CANNOT TALK ITS WAY PAST.
    #
    # The `not fix_note` escape below exists so a HUMAN can say "I know, proceed". The shepherd
    # passes fix_note on every single retry, so for automated repair that condition is always
    # False and the breaker under it can never fire. Worse, the ledger that is supposed to stop
    # a remedy repeating keys on `task_ref` — and a retry mints a NEW run id, so each child
    # starts with an empty ledger. Bounded per instance, unbounded per lineage; at $4-15 a link.
    #
    # `attempt` is carried in finalize_ctx across the whole lineage and cannot be reset by
    # minting a new run, which is exactly why the bound belongs on it.
    # CONTINUE AS A NEW BUILD ON THIS BRANCH: the ceiling counts attempts since the lineage's
    # last continuation (`ceiling_base`), so a PERSON who reads the history and continues gets a
    # fresh window on the same branch, PR and history — BOSS's own retries never can.
    _ceiling_base = (attempt - 1) if (continue_as_new and not automatic) \
        else int(fctx_prev.get(CEILING_BASE_KEY) or 0)
    if attempt_ceiling is not None and attempt - _ceiling_base > attempt_ceiling:
        raise RetryCeilingReached(
            f"retry ceiling reached: this lineage (root {root}) has already made "
            f"{attempt - 1} attempts and the caller's ceiling is {attempt_ceiling}. "
            f"Last error: {str(prev.get('error') or 'none recorded')[:200]!r}. "
            "Repeating it will not change the outcome — diagnose the cause, or continue it "
            "as a new build on this branch (its history carried over).",
            run_id=run_id, root=root, attempts=attempt - 1)

    prev_infra = (fctx_prev.get("failure_class") == "infra")
    prev_substrate = (fctx_prev.get("execution_substrate") or "").lower()
    substrate_override = spec.get("substrate")
    substrate_fallback_note = ""
    current_commit = _running_boss_commit()
    bypass_allowed, next_bypasses = _breaker_bypass_state(fctx_prev, current_commit)
    auto_budget_ok = bool(platform_retry and _within_auto_retry_budget(settings, fctx_prev, automatic))
    if prev_infra and prev_substrate == "microvm":
        substrate_override = "local"
        substrate_fallback_note = (
            "NOTE: the previous attempt failed with an infrastructure error on the micro-VM "
            "substrate; this attempt runs on the local substrate (degraded mode).")
    elif prev_infra and prev_substrate == "local_subprocess" and attempt >= 3 and not auto_budget_ok:
        wants_bypass = bool(fix_note or (by_person and not automatic))
        if (not fix_note and not (by_person and not automatic)) or not bypass_allowed:
            why_refused = (
                f"already bypassed once on BOSS build {current_commit} without a BOSS update"
                if wants_bypass and not bypass_allowed
                else "fix the platform issue (see the error above), then press Retry or retry with a note"
            )
            raise ValueError(
                f"circuit breaker: {attempt - 1} attempts in this lineage have failed with "
                f"infrastructure errors (last: {str(prev.get('error') or '')[:200]!r}) and the run is "
                f"already on the local substrate. A blind retry will fail the same way — {why_refused}.")
        next_bypasses[current_commit] = int(next_bypasses.get(current_commit) or 0) + 1

    work_branch = f"boss/code/{root}"
    pr_url = prev.get("pull_request_url")

    # Retry admission creates local work only. Refreshing the remote PR branch here
    # would write before the child job, reservation and governed provider boundary.
    # Reuse the lineage branch as recorded; do not promise that its base is current.

    # Prior adversarial findings — only meaningful when the previous attempt did NOT
    # complete (a completed attempt's reviews passed; carrying them as "findings" would
    # be misleading — for a completed task the operator's feedback drives the iteration).
    findings = []
    if prev.get("status") != "completed":
        if prev.get("error"):
            findings.append(f"Outcome of previous attempt: {prev['error']}")
        for label, key in (("Security review", "security_summary"),
                           ("Code review", "review_summary"),
                           ("Consistency review", "consistency_summary")):
            if state.get(key):
                findings.append(f"## {label} findings (previous attempt)\n{state[key]}")
        failure = previous_failure_block(prev, prev_gates_failed)
        if failure:
            findings.append(failure)

    # The KEY context is that the prior attempt's code is ALREADY in the working tree
    # (the governed run clones the iteration branch) — so the model iterates on real
    # code instead of regenerating from scratch. Feedback drives WHAT to change.
    fb = [
        f"You are ITERATING on this task (attempt {attempt}). The previous attempt's code is "
        f"ALREADY PRESENT in your working tree on branch `{work_branch}`"
        + (f" (open PR: {pr_url})" if pr_url else "")
        + ". DO NOT rebuild from scratch — modify the existing code to address the feedback below "
        "and preserve everything that already works."
    ]
    # A LONG FIX LIST IS SPLIT INTO ROUNDS (fix_rounds): this attempt gets round 1's items,
    # the queue rides on it, and the pipeline starts the next round when it finishes.
    from . import build_coverage as _build_coverage
    from . import fix_rounds as _fix_rounds
    from . import guidance_carry as _guidance
    from . import test_streak as _test_streak

    _queue = dict(fix_queue) if isinstance(fix_queue, dict) else None
    _prev_queue = fctx_prev.get(_fix_rounds.KEY)
    if (_queue is None and isinstance(_prev_queue, dict) and not _prev_queue.get("finished")
            and not recheck and not (fix_note and not automatic)):
        # A ROUND THAT DID NOT FINISH IS RETRIED AS THAT ROUND: its items, not "agent timed out".
        _queue = dict(_prev_queue)
        fix_note = (_fix_rounds.note_for(_queue)
                    + (f"\n\n{fix_note}" if str(fix_note or "").strip() else ""))
    if _queue is None and fix_note and not automatic and not recheck:
        _queue = _fix_rounds.plan(fix_note, stage_budget_minutes
                                  or getattr(settings, "build_implement_budget_minutes", None))
        if _queue is not None:
            fix_note = _fix_rounds.note_for(_queue)
    # THE OPERATOR'S GUIDANCE FOLLOWS THE LINEAGE (guidance_carry, G28): an automatic attempt
    # (a timeout retry, a repair, a CI repair) carries what a person asked for, never only its
    # own error; a person's new note joins it as the latest entry.
    _in_force = _guidance.in_force(fctx_prev, parent_run_id=run_id)
    _carried_block = _guidance.block(_in_force, exclude_text=fix_note) if (
        automatic or _queue is not None) else ""
    if fix_note and not automatic:
        _in_force = _guidance.add(_in_force, _guidance.entry(
            fix_note if _queue is None else (_queue.get("preamble") or "") + "\n"
            + "\n".join(f"{i['n']}. {i['text']}" for i in _queue.get("items") or []),
            source="fix_note", run_id=run_id))
    # A TEST GATE RED ROUND AFTER ROUND GETS A DIAGNOSIS (test_streak), not another blind retry.
    def _load_for_streak(rid: str):
        with _transaction(engine) as c:
            return load_code_task_run(c, rid)

    try:
        _streak_gate, _streak_n = _test_streak.streak(_load_for_streak, run_id, prev)
    except Exception:  # noqa: BLE001 — a streak that cannot be read never blocks a retry
        logger.debug("test streak unreadable", exc_info=True)
        _streak_gate, _streak_n = None, 0
    if automatic and not recheck and _streak_gate and _streak_n >= _test_streak.STOP_AT:
        raise RetryNeedsPerson(
            f"`{_streak_gate}` has failed {_streak_n} attempts in a row, a diagnosis round "
            "included, so BOSS stops retrying it by itself. Read the diagnosis on the last "
            "attempt, then retry with a note saying which side is wrong (the test or the code).")
    _diagnose = bool(_streak_gate and _streak_n >= _test_streak.DIAGNOSE_AT and not recheck)
    if _diagnose:
        fb.append(_test_streak.diagnosis_brief(_streak_gate, _streak_n))
    # FILES A PERSON SAID TO REMOVE ARE REMOVED, AS STATED (build_coverage, G27).
    _removals = list(fctx_prev.get(_build_coverage.REMOVALS_KEY) or [])
    if fix_note and not automatic:
        for _r in _build_coverage.removal_targets(fix_note):
            if _r not in _removals:
                _removals.append(_r)
    if _carried_block:
        fb.append(_carried_block)
    if fix_note:
        fb.append(f"## Feedback to address (from the operator)\n{fix_note}")
    if _removals:
        fb.append(_build_coverage.removal_rule(_removals))
    if findings:
        fb.append("\n\n".join(findings))
    if not fix_note and not findings:
        fb.append("(No specific feedback was provided — review the code for correctness, fix any "
                  "bugs, and improve robustness.)")
    feedback_block = "\n\n".join(fb)

    # Keep the prompt bounded across repeated iterations: strip the deployability note
    # and any prior ITERATION-FEEDBACK block, then re-append the latest. Full history is
    # retained in finalize_ctx.feedback_history, and the prior CODE lives on the branch.
    base_instr = (spec.get("instructions") or "")
    base_instr = base_instr.split("\n\n=== ITERATION FEEDBACK")[0]
    base_instr = base_instr.split(_DEPLOYABILITY_NOTE)[0]
    augmented = f"{base_instr}\n\n=== ITERATION FEEDBACK (attempt {attempt}) ===\n{feedback_block}"

    if not str(title or "").strip():
        base_title = (prev.get("title") or "Code task").split(" · retry")[0]
        title = f"{base_title} · retry {attempt - 1}"
    title = str(title)[:160]

    # CONTINUE FROM THE FAILED ATTEMPT'S WORKSPACE when it saved one (a held template build
    # pushes nothing, so the branch cannot carry it): the child seeds its sandbox from it and
    # goes straight to repair (governed_code_task_service.saved_workspace_files).
    from .governed_code_task_service import layered_workspace_files, saved_workspace_files

    # WHICH SAVED WORKSPACE TO CONTINUE FROM. The newest attempt in the lineage whose kept
    # files still hold the app, i.e. at least half of the fullest recent attempt's. An attempt
    # refused before it ran saved nothing (crun_3f3d6b5a); one whose agent moved the app into a
    # copy folder kept almost nothing once copies are filtered (crun_953d5879: 5 files after
    # crun_cb6e15f4's 75). Either is skipped instead of rebuilding or repairing a husk.
    seed_files, seed_from = 0, run_id
    # A RE-CHECK (change_recheck) judges the BRANCH HEAD, never a saved workspace.
    if prev.get("status") != "completed" and not recheck:
        # (id, whole-tree files, how far it got) newest first. HOW FAR: tests passed, then the
        # fewest failing gates. A retry continues from the attempt that got FURTHEST, newest
        # breaking ties: crun_053f2098 seeded from a just-cancelled sibling of the older attempt
        # instead of crun_fe2dbbc8 (tests green, one gate left).
        window: list[tuple[str, int, tuple]] = []
        node, node_id, age = prev, run_id, 0
        for _ in range(12):
            if node is None or node.get("status") == "completed":
                break

            def _ld(rid: str):
                with _transaction(engine) as c:
                    return load_code_task_run(c, rid)
            st = node.get("state") or {}
            fctx_n = node.get("finalize_ctx") or {}
            failing = fctx_n.get("failing_gates")
            reached = (1 if st.get("tests_passed") is True else 0,
                       -(len(failing) if isinstance(failing, list) else 99), -age)
            window.append((node_id, len(layered_workspace_files(_ld, node)), reached))
            node_id = str(fctx_n.get("parent_run_id") or "")
            age += 1
            if not node_id:
                break
            node = _ld(node_id)
        fullest = max((n for _, n, _r in window), default=0)
        whole = [(rid, n, r) for rid, n, r in window if n and n * 2 >= fullest]
        if whole:
            rid, n, _r = max(whole, key=lambda w: w[2])
            seed_files, seed_from = n, rid
    # NOTHING TO REPAIR: every earlier attempt stopped before producing anything (crun_2f76585e
    # died at the clone, 1.1 min in). The retry is then a FRESH build of the same brief — the
    # same app folder, the same criteria — not a repair: telling it "the previous attempt's code
    # is ALREADY PRESENT" and holding it to "the app's existing tests" sent crun_37f4ccef to treat
    # other apps' suites at the repo root as its own.
    # NEVER REPAIR AN EMPTY TREE: a lineage that kept no FILES (lineage_kept_work) is rebuilt in
    # full, whatever stages or design it reached — nothing of its code exists to repair.
    fresh = (prev.get("status") != "completed" and not seed_files and not pr_url
             and not recheck and not lineage_kept_work(engine, prev, run_id))
    if fresh:
        why = str(prev.get("error") or "it stopped before producing anything").strip()
        augmented = (f"{base_instr}\n\n=== ITERATION FEEDBACK (attempt {attempt}) ===\n"
                     "This is a FRESH build of the brief above: the previous attempt kept no "
                     f"work to continue from (its outcome: {why[:300]}), so none of its code "
                     "exists in your tree. Build it as the brief says, in the place the brief "
                     "names, and avoid what stopped the previous attempt."
                     + (f"\n\n{_carried_block}" if _carried_block else "")
                     + (f"\n\n## Note from the operator\n{fix_note}" if fix_note else "")
                     + (f"\n\n{_build_coverage.removal_rule(_removals)}" if _removals else ""))
    history = list(fctx_prev.get("feedback_history") or [])
    history.append({
        "attempt": attempt, "parent_run_id": run_id, "prev_status": prev.get("status"),
        "fix_note": fix_note or "", "at": datetime.now(timezone.utc).isoformat(),
        "by": "boss" if automatic else "operator",
        **({"substrate_fallback": substrate_fallback_note} if substrate_fallback_note else {}),
    })

    # THE PARENT'S IMPLEMENT SESSION FOLLOWS THE WORK (BOSSAPP-1001): a repair/CI-repair/retry
    # child resumes it for its repair pass instead of cold-starting a fresh CLI session onto the
    # same tree. A fresh build carries none — there is no work of this lineage to continue.
    def _load_attempt(rid: str) -> Optional[dict]:
        with _transaction(engine) as c:
            return load_code_task_run(c, rid)

    resume_impl = (None if fresh else resumable_implement_session(
        _load_attempt, run_id=run_id, state=state, seed_from=seed_from,
        seeded=bool(seed_files)))

    started: dict = {}
    with _transaction(engine) as c:
        new_id = start_code_task(
            c, project_id=prev["project_id"], task_id=prev.get("task_id"), title=title,
            instructions=augmented, supersedes=run_id,
            # AN OPERATOR'S CHANGE TO A WORKING APP (a quick change: the note says what to
            # change) is held to the app's existing tests, as every other change path is —
            # enforced here so no client can drop it. A blind retry keeps its own criteria.
            acceptance_criteria=(with_existing_tests_criterion(spec.get("acceptance_criteria"))
                                 if str(fix_note or "").strip() and not fresh
                                 else spec.get("acceptance_criteria") or []),
            test_commands=spec.get("test_commands") or [],
            owner=spec.get("owner") or settings.target_github_owner,
            repo=spec.get("repo") or settings.target_github_repo,
            base_branch=spec.get("base_branch") or None,
            role_key=spec.get("role_key"),
            finalize_ctx={"parent_run_id": run_id, "root_run_id": root, "attempt": attempt,
                          **({"infra_breaker_bypasses": next_bypasses} if next_bypasses else {}),
                          # WHO STARTED THIS ATTEMPT (lineage_cap): BOSS's own attempts share
                          # one cap per lineage; a person's Retry starts a new window.
                          _lineage_cap.STARTED_BY: _lineage_cap.started_by(
                              automatic=automatic, by_person=by_person,
                              platform_retry=platform_retry),
                          # A VERIFIED PERSON'S repair budget is their window's cap (clamped);
                          # any other caller's figure never moves it.
                          **({_lineage_cap.PERSON_BUDGET: _budget}
                             if (_budget := _lineage_cap.person_budget(
                                 repair_retries, person=bool(by_person and not automatic)))
                             is not None else {}),
                          **({key: fctx_prev[key] for key in ("local_review_of_push",
                              "local_change_branch", "local_change_set_id") if key in fctx_prev}
                             if fctx_prev.get("local_review_of_push") and not fix_note else {}),
                          # WHICH AUTOMATIC PLATFORM RETRY THIS IS, written WITH the row — never
                          # after the job is queued (a fast-failing attempt read it as 0).
                          **({"auto_infra_retry": int(auto_retry_attempt)}
                             if auto_retry_attempt else {}),
                          # RE-CHECK THIS CHANGE (change_recheck): every gate on the branch
                          # head, no code written, no repair round.
                          **({"recheck_only": True, "recheck_of": run_id} if recheck else {}),
                          # A re-check AT THE PRODUCTION BAR (change_recheck._bar_asked): raises
                          # this run's bar so every review seat sits (governed _bar_for_run).
                          **({"recheck_bar": recheck_bar} if recheck and recheck_bar else {}),
                          # A fresh build of the same brief, not a repair (see `fresh` above).
                          **({"fresh_build": True} if fresh else {}),
                          # AN EXPLICIT CHOICE MAKES THIS A PIECE OF WORK IN ITS OWN RIGHT.
                          # A retry inherits its parent's run; a change the operator chose a
                          # workflow for is a new piece of work following that path.
                          **({"workflow_version_id": workflow_version_id}
                             if workflow_version_id else {}),
                          # THE SAME WORKFLOW RUN ASKED FOR THIS ATTEMPT. Without the link a
                          # repair of a template build lost its template (templates.gate reads
                          # it from the workflow run's input), so the child ran WITHOUT the
                          # template gates, and the application never saw the attempt.
                          **({"workflow_run_id": fctx_prev["workflow_run_id"]}
                             if fctx_prev.get("workflow_run_id") and not workflow_version_id
                             else {}),
                          "feedback_history": history,
                          # What a person asked this lineage for (guidance_carry, G28).
                          **({_guidance.KEY: _in_force} if _in_force else {}),
                          # The fix list's rounds and each item's status (fix_rounds).
                          **({_fix_rounds.KEY: _queue} if _queue is not None else {}),
                          # A diagnosis round of a test gate red N times (test_streak).
                          **({_test_streak.KEY: {"gate": _streak_gate, "streak": _streak_n}}
                             if _diagnose else {}),
                          # Files a person said to remove (build_coverage, G27).
                          **({_build_coverage.REMOVALS_KEY: _removals[:20]} if _removals else {}),
                          # Where the retry ceiling counts from (continue as a new build).
                          **({CEILING_BASE_KEY: _ceiling_base} if _ceiling_base else {}),
                          **({"continued_as_new_from": run_id}
                             if continue_as_new and not automatic else {}),
                          **({"seed_workspace_from": seed_from} if seed_files else {}),
                          # The parent's implement session, for the child's repair pass to
                          # resume (BOSSAPP-1001); re-validated at run time, never a promise.
                          **({"resume_implement_session": resume_impl} if resume_impl else {}),
                          # UNRESOLVED REVIEW COMMENTS FOLLOW THE WORK, NOT THE ATTEMPT.
                          #
                          # Comments are stored per run, and a retry mints a NEW run — so a
                          # comment left on a finished attempt reached nothing, and the run
                          # that would have acted on it started without it. That is the only
                          # moment a person leaves one: they read the PR, they point at a
                          # line, they press retry. Addressed and dismissed comments stay
                          # behind; carrying those forward would re-litigate decisions the
                          # last attempt already made.
                          **({"review_comments": _carry_open_comments(fctx_prev)}
                             if _carry_open_comments(fctx_prev) and not fresh else {}),
                          # Carried across every attempt: a retry is the same outcome, and a
                          # console that loses that shows one app as several.
                          **({"origin": fctx_prev["origin"]} if fctx_prev.get("origin") else {}),
                          # A RETRY OF A FOLLOW-UP IS STILL A FOLLOW-UP. Without the mark the
                          # recursion guard ("a follow-up never spawns its own follow-up") saw a
                          # fresh build: every repair round of a checks-failing follow-up spawned
                          # another, and boss-platform grew chains titled "Follow-up: checks
                          # failing — Follow-up: checks failing — Follow-up: …" (2026-10-28..11-03).
                          **({"is_followup": True} if fctx_prev.get("is_followup") else {}),
                          # THE PERSON'S REQUEST TOO (BOSSAPP-1322): a retry is held to the
                          # same added must-haves (the same id: never added twice).
                          # An extend that carries a person's NEW request (an
                          # increment) holds that one instead.
                          **({"change_request": change_request} if change_request
                             else {"change_request": fctx_prev["change_request"]}
                             if isinstance(fctx_prev.get("change_request"), dict) else {}),
                          # ITS INSTRUCTIONS ARE STILL FINDINGS, NOT A BRIEF (BOSSAPP-1307):
                          # verification_target.app_scope never reads a folder out of them.
                          **({"instructions_are_findings": True}
                             if fctx_prev.get("instructions_are_findings")
                             or fctx_prev.get("deferred_from_run") else {}),
                          # The same BUILDER across every attempt (runs.code_task_builder): the
                          # agent the parent ran as, which the carried grant names.
                          **({"agent": fctx_prev["agent"]} if fctx_prev.get("agent") else {}),
                          # Same app across every attempt; see start_followup_task.
                          "app_id": (fctx_prev.get("app_id") or fctx_prev.get("root_run_id")
                                     or run_id),
                          # A NEW APP STAYS ONE on every attempt (app_scope): its retry is never
                          # stopped by another app's unmerged branch in the repository.
                          **({"new_app": True} if fctx_prev.get("new_app") is True else {}),
                          **({"official": True} if fctx_prev.get("official") else {}),
                          **({"qa_benchmark": dict(fctx_prev["qa_benchmark"])}
                             if isinstance(fctx_prev.get("qa_benchmark"), dict)
                             and fctx_prev.get("qa_benchmark") else {}),
                          # Carry the web-app treatment across retries — else the retry loses
                          # web_app_build, infer_risk_tier re-derives tier 2, and it runs the full
                          # design+write_tests+blocking-review pipeline (wrong for a scaffolded app,
                          # and loops on repair). Keep it a lean advisory web build on every attempt.
                          **({"web_app_build": True} if fctx_prev.get("web_app_build") else {}),
                          # A release fix's retry stays on the fix's own branch (release_scope).
                          **({"release_branch": dict(fctx_prev["release_branch"])}
                             if isinstance(fctx_prev.get("release_branch"), dict) else {}),
                          # RESUME: hand the parent's approved design to the next attempt so it
                          # skips standards+spec+plan+review_plan instead of re-deriving a plan
                          # for a task that has not changed. Guarded on a real plan EXISTING,
                          # not on `plan_ok` — that flag is a "REVISE" substring check and is
                          # false even on runs that shipped clean, so it would disable resume.
                          # A FRESH build carries none of a repair's shortcuts (the design, the
                          # failed gates, the finished stages): it builds the brief in full.
                          # A DESIGN SURVIVES AN INFRA DEATH (G18): a fresh build keeps no code,
                          # but a design finished before the platform failed (an API worker
                          # killed, a dropped connection, a timeout) was never judged, so the
                          # retry continues from it instead of designing again
                          # (carries_design).
                          **({"inherited_design": state["design"]}
                             if carries_design(state.get("design"), fresh=fresh,
                                               prior_error=prev.get("error")) else {}),
                          # RESUME FROM WHERE IT FAILED. Which gates failed says which stages
                          # are actually stale: a run rejected for `code_review_passed` has a
                          # perfectly good test suite sitting on the branch, and re-authoring it
                          # costs a full agent session (measured: 24 turns / 8.6 min) to arrive
                          # at the same tests. Carried as data so the child can skip stages
                          # instead of replaying the pipeline from the top.
                          **({"prior_failing_gates": _prior_failing_gates(fctx_prev, state)}
                             if _prior_failing_gates(fctx_prev, state) and not fresh else {}),
                          # THE ROUTER'S EVIDENCE FOLLOWS THE LINEAGE (model_router.escalation):
                          # tests that failed and gates that blocked in the parent count toward
                          # the child's escalation, so a repair round can move up a tier.
                          **({"route_escalations": (state.get("routing") or {}).get("signals")}
                             if isinstance((state.get("routing") or {}).get("signals"), dict)
                             and (state.get("routing") or {}).get("signals") else {}),
                          # Carry the parent's error so the child can tell a PLATFORM death
                          # (spend cap, timeout) from a code verdict. The former must resume
                          # onto the checkpointed branch, not re-author what already exists.
                          **({"prior_error": str(prev.get("error"))[:400]}
                             if prev.get("error") else {}),
                          # RESUME POINT. Which stages the dead attempt actually finished.
                          # Carried ONLY when the harness died (spend cap, timeout, lease) —
                          # after a real code verdict the stages must re-run, because their
                          # output is what was judged wanting.
                          **({"resume_completed_stages":
                              _resume_stages_after_steer(
                                  list((fctx_prev.get("completed_stages") or [])),
                                  stage_hashes=fctx_prev.get("stage_hashes") or {},
                                  brief_text=augmented,
                                  steer_notes=fctx_prev.get("steer_notes") or [])}
                             if (fctx_prev.get("completed_stages") and not fresh
                                 and _is_system_failure(prev.get("error"))) else {})},
            jobs=jobs, profile=profile or spec.get("profile"),
            # BOSS'S OWN ATTEMPT KEEPS THE LINEAGE'S TIER: its brief now carries the findings,
            # and re-deciding the tier from their wording ("auth", "secret") raised a tier-1
            # change to a plan approval (ENT-REC-52). A person's Retry is decided afresh.
            risk_tier=(_lineage_cap.risk_tier(prev) if automatic else spec.get("risk_tier")),
            model_config=spec.get("model_config"), open_pr=spec.get("open_pr"),
            repair_retries=(repair_retries if isinstance(repair_retries, int)
                            else spec.get("repair_retries")),
            substrate=substrate_override,
            # THE SAME REPOSITORY HOST: a retry of a build on this machine's local repository
            # stays local (it lost `local` and was read as a GitHub repository nothing could
            # clone).
            repo_host=spec.get("repo_host") or None,
            job_priority=job_priority,
            automatic_retry=automatic,
            outcome=started,
            run_after_seconds=run_after_seconds,
        )
        if pr_url and new_id:
            # A NEWER BUILD OF THE CHANGE makes every "Fix these" card of its PR a stale
            # snapshot (change_recheck, BOSSAPP-1328): withdrawn, naming this attempt.
            from .run_decisions import withdraw_fix_cards

            withdraw_fix_cards(c, prev["project_id"], str(pr_url),
                               note=f"Superseded: a newer build of this change ({new_id}) "
                                    "decides what is left to fix.")
        if pr_url:
            emit_event(
                c, prev["project_id"], "code_task.branch_refresh_not_requested",
                "boss", "code_task_run", new_id,
                {"parent_run_id": run_id, "child_run_id": new_id, "branch": work_branch,
                 "why": "Retry admission reused the lineage branch without requesting a provider-side refresh."},
            )
        if allow_test_retirement:
            # Declared on the RUN's spec so the gate can read it. Kept out of start_code_task's
            # signature: this is an exception a caller asks for, not a property of every task.
            c.execute(sql("UPDATE code_task_runs SET spec = COALESCE(spec,'{}'::jsonb) "
                          "|| jsonb_build_object('allow_test_retirement', true) WHERE id=:i"),
                      {"i": new_id})
    return {"status": "queued", "run_id": new_id, "attempt": attempt,
            # False when the same work was already in flight and this returned THAT run: the
            # caller asked for a retry and got the live attempt, not a new one.
            "created": bool(started.get("created", True)),
            "parent_run_id": run_id, "root_run_id": root,
            "continues_from_workspace": seed_files,
            **({"fresh_build": True} if fresh else {}),
            "resume": (f"repairs the previous attempt's saved workspace ({seed_files} files): "
                       "no re-planning, no re-written tests"
                       if seed_files else
                       "a fresh, full build: no attempt of this build kept work to build onto"
                       if fresh else
                       "full pipeline onto the build's branch: the previous attempt saved no "
                       "workspace, its work is on the branch")}


def override_code_task(engine, settings: Settings, jobs, run_id: str, *,
                       waive_gates: list[str], actor: str = "operator", reason: str = "") -> dict:
    """Human gate override: waive the named failed gate(s) and open the PR from the diff that was
    preserved at gate-failure time — NO re-run. Gates the human does NOT waive still block, and the
    opened PR keeps its own merge-gate Decision (this opens, it does not merge)."""
    from ..schemas import FileChange
    with _transaction(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        raise ValueError(f"code task run not found: {run_id}")
    if run.get("pull_request_url"):
        return {"status": "completed", "pull_request_url": run["pull_request_url"], "already_open": True}
    fctx = run.get("finalize_ctx") or {}
    failing = fctx.get("failing_gates") or []
    from .build_files import files_of, unavailable

    kept = files_of(run)
    if unavailable(kept):
        raise ValueError(f"The preserved diff is sealed at rest and cannot be opened right now "
                         f"({unavailable(kept)}). Try again once the run data key service answers.")
    pending = kept.get("pending_diff")
    if not pending:
        raise ValueError("no preserved diff — only runs blocked at 'awaiting_gate_override' can be overridden.")
    waive = list(waive_gates or [])
    if "*" in waive or "all" in waive:
        waive = list(failing)
    from .factory_view import UNWAIVABLE_GATES, UNWAIVABLE_WHY
    unwaivable = [g for g in waive if g in UNWAIVABLE_GATES] + [
        g for g in failing if g in UNWAIVABLE_GATES and g not in waive]
    if unwaivable:
        # A PR for an app that does not start is not a PR anyone can review (factory §4.2.1);
        # a template's failed tests or a committed secret never reach one either (F2 §2.3).
        names = sorted(set(unwaivable))
        raise ValueError("refused: can't be waived: "
                         + "; ".join(UNWAIVABLE_WHY.get(g, g) for g in names)
                         + f" ({', '.join(names)})")
    not_waived = [g for g in failing if g not in waive]
    if not_waived:
        raise ValueError(f"refused: failing gates not waived: {not_waived}. "
                         "Waive them explicitly to proceed (or leave them to keep blocking).")
    waive_gates = waive
    files = [FileChange(path=f["path"], content=f["content"]) for f in pending]
    ports = _engine_ports()
    budget = ports.budget
    sf = SoftwareFactoryService(settings, ports=ports)
    project_id = run["project_id"]
    task_id = run.get("task_id")
    qg = fctx.get("quality_gate_id")
    with _transaction(engine) as c:
        reservation = budget.reserve(c, project_id, category="code_task",
            amount_usd_micros=_build_budget.reservation_estimate(
                c, settings, project_id, _build_budget.DELIVERY_ESTIMATE_USD_MICROS),
            reason=f"gate-override PR {run_id[:12]}", expires_in_minutes=15)
        _build_budget.bind(c, run_id, None)
        _set_phase(c, run_id, "opening_pr")
        # Use the root-run branch so a waived iteration lands on the SAME branch/PR the
        # iteration chain has been accumulating (create_pull_request reuses the open PR).
        root_run = fctx.get("root_run_id") or run_id
        pr_base = _build_base.pr_base_for_run(c, run, getattr(sf, "github", None))
    proposal = sf.propose_pull_request(
        None, project_id, task_id, reservation_id=reservation.get("reservation_id"),
        dedupe_key=f"code:task:{run_id}", title=run["title"],
        branch_name=f"boss/code/{root_run}", settle_run_id=run_id,
        summary=(f"⚠️ GATE OVERRIDE by {actor}: waived {waive_gates} (QualityGate {qg}).\n"
                 f"Reason: {reason or '(none given)'}\n\n{fctx.get('pr_summary', '')}"),
        files=files, created_by_job_id=fctx.get("created_by_job_id"),
        pr_base=pr_base, db_engine=engine)
    status = proposal.get("status")
    # `reused`: this build's PR effect already happened (a prior receipt) — the PR is open.
    if status not in ("created", "succeeded", "reused"):
        # No PR opened: the build is still waiting on the operator's waiver. Leaving it parked
        # at `opening_pr` made it read Blocked with nothing to press (the card was gone).
        with _transaction(engine) as c:
            _set_phase(c, run_id, "awaiting_gate_override")
        # `status` last: the proposal's own status ("failed") used to overwrite "error".
        return {**proposal, "status": "error", "detail": f"PR not created: {status}"}
    with _transaction(engine) as c:
        override_error = f"Gate {qg} OVERRIDDEN by {actor}: waived {waive_gates}."
        if hasattr(c, "save_run"):
            c.save_run(
                run_id,
                {
                    "status": "completed",
                    "phase": "done",
                    "pull_request_url": proposal.get("pull_request_url"),
                    "pull_request_number": proposal.get("pull_request_number"),
                    "decision_id": proposal.get("decision_id"),
                    "error": override_error,
                },
            )
        else:
            c.execute(
                sql(
                    "UPDATE code_task_runs SET status='completed', phase='done', "
                    "pull_request_url=:u, pull_request_number=:n, decision_id=:d, "
                    "error=:e, updated_at=now() WHERE id=:id"
                ),
                {
                    "u": proposal.get("pull_request_url"),
                    "n": proposal.get("pull_request_number"),
                    "d": proposal.get("decision_id"),
                    "e": override_error,
                    "id": run_id,
                },
            )
        if not hasattr(c, "save_run"):
            # Who waived what, so Checks says `Waived by <actor>` (factory spec §4.5.5).
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object('waived', CAST(:w AS JSONB)) WHERE id=:id"),
                {"w": json.dumps({"gates": list(waive_gates), "by": actor, "reason": reason,
                                  "at": datetime.now(timezone.utc).isoformat()}),
                 "id": run_id})
        emit_event(c, project_id, "code_task.gate_overridden", actor, "code_task_run", run_id,
                   {"waived_gates": waive_gates, "reason": reason, "quality_gate_id": qg,
                    "pull_request_url": proposal.get("pull_request_url")})
        # VAG #107 ratchet: a human overriding the gate means the gate was wrong to block —
        # capture the (now-blessed) implementation as a CLEAN corpus item so the verifier is
        # measured against this false-fail forever after. Never let it break the override.
        if not hasattr(c, "save_run"):
            try:
                from .verifier_ratchet import tag_run
                tag_run(c, run_id, label="clean", source="gate_override",
                        files=pending, reason=reason or f"override waived {waive_gates}")
            except Exception:  # noqa: BLE001
                logger.exception("ratchet capture failed for override %s", run_id)
            # AP-P4: the waiver is a miss — a PROPOSED example in the annotation inbox, which a
            # person confirms before it counts (services/evals.capture_gate_waiver; never raises).
            from .evals import capture_gate_waiver
            capture_gate_waiver(c, project_id, run, waived=list(waive_gates), failing=list(failing),
                                actor=actor, reason=reason, quality_gate_id=qg, files=pending)
    return {"status": "completed", "run_id": run_id, "waived_gates": waive_gates,
            "pull_request_url": proposal.get("pull_request_url"),
            "pull_request_number": proposal.get("pull_request_number"),
            "decision_id": proposal.get("decision_id")}


def open_parked_with_checks_failing(engine, settings: Settings, jobs, run_id: str, *,
                                    actor: str = "boss", why: str = "") -> dict:
    """A build PARKED FOR A WAIVER (awaiting_gate_override) opens its pull request with its
    checks failing instead (checks_failing.py, the operator's rule) — from the diff kept when
    its gates failed, no re-run, no waiver: a draft labelled `checks failing`, every failing
    gate and finding listed (security first), its follow-up build queued, and a merge card that
    a person answers with a reason. Nothing is waived: the gates stay failed on the run.

    For a build parked before the rule was on, or whose recovery agent could not close its
    findings (workflow_capability_runner._recover_open_findings). Refused, saying why, when the
    rule cannot open it: a template's gate or a committed secret, a secret only a person can
    set, no kept diff. Returns {"status": "completed", ...} or {"status": "refused", "why"}."""
    from ..schemas import FileChange
    from . import checks_failing as cf
    from .governed_code_task_service import (_spawn_deferred_findings_task,
                                             classify_gate_faults)

    with _transaction(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        return {"status": "refused", "why": f"code task run not found: {run_id}"}
    if str(run.get("phase") or "") != "awaiting_gate_override":
        return {"status": "refused", "why": "the build is not parked for a waiver"}
    fctx = dict(run.get("finalize_ctx") or {})
    evidence = dict(run.get("state") or {})
    failing = [str(g) for g in fctx.get("failing_gates") or [] if g]
    from .build_files import files_of, unavailable

    kept = files_of(run)
    if unavailable(kept):
        return {"status": "refused", "why": f"the preserved diff is sealed and cannot be opened right now "
                f"({unavailable(kept)}); try again once the run data key service answers"}
    pending = kept.get("pending_diff") or []
    # A PARKED BUILD USUALLY HAS ITS PR ALREADY: the exit rescue opened it as `[partial]`
    # (governed_code_task_service._rescue_pr), with an ordinary merge card. That PR is the one
    # this build delivers; its card is told the checks are failing below.
    already = str(run.get("pull_request_url") or "")
    faults = classify_gate_faults(failing=failing, evidence=evidence) if failing else {}
    if not cf.may_open(failing, faults=faults, open_pr=bool(pending or already)):
        return {"status": "refused",
                "why": ("no diff was kept to open a pull request from" if not pending else
                        "a person must act (set a secret) or an applied template's gate failed, "
                        "so no pull request opens past it")}
    details = {}
    if "app_serves" in failing:
        from .preview_service import app_serves_failure_sentence

        details["app_serves"] = app_serves_failure_sentence(evidence.get("app_serves"))[:700]
    record = {**cf.collect(failing, evidence, details=details), "hard": True,
              "quality_gate_id": fctx.get("quality_gate_id"), "from_parked_build": True}
    files = [FileChange(path=f["path"], content=f["content"]) for f in pending]
    ports = _engine_ports()
    budget = ports.budget
    sf = SoftwareFactoryService(settings, ports=ports)
    project_id = run["project_id"]
    task_id = run.get("task_id")
    root_run = fctx.get("root_run_id") or run_id
    branch = f"boss/code/{root_run}"
    if already:
        proposal = {"status": "reused", "pull_request_url": already,
                    "pull_request_number": run.get("pull_request_number"),
                    "decision_id": run.get("decision_id")}
    else:
        with _transaction(engine) as c:
            reservation = budget.reserve(c, project_id, category="code_task",
                amount_usd_micros=_build_budget.reservation_estimate(
                    c, settings, project_id, _build_budget.DELIVERY_ESTIMATE_USD_MICROS),
                reason=f"checks-failing PR {run_id[:12]}", expires_in_minutes=15)
            _build_budget.bind(c, run_id, None)
            _set_phase(c, run_id, "opening_pr")
            pr_base = _build_base.pr_base_for_run(c, run, getattr(sf, "github", None))
        proposal = sf.propose_pull_request(
            None, project_id, task_id, reservation_id=reservation.get("reservation_id"),
            dedupe_key=f"code:task:{run_id}", title=run["title"], branch_name=branch,
            summary=cf.pr_section(record) + str(fctx.get("pr_summary") or ""),
            files=files, created_by_job_id=fctx.get("created_by_job_id"),
            evidence=evidence, quality_gate_id=fctx.get("quality_gate_id"), run_id=run_id,
            checks_failing=record, pr_base=pr_base, db_engine=engine)
    status = proposal.get("status")
    if status not in ("created", "succeeded", "reused") or not proposal.get("pull_request_url"):
        with _transaction(engine) as c:
            _set_phase(c, run_id, "awaiting_gate_override")
        return {"status": "refused", "why": f"the pull request was not opened ({status})",
                "proposal": proposal}
    if status == "reused":
        # The PR (and its merge card) existed before this record: the card is told, so its
        # merge is a person's stated decision like any checks-failing PR's.
        with _transaction(engine) as c:
            proposal["decision_id"] = cf.flag_existing_decision(
                c, project_id, str(proposal.get("pull_request_url") or ""), record,
                decision_id=proposal.get("decision_id"))
        try:
            number = int(proposal.get("pull_request_number") or 0)
            spec = dict(run.get("spec") or {})
            with _transaction(engine) as c:
                sf.bind_project_github(c, project_id, owner=spec.get("owner"),
                                       repo=spec.get("repo"))
            add = getattr(sf.github, "add_labels", None)
            if number and add is not None:
                add(number, [cf.LABEL])
        except Exception:  # noqa: BLE001 — the card, not the label, refuses a silent merge
            logger.info("checks-failing label not added to %s", proposal.get("pull_request_url"))
    with _transaction(engine) as c:
        c.execute(sql(
            "UPDATE code_task_runs SET status='completed', phase='done', pull_request_url=:u, "
            "pull_request_number=:n, decision_id=:d, error=:e, "
            "finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
            "|| jsonb_build_object('checks_failing', CAST(:cf AS JSONB)), "
            "updated_at=now() WHERE id=:id"),
            {"u": proposal.get("pull_request_url"), "n": proposal.get("pull_request_number"),
             "d": proposal.get("decision_id"),
             "e": f"PR open with checks failing: {cf.headline(record)}.",
             "cf": json.dumps(record), "id": run_id})
        emit_event(c, project_id, cf.OPENED_EVENT, actor, "code_task_run", run_id,
                   {"failing_gates": cf.gate_names(record), "security": record.get("security"),
                    "findings": len(record.get("findings") or []),
                    "pull_request_url": proposal.get("pull_request_url"),
                    "from_parked_build": True,
                    "why": why or "the build was parked for a waiver; the rule opens its PR"})
    followup = None
    try:
        from .governed_code_task_service import _already_spawned_followup

        if not fctx.get("is_followup") and not _already_spawned_followup(engine, run_id):
            followup = _spawn_deferred_findings_task(
                engine, settings, jobs, project_id=project_id, task_id=task_id,
                spec=dict(run.get("spec") or {}), base_branch=branch,
                findings=cf.followup_findings(record), parent_run_id=run_id,
                parent_title=run["title"], parent_root=root_run,
                parent_origin=fctx.get("origin"), checks_failing=record,
                # The workflow run it belongs to, as the gate path passes it: the follow-up is
                # listed (and its merge approval shown) on that run, not as work of its own.
                parent_workflow_run_id=fctx.get("workflow_run_id"))
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.deferred_findings_task", "boss",
                           "code_task_run", run_id,
                           {"followup_run_id": followup, "checks_failing": True,
                            "findings": cf.followup_findings(record)[:20]})
                if followup:
                    c.execute(sql(
                        "UPDATE code_task_runs SET finalize_ctx = jsonb_set(finalize_ctx, "
                        "'{checks_failing,followup_run_id}', to_jsonb(CAST(:f AS text))) "
                        "WHERE id = :id"), {"f": str(followup), "id": run_id})
    except Exception:  # noqa: BLE001 — the PR is open; its follow-up is bookkeeping
        logger.exception("checks-failing follow-up for %s not queued", run_id)
    return {"status": "completed", "run_id": run_id, "checks_failing": record,
            "pull_request_url": proposal.get("pull_request_url"),
            "pull_request_number": proposal.get("pull_request_number"),
            "decision_id": proposal.get("decision_id"), "followup_run_id": followup}


def _release(
    budget, connection, project_id: str, reservation_id: Optional[str], reason: str,
    run_id: Optional[str] = None,
) -> None:
    """Settle-then-release (BOSS-280): money already burned on model calls is REAL even when
    the run failed, so the run's unsettled money is settled as a cost receipt and only a run
    with none releases cleanly. ONE rule for every build exit: build_budget.settle_or_release
    (money from the run's llm_calls, subscription calls $0, the delta only — plan-approval
    pauses already settled theirs under ``code_task:{run_id}``)."""
    from .build_budget import settle_or_release

    settle_or_release(budget, connection, project_id, reservation_id, reason, run_id=run_id)


def _set_phase(connection, run_id: str, phase: str) -> None:
    # Record how long the phase we're LEAVING took, then start the clock on the new
    # one. Timings live in finalize_ctx (merged with ||, so the mid-run state overwrite
    # can't clobber them). Lets us see where a code task spends its time — especially
    # the big 'coding' phase (the whole inner agent loop). Atomic in one statement.
    if hasattr(connection, "save_run"):
        run = connection.get_run(run_id) or {}
        finalize_ctx = dict(run.get("finalize_ctx") or {})
        finalize_ctx["phase_started_at"] = datetime.now(timezone.utc).isoformat()
        connection.save_run(
            run_id, {"phase": phase, "finalize_ctx": finalize_ctx}
        )
        return
    connection.execute(
        sql(
            """
            UPDATE code_task_runs SET
              finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb)
                || jsonb_build_object('phase_started_at', to_jsonb(now()))
                || CASE
                     WHEN finalize_ctx ? 'phase_started_at' AND phase IS NOT NULL THEN
                       jsonb_build_object(
                         'phase_timings',
                         COALESCE(finalize_ctx->'phase_timings', '[]'::jsonb)
                         || jsonb_build_array(jsonb_build_object(
                              'phase', phase,
                              'ms', GREATEST(0, EXTRACT(EPOCH FROM (
                                      now() - (finalize_ctx->>'phase_started_at')::timestamptz)) * 1000)::bigint
                            ))
                       )
                     ELSE '{}'::jsonb
                   END,
              phase = :ph,
              updated_at = now()
            WHERE id = :id
            """
        ),
        {"ph": phase, "id": run_id},
    )


def _persist_sandbox_id(connection, run_id: str, sbx_id: Optional[str]) -> None:
    """Record the micro-VM's sandbox-service task id on the run so the console can
    inspect the retained VM after a failure (browse /work/repo, view logs, hold)."""
    if not sbx_id:
        return
    if hasattr(connection, "save_run"):
        run = connection.get_run(run_id) or {}
        finalize_ctx = dict(run.get("finalize_ctx") or {})
        finalize_ctx["sandbox_task_id"] = sbx_id
        connection.save_run(run_id, {"finalize_ctx": finalize_ctx})
        return
    connection.execute(
        sql("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
             "|| jsonb_build_object('sandbox_task_id', CAST(:s AS text)), updated_at = now() "
             "WHERE id = :id"),
        {"s": sbx_id, "id": run_id},
    )


_RULES_403 = re.compile(
    r"\b403\b|repo_not_allowed|\"error\"\s*:\s*\"forbidden\"", re.IGNORECASE)
_RATE_LIMIT_NOT_A_RULE = re.compile(
    r"\b429\b|rate[_ ]limit|too many requests|tokens per minute", re.IGNORECASE)


def is_rules_forbidden(reason: str) -> bool:
    """A rules 403 from egress or git. A 429, a 5xx and a timeout are not one."""
    text = reason or ""
    if _RATE_LIMIT_NOT_A_RULE.search(text):
        return False
    if re.search(r"\b5\d\d\b", text) and not _RULES_403.search(text):
        return False
    return _RULES_403.search(text) is not None


#: FAILURES ONLY THE PERSON'S OWN SETUP CAN FIX (stranger test r6, 2026-11-18: a plain-http custom
#: model's key refusal was classed `infra`, retried 14 times and filed as a BOSS self-fix). Each is
#: a refusal of what the person connected — a credential, their model's key, a repository's
#: access — so another attempt meets the same answer: needs_human, never an automatic retry.
#:
#: NEVER BOSS'S OWN (review of #227): in egress mode the person never holds the git credential —
#: BOSS's helper or the run's shim socket does — and the egress proxy answers 401 for its own
#: run tokens and handles. A failure that names BOSS's egress, its model gateway or its own
#: tokens is BOSS's, whatever words git or a client wraps it in; so is "could not read Username"
#: (BOSS's credential helper not answering, every time it was seen).
_BOSS_OWN_AUTH = re.compile(
    r"boss-egress|boss_egress|model[ _-]gateway|run_token_|handle_(?:expired|revoked|replay)|"
    r"egress_not_registered|host_proof_required|could not read username", re.I)
#: The person's model provider refusing its key, in the provider's own words (a bare "401
#: Unauthorized" can be BOSS's gateway or egress and is not enough).
_PROVIDER_KEY_REFUSED = ("invalid x-api-key", "invalid api key", "incorrect api key",
                         "authentication_error", "invalid_api_key")


def _person_side(lowered: str) -> Optional[str]:
    if "boss only sends keys over https" in lowered:
        return "credential_plain_http"
    if "is sent only to" in lowered and "refusing to send" in lowered:
        return "credential_misdirected"
    if _BOSS_OWN_AUTH.search(lowered):
        return None
    import os
    from urllib.parse import urlsplit

    egress = (urlsplit(os.environ.get("BOSS_EGRESS_URL") or "").hostname or "").lower()
    if egress and egress in lowered:
        return None                          # BOSS's egress under another name
    if any(s in lowered for s in _PROVIDER_KEY_REFUSED):
        return "model_auth_rejected"
    if ("permission to " in lowered and " denied to " in lowered) or re.search(
            r"repository '[^']*' not found", lowered) or any(
            s in lowered for s in ("repository not found", "access denied to repository",
                                   "not have access to this repository")):
        return "repo_access_denied"          # git: "Permission to o/r.git denied to user."
    return None


def person_side_reason(reason: str) -> Optional[str]:
    """The reason code when `reason` is a failure only the person's own setup can fix
    (credential_plain_http, credential_misdirected, model_auth_rejected, repo_access_denied),
    else None. The one classifier for builds and panels (meeting_service.person_side_failure)."""
    return _person_side(str(reason or "").lower())


def _is_limit_message(reason: str, *, strict: bool = True) -> bool:
    """STRICT for mixed pipeline output ("expected 'Weekly limit reached' to be visible");
    NON-STRICT for a direct provider/CLI error line (BOSSAPP-1488)."""
    from .model_router.headroom import is_limit_message

    return is_limit_message(reason, strict=strict)


def classify_pipeline_exception(reason: str, *,
                                provider_error: Optional[str] = None) -> tuple[str, str]:
    """Map a pipeline exception onto the failure taxonomy. Most unexpected exceptions ARE infra
    (platform's fault) — but an agent that exhausted its turn cap is a RECOVERABLE task-shaped
    failure: retrying with more turns / on the existing branch is the fix, and it must NOT trigger
    the infra substrate-fallback or circuit breaker.

    Model TPM / rate-limit / credits / budget exhaustion is needs_human: escalate to a Decision
    rather than retrying forever into the DLQ (W2.5 / W-REL-03).

    BOSSAPP-1488: when `provider_error` (CLI stderr / provider error line separate from mixed
    build output) is supplied, classify it non-strictly while keeping mixed `reason` strict.
    """
    r = (reason or "").lower()
    from .harness_failures import parse_sentence

    if parse_sentence(reason) is not None:
        # The ENGINE could not run (harness_failures): its sandbox, a runtime binary, its login
        # or account. Not `infra` — an automatic retry meets the same broken engine — and not
        # the code's fault: the operator makes the fix the verdict names, then retries.
        return "needs_human", "harness_unavailable"
    person = _person_side(r)
    if person is not None:
        return "needs_human", person
    if "build services unavailable" in r:
        # The run declared a database BOSS could not give it: an operator starts build-services
        # (or removes the declaration). Retrying without it would only fail the same way.
        return "needs_human", "build_services_unavailable"
    if "error_max_turns" in r or "max turns" in r or "max_turns" in r:
        return "recoverable", "max_turns_exhausted"
    if provider_error and _is_limit_message(provider_error, strict=False):
        return "needs_human", "model_rate_limit"
    # Model capacity / economics — human or capacity change required; not silent requeue.
    if any(
        sig in r
        for sig in (
            "tpm",
            "tokens per minute",
            "rate limit",
            "rate_limit",
            "ratelimit",
            "too many requests",
            "429",
            "usage limit",
            "spend limit",
            "credit",
            "quota",
            "resource exhausted",
            "overloaded",
            "throttl",
        )
    ) or _is_limit_message(r):
        # The keywords above miss Claude's own wording ("You've hit your weekly limit",
        # "5-hour limit reached"); the one limit detector (model_router.headroom) knows it.
        return "needs_human", "model_rate_limit"
    if any(
        sig in r
        for sig in (
            "budget reservation denied",
            "budget denied",
            "budget exhaust",
            "reservation denied",
            "insufficient budget",
        )
    ):
        return "needs_human", "budget_exhausted"
    if any(
        sig in r
        for sig in (
            "no such file or directory: 'git'",
            'no such file or directory: "git"',
            "missing git",
            "not a git repository",
        )
    ):
        return "infra", "missing_git"
    if any(
        sig in r
        for sig in (
            "claims_frozen",
            "not claimed for community ga",
            "boss_microvm_claims_frozen",
        )
    ):
        return "needs_human", "microvm_claims_frozen"
    if any(
        sig in r
        for sig in (
            "sandbox host task missing",
            "sandbox task missing",
            "sandbox not found",
            "sandbox task 404",
            "sandbox host 404",
        )
    ) or ("404" in r and "sandbox" in r):
        # Host task is gone — retry/DLQ cannot recreate it. Fail closed.
        return "needs_human", "sandbox_task_missing"
    if any(sig in r for sig in ("sandbox", "microvm", "not allowlisted", "rootfs")):
        return "infra", "sandbox_error"
    # A rules 403 is an answer (the allow-list, the installation). Retrying the build
    # meets the same refusal. A 5xx or a timeout stays infra and can be retried.
    if is_rules_forbidden(reason):
        return "needs_human", "rules_forbidden"
    if any(
        sig in r
        for sig in (
            "github",
            "pull request",
            "installation token",
            "bad credentials",
            "api.github",
        )
    ):
        return "infra", "github_error"
    return "infra", "pipeline_exception"


def _fail(
    connection, run_id: str, project_id: str, reason: str, *, status: str = "failed",
    failure_class: str = "terminal", reason_code: str = "unknown",
) -> dict:
    """Fail a code task with a TAXONOMY so failures are legible + actionable, not opaque:

      failure_class ∈ {recoverable, terminal, needs_human, infra}
        recoverable — transient/external; a retry could succeed (provider blip, flake).
        terminal    — a genuine dead-end for this attempt (produced nothing usable).
        needs_human — a human decision is required to proceed (ambiguity, policy).
        infra       — BOSS platform/harness problem (not the task's fault).
      reason_code — a short machine code (no_diff, no_test_files, tests_failed, budget_denied,
        provider_error, exception, …) for dashboards + auto-recovery routing.

    Recorded on the run (finalize_ctx) and the event so the console/API can show WHY + WHAT."""
    from . import step_recovery as _step_recovery

    infra_commit = _step_recovery.boss_build() if failure_class == "infra" else None
    if hasattr(connection, "save_run"):
        run = connection.get_run(run_id) or {}
        finalize_ctx = dict(run.get("finalize_ctx") or {})
        finalize_ctx.update(
            {"failure_class": failure_class, "reason_code": reason_code,
             **({"infra_boss_commit": infra_commit} if infra_commit else {})}
        )
        connection.save_run(
            run_id,
            {
                "status": status,
                "phase": "done",
                "error": reason[:2000],
                "finalize_ctx": finalize_ctx,
            },
        )
    else:
        extra_fc = (" || jsonb_build_object('infra_boss_commit', CAST(:ibc AS text))"
                    if infra_commit else "")
        connection.execute(
            sql(
                "UPDATE code_task_runs SET status=:st, phase='done', error=:e, "
                "finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
                "|| jsonb_build_object('failure_class', CAST(:fc AS text), "
                "'reason_code', CAST(:rc AS text))" + extra_fc + ", updated_at=now() WHERE id=:id"
            ),
            {
                "st": status,
                "e": reason[:2000],
                "fc": failure_class,
                "rc": reason_code,
                "id": run_id,
                **({"ibc": infra_commit} if infra_commit else {}),
            },
        )
    emit_event(connection, project_id, "code_task.failed", "boss", "code_task_run", run_id,
               {"reason": reason[:300], "status": status,
                "failure_class": failure_class, "reason_code": reason_code})
    if not hasattr(connection, "save_run") and reason_code in (
            "credential_plain_http", "credential_misdirected", "model_auth_rejected"):
        try:
            from . import setup_actions

            with connection.begin_nested():
                setup_actions.mark_model_refused(
                    connection, project_id, reason_code=reason_code, error=reason)
        except Exception:  # noqa: BLE001
            pass
    return {"status": status, "done": True, "error": reason,
            "failure_class": failure_class, "reason_code": reason_code}


def _identity_org(engine, project_id: str) -> str:
    """The org a project belongs to (identity rows are org-scoped)."""
    try:
        with _transaction(engine) as c:
            return str(c.execute(sql("SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                                     "WHERE p.id = :p"), {"p": project_id}).scalar() or "")
    except Exception:  # noqa: BLE001
        return ""


def refused_reservation(engine, jobs, *, run_id: str, project_id: str, reservation: dict,
                        fencing_token: Optional[str]) -> dict:
    """THE ONE READING of a code task's refused budget reservation.

    It used to format the refusal from the reservation's STATUS and block every refusal as
    needing a person — "Budget reservation denied: denied", blocked as needing a person, and explained by model_failures as "Raise the
    daily or monthly cap". A code task holds $2 while it runs; started in the same minute as
    other reserved work, its refusal is the per-minute cap or other work's held headroom, and
    both clear by themselves (`transient`, `retry_after_seconds` from BudgetGovernor.reserve).

    * A refusal only a person can lift blocks the run, in the governor's own words.
    * A transient one hands the job back to the queue for `retry_after_seconds` WITHOUT
      spending an attempt (JobLeaseService.defer_leased) and leaves the run `running`; the
      worker neither completes nor fails a deferred job.
    * Transient with no lease to hand back (not run by a worker): the attempt fails retryably
      and the run is left running, so the job's own retry reserves again.
    """
    message = str(reservation.get("message") or "Budget reservation denied.")
    if not reservation.get("transient"):
        # A call-class refusal (BOSSAPP-999) rides the same refused-start reading, but it is
        # the project's CLASS POLICY speaking, not the budget — say so, in the policy's words.
        words = (message if reservation.get("refused_by") == "call_class"
                 else f"The budget refused this code task: {message}")
        with _transaction(engine) as c:
            return _fail(c, run_id, project_id, words,
                         status="blocked", failure_class="needs_human",
                         reason_code="budget_denied")
    wait = int(reservation.get("retry_after_seconds") or 30)
    if fencing_token and hasattr(jobs, "defer_leased"):
        import hashlib

        try:
            with _transaction(engine) as c:
                job = c.execute(
                    sql("SELECT id, lease_owner FROM jobs WHERE kind = 'code.task' "
                        "AND payload->>'run_id' = :run_id AND lease_token_hash = :h "
                        "AND status IN ('leased', 'running') LIMIT 1"),
                    {"run_id": run_id,
                     "h": hashlib.sha256(fencing_token.encode("utf-8")).hexdigest()},
                ).mappings().first()
                if job is not None:
                    jobs.defer_leased(c, job["lease_owner"], job["id"], fencing_token,
                                      delay_seconds=wait, reason="budget_wait", message=message)
                    emit_event(c, project_id, "code_task.budget_wait", "boss", "code_task_run",
                               run_id, {"message": message, "refusal": reservation.get("refusal"),
                                        "retry_after_seconds": wait, "job_id": job["id"]})
                    # THE WAIT IS VISIBLE (factory spec §6.4): the build says `Waiting · budget`
                    # from this stamp, cleared when its next stage opens — no event scan per row.
                    c.execute(sql(
                        "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb)"
                        " || jsonb_build_object('budget_wait_since', COALESCE("
                        "finalize_ctx->'budget_wait_since', to_jsonb(now()))) WHERE id = :id"), {"id": run_id})
                    return {"status": "running", "done": False, "job_deferred": True,
                            "retry_after_seconds": wait, "error": message}
        except Exception:  # noqa: BLE001 — fall through to a retryable attempt
            logger.exception("could not defer code task %s for the budget", run_id)
    return {"status": "failed", "done": False, "retryable": True, "error": message,
            "reason_code": "budget_wait", "retry_after_seconds": wait}


# --------------------------------------------------------------------------- #
#  The job handler                                                            #
# --------------------------------------------------------------------------- #
def _parent_workflow_run(connection, parent_run_id: str) -> Optional[str]:
    """The workflow run a lineage's parent build belongs to (its finalize_ctx), or None."""
    try:
        wf = connection.execute(sql(
            "SELECT finalize_ctx->>'workflow_run_id' FROM code_task_runs WHERE id = :id"),
            {"id": parent_run_id}).scalar()
    except Exception:  # noqa: BLE001 — no workflow run: the parent's own authority decides
        return None
    return str(wf) if wf else None


def _consent_repos(owner: Optional[str], repo: Optional[str], repo_host: Optional[str]) -> list[str]:
    """The repositories a build's grant must cover: `owner/repo` when the build names one on GitHub
    or ON THIS MACHINE (a local repository, `local_<project>/<name>`: granted as `resources.local`,
    BOSSAPP-1163 — whether the spec says `repo_host: local` or the owner says it), else none. A
    build with no repository asked for consent on a repo called "/" (round 3 upgrade walk), which
    no grant can ever cover, so the start answered 409 for good."""
    from .local_repo import is_local_owner

    owner, repo = str(owner or "").strip().strip("/"), str(repo or "").strip().strip("/")
    if not owner or not repo:
        return []
    host = (repo_host or "github").strip().lower()
    if host == "local" or is_local_owner(owner):
        return [f"{owner}/{repo}"]
    if host != "github":
        return []
    return [f"{owner}/{repo}"]


class RetryNeedsPerson(ValueError):
    """BOSS will not start an automatic retry: only a person may (retry_code_task(automatic=True)).
    A ValueError, so every automatic caller's existing "could not retry" handling applies."""


class WorkflowRunEnded(RetryNeedsPerson):
    """BOSS will not start work FOR a workflow run that has ended. A RetryNeedsPerson, so every
    automatic caller's "withheld" handling applies; a person starts the workflow again."""


#: A workflow run in one of these states never resumes: nothing BOSS starts may belong to it.
ENDED_WORKFLOW_STATES = frozenset({"completed", "rejected", "cancelled", "compensated"})
#: A failed run can be revived step by step (workflows.retry_failed_step; failure_owner retries
#: its build to do so), so only a FOLLOW-UP is refused on it — a follow-up is new work.
_FOLLOWUP_ENDED_STATES = ENDED_WORKFLOW_STATES | {"failed", "deadlettered"}


def refuse_after_ended_workflow_run(connection, finalize_ctx: Optional[dict], *,
                                    continuation: bool, automatic_retry: bool,
                                    person_initiated: bool = False) -> None:
    """NOTHING STARTS AFTER A TERMINAL RUN (wfr_bd86e029, 2026-12-01): the run ended rejected at
    20:39:42 and its build's finalize started "Follow-up: checks failing" (crun_c9c02b4f) a
    second later, outside it. Work BOSS itself starts for a workflow run — a follow-up
    (``continuation``) or an automatic retry — is refused once that run has ended. Raises
    WorkflowRunEnded; a person's own start is never refused here — a plain start, and a
    ``person_initiated`` continuation too (a person pressed "Fix these" on a re-check card of
    the ended run: PR #436 review)."""
    if person_initiated or not (continuation or automatic_retry):
        return
    fctx = dict(finalize_ctx or {})
    wf = str(fctx.get("workflow_run_id") or "").strip()
    parent = str(fctx.get("parent_run_id") or fctx.get("deferred_from_run") or "").strip()
    if not wf and parent:
        wf = _parent_workflow_run(connection, parent) or ""
    if not wf:
        return
    try:
        status = connection.execute(sql("SELECT status FROM workflow_runs WHERE id = :r"),
                                    {"r": wf}).scalar()
    except Exception:  # noqa: BLE001 — no such table/row: nothing to refuse on
        return
    ended = _FOLLOWUP_ENDED_STATES if continuation else ENDED_WORKFLOW_STATES
    if status and str(status) in ended:
        raise WorkflowRunEnded(
            f"BOSS did not start this: its workflow run {wf} has already ended ({status}). "
            "Start the workflow again to continue the work.")


class AuthorityRefused(RuntimeError):
    """The build has no authority to act (identity.runs.start_code_task_run refused it: no grant,
    a grant that no longer covers, an agent with no Passport). A REFUSAL, never a crash: the run
    ends `blocked` with what to do, and the worker gets an answer (not a 500 it retries)."""

    def __init__(self, reason: str):
        self.reason = str(reason or "refused")
        super().__init__(f"authority refused: {self.reason}")


def authority_refusal_words(reason: str, agent_name: Optional[str] = None) -> str:
    """What a person reads on a build refused for want of authority, and what to do about it.
    `agent_name` names the agent a `grant_does_not_name_agent:<id>` refusal is about."""
    r = (reason or "").lower()
    if "grant_does_not_name_agent" in r:
        who = agent_name or (reason.split(":", 1)[1] if ":" in reason else "the agent that builds it")
        return (f"The grant this build runs under does not let {who} act, and {who} is the agent "
                "that builds it. Retry it from the console (in a workflow run, Retry on the build "
                f"step): you will be asked to consent again, this time for {who} too.")
    if "captain_review" in r:
        return ("Always-on builds in this project wait for a person's review before they start "
                "(Project ▸ Settings ▸ Autonomy & budget). Approve the card to let it start on the "
                "project's Captain authority, or reject it to drop it.")
    if "no_grant" in r or "no grant" in r or r == "noauthority":
        return ("No one's authority covers this build: it was started by BOSS itself (or a key) and no "
                "person's grant lets its builder act. Start it again from the console as a person "
                "(you will be asked to consent), or give the builder a standing grant under "
                "My account ▸ Agents acting for me.")
    if "passport" in r:
        return ("The builder has no Passport, so it cannot act for anyone. An Owner can give it one "
                "under Identity ▸ Agents; then start the build again.")
    if "revoked" in r or "expired" in r or "suspended" in r or "covers" in r or "outside" in r:
        return ("The grant this build was started under no longer covers it (revoked, expired or "
                "narrowed). Start it again from the console; you will be asked to consent.")
    return ("This build was refused the authority to act (" + reason[:80] + "). Start it again from the "
            "console as a person; you will be asked to consent if a grant is needed.")


def _refused_agent_name(engine, reason: str) -> Optional[str]:
    """The display name of the agent a `grant_does_not_name_agent:<id>` refusal names."""
    if ":" not in str(reason or "") or "grant_does_not_name_agent" not in str(reason):
        return None
    agent_id = str(reason).split(":", 1)[1].strip()
    try:
        with _transaction(engine) as c:
            name = c.execute(sql("SELECT display_name FROM identity_principals WHERE id = :i"),
                             {"i": agent_id}).scalar()
    except Exception:  # noqa: BLE001 — the id still says who
        return None
    return f"{name} ({agent_id})" if name else None


#: When this BOSS process started. A build that failed before it is never retried automatically.
PROCESS_STARTED_AT = datetime.now(timezone.utc)


def _failed_at(connection, run_id: str):
    """When the build failed: its last `code_task.failed` event, else when its row last moved."""
    return connection.execute(sql(
        "SELECT COALESCE((SELECT max(e.created_at) FROM events e WHERE e.entity_id = r.id "
        "AND e.event_type = 'code_task.failed'), r.updated_at) FROM code_task_runs r WHERE r.id = :r"),
        {"r": run_id}).scalar()


def _transient_retry_recorder(engine, run_id: str):
    """Each in-place retry of a GitHub/network operation in this build, as an event on the run
    (`code_task.transient_retry`: which operation, which attempt, the error, the wait)."""
    def record(info: dict) -> None:
        project_id = _run_project(engine, run_id)
        if not project_id:
            return
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.transient_retry", "boss", "code_task_run",
                       run_id, dict(info))
    return record


def _clone_token(engine, settings: Settings, *, owner: str, repo: str, project_id: str,
                 repo_host_kind: str) -> tuple[str, str]:
    """The credential the build clones and pushes with. A repository BOSS keeps on this machine
    (`local_<project>/<name>`, or the spec's repo_host "local") needs none: asking GitHub for one
    failed every local build with a 500 on an install without a GitHub token (Easy Mode,
    2026-11-18). The governed lane makes the same decision."""
    from .local_repo import is_local_owner as _is_local_owner

    if repo_host_kind == "bitbucket":
        return settings.bitbucket_token or "", ""
    if repo_host_kind == "local" or _is_local_owner(owner):
        return "", ""
    # Shared decision — see repo_token. Was: prefer the App and fail hard when this repo
    # is outside its installation, even with a working PAT configured.
    from .github_connections import build_credential

    # THE PROJECT'S OWN REGISTERED CREDENTIAL, as a third source after the App and the
    # environment. This is the build that used to die on "BOSS_GITHUB_TOKEN is not set"
    # against a repository the operator had just connected in Setup. The token comes WITH the
    # host it belongs to (BOSSAPP-1286): a GHES repository clones from GHES with its own token.
    with _transaction(engine) as c:
        return build_credential(c, settings, project_id, owner, repo)


def run_code_task(engine, settings: Settings, jobs, run_id: str,
                  *, fencing_token: Optional[str] = None, job_id: Optional[str] = None) -> dict:
    """Execute one full code-task attempt. Safe to re-run after a crash.

    ONCE ACROSS EVERY API PROCESS. A redelivered job for a run an API process is STILL executing
    (its lease lapsed and another worker slot reclaimed it; with N API workers it may land on any
    of them) joins the live execution instead of starting a second one (the claim is
    code_task_runs.executor_process, BOSSAPP-1642). The second one used to crash on entry and its cleanup — terminate_owner(run_id) — sent
    SIGTERM to the first execution's live agent: crun_1839849d, killed three times in ten
    minutes, "claude code agent exited 143" (run_liveness)."""
    from . import run_liveness

    joined: list[bool] = []

    def _joined() -> None:
        joined.append(True)
        logger.warning("code_task_redelivery_joined run_id=%s — this run is already executing "
                       "in an API process; the redelivery waits for it instead of starting it "
                       "again", run_id)
        with _transaction(engine) as c:
            run = load_code_task_run(c, run_id)
            if run is not None:
                # WHY THE LEASE LAPSED, when this process knows (host_suspend): a host that
                # slept froze the build and its heartbeats; nothing was lost.
                from . import host_suspend

                slept = host_suspend.last_suspension(
                    float(getattr(settings, "lease_ttl_seconds", 0) or 0) + 600)
                emit_event(c, run["project_id"], "code_task.redelivery_joined", "boss",
                           "code_task_run", run_id,
                           {"reason": "already executing in an API process; not started twice",
                            **({"said": (host_suspend.words(slept).capitalize()
                                         + ": the build's lease ran out while it slept and the "
                                           "build carried on when it woke; nothing was redone."),
                                "host_asleep_seconds": int(slept["seconds"])}
                               if slept else {})})

    def execute() -> dict:
        # THE JOB IS STILL THIS EXECUTION'S (review of #387): checked once this process counts
        # the run as executing (run_once claimed it), under a shared lock on the job row.
        # run_liveness.end_build_jobs locks the same row for update and then asks whether the
        # run executes: whichever comes first, a live execution never loses its job and a
        # replaced job never starts.
        if job_id and fencing_token and not _job_still_ours(engine, job_id, fencing_token):
            logger.warning("code_task_step_stood_down run_id=%s job_id=%s — its job was replaced",
                           run_id, job_id)
            return {"status": "cancelled", "done": True, "reason": "job_replaced"}
        # A STOPPED BUILD IS NEVER STARTED AGAIN. A delivery (a lease reclaim after the stop
        # could not be written) finishes the stop first and runs nothing.
        stopped = _stopped_before_start(engine, run_id)
        if stopped is not None:
            return stopped
        # STOP KILLS IN WHICHEVER PROCESS RUNS THE BUILD (stop_watch). The watch only sees the
        # processes of its own process, and it was started only in the API, while builds run
        # in a build host (BOSS_BUILD_HOST=runner): Stop wrote its request and the agent worked
        # on to the end of its stage, holding the build slot (crun_a4bbaefb, 2027-01-02).
        _watch_stops_here(engine)
        return _run_code_task_once(engine, settings, jobs, run_id, fencing_token=fencing_token)

    try:
        result = run_liveness.run_once(engine, run_id, execute, on_join=_joined)
    except run_liveness.ClaimLost as lost:
        # ANOTHER PROCESS EXECUTES THIS RUN NOW (BOSSAPP-1642): this one stopped and wrote
        # nothing more; its answer is not the run's, and no crash is recorded on the run.
        logger.error("code_task_step_claim_lost run_id=%s — %s", run_id, lost)
        return {"status": "claim_lost", "done": True, "reason": "executing_elsewhere"}
    if joined and _resumed_after_park(engine, run_id, result):
        # A JOINED PARK OR STAND-DOWN IS NOT THIS JOB'S ANSWER (review of #387): the attempt this
        # redelivery joined parked on a person (the plan gate) and the person approved while it
        # ended, or it stood down because its own job was replaced. The run is running; this
        # job runs it.
        return run_liveness.run_once(engine, run_id, execute, on_join=_joined)
    return result


def _watch_stops_here(engine) -> None:
    """Start this process's stop watch (idempotent): its 2-second poll ends a stopped build's
    processes mid-stage. Only for a real database engine."""
    try:
        from sqlalchemy.engine import Engine

        if isinstance(engine, Engine):
            from . import stop_watch

            stop_watch.start(engine)
    except Exception:  # noqa: BLE001 — the stage boundary still honours a stop
        logger.warning("stop watch not started", exc_info=True)


def _stopped_before_start(engine, run_id: str) -> Optional[dict]:
    """A pending stop, honoured before any stage runs; None when there is none."""
    try:
        with _transaction(engine) as c:
            if not pending_stop(c, run_id):
                return None
    except Exception:  # noqa: BLE001 — the stage boundary checks again
        return None
    try:
        honour_stop_durably(engine, run_id)
    except Exception:  # noqa: BLE001 — still pending: nothing runs, the next delivery retries
        logger.warning("stop_not_finalized_before_start run_id=%s", run_id, exc_info=True)
    return {"status": "cancelled", "done": True, "reason": "stopped before it started again"}


def _job_still_ours(engine, job_id: str, fencing_token: str) -> bool:
    """The worker's job is live and still holds this lease (FOR SHARE: a replacement waits)."""
    import hashlib

    with _transaction(engine) as c:
        row = c.execute(sql(
            "SELECT status, lease_token_hash FROM jobs WHERE id = :j FOR SHARE"),
            {"j": job_id}).mappings().first()
    if row is None:
        return True     # an unknown id is not evidence of a replacement (dev and direct paths)
    return (row["status"] in ("leased", "running") and row["lease_token_hash"] ==
            hashlib.sha256(fencing_token.encode("utf-8")).hexdigest())


def _resumed_after_park(engine, run_id: str, result: Any) -> bool:
    """The joined attempt's answer is not this job's: it parked the run on a person yet the run
    is running now (the person answered while that attempt was ending), or it stood down because
    its own job was replaced (job_replaced) while the run still runs."""
    if not isinstance(result, dict):
        return False
    stood_down = result.get("status") == "cancelled" and result.get("reason") == "job_replaced"
    if not stood_down and result.get("status") not in ("blocked", "waiting_on_person"):
        return False
    with _transaction(engine) as c:
        run = load_code_task_run(c, run_id)
    return bool(run) and run.get("status") == "running"


def _record_package_sources(engine, run_id: str) -> None:
    """BUILD-03 (enterprise validation): where this attempt's npm, pip, Go and Maven fetch from,
    the proxy and the CA they trust, on the run (finalize_ctx.package_sources) for its
    diagnostics. Hosts and fingerprints only. Never stops a build."""
    try:
        import os

        from .enterprise_network import package_sources

        found = package_sources(os.environ)
        with _transaction(engine) as c:
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
                "jsonb_build_object('package_sources', CAST(:f AS jsonb)) WHERE id = :id"),
                {"f": json.dumps(found), "id": run_id})
    except Exception:  # noqa: BLE001 — evidence, never a reason a build fails
        logger.debug("package_sources_not_recorded run_id=%s", run_id, exc_info=True)


def _run_code_task_once(engine, settings: Settings, jobs, run_id: str,
                        *, fencing_token: Optional[str] = None) -> dict:
    """Everything the attempt starts is owned by the run and runs as the run's own sandbox uid
    (sandbox_identity, IDENTITY.md §7.6) — never as the control plane's."""
    from . import owned_process
    from .sandbox_identity import bind as _sandbox_bind
    from ..app_links.run_env import for_run as _link_env

    from .sandbox_identity import SandboxUnavailable
    from . import heavy_slot
    from . import transient_retry as _transient_retry

    try:
        # The job's heavy-build slot follows the work (heavy_slot): given back while the build
        # only thinks, taken back, in order, before it works the machine again.
        with heavy_slot.tracking(engine, run_id, lease_token=fencing_token), \
                owned_process.owner_scope("code_run", run_id, fresh=True), _sandbox_bind(run_id), \
                _link_env(engine, run_id, _run_project(engine, run_id)), \
                _transient_retry.reporting(_transient_retry_recorder(engine, run_id)):
            _record_package_sources(engine, run_id)
            return _run_code_task(engine, settings, jobs, run_id, fencing_token=fencing_token)
    except GitHubNotConnected as exc:
        # ONLY "no credential anywhere" -- a token-issue 5xx, a missing private key or a missing
        # PyJWT still raise (the worker retries, the step logs it at error level).
        # NEVER A 500 FOR A MISSING GITHUB CREDENTIAL (Easy Mode, crun_3c87d5a3, 2026-11-18): the
        # step endpoint answered 500 and the worker said "the control plane crashed". It is a
        # setup gap a person fixes: the run stops in words, with where to fix it.
        words = (f"This build could not reach its GitHub repository: {exc} Connect GitHub in "
                 "Setup › GitHub (or connect this repository to the project), then retry.")
        with _transaction(engine) as c:
            run = load_code_task_run(c, run_id)
            if run is not None and run["status"] not in (
                    "completed", "failed", "cancelled", "blocked", "waiting_on_person"):
                return _fail(c, run_id, run["project_id"], words, status="blocked",
                             failure_class="needs_human", reason_code="github_not_connected")
        return {"status": "blocked", "done": True, "reason": "github_not_connected",
                "message": words}
    except SandboxUnavailable as exc:
        # Fail closed: a build never runs unisolated when isolation is required.
        with _transaction(engine) as c:
            run = load_code_task_run(c, run_id)
            if run is not None and run["status"] == "running":
                return _fail(c, run_id, run["project_id"], f"Sandbox unavailable: {exc}",
                             status="blocked", failure_class="needs_human", reason_code="sandbox_unavailable")
        return {"status": "blocked", "done": True, "reason": "sandbox_unavailable"}
    except AuthorityRefused as exc:
        # A refusal, said as one: the run is blocked with what to do; the worker is answered.
        words = authority_refusal_words(exc.reason, _refused_agent_name(engine, exc.reason))
        terminal = ("completed", "failed", "cancelled", "blocked", "waiting_on_person")
        with _transaction(engine) as c:
            run = load_code_task_run(c, run_id)
            gap = str(((run or {}).get("finalize_ctx") or {}).get("authority_gap") or "")
            if gap:
                # A continuation BOSS started for a lineage (a follow-up): say exactly which
                # grant is missing, found when it was created (start_code_task(continuation)).
                # This already names the gap precisely, so it is a dead end for this lineage,
                # not a person-wait pause -- restore the pre-existing `_fail(...blocked...)`.
                words = (f"BOSS started this to continue an earlier build, but no person's "
                         f"authority carries over: {gap}. Start it again from the console as a "
                         "person (you will be asked to consent), or give the builder a standing "
                         "grant under My account ▸ Agents acting for me.")
                if run is not None and run["status"] not in terminal:
                    _fail(c, run_id, run["project_id"], words, status="blocked",
                          failure_class="needs_human", reason_code="no_authority")
                return {"status": "blocked", "done": True, "reason": "no_authority",
                        "authority": exc.reason, "message": words}
            if run is not None and run["status"] not in terminal:
                # A no-grant/no-principal refusal is a PERSON blocker, not a dead end: pause,
                # ask the one thing needed, and resume from here once a grant covers it
                # (L2b) instead of failing the run outright.
                from . import person_wait

                ports = get_engine_ports()
                budget = ports.budget if ports is not None else None
                reservation_id = run.get("reservation_id")
                budget_adapter = SimpleNamespace(
                    release=lambda **_: (_release(
                        budget, c, run["project_id"], reservation_id, words, run_id=run_id,
                    ) if budget is not None else None),
                )
                try:
                    with c.begin_nested():
                        waited = person_wait.enter_waiting_on_person(
                            c, budget_adapter, run_id=run_id, project_id=run["project_id"],
                            task_id=run.get("task_id"), reason=exc.reason, question=words,
                            refused_grant_id=_refused_grant(c, run_id),
                        )
                except Exception as wait_exc:  # noqa: BLE001
                    # Pausing failed: never a 500 the worker cannot report (the run would be
                    # re-leased for ever, saying "Queued"). Block it in words instead.
                    logger.exception("person_wait_failed run_id=%s", run_id)
                    _fail(c, run_id, run["project_id"],
                          f"{words} (BOSS could not pause it to ask: {type(wait_exc).__name__})",
                          status="blocked", failure_class="needs_human", reason_code="no_authority")
                    return {"status": "blocked", "done": True, "reason": "no_authority",
                            "authority": exc.reason, "message": words}
                if waited.get("resumed"):
                    # A standing grant already covers it: re-queued under that grant, no ask.
                    return {"status": "running", "done": True, "reason": "authority_found",
                            "grant_id": waited.get("grant_id")}
        return {"status": "waiting_on_person", "done": True, "reason": "no_authority",
                "authority": exc.reason, "message": words}
    finally:
        owned_process.terminate_owner(run_id, reason="run_ended", grace=2.0)


def _refused_grant(c, run_id: str) -> Optional[str]:
    """The grant the refused attempt carried (its build's recorded authority), so a refusal under
    a grant is never 'resumed' under that same grant in a loop."""
    try:
        from boss_engine.identity.runs import original_build_authority

        with c.begin_nested():
            acting = original_build_authority(c, run_id)
        return getattr(acting, "grant_id", None)
    except Exception:  # noqa: BLE001 — unknown: treat as none
        return None


def _guest_model_fields(settings: Settings, guest_engine: Optional[str]) -> dict:
    """The model fields a micro-VM guest of `guest_engine` reads, and no other engine's.

    claude_code gets nothing here (its credential is resolved by claude_credential), echo gets
    nothing; the OpenAI-compatible engines get the OpenAI/Azure lane. An engine this does not
    know gets nothing, and the contract refuses whatever it cannot place."""
    name = str(guest_engine or "").strip().lower()
    if name not in ("openai", "native"):
        return {}
    return {
        "openai_api_key": settings.openai_api_key, "model": settings.openai_model,
        # provider-agnostic: base_url selects OpenAI/Grok/Together/etc.
        "openai_base_url": settings.openai_base_url,
        "azure_endpoint": settings.azure_openai_endpoint,
        "azure_deployment": settings.azure_openai_deployment,
        "azure_api_version": settings.azure_openai_api_version,
        "azure_key": settings.azure_openai_key,
    }


def _run_project(engine, run_id: str) -> Optional[str]:
    """The run's project, for its link environment (app_links.run_env); None if unreadable."""
    try:
        with _transaction(engine) as c:
            run = load_code_task_run(c, run_id)
        return (run or {}).get("project_id")
    except Exception:  # noqa: BLE001 — the attempt reads the run itself and reports what is wrong
        return None


def _run_code_task(engine, settings: Settings, jobs, run_id: str,
                   *, fencing_token: Optional[str] = None) -> dict:
    with _transaction(engine) as c:
        run = load_code_task_run(c, run_id)
    if run is None:
        return {"status": "not_found", "done": True}
    if run["status"] != "running" or run["pull_request_url"]:
        # already terminal or PR already opened — idempotent no-op. BUT if this is a COMPLETED
        # decomposition step, still advance the chain (a reclaim/re-invoke lands here after the
        # step finished, and the in-process advance may have been lost) — advance() is idempotent.
        if run["status"] == "completed" and (run.get("finalize_ctx") or {}).get("decomposition_plan"):
            try:
                from .prd_decomposition import advance_decomposition
                advance_decomposition(engine, settings, jobs, run_id)
            except Exception:  # noqa: BLE001 — best-effort chain advance
                logger.exception("decomposition advance (idempotent path) failed for %s", run_id)
        return {"status": run["status"], "done": True,
                "pull_request_url": run["pull_request_url"], "decision_id": run["decision_id"]}

    if not settings.enable_code_task:
        with _transaction(engine) as c:
            return _fail(c, run_id, run["project_id"],
                         "Code tasks are disabled (BOSS_ENABLE_CODE_TASK=false).", status="blocked",
                         failure_class="needs_human", reason_code="feature_disabled")

    # Default for all coding tasks: route through the governed, role-separated pipeline.
    # IaC tasks are ALWAYS governed regardless of the flag (spec 05 §3.2 / T4): the
    # native inline lane truncates repo context (40 files / 20KB) and has no IaC
    # verify lane, so Terraform work must never run there.
    iac_task = is_iac_task(run["spec"], run["title"])
    if settings.governed_coding_pipeline or iac_task:
        if iac_task:
            # Auditable routing evidence (mirrors the execution_substrate pattern):
            # record on the run WHY it went governed, not just that it did.
            lane_routing = {
                "lane": "governed",
                "iac_task": True,
                "forced": not settings.governed_coding_pipeline,
                "reason": ("IaC task routed to the governed pipeline: the native lane "
                           "truncates repo context and has no IaC verify lane (spec 05 T4)"),
            }
            with _transaction(engine) as c:
                c.execute(
                    sql("UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx, '{}'::jsonb) "
                         "|| jsonb_build_object('lane_routing', CAST(:lr AS JSONB)), "
                         "updated_at=now() WHERE id=:id"),
                    {"lr": json.dumps(lane_routing), "id": run_id},
                )
        from .governed_code_task_service import run_governed_code_task
        result = run_governed_code_task(engine, settings, jobs, run_id,
                                        fencing_token=fencing_token)
        # Autonomous decomposition chain: when a decomposed build task lands successfully, start
        # the NEXT task in the plan (as a continuation on the shared branch) so BOSS delivers the
        # whole product itself, scaffold -> features -> wire-up, without a human between steps.
        if result.get("status") == "completed":
            try:
                from .prd_decomposition import advance_decomposition
                nxt = advance_decomposition(engine, settings, jobs, run_id)
                if nxt:
                    result = {**result, "decomposition_next_run": nxt}
            except Exception:  # noqa: BLE001 — the chain is best-effort; never fail the finished task
                logger.exception("decomposition advance failed for %s", run_id)
        return result

    project_id = run["project_id"]
    task_id = run["task_id"]
    spec = run["spec"]
    fctx = run["finalize_ctx"] or {}
    ports = _engine_ports()
    budget = ports.budget
    sf = SoftwareFactoryService(settings, ports=ports)

    # 1) Reserve budget for this code task's model spend.
    with _transaction(engine) as c:
        if run.get("reservation_id"):  # a re-entry settles the earlier attempt's hold first
            _release(budget, c, project_id, run["reservation_id"],
                     "re-entry: the earlier attempt's hold settled", run_id=run_id)
        reservation = budget.reserve(
            c, project_id, category="code_task",
            # Marginal cost: $0 held on subscription capacity (included_spend).
            amount_usd_micros=_build_budget.reservation_estimate(c, settings, project_id),
            reason=f"code task: {run['title'][:80]}",
            expires_in_minutes=_build_budget.RESERVATION_MINUTES,
            job_id=fctx.get("created_by_job_id"),
        )
    if reservation.get("status") != "reserved":
        return refused_reservation(engine, jobs, run_id=run_id, project_id=project_id,
                                   reservation=reservation, fencing_token=fencing_token)
    reservation_id = reservation["reservation_id"]
    with _transaction(engine) as c:
        _build_budget.bind(c, run_id, reservation_id)

    # 2) Resolve a clone token: prefer a short-lived GitHub-App installation token
    #    (Phase 2 impersonation); fall back to the PAT (Phase 0).
    owner = spec.get("owner") or settings.target_github_owner
    repo = spec.get("repo") or settings.target_github_repo
    # BOSS-267: per-task repo host (spec.repo_host) else the project setting; github default.
    from .repo_host import resolve_repo_host_kind
    repo_host_kind = resolve_repo_host_kind(settings, spec)
    # ONE BASE FOR THE CLONE AND THE PR (build_base_branch): explicit spec base, else the
    # project's bound branch, else the host's default — never a bare "main" placeholder.
    def _host_default():
        # The adapter the PR is opened through, so the fallback is that repo's default.
        return _build_base.host_default_branch(sf.github) if repo_host_kind == "github" else None

    with _transaction(engine) as c:
        _bases = _build_base.resolve_build_base(
            c, project_id=project_id, owner=owner, repo=repo,
            explicit=spec.get("base_branch"), host_default=_host_default, run_id=run_id,
            # A DEFAULT BRANCH THAT MOVED is followed, and said (BOSSAPP-1439).
            branch_exists=(getattr(sf.github, "branch_exists", None)
                           if repo_host_kind == "github" else None))
        emit_event(c, project_id, "code_task.base_branch_resolved", "boss", "code_task_run",
                   run_id, _bases.as_event())
        if _bases.note:
            emit_event(c, project_id, "code_task.default_branch_moved", "boss",
                       "code_task_run", run_id, {"message": _bases.note,
                                                 "from": _bases.moved_from, "to": _bases.clone})
    base_branch = _bases.clone     # may advance to work_branch below (a repair)
    repo_base_branch = _bases.pr   # the PR's base
    token, clone_api_base = _clone_token(engine, settings, owner=owner, repo=repo,
                                         project_id=project_id, repo_host_kind=repo_host_kind)
    from ..identity import github_urls as _github_urls

    clone_web_base = _github_urls.web_base_for(clone_api_base) if clone_api_base else ""

    # Feedback-iteration: reuse the ROOT run's branch and clone its accumulated code so the
    # model builds ON prior work (not from base), and update the SAME PR. Mirrors the governed
    # path so iteration preserves context regardless of substrate (local OR micro-VM).
    root_run = fctx.get("root_run_id") or run_id
    work_branch = f"boss/code/{root_run}"
    if root_run != run_id and sf.github.branch_exists(work_branch):
        base_branch = work_branch  # clone the prior attempt's code

    # The provider decides the substrate + WHERE the agent runs.
    #  - microVM/container provider: the whole pipeline runs guest-side; we send a
    #    spec and collect the result (run_code_task).
    #  - local provider: the control plane drives the agent against a host sandbox.
    # ONE WARM SANDBOX PER LINEAGE (Build E): a repair round, retry or follow-up of this
    # same root_run_id claims the lineage's sandbox row instead of provisioning fresh each
    # time — fetch+reset cost, not clone+install cost, and no two lineages ever share one.
    sandbox_claim = lineage_sandbox.claim(
        engine, settings, lineage_id=root_run, run_id=run_id, project_id=project_id,
        owner=owner,
    )
    with _transaction(engine) as c:
        c.execute(
            sql("UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx, '{}'::jsonb) "
                 "|| jsonb_build_object('lineage_sandbox_reused', CAST(:r AS boolean)), "
                 "updated_at=now() WHERE id=:id"),
            {"r": bool(sandbox_claim.reused), "id": run_id},
        )

    provider = make_sandbox_provider(settings)
    # Persist the resolved provider, rather than re-deriving it from mutable settings
    # when an operator later asks where this run actually executed.
    from .execution_substrate import normalize_build_substrate
    execution_substrate = normalize_build_substrate(getattr(provider, "kind", "local")).value
    with _transaction(engine) as c:
        c.execute(
            sql("UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx, '{}'::jsonb) "
                 "|| jsonb_build_object('execution_substrate', CAST(:s AS text)), updated_at=now() "
                 "WHERE id=:id"),
            {"s": execution_substrate, "id": run_id},
        )
    # IDENTITY (docs/product/IDENTITY.md §7.9-§7.10): with the egress proxy on and a verified
    # principal + grant on this build, the sandbox clones through boss-egress and holds NO GitHub
    # token. A refused authority is a refusal: it never falls back to the shared token above.
    from boss_engine.identity import runs as identity_runs

    identity_run = None
    sandbox = None
    try:
        if repo_host_kind == "github":
            try:
                identity_run = identity_runs.start_code_task_run(
                    engine, task_run_id=run_id, project_id=project_id, owner=owner, repo=repo,
                    role_key=identity_runs.code_task_builder(spec, fctx),
                    job_id=fctx.get("created_by_job_id"))
            except Exception as exc:  # noqa: BLE001 — refused authority fails the build, never widens
                raise AuthorityRefused(getattr(exc, 'reason', None) or type(exc).__name__) from exc
            if identity_run is not None:
                token = ""
        if hasattr(provider, "run_code_task"):
            with _transaction(engine) as c:
                _set_phase(c, run_id, "coding")
            from .repo_host import guest_github_web

            # The guest is a send point: the token's own host, checked (BOSSAPP-1286).
            guest_web = guest_github_web(token, clone_web_base, host=repo_host_kind)
            guest_spec = {
                "task_id": run_id, "work_branch": work_branch,
                "owner": owner, "repo": repo, "base_branch": base_branch,
                "title": run["title"], "instructions": spec.get("instructions", ""),
                "acceptance_criteria": spec.get("acceptance_criteria", []),
                "test_commands": spec.get("test_commands", []),
                "engine": settings.sandbox_guest_engine,
                "token": token, "timeout": settings.code_agent_timeout_seconds,
                "repo_host": repo_host_kind,
                # The web origin the token belongs to (BOSSAPP-1286): the guest clones there.
                "github_web": guest_web,
            }
            # ONLY THE SELECTED ENGINE'S CREDENTIAL (P8-pre S5, BOSSAPP-1061): the OpenAI and
            # Azure keys were sent to every guest, a claude_code one included.
            guest_spec.update(_guest_model_fields(settings, guest_spec["engine"]))
            # The credential reads below are attributed to this run (secret_access_events).
            set_llm_context(db_engine=engine, project_id=project_id, run_id=run_id)
            if guest_spec["engine"] == "claude_code":
                # The login or the console's Anthropic API key (claude_credential).
                from .claude_credential import resolve_claude_credential

                with _transaction(engine) as c:
                    guest_spec.update(resolve_claude_credential(
                        settings, connection=c, project_id=project_id).guest_fields())
            if identity_run is not None:
                # The guest's shim holds the per-run egress credential; git inside the VM goes
                # through egress (guest support: git_config + shim). No GitHub token is sent.
                guest_spec["egress"] = {"clone_url": identity_run[1].clone_url,
                                        "git_config": [list(kv) for kv in identity_run[1].git_config
                                                       if kv[0] != "credential.helper"],
                                        "credential": identity_run[0].egress_credential}
            result = provider.run_code_task(guest_spec, tenant_id=project_id)
            # The guest reports ONE aggregate usage for its whole edit/test loop — record it
            # as a single llm_calls row so micro-VM runs still count toward $/verified-outcome
            # (VAG Phase 0). Per-call detail inside the guest needs guest support (later).
            set_llm_context(db_engine=engine, project_id=project_id, run_id=run_id)
            from .governed_code_task_service import _guest_billed

            record_llm_call(engine_name=f"guest:{settings.sandbox_guest_engine}",
                            usage=_guest_billed(result.usage, guest_spec),
                            cost_usd_micros=int(result.cost_usd_micros or 0),
                            turns=int(result.turns or 0), stage="guest",
                            ok=bool(result.diff))
        else:
            sandbox = provider.acquire(task_id=run_id, tenant_id=project_id)
            with _transaction(engine) as c:
                _set_phase(c, run_id, "provisioning")
            sandbox.provision(owner, repo, base_branch=base_branch,
                              work_branch=work_branch, token=token,
                              repo_host=repo_host_kind,
                              egress=identity_run[1] if identity_run is not None else None,
                              warm_dir=sandbox_claim.run_dir, reuse_warm=sandbox_claim.reused,
                              web_base=clone_web_base)
            # The claim was a reservation; this is whether provisioning actually fetched+reset
            # the warm checkout instead of cloning. They can differ (a claimed-but-missing
            # checkout falls back to a fresh clone inside `provision`) — the recorded flag must
            # track what happened, not what was merely requested.
            actually_reused = bool(getattr(sandbox, "warm_reused", False))
            if actually_reused != sandbox_claim.reused:
                with _transaction(engine) as c:
                    c.execute(
                        sql("UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx, '{}'::jsonb) "
                             "|| jsonb_build_object('lineage_sandbox_reused', CAST(:r AS boolean)), "
                             "updated_at=now() WHERE id=:id"),
                        {"r": actually_reused, "id": run_id},
                    )
            with _transaction(engine) as c:
                _set_phase(c, run_id, "coding")
            # VAG Phase 0: attribute the host agent's model calls to this run.
            set_llm_context(db_engine=engine, project_id=project_id, run_id=run_id, stage="solo")
            # RUN AS AN AGENT: its held MCP servers reach the harness (code_task_mcp, E6).
            from .code_task_mcp import prepare as _prepare_mcp

            with _transaction(engine) as c:
                harness_mcp = _prepare_mcp(c, settings, project_id, spec.get("role_key"),
                                           run_id=run_id)
                # AND ITS OWN SETUP (agent-loadout §4.8, BOSSAPP-1585): its boundaries and work
                # instructions, only when it runs as a role. The governed pipeline sends the same
                # text (agent_instructions.for_build is the one composition).
                from .agent_instructions import for_build

                ran_as = for_build(c, project_id, spec.get("role_key"))
            agent = make_code_agent(settings, mcp=harness_mcp)
            code_spec = CodeTaskSpec(
                task_id=run_id, title=run["title"],
                instructions=spec.get("instructions", ""),
                acceptance_criteria=spec.get("acceptance_criteria", []),
                test_commands=spec.get("test_commands", []),
                agent_instructions=ran_as["text"],
            )
            if ran_as["meta"]:
                # Which definition (and which instructions) the code was written under.
                with _transaction(engine) as c:
                    c.execute(sql("UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) "
                                  "|| jsonb_build_object('ran_as_instructions', "
                                  "CAST(:m AS JSONB)) WHERE id = :id"),
                              {"m": json.dumps(ran_as["meta"]), "id": run_id})
            try:
                result = agent.run(code_spec, RepoContext(owner=owner, repo=repo,
                                                          base_branch=base_branch), sandbox)
            finally:
                if harness_mcp is not None:
                    harness_mcp.cleanup()

        # 5) Record agent outcome (governance metadata only — never the patch).
        with _transaction(engine) as c:
            _set_phase(c, run_id, "validating")
            c.execute(
                # The outcome replaces the state, keeping which instructions it ran under.
                sql("UPDATE code_task_runs SET state=CAST(:s AS JSONB) || jsonb_strip_nulls("
                     "jsonb_build_object('ran_as_instructions', state->'ran_as_instructions')), "
                     "usage=jsonb_build_object('cost_usd_micros', CAST(:cost AS bigint), 'model', CAST(:m AS text)), "
                     "updated_at=now() WHERE id=:id"),
                {"s": json.dumps(result.to_metadata()), "cost": int(result.cost_usd_micros or 0),
                 "m": result.usage.get("model"), "id": run_id},
            )
            # Record the micro-VM id so a failed/incomplete run can be inspected later.
            _persist_sandbox_id(c, run_id, getattr(provider, "last_sandbox_task_id", None))

        if not result.diff:
            with _transaction(engine) as c:
                _release(budget, c, project_id, reservation_id, "no changes produced", run_id=run_id)
                return _fail(c, run_id, project_id, "Agent produced no file changes.",
                             failure_class="terminal", reason_code="no_diff")
        if not result.tests_passed:
            with _transaction(engine) as c:
                _release(budget, c, project_id, reservation_id, "tests did not pass", run_id=run_id)
                return _fail(c, run_id, project_id,
                             "Tests did not pass; not opening a PR. See run state for details.",
                             failure_class="terminal", reason_code="tests_failed")

        # 6) Open the PR via the EXISTING software-factory path (receipt dedupe,
        #    CI wait, merge-gate Decision, budget settle all handled there).
        with _transaction(engine) as c:
            # THE STOP WINS WHEN IT CAN (factory walk D1): a Stop pressed before the PR is
            # opened is honoured here, before any GitHub write.
            if pending_stop(c, run_id):
                honour_stop_request(c, run_id)
                lineage_sandbox.purge(engine, settings, lineage_id=root_run,
                                       reason="cancelled")
                return {"status": "cancelled", "done": True,
                        "reason": "stopped before the PR was opened"}
            _set_phase(c, run_id, "opening_pr")
            trailers = _pr_trailers(c, run_id)
        proposal = sf.propose_pull_request(
            None, project_id, task_id,
            reservation_id=reservation_id,
            dedupe_key=f"code:task:{run_id}",
            title=f"{run['title']}",
            branch_name=work_branch,
            # Who made it, as git trailers in the PR body (agent_acts; "" when unsigned).
            summary=result.summary + trailers,
            files=result.diff,
            created_by_job_id=fctx.get("created_by_job_id"),
            settle_run_id=run_id,
            pr_base=repo_base_branch,
            db_engine=engine,
        )

        status = proposal.get("status")
        if status not in ("created", "succeeded"):
            # blocked by data-boundary / routing / missing reservation, etc.
            with _transaction(engine) as c:
                c.execute(
                    sql("UPDATE code_task_runs SET status='blocked', phase='done', "
                         "decision_id=:d, error=:e, updated_at=now() WHERE id=:id"),
                    {"d": proposal.get("decision_id"), "e": f"PR not created: {status}", "id": run_id},
                )
                on_status_written(c, run_id)
            return {"status": "blocked", "done": True, **proposal}

        with _transaction(engine) as c:
            c.execute(
                sql("UPDATE code_task_runs SET status='completed', phase='done', "
                     "pull_request_url=:u, pull_request_number=:n, decision_id=:d, updated_at=now() WHERE id=:id"),
                {"u": proposal.get("pull_request_url"), "n": proposal.get("pull_request_number"),
                 "d": proposal.get("decision_id"), "id": run_id},
            )
            emit_event(c, project_id, "code_task.pr_opened", "boss", "code_task_run", run_id,
                       {"pull_request_url": proposal.get("pull_request_url"),
                        "decision_id": proposal.get("decision_id")})
        # A successful micro-VM is held for the bounded preview window so the app can
        # be served from the exact build rootfs. The sandbox service reaps the hold.
        if hasattr(provider, "release"):
            sid = getattr(provider, "last_sandbox_task_id", None)
            if sid and hasattr(provider, "hold"):
                provider.hold(sid, ttl_seconds=7200, reason="successful build available for preview")
            else:
                provider.release(sid)
        return {"status": "completed", "done": True, **proposal}

    except (SandboxError, RuntimeError) as exc:
        # A blank reason makes every retry blind — always record at least the exception type.
        reason = str(exc).strip() or f"{type(exc).__name__} with no message"
        fclass, rcode = classify_pipeline_exception(reason)
        with _transaction(engine) as c:
            _release(budget, c, project_id, reservation_id, f"code task error: {reason}", run_id=run_id)
            # Retain + record the micro-VM so the failure can be root-caused in the console.
            _persist_sandbox_id(c, run_id, getattr(provider, "last_sandbox_task_id", None))
            return _fail(c, run_id, project_id, reason,
                         failure_class=fclass, reason_code=rcode)
    finally:
        try:
            if identity_run is not None:
                # Run end, FIRST: its tokens, egress credential, "this build only" grant and GitHub
                # installation tokens all end with it — before anything below that could raise
                # (a teardown that fails must never leave the run's credentials alive).
                identity_runs.finish_code_task_run(engine, identity_run[0], org_id=_identity_org(engine, project_id))
        finally:
            # Its stages end with it: a build that finished, failed or now waits on a person stops
            # showing its agents as working (agent_acts; never raises).
            from .agent_acts import settle_code_task

            settle_code_task(engine, run_id)
            # Request/worker threads are pooled — a stale run_id here would mis-attribute
            # the next job's (or run_research's) llm_calls rows.
            clear_llm_context()
            if sandbox is not None:
                sandbox.teardown()
