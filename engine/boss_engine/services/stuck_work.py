"""WHY WORK IS WAITING, AND WHAT AN AGENT FOUND WHEN IT STOPPED MOVING. Nobody has to dig.

Two halves, one module, so every surface and the diagnosing agent read the SAME facts:

1. `wait_reason(...)` — THE "waiting for what" of a build. The Code Task header and its Now card,
   Project › Work rows and drawer, Agents at work: each said "Queued" / "Waiting" with nothing
   behind it. On the laptop (2026-11-07) four CVE builds said "Queued 0 of 7 · 1h 19m" for hours
   while every attempt crashed in five seconds. This reads the run, its job and the queue and
   says it plainly ("Waiting for a build slot: 2 in use by X and Y · next in about 4 min",
   "Waiting for you: give Forge a grant", "Stuck: every attempt crashed (30×) …"). Never a bare
   word.

2. `sweep(...)` / `diagnose(...)` — ALWAYS-ON DIAGNOSIS. Work with no progress for
   STUCK_MINUTES, work that failed or was blocked, and work paused on a person gets an
   investigation without anyone asking: BOSS gathers the evidence (run, job, its last crash,
   events, the queue), triages it with its own rules, and the Shepherd agent takes ONE turn
   through the one agent pipeline (AgentService.decide, model-agnostic; BOSSAPP-759) to choose
   the next move and say why. A safe move within autonomy (restart a dead job, put a lost one
   back in the queue, resume under a grant that now covers it) is taken at once; only when no
   safe move exists is ONE plain card raised saying exactly what a person must do. The result
   lives on the run (`finalize_ctx.diagnosis`) as five short steps — stuck → checked → cause →
   tried → next — which every surface draws as a small diagram (visibility rule).
"""
from __future__ import annotations

import json
import logging
import re
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text

from .run_payload import lean_finalize_ctx, run_columns

log = logging.getLogger("boss.stuck_work")

#: A build that has not left the queue, or not moved, for this long is investigated.
STUCK_MINUTES = 15
#: Attempts that crashed before reporting back, past which a build is crash-looping.
CRASH_LOOP_ATTEMPTS = 3
#: Model turns one sweep may spend (each is a governed, receipted call).
MAX_TURNS_PER_SWEEP = 3
#: A diagnosis is redone when its facts change, or after this long while still stuck.
REDIAGNOSE_MINUTES = 60
#: Fixes the Shepherd takes on ONE build before it stops and hands it to a person, whatever the
#: cause: an agent that keeps "fixing" the same stuck build for ever is worse than none.
MAX_FIXES_PER_ITEM = 3
#: Why BOSS does not fix it itself, per cause: the one line a person reads under "what to do".
WHY_NOT: dict[str, str] = {
    "no_grant": "Only a person can let an agent act for them.",
    "needs_model": "Only a person can connect a model (a subscription sign-in or an API key).",
    "review": "You asked to review always-on builds before they start.",
    "crash_loop": "It is BOSS's own bug: another attempt runs the same code.",
    "budget": "Raising a budget is a person's call.",
    "no_worker": "BOSS cannot start its own worker from inside it (infrastructure).",
    "failed": "The failure is in the work itself; trying again needs a person's go-ahead.",
    "quiet": "BOSS restarted the step and it still does not reach its agent.",
    "capped": "BOSS already tried its fixes and the work still does not move.",
    "executing_wedged": "Ending a live execution could lose its work; that is a person's call.",
}
#: An event a build writes every time a step starts over. The same one seen this many times in
#: its recent events, with no agent turn between, is a step that keeps restarting.
REPEAT_CYCLE = 3
#: A live worker (fresh heartbeat) inside a step with no new agent turn may be running something
#: long (a test suite, a build): it is left alone this long before the step is restarted.
LONG_STEP_MINUTES = 90
#: Who investigates. The Shepherd: BOSS's agent for work that stopped moving.
AGENT = "Shepherd"
ACTOR = "agent:shepherd"

LIVE_STATUSES = ("running", "queued", "repairing")
#: Moves that end or replace a build's job; never taken while its attempt is executing.
REPLACES_THE_JOB = frozenset({"restart_job", "restart_step", "retry_on_this_version",
                              "stop_crash_loop"})
ENDED_STATUSES = ("failed", "blocked")
WAITING_ON_PERSON = "waiting_on_person"
#: A build that finished while GitHub was down (BOSSAPP-922), said the same on every surface.
GITHUB_WAIT_WORDS = ("Waiting for GitHub · your work is saved here and will push when GitHub "
                     "is back")

# ───────────────────────────── small helpers ─────────────────────────────


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _mins(delta_seconds: float) -> int:
    return max(0, int(delta_seconds // 60))


def span_words(minutes: int) -> str:
    """12 -> "12 min", 135 -> "2h 15m"."""
    if minutes < 60:
        return f"{minutes} min"
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def _clip(value: Any, n: int = 160) -> str:
    from .redaction import redact_secrets

    # The sandbox tag is BOSS's bookkeeping, never words for a person (stranger test r6).
    s = " ".join(re.sub(r"\s*\[substrate=[^\]]*\]", "", str(value or "")).split())
    s = redact_secrets(s)
    from ..identity.redaction import redact_text

    s = redact_text(s, public=True)          # a secret's id is not words for a person either
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _names(titles: list[str]) -> str:
    titles = [t for t in titles if t]
    if not titles:
        return ""
    if len(titles) == 1:
        return titles[0]
    if len(titles) == 2:
        return f"{titles[0]} and {titles[1]}"
    return f"{titles[0]}, {titles[1]} and {len(titles) - 2} more"


def _short_title(title: Any) -> str:
    from .plain_words import plain_title

    first = plain_title((str(title or "").splitlines() or [""])[0].strip())
    return first if len(first) <= 40 else first[:39].rstrip() + "…"


# ───────────────────────────── crash capture ─────────────────────────────


def where_it_broke(exc: BaseException) -> str:
    """The deepest BOSS frame of a traceback: `person_wait.py:125 _load_run`."""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    own = [f for f in frames if "boss_engine" in f.filename or "/app/" in f.filename
           or "apps/" in f.filename]
    f = (own or frames or [None])[-1]
    if f is None:
        return ""
    return f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno} {f.name}"


def crash_words(exc: BaseException) -> str:
    return _clip(f"{type(exc).__name__}: {exc}", 240)


def record_step_crash(engine: Any, run_id: str, exc: BaseException) -> str:
    """Write what crashed onto the run (`finalize_ctx.last_crash`, counted) and an event, in its
    own transaction; return the words the step answers with. Never raises."""
    said = crash_words(exc)
    where = where_it_broke(exc)
    try:
        from .core import emit_event

        with engine.begin() as c:
            row = c.execute(text("SELECT project_id, finalize_ctx FROM code_task_runs "
                                 "WHERE id = :id"), {"id": run_id}).mappings().first()
            if row is None:
                return said
            prev = _as_dict(_as_dict(row["finalize_ctx"]).get("last_crash"))
            crash = {"type": type(exc).__name__, "message": said, "where": where,
                     "at": _now().isoformat(), "count": int(prev.get("count") or 0) + 1,
                     "first_at": prev.get("first_at") or _now().isoformat()}
            c.execute(text(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
                "jsonb_build_object('last_crash', CAST(:c AS jsonb)) WHERE id = :id"),
                {"c": json.dumps(crash), "id": run_id})
            emit_event(c, row["project_id"], "code_task.step_crashed", "boss", "code_task_run",
                       run_id, crash)
    except Exception:  # noqa: BLE001 — recording a crash must never become a second crash
        log.warning("step crash not recorded run_id=%s", run_id, exc_info=True)
    return f"{said}" + (f" (at {where})" if where else "")


# ───────────────────────────── the facts ─────────────────────────────


def _job(connection: Any, run_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, status, attempt, max_attempts, lease_owner, lease_expires_at, heartbeat_at, "
        "run_after, last_error, priority, created_at, updated_at, on_behalf_of, grant_id "
        "FROM jobs WHERE kind = 'code.task' AND payload->>'run_id' = :r "
        "ORDER BY created_at DESC LIMIT 1"), {"r": run_id}).mappings().first()
    return dict(row) if row else None


def _lineage_root(ctx: Mapping[str, Any], run_id: str) -> str:
    """The build a lineage of attempts started from (finalize_ctx.root_run_id), else itself."""
    return str(ctx.get("root_run_id") or run_id)


def _running_builds(connection: Any, project_id: Optional[str], exclude: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT r.id, r.title, r.project_id, j.created_at AS job_at, j.heartbeat_at, "
        "r.finalize_ctx->>'root_run_id' AS root, NOT EXISTS (SELECT 1 FROM heavy_slot_releases h "
        "WHERE h.job_id = j.id AND h.fence_epoch = j.fence_epoch) AS holding "
        "FROM jobs j JOIN code_task_runs r ON r.id = j.payload->>'run_id' "
        "WHERE j.kind = 'code.task' AND j.status IN ('leased', 'running') "
        "AND j.lease_expires_at > now() AND r.id <> :x ORDER BY j.created_at LIMIT 20"),
        {"x": exclude}).mappings().all()
    return [dict(r) for r in rows]


def _queue_position(connection: Any, job: Mapping[str, Any]) -> tuple[int, int]:
    """(this job's place among queued builds, how many are queued)."""
    rows = connection.execute(text(
        "SELECT id FROM jobs WHERE kind = 'code.task' AND status IN ('queued', 'failed_retryable') "
        "ORDER BY priority ASC, created_at ASC LIMIT 200")).scalars().all()
    ids = list(rows)
    place = ids.index(job["id"]) + 1 if job["id"] in ids else 0
    return place, len(ids)


def _typical_minutes(connection: Any, project_id: Optional[str]) -> Optional[int]:
    """Median minutes a finished build took in this project (last 10), else None."""
    vals = connection.execute(text(
        "SELECT EXTRACT(EPOCH FROM (updated_at - created_at)) / 60 FROM code_task_runs "
        "WHERE project_id = :p AND status = 'completed' ORDER BY updated_at DESC LIMIT 10"),
        {"p": project_id}).scalars().all()
    vals = sorted(float(v) for v in vals if v is not None and float(v) > 0)
    if not vals:
        return None
    return max(1, int(round(vals[len(vals) // 2])))


def _attempts_lost(run: Mapping[str, Any], job: Optional[Mapping[str, Any]]) -> int:
    ctx = _as_dict(run.get("finalize_ctx"))
    redelivered = ctx.get("redelivered_attempts") or []
    lost = len(redelivered) if isinstance(redelivered, list) else 0
    if job is not None:
        lost = max(lost, int(job.get("attempt") or 0) - int(job.get("max_attempts") or 3))
    return lost


def _decision(connection: Any, decision_id: Optional[str]) -> Optional[dict[str, Any]]:
    if not decision_id:
        return None
    row = connection.execute(text(
        "SELECT id, status, question, recommendation FROM decisions WHERE id = :d"),
        {"d": decision_id}).mappings().first()
    return dict(row) if row else None


# ───────────────────────────── 1. waiting for what ─────────────────────────────


def _needs_model(connection: Any, project_id: Any, since: Any = None
                 ) -> Optional[dict[str, Any]]:
    """The wait reason of work in a project with no usable model (model_readiness), or None.
    A person's move, with where to fix it (`href`)."""
    if not project_id:
        return None
    from . import model_readiness
    from ..config import get_settings

    if model_readiness.usable_model(connection, get_settings(), str(project_id)):
        return None
    s = _aware(since)
    return {"code": "needs_model", "who": "you", "words": model_readiness.WAITING_FOR_MODEL,
            "detail": "", "since": s.isoformat() if s else None, "eta_minutes": None,
            "href": model_readiness.SETUP_MODELS_HREF}


def wait_reason(connection: Any, run: Mapping[str, Any], *, job: Any = "load",
                now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """Why this build is not moving right now, in words, from real state. None while it is
    genuinely working (an agent is on it) or has ended well.

    Returns {code, who, words, detail, since, eta_minutes}:
      who = "you" (a person's move), "boss" (BOSS is on it / will retry), "queue" (its turn
      comes), "stuck" (nothing will move it without a fix).
    """
    now = now or _now()
    status = str(run.get("status") or "")
    phase = str(run.get("phase") or "")
    run_id = str(run.get("id") or run.get("run_id") or "")
    ctx = _as_dict(run.get("finalize_ctx"))
    if status in ("completed", "cancelled", "simulated"):
        return None
    if job == "load":
        job = _job(connection, run_id) if run_id else None

    def out(code: str, who: str, words: str, detail: str = "", since: Any = None,
            eta: Optional[int] = None) -> dict[str, Any]:
        s = _aware(since)
        return {"code": code, "who": who, "words": words, "detail": detail,
                "since": s.isoformat() if s else None, "eta_minutes": eta}

    # A person's move first: it is never "stuck".
    if status == WAITING_ON_PERSON:
        pw = _as_dict(ctx.get("person_wait"))
        if phase == "awaiting_manager" and pw.get("offered_to"):
            # BOSSAPP-885: the org chart's chain holds it — its manager may take it over first.
            manager = str(pw["offered_to"]).split(":", 1)[-1].replace("_", " ").title()
            return out("manager", "boss",
                       f"Waiting for {manager} (its manager) to take it over, then a person",
                       _clip(pw.get("ask") or "", 300), pw.get("opened_at"))
        builder = pw.get("builder") or "the builder"
        return out("person_grant", "you",
                   f"Waiting for you: let {builder} build for you (a standing grant)",
                   _clip(pw.get("ask") or "", 300), pw.get("opened_at"))
    if status == "waiting_on_environment":
        # BOSSAPP-1561 (environment_blockers): no internet, a login, a usage limit, the disk.
        # The run's state carries what it waits on; the words and the fix are the module's own.
        from .environment_blockers import wait_reason_for

        return wait_reason_for(_as_dict(ctx.get("waiting_on_environment")))
    if status == "waiting_for_github":
        # BOSSAPP-922: the build is done and its commits are safe in the repository's local
        # mirror; the push-pending job pushes them and opens the PR when GitHub answers.
        pending = None
        try:
            with connection.begin_nested():
                pending = connection.execute(text(
                    "SELECT attempts, next_attempt_at, last_error, status FROM repo_push_pending "
                    "WHERE run_id = :r ORDER BY created_at DESC LIMIT 1"),
                    {"r": run_id}).mappings().first()
        except Exception:  # noqa: BLE001 — the words stand without the row
            pending = None
        detail = _clip(_as_dict(ctx.get("github_pending")).get("reason") or "", 300)
        eta = None
        nxt = None
        if pending:
            nxt = _aware(pending["next_attempt_at"])
            eta = max(0, int((nxt - now).total_seconds() // 60)) if nxt else None
            detail = _clip(f"{pending['attempts']} push tries so far"
                           + (f"; last: {pending['last_error']}" if pending["last_error"] else ""), 300)
        # THE WORDS EVERY SURFACE SHOWS (BOSSAPP-922): waiting, never failed; the next try's
        # time rides along (`next_at`) so a screen can say "next try 14:32".
        said = out("github", "boss", GITHUB_WAIT_WORDS, detail, run.get("updated_at"), eta)
        said["next_at"] = nxt.isoformat() if nxt else None
        return said
    from .build_waits import why_waiting

    dec = _decision(connection, run.get("decision_id"))
    asked = why_waiting(phase, (dec or {}).get("status"))
    if asked and status not in ("failed",):
        return out("person", "you", f"Waiting for you: {asked}",
                   _clip((dec or {}).get("question") or "", 300), run.get("updated_at"))

    # HANDED ON, NOT FAILED (continuation.py): an attempt whose repair continued elsewhere says
    # where it went and how that ended — never "Blocked: … press Retry" on it.
    from .continuation import continued_in

    cont = continued_in(connection, run)
    if cont is not None:
        said = out("continued", "boss", cont["words"], "Open that attempt for its outcome.",
                   run.get("updated_at"))
        from .project_experience.common import href as _href

        said["run_id"] = cont["run_id"]
        said["href"] = _href(run.get("project_id"), area="code_tasks", build=cont["run_id"])
        return said

    if status in ENDED_STATUSES:
        diag = _as_dict(ctx.get("diagnosis"))
        # The Shepherd's words only when they are about THIS ending (not an earlier one).
        fresh = _aware(diag.get("at")) and _aware(run.get("updated_at")) and \
            _aware(diag.get("at")) >= _aware(run.get("updated_at")) - timedelta(minutes=5)
        from .plain_words import plain_sentence

        words = ("Blocked: " if status == "blocked" else "Failed: ") + _clip(plain_sentence(
            (diag.get("cause") if fresh else None) or run.get("error") or diag.get("cause")
            or "no reason was recorded"), 140)
        return out(status, "you" if diag.get("needs_person") or status == "blocked" else "boss",
                   words, _clip(run.get("error") or "", 300), run.get("updated_at"))

    if status not in LIVE_STATUSES:
        return None

    # The job's own verdict outranks every timing guess.
    crash = _as_dict(ctx.get("last_crash"))
    lost = _attempts_lost(run, job)
    if job is None:
        if phase == "queued" or status == "queued":
            return out("no_job", "stuck", "Stuck: nothing is carrying it (no job in the queue)",
                       "BOSS will restart it.", run.get("created_at"))
        return None
    jstatus = str(job.get("status") or "")
    if jstatus in ("deadlettered", "failed_final", "cancelled"):
        err = _as_dict(job.get("last_error")).get("message") or ""
        return out("job_ended", "stuck", "Stuck: its job ended and the build never noticed",
                   _clip(err, 300), job.get("updated_at"))
    if lost >= CRASH_LOOP_ATTEMPTS or (crash and int(crash.get("count") or 0) >= CRASH_LOOP_ATTEMPTS):
        n = max(lost, int(crash.get("count") or 0))
        what = crash.get("message") or "each attempt stopped before it could report back"
        return out("crash_loop", "stuck", f"Stuck: every attempt crashed ({n}×)",
                   _clip(what, 300), crash.get("first_at") or run.get("created_at"))
    lease = _aware(job.get("lease_expires_at"))
    if jstatus in ("leased", "running") and lease is not None and lease < now:
        silent = _mins((now - lease).total_seconds())
        return out("lost", "boss", f"Its worker stopped answering {span_words(silent)} ago",
                   "BOSS puts it back in the queue; it restarts the step it was on.", lease)
    if jstatus in ("leased", "running"):
        if phase in ("queued", "provisioning", ""):
            return out("starting", "boss", "Starting: a worker has it", "", job.get("heartbeat_at"))
        # IT GAVE ITS HEAVY-BUILD SLOT BACK WHILE IT THOUGHT AND WAITS TO TAKE IT AGAIN
        # (heavy_slot): said, with who holds it, never "working".
        from .heavy_slot import waiting_row

        wait = waiting_row(connection, run_id)
        if wait is not None:
            holders = [r for r in _running_builds(connection, run.get("project_id"), run_id)
                       if r.get("holding")]
            names = _names([_short_title(r["title"]) for r in holders[:2]])
            return out("heavy_slot", "queue",
                       "Waiting for the heavy-build slot" + (f": in use by {names}" if names else ""),
                       "It thinks without the slot and takes it back, in order, before it runs "
                       "installs, tests or the app. This wait does not count against its time.",
                       wait.get("waiting_since"))
        return None  # an agent is on it: working, not waiting

    # Queued: what it waits for, from what the claim path wrote.
    err = _as_dict(job.get("last_error"))
    run_after = _aware(job.get("run_after"))
    eta_retry = _mins((run_after - now).total_seconds()) + 1 if run_after and run_after > now else None
    code = str(err.get("code") or err.get("kind") or "")
    if jstatus == "failed_retryable":
        return out("retrying", "boss",
                   f"Retrying{' in about ' + span_words(eta_retry) if eta_retry else ' now'} "
                   f"after: {_clip(err.get('message') or 'an error', 90)}",
                   _clip(err.get("message") or "", 300), job.get("updated_at"), eta_retry)
    # NO MODEL, SAID AS THAT (stranger test r3, 2026-11-18): a queued build with no model to run
    # on read as "Waiting for budget" or as next in line. It waits for a person to add a model.
    # After the job's own verdicts (a crash loop, a lost worker, a retry) and before every wait.
    needs = _needs_model(connection, run.get("project_id"), job.get("updated_at"))
    if needs is not None:
        return needs
    if code == "budget_hold" or ctx.get("budget_wait_since"):
        return out("budget", "you", "Waiting for budget: the project's cap is reached",
                   _clip(err.get("message") or "Raise the cap or wait for spend to free up.", 300),
                   ctx.get("budget_wait_since") or job.get("updated_at"))
    running = _running_builds(connection, run.get("project_id"), run_id)
    # ITS OWN REPAIR IS NOT A QUEUE (e2e recipe-box): a slot held by an attempt of this same
    # build is this build moving, never "Waiting for a build slot … next in about 1h 17m".
    mine = _lineage_root(ctx, run_id)
    own = [r for r in running if mine in (str(r.get("root") or ""), str(r["id"]))
           or str(r.get("root") or "") == run_id]
    if own and len(own) == len(running):
        return out("own_repair", "boss",
                   f"Its repair is running: {_short_title(own[0]['title'])}",
                   "This build's own next attempt holds the slot; nothing else is ahead of it.",
                   job.get("updated_at"))
    running = [r for r in running if r not in own]
    names = _names([_short_title(r["title"]) for r in running[:2]])
    typical = _typical_minutes(connection, run.get("project_id"))
    eta_slot: Optional[int] = None
    if running and typical:
        started = [_aware(r["job_at"]) for r in running if r.get("job_at")]
        if started:
            oldest = min(s for s in started if s is not None)
            eta_slot = max(1, typical - _mins((now - oldest).total_seconds()))
    in_use = (f"{len(running)} in use by {names}" if running else "")
    if code == "host_capacity":
        # WHY THE DOCTOR IS NOT ADDING A SLOT (capacity_steward), on the item that waits.
        from .capacity_steward import busy_note

        _note = busy_note(connection)
        if _note:
            err = {**err, "message": f"{err.get('message') or ''} {_note}.".strip()}
    if code == "host_capacity":
        # The builds that hold the heavy slot are what it waits for; the ones thinking with
        # their slot given back are not in its way (heavy_slot).
        holding = [r for r in running if r.get("holding", True)]
        if err.get("hold") in ("memory_critical", "memory_elevated"):
            # MEMORY PRESSURE, SAID AS THAT (Phase 0b-C): not a slot, the machine's memory.
            return out("host", "queue",
                       f"Admission control: holding while memory is {err.get('pressure') or 'under pressure'}",
                       _clip(err.get("message") or "", 300), job.get("updated_at"), None)
        if holding and len(holding) < len(running):
            in_use = f"{len(holding)} in use by {_names([_short_title(r['title']) for r in holding[:2]])}"
        return out("host", "queue",
                   "Waiting for room on this machine" + (f": {in_use}" if in_use else ""),
                   _clip(err.get("message") or "", 300), job.get("updated_at"), eta_slot)
    if code == "yielded_to_operator":
        return out("yielded", "queue", "Waiting: a person's build goes first",
                   _clip(err.get("waiting_for") or err.get("message") or "", 300),
                   job.get("updated_at"), eta_slot)
    if code and ("quota" in code or "allocation" in code or "tracker" in code
                 or err.get("message") == "Job is waiting for tracked quota allocation."):
        return out("quota", "queue",
                   "Waiting for a build slot" + (f": {in_use}" if in_use else "")
                   + (f" · next in about {span_words(eta_slot)}" if eta_slot else ""),
                   f"Held by the project's work allocation ({code.replace('_', ' ')}).",
                   job.get("updated_at"), eta_slot)
    place, total = _queue_position(connection, job)
    waited = _mins((now - (_aware(job.get("created_at")) or now)).total_seconds())
    if running:
        words = (f"Waiting for a build slot: {in_use}"
                 + (f" · next in about {span_words(eta_slot)}" if eta_slot else ""))
        detail = f"Place {place} of {total} in the queue." if place else ""
        from .capacity_steward import busy_note

        _note = busy_note(connection)
        if _note:
            detail = f"{detail} {_note}.".strip()
        return out("slot", "queue", words, detail, job.get("created_at"), eta_slot)
    if waited >= STUCK_MINUTES:
        return out("no_worker", "stuck",
                   f"Stuck: queued {span_words(waited)} and no worker has taken it",
                   "Nothing else is running, so a worker should have picked it up.",
                   job.get("created_at"))
    return out("next", "queue", "Next in line for a worker"
               + (f" (place {place} of {total})" if total > 1 and place else ""),
               "", job.get("created_at"))


def wait_reasons(connection: Any, runs: list[Mapping[str, Any]]) -> dict[str, Optional[dict]]:
    """`wait_reason` for several runs (Project › Work, Agents at work). Never raises."""
    out: dict[str, Optional[dict]] = {}
    for r in runs:
        rid = str(r.get("id") or r.get("run_id") or "")
        if not rid:
            continue
        try:
            with connection.begin_nested():
                full = r if "finalize_ctx" in r else _load(connection, rid) or r
                out[rid] = wait_reason(connection, full)
        except Exception:  # noqa: BLE001 — a row with no reason still renders
            log.warning("wait_reason failed run_id=%s", rid, exc_info=True)
            out[rid] = None
    return out


def _load(connection: Any, run_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text("SELECT " + run_columns() + " FROM code_task_runs WHERE id = :id"),
                             {"id": run_id}).mappings().first()
    return dict(row) if row else None


# ───────────────────────────── 2. the investigation ─────────────────────────────

#: The moves the Shepherd may choose. `acts` = BOSS does it itself, now, within autonomy.
MOVES: dict[str, dict[str, Any]] = {
    "restart_job": {"acts": True, "label": "Restart its job",
                    "means": "Put a fresh job in the queue for this build: its old one ended or "
                             "was lost, so nothing is carrying it. The build resumes from the "
                             "stage it reached."},
    "requeue_lost": {"acts": True, "label": "Hand it back to the queue",
                     "means": "Its worker stopped answering: release the lease so another worker "
                              "slot takes it now."},
    "resume_under_grant": {"acts": True, "label": "Resume under the grant",
                           "means": "A person's standing grant now covers this build: resume it "
                                    "under that grant."},
    "stop_crash_loop": {"acts": True, "label": "Stop retrying, report it",
                        "means": "Every attempt crashed the same way before it could report: "
                                 "stop re-running it (another attempt changes nothing), mark it "
                                 "failed with the crash, and tell a person what to do."},
    "restart_step": {"acts": True, "label": "Restart the step",
                     "means": "Nothing recorded says why it stopped: end its current job and start "
                              "the step again on a fresh one (bounded: at most "
                              f"{MAX_FIXES_PER_ITEM} fixes per build, then a person is asked)."},
    "retry_on_this_version": {"acts": True, "label": "Try once on this version",
                              "means": "Every attempt was lost while an older BOSS ran, so none "
                                       "of them says anything about this version: run it once "
                                       "more here. If it fails again, the reason is recorded."},
    "wait": {"acts": False, "label": "Let it wait",
             "means": "It is waiting for something that frees up by itself (a slot, a retry "
                      "timer, budget headroom): nothing to do but say so."},
    "ask_person": {"acts": False, "label": "Ask a person",
                   "means": "Only a person can unblock it: raise ONE plain card that says what "
                            "they must do and why."},
}


def progress_clock(run: Mapping[str, Any], last_turn: Any = None) -> datetime:
    """When this build last showed progress: its start, its last agent turn, or the moment the
    Shepherd last restarted it (a fresh start is a fresh clock — it re-diagnosed a build 30
    seconds after restarting it on the laptop, 2026-11-07, and called it stuck for 268 min)."""
    ctx = _as_dict(run.get("finalize_ctx"))
    marks = (_aware(run.get("created_at")), _aware(last_turn), _aware(ctx.get("shepherd_fixed_at")),
             _aware(ctx.get("retried_after_upgrade")))
    return max([d for d in marks if d is not None] or [_now()])


def last_turn_at(connection: Any, run_id: str) -> Optional[datetime]:
    return _aware(connection.execute(text(
        "SELECT max(created_at) FROM agent_turns WHERE code_task_run_id = :r"), {"r": run_id}).scalar())


def moved_since(connection: Any, run: Mapping[str, Any], at: Any) -> bool:
    """The build is moving again after `at`: still live (or finished well) and an agent took a
    turn after it. THE one test every surface uses to drop a stale "stuck" (the diagnosis on the
    page, the Shepherd's card, an always-on squad's "stuck" ask)."""
    since = _aware(at)
    status = str(run.get("status") or "")
    if since is None:
        return False
    if status == "completed":
        return True
    if status not in LIVE_STATUSES:
        return False
    turn = last_turn_at(connection, str(run.get("id") or ""))
    return bool(turn and turn > since)


def evidence(connection: Any, run_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Everything the Shepherd reads about one build: the run, its job, its last crash, the
    queue around it, its recent events and agent turns. Small, redacted, no secrets."""
    now = now or _now()
    run = _load(connection, run_id) or {}
    if not run:
        return {}
    ctx = _as_dict(run.get("finalize_ctx"))
    job = _job(connection, run_id)
    events = connection.execute(text(
        "SELECT event_type, created_at, data FROM events WHERE entity_id = :r "
        "ORDER BY created_at DESC LIMIT 12"), {"r": run_id}).mappings().all()
    turns = connection.execute(text(
        "SELECT max(created_at) AS last, count(*) AS n FROM agent_turns "
        "WHERE code_task_run_id = :r"), {"r": run_id}).mappings().first() or {}
    deadletter = None
    if job and job.get("status") == "deadlettered":
        deadletter = connection.execute(text(
            "SELECT reason, created_at FROM deadletters WHERE source_kind = 'job' AND source_id = :j "
            "ORDER BY created_at DESC LIMIT 1"), {"j": job["id"]}).mappings().first()
    created = _aware(run.get("created_at")) or now
    last_turn = _aware(turns.get("last"))
    progress_at = progress_clock(run, last_turn)
    reason = wait_reason(connection, run, job=job, now=now)
    jobs = connection.execute(text(
        "SELECT status, count(*) AS n FROM jobs WHERE kind = 'code.task' AND payload->>'run_id' = :r "
        "GROUP BY status ORDER BY status"), {"r": run_id}).mappings().all()
    return {
        "executing": executing_now(connection, run_id),
        "executing_horizon_minutes": _turn_horizon_minutes(),
        "run": {"id": run_id, "project_id": run.get("project_id"), "title": _short_title(run.get("title")),
                "status": run.get("status"), "phase": run.get("phase"),
                "error": _clip(run.get("error"), 400),
                "age_minutes": _mins((now - created).total_seconds()),
                "minutes_without_progress": _mins((now - progress_at).total_seconds()),
                "agent_turns": int(turns.get("n") or 0)},
        "job": None if job is None else {
            "id": job["id"], "status": job.get("status"), "attempt": job.get("attempt"),
            "max_attempts": job.get("max_attempts"), "holder": job.get("lease_owner"),
            "lease_expired_minutes_ago": (_mins((now - _aware(job["lease_expires_at"])).total_seconds())
                                          if _aware(job.get("lease_expires_at"))
                                          and _aware(job["lease_expires_at"]) < now else None),
            "last_error": _clip(_as_dict(job.get("last_error")).get("message"), 300),
            "carries_grant": bool(job.get("grant_id")),
            "heartbeat_minutes_ago": (_mins((now - _aware(job["heartbeat_at"])).total_seconds())
                                      if _aware(job.get("heartbeat_at")) else None),
            "lost_on_older_boss": bool(_as_dict(job.get("last_error")).get("lost_on_older_boss"))
            or _older_boss(job, ctx)},
        "retried_after_upgrade": bool(ctx.get("retried_after_upgrade")),
        "attempts_lost": _attempts_lost(run, job),
        "last_crash": _as_dict(ctx.get("last_crash")) or None,
        "person_wait": {k: v for k, v in _as_dict(ctx.get("person_wait")).items()
                        if k in ("builder", "ask", "blocker_type", "decision_id", "opened_at")}
        or None,
        "deadletter": _clip((deadletter or {}).get("reason"), 300) if deadletter else None,
        "wait_reason": reason,
        "recent_events": [{"type": e["event_type"],
                           "at": (_aware(e["created_at"]) or now).isoformat()} for e in events],
        "job_history": {str(j["status"]): int(j["n"]) for j in jobs},
        "last_event": ({"type": events[0]["event_type"],
                        "minutes_ago": _mins((now - (_aware(events[0]["created_at"]) or now))
                                             .total_seconds())} if events else None),
        "previous_diagnosis": {k: _as_dict(ctx.get("diagnosis")).get(k)
                               for k in ("signature", "chosen", "at")}
        if ctx.get("diagnosis") else None,
    }


def _turn_horizon_minutes() -> int:
    """How long an executing attempt may go without a sign of progress before a person is asked:
    one agent turn's horizon (run_liveness.stall_horizon_seconds)."""
    from . import run_liveness
    from ..config import get_settings

    try:
        return int(run_liveness.stall_horizon_seconds(get_settings()) // 60)
    except Exception:  # noqa: BLE001 — the default horizon
        return int(run_liveness.MIN_HORIZON_SECONDS // 60)


def executing_now(connection: Any, run_id: str) -> bool:
    """run_liveness.executing_now: the one answer every remedy reads."""
    from . import run_liveness

    return run_liveness.executing_now(connection, run_id)


def _older_boss(job: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """Every lost attempt of this job happened while an OLDER BOSS ran: its last sign of life and
    its last recorded crash both predate this process. Then those attempts say nothing about the
    code running now, and one try on this version is the honest next step."""
    from .jobs import PROCESS_STARTED_AT

    seen = _aware(job.get("heartbeat_at")) or _aware(job.get("lease_expires_at"))
    crash_at = _aware(_as_dict(ctx.get("last_crash")).get("at"))
    return bool(seen and seen <= PROCESS_STARTED_AT and (crash_at is None or crash_at <= PROCESS_STARTED_AT))


def triage(ev: Mapping[str, Any]) -> dict[str, Any]:
    """BOSS's own reading of the facts: the likely cause (with its evidence), the moves that are
    permissible, and the move its rules would take. A HINT for the Shepherd, never the decider
    when a model answers; the answer when none does. Pure."""
    run = ev.get("run") or {}
    job = ev.get("job") or {}
    crash = ev.get("last_crash") or {}
    reason = ev.get("wait_reason") or {}
    code = str(reason.get("code") or "")
    pw = ev.get("person_wait") or {}

    def t(cause_code: str, cause: str, proof: str, moves: list[str], pick: str,
          nxt: str, who: str) -> dict[str, Any]:
        return {"cause_code": cause_code, "cause": cause, "proof": proof, "moves": moves,
                "pick": pick, "next": nxt, "who": who, "why_not": WHY_NOT.get(cause_code, "")}

    if ev.get("executing") and run.get("status") in LIVE_STATUSES:
        # NO REMEDY REPLACES A LIVE EXECUTION (REC-34, run_liveness): after a worker restart the
        # build went on in the API, and two "restart the step" fixes cancelled its job twice.
        # But a live execution silent past one agent turn's horizon is wedged, not working:
        # a person is asked (BOSS never ends a live execution itself).
        horizon = int(ev.get("executing_horizon_minutes") or 0)
        quiet = int(run.get("minutes_without_progress") or 0)
        if horizon and quiet >= horizon:
            return t("executing_wedged",
                     f"It is executing in BOSS but has shown no progress for {span_words(quiet)}",
                     f"The attempt is still live in this BOSS, longer than one agent turn may take "
                     f"({span_words(horizon)}) with no agent turn or state change.",
                     ["ask_person"], "ask_person",
                     "Open its log: if it is stuck, cancel it or press Retry. BOSS does not end a "
                     "live execution on its own.", "you")
        return t("executing", "It is running inside BOSS now",
                 "BOSS is executing this attempt at this moment (an agent or its tests are inside "
                 "a long step); a worker restart or a quiet step does not stop it.",
                 ["wait"], "wait",
                 "Nothing: BOSS leaves it running and looks again once that execution ends.",
                 "boss")
    if pw.get("blocker_type") == "always_on_review":
        return t("review", f"Waiting for your review before {pw.get('builder') or 'its builder'} starts",
                 "An always-on squad decided it; this project reviews always-on builds before they "
                 "start (Project ▸ Settings ▸ Autonomy & budget).",
                 ["ask_person"], "ask_person",
                 "Approve the card to let it start on the project's Captain authority, or reject it.",
                 "you")
    if code == "manager":
        return t("manager", reason.get("words") or "Its manager may take it over first",
                 "The org chart's chain holds it: its manager agent is offered the work before a "
                 "person is asked (BOSSAPP-885).", ["wait"], "wait",
                 "BOSS asks the next manager, then a person, if nobody takes it over in time.",
                 "boss")
    if code == "needs_model":
        return t("needs_model", "No model is connected",
                 "Setup › Models has no usable model for this project, so nothing can run it.",
                 ["ask_person"], "ask_person",
                 "Add a model in Setup › Models, then press Retry.", "you")
    if code == "person_grant" or pw.get("blocker_type") == "authority_no_grant":
        return t("no_grant", f"No person's grant lets {pw.get('builder') or 'its builder'} act",
                 "Started by an always-on agent, not a person; the build refused to run without "
                 "a grant (identity: no_grant).",
                 ["resume_under_grant", "ask_person"], "ask_person",
                 f"Give {pw.get('builder') or 'the builder'} a standing grant (My account ▸ "
                 "Agents acting for me); BOSS resumes it by itself.", "you")
    if (code == "crash_loop" and job.get("lost_on_older_boss")
            and not ev.get("retried_after_upgrade")):
        return t("lost_on_older_boss", "Every attempt crashed on the previous BOSS version",
                 f"{ev.get('attempts_lost')} attempts of job {job.get('id')}, none reported back, "
                 "all before this BOSS started",
                 ["retry_on_this_version", "ask_person"], "retry_on_this_version",
                 "BOSS tries it once on this version; if it stops again, the reason is shown "
                 "here.", "boss")
    if code == "crash_loop" or (crash and int(crash.get("count") or 0) >= CRASH_LOOP_ATTEMPTS):
        where = f" at {crash.get('where')}" if crash.get("where") else ""
        return t("crash_loop", f"BOSS crashes running this build{where}",
                 f"{ev.get('attempts_lost') or crash.get('count')} attempts, each ended in seconds: "
                 f"{crash.get('message') or job.get('last_error') or 'no report reached the queue'}",
                 ["stop_crash_loop", "ask_person"], "stop_crash_loop",
                 "It needs a BOSS fix: send the crash (Details) to your BOSS admin, then press "
                 "Retry.", "you")
    if code == "job_ended":
        return t("job_ended", "Its job ended and the build was never told",
                 f"job {job.get('id')} is {job.get('status')}: {ev.get('deadletter') or job.get('last_error') or ''}",
                 ["restart_job", "ask_person"], "restart_job",
                 "BOSS restarted its job; it resumes from the stage it reached.", "boss")
    if code == "no_job":
        return t("no_job", "Nothing is carrying this build", "No code.task job exists for it.",
                 ["restart_job", "ask_person"], "restart_job",
                 "BOSS restarted its job.", "boss")
    if code == "lost":
        return t("lost_lease", "Its worker stopped answering",
                 f"lease held by {job.get('holder')} expired {job.get('lease_expired_minutes_ago')} min ago",
                 ["requeue_lost", "ask_person"], "requeue_lost",
                 "BOSS handed it back to the queue; another worker slot takes it.", "boss")
    if code in ("slot", "quota", "host", "yielded", "next", "retrying", "starting"):
        return t(code, reason.get("words") or "It is waiting its turn", reason.get("detail") or "",
                 ["wait"], "wait", reason.get("words") or "It runs when its turn comes.", "boss")
    if code == "budget":
        return t("budget", "The project's budget cap is reached", reason.get("detail") or "",
                 ["wait", "ask_person"], "ask_person",
                 "Raise the project's budget cap, or wait for spend to free up.", "you")
    if code == "no_worker":
        return t("no_worker", "No worker is taking work from the queue",
                 reason.get("words") or "", ["ask_person"], "ask_person",
                 "Restart BOSS's worker (boss restart worker); queued builds then start.", "you")
    if (run.get("status") == "failed" and job.get("lost_on_older_boss")
            and not ev.get("retried_after_upgrade")):
        return t("lost_on_older_boss", "Every attempt was lost on the previous BOSS version",
                 f"job {job.get('id')}: {job.get('attempt')} attempts, none reported back, all "
                 "before this BOSS started",
                 ["retry_on_this_version", "ask_person"], "retry_on_this_version",
                 "BOSS tries it once on this version; if it stops again, the reason is shown "
                 "here.", "boss")
    if code == "continued":
        return t("continued", reason.get("words") or "Its repair continued in the next attempt",
                 reason.get("detail") or "", ["wait"], "wait",
                 "Open the next attempt for its outcome; nothing is needed on this one.", "boss")
    if code == "own_repair":
        return t("own_repair", reason.get("words") or "Its repair is running",
                 reason.get("detail") or "", ["wait"], "wait",
                 "Nothing: its own next attempt is working on it.", "boss")
    if run.get("status") in ENDED_STATUSES:
        raw_err = str(run.get("error") or "no reason recorded").strip()
        for prefix in ("It failed: ", "Failed: "):
            if raw_err.startswith(prefix):
                raw_err = raw_err[len(prefix):].strip()
                break
        return t("failed", _clip(raw_err or "no reason recorded", 120),
                 _clip(run.get("error") or "", 300), ["ask_person"], "ask_person",
                 "Read the failure and press Retry, or change the request.", "you")
    # NO RULE MATCHED. Never "no recorded cause": investigate what the run, its job, its job
    # history and its events show, say the likely cause with that evidence (or exactly what was
    # checked and what is still unknown), and take the safe fix -- restart the step -- first.
    found = investigate_quiet(ev)
    if found["pick"] == "wait":
        return t("quiet", found["cause"], found["proof"], ["wait", "restart_step", "ask_person"],
                 "wait", f"BOSS leaves it running and restarts the step if it is still quiet "
                         f"after {span_words(LONG_STEP_MINUTES)}.", "boss")
    return t("quiet", found["cause"], found["proof"], ["restart_step", "ask_person"],
             "restart_step",
             "BOSS restarted the step; it resumes from the stage it reached. If it still does not "
             f"move after {MAX_FIXES_PER_ITEM} fixes, BOSS asks you with what it found.", "boss")


def investigate_quiet(ev: Mapping[str, Any]) -> dict[str, str]:
    """The likely cause of a build that is not moving when no rule names one, from the facts
    alone: its job (holder, heartbeat, attempts), its job history, its recent events (a step
    that keeps starting over), its crash record and its agent turns. Pure.
    Returns {cause, proof, checked, unknown, pick}: pick is `restart_step`, or `wait` while a
    live worker may still be inside a long step."""
    run = ev.get("run") or {}
    job = ev.get("job") or {}
    events = ev.get("recent_events") or []
    span = span_words(int(run.get("minutes_without_progress") or 0))
    turns = int(run.get("agent_turns") or 0)
    checked = []
    if job:
        hb = job.get("heartbeat_minutes_ago")
        checked.append(f"job {job.get('status')}, attempt {job.get('attempt')} of "
                       f"{job.get('max_attempts')}"
                       + (f", held by {job.get('holder')}" if job.get("holder") else "")
                       + (f", heartbeat {span_words(int(hb))} ago" if hb is not None else ""))
    else:
        checked.append("no job")
    history = ev.get("job_history") or {}
    if sum(history.values()) > 1:
        checked.append("job history: " + ", ".join(f"{n} {k}" for k, n in sorted(history.items())))
    last = ev.get("last_event") or {}
    checked.append(f"{len(events)} recent events"
                   + (f" (last: {str(last.get('type')).split('.')[-1].replace('_', ' ')}, "
                      f"{span_words(int(last.get('minutes_ago') or 0))} ago)" if last else ""))
    checked.append("crash record: " + ("yes" if ev.get("last_crash") else "none"))
    checked.append(f"{turns} agent turns")
    counts: dict[str, int] = {}
    for e in events:
        counts[str(e.get("type"))] = counts.get(str(e.get("type")), 0) + 1
    repeating = sorted((k for k, n in counts.items() if n >= REPEAT_CYCLE and
                        not k.startswith("code_task.diagnos")), key=lambda k: -counts[k])
    stage = (repeating[0].split(".")[-1].replace("_", " ") if repeating else "")
    attempt, cap = int(job.get("attempt") or 0), int(job.get("max_attempts") or 0)
    quiet_for = int(run.get("minutes_without_progress") or 0)
    hb = job.get("heartbeat_minutes_ago") if job else None
    alive = hb is not None and int(hb) <= 5
    pick = "restart_step"
    if cap and attempt > cap:
        cause = f"Its job was handed out {attempt} times (limit {cap}) and never reached an agent"
        proof = (f"Each attempt started over without an agent turn for {span}; the queue kept "
                 "redelivering it instead of failing it.")
    elif repeating:
        cause = f"It keeps starting over at '{stage}' and never reaches its agent"
        proof = (f"'{stage}' appears {counts[repeating[0]]} times in its last {len(events)} events "
                 f"with {turns} agent turns in {span}: each attempt dies after setup.")
    elif alive and turns > 0 and quiet_for < LONG_STEP_MINUTES:
        cause = "A worker is still inside a long step (no new agent turn yet)"
        proof = (f"{job.get('holder') or 'A worker'} renewed the lease {span_words(int(hb))} ago "
                 f"and the step is not cycling; its last agent turn was {span} ago.")
        pick = "wait"
    elif alive and turns == 0:
        cause = "A worker holds it and is alive, but its step never started an agent"
        proof = (f"{job.get('holder') or 'A worker'} renewed the lease "
                 f"{span_words(int(hb))} ago; no agent turn in {span}.")
    elif last and int(last.get("minutes_ago") or 0) >= STUCK_MINUTES:
        cause = f"It went silent after '{str(last.get('type')).split('.')[-1].replace('_', ' ')}'"
        proof = (f"Nothing recorded for {span_words(int(last.get('minutes_ago') or 0))}: no event, "
                 "no agent turn, no crash.")
    else:
        cause = f"No agent turn for {span}, and nothing recorded says why"
        proof = "Checked: " + "; ".join(checked) + "."
    return {"cause": cause, "proof": proof, "checked": "; ".join(checked), "pick": pick,
            "unknown": "why the step does not reach its agent (the worker log on the host has "
                       "the rest)"}


def signature(ev: Mapping[str, Any], tri: Mapping[str, Any]) -> str:
    run = ev.get("run") or {}
    return f"{tri.get('cause_code')}|{run.get('status')}|{run.get('phase')}"


def _steps(ev: Mapping[str, Any], tri: Mapping[str, Any], *, chosen: str, tried: str,
           nxt: str, who: str) -> list[dict[str, Any]]:
    run = ev.get("run") or {}
    job = ev.get("job") or {}
    stuck_for = int(run.get("minutes_without_progress") or 0)
    if run.get("status") in ENDED_STATUSES:
        stuck = {"k": "stuck", "label": "Failed" if run.get("status") == "failed" else "Blocked",
                 "detail": _clip(run.get("error") or "", 200)}
    elif run.get("status") == WAITING_ON_PERSON:
        stuck = {"k": "stuck", "label": "Paused", "detail": "Waiting on a person"}
    else:
        stuck = {"k": "stuck", "label": f"No progress {span_words(stuck_for)}",
                 "detail": (ev.get("wait_reason") or {}).get("words") or ""}
    checked_bits = []
    if job:
        checked_bits.append(f"job {job.get('status')} (attempt {job.get('attempt')} of "
                            f"{job.get('max_attempts')})")
    if ev.get("last_crash"):
        checked_bits.append(f"{(ev['last_crash'] or {}).get('count')} crashes")
    checked_bits.append(f"{len(ev.get('recent_events') or [])} events")
    checked_bits.append(f"{run.get('agent_turns') or 0} agent turns")
    return [
        stuck,
        {"k": "checked", "label": "Job, events, log", "detail": "; ".join(checked_bits)},
        {"k": "cause", "label": _clip(tri.get("cause"), 60), "detail": _clip(tri.get("proof"), 300)},
        {"k": "tried", "label": MOVES.get(chosen, {}).get("label", chosen), "detail": _clip(tried, 300)},
        {"k": "next", "label": "You" if who == "you" else "BOSS", "detail": _clip(nxt, 300),
         "who": who},
    ]


SITUATION = ("{agent} is BOSS's agent for work that stopped moving. It reads a build's run, job, "
             "crash record, queue and events, names the likely cause with its evidence, and picks "
             "the ONE next move. BOSS carries out a move that acts, inside its own governance.")
REQUEST = ("Build {run_id} (\"{title}\") is {state}. Read the evidence, name the likely cause, and "
           "choose the one next move. Prefer a move BOSS can take itself; choose ask_person only "
           "when nothing BOSS does would move it.")
BRIEF = ("Cite only facts in the context. In `reason` write two short sentences for the operator: "
         "what happened and why (the cause, with its evidence). Never invent a fix BOSS cannot "
         "take; never choose a move the context does not offer.")


def _agent_turn(connection: Any, settings: Any, ev: Mapping[str, Any], tri: Mapping[str, Any],
                adapter: Any = None) -> dict[str, Any]:
    """The Shepherd's ONE turn through the one agent pipeline. Never raises."""
    try:
        from .agent_service import AgentService, Choice

        run = ev.get("run") or {}
        choices = [Choice(k, MOVES[k]["means"], acts=MOVES[k]["acts"], label=MOVES[k]["label"])
                   for k in tri.get("moves") or [] if k in MOVES]
        got = AgentService(settings).decide(
            connection, project_id=str(run.get("project_id") or ""), actor=ACTOR, role="sre",
            agent=AGENT, external_ref=f"code_task_run:{run.get('id')}",
            ref=f"stuck:{run.get('id')}", situation=SITUATION.format(agent=AGENT),
            message=REQUEST.format(run_id=run.get("id"), title=run.get("title") or "",
                                   state=(ev.get("wait_reason") or {}).get("words")
                                   or run.get("status")),
            choices=choices, context=dict(ev),
            hints=[f"BOSS's rules read: cause={tri.get('cause')}; proof={tri.get('proof')}; "
                   f"they would choose {tri.get('pick')}"],
            brief=BRIEF, adapter=adapter, min_confidence=0.0, context_limit=9000)
        return {"decided": bool(got.decided), "action": got.action, "reason": got.reason,
                "status": got.status, "by": dict(got.by or {}),
                "cost_usd_micros": int(got.cost_usd_micros or 0), "error": got.error}
    except Exception as exc:  # noqa: BLE001 — the coded diagnosis still lands
        log.warning("shepherd turn failed", exc_info=True)
        return {"decided": False, "error": f"{type(exc).__name__}: {exc}"[:200]}


def _act(connection: Any, settings: Any, run_id: str, move: str,
         ev: Mapping[str, Any]) -> tuple[bool, str]:
    """Carry out a move that acts. (done, what was done, in words). Bounded and idempotent."""
    from .core import emit_event
    from .jobs import JOB_PRIORITY_INTERACTIVE, JobLeaseService, enqueue_job

    run = _load(connection, run_id) or {}
    project = run.get("project_id")
    job = ev.get("job") or {}
    if move in REPLACES_THE_JOB and executing_now(connection, run_id):
        # Checked again at the moment of acting, whatever chose the move (a model's turn too).
        return False, "It is executing in BOSS right now, so its job was left as it is."
    if move == "restart_job":
        if run.get("status") not in LIVE_STATUSES:
            return False, "It is no longer running, so no job was restarted."
        live = connection.execute(text(
            "SELECT 1 FROM jobs WHERE kind = 'code.task' AND payload->>'run_id' = :r "
            "AND status IN ('queued', 'leased', 'running', 'failed_retryable')"), {"r": run_id}).first()
        if live:
            return False, "A live job already carries it."
        enqueue_job(connection, project, "code.task", {"run_id": run_id},
                    task_id=run.get("task_id"), priority=JOB_PRIORITY_INTERACTIVE)
        emit_event(connection, project, "code_task.job_restarted", ACTOR, "code_task_run", run_id,
                   {"reason": "no live job carried it"})
        return True, "Restarted its job; it resumes from the stage it reached."
    if move == "restart_step":
        if run.get("status") not in LIVE_STATUSES:
            return False, "It is no longer running, so the step was not restarted."
        from .run_liveness import StillExecuting, end_build_jobs

        try:
            ended = end_build_jobs(connection, run_id,
                                   reason="replaced: the Shepherd restarted the step")
        except StillExecuting:
            return False, "It is executing in BOSS right now, so its job was left as it is."
        enqueue_job(connection, project, "code.task", {"run_id": run_id},
                    task_id=run.get("task_id"), priority=JOB_PRIORITY_INTERACTIVE)
        emit_event(connection, project, "code_task.step_restarted", ACTOR, "code_task_run",
                   run_id, {"reason": "not moving and no recorded cause", "replaced_jobs": ended})
        return True, ("Restarted the step on a fresh job; it resumes from the stage it reached."
                      + (" Its old job was ended." if ended else ""))
    if move == "retry_on_this_version" and run.get("status") in LIVE_STATUSES:
        if _as_dict(run.get("finalize_ctx")).get("retried_after_upgrade"):
            return False, "Already tried once on this version."
        # The old job's attempt count belongs to the old version: end it and start a fresh one.
        from .run_liveness import StillExecuting, end_build_jobs

        try:
            end_build_jobs(connection, run_id,
                           reason="replaced: every attempt was lost on an older BOSS")
        except StillExecuting:
            return False, "It is executing in BOSS right now, so its job was left as it is."
        connection.execute(text(
            "UPDATE code_task_runs SET finalize_ctx = (COALESCE(finalize_ctx, '{}'::jsonb) - "
            "'redelivered_attempts' - 'last_crash') || jsonb_build_object('retried_after_upgrade', "
            "CAST(:at AS text), 'lost_before_upgrade', COALESCE(finalize_ctx->'redelivered_attempts', "
            "'[]'::jsonb)) WHERE id = :id"),
            {"at": _now().isoformat(), "id": run_id})
        enqueue_job(connection, project, "code.task", {"run_id": run_id},
                    task_id=run.get("task_id"), priority=JOB_PRIORITY_INTERACTIVE)
        emit_event(connection, project, "code_task.retried_after_upgrade", ACTOR, "code_task_run",
                   run_id, {"reason": "every attempt was lost on an older BOSS"})
        return True, "Started it fresh on this BOSS version (the old attempts ran older code)."
    if move == "retry_on_this_version":
        if run.get("status") != "failed" or _as_dict(run.get("finalize_ctx")).get("retried_after_upgrade"):
            return False, "Already tried once on this version."
        connection.execute(text(
            "UPDATE code_task_runs SET status = 'running', phase = 'queued', error = NULL, "
            "updated_at = now(), finalize_ctx = (COALESCE(finalize_ctx, '{}'::jsonb) - "
            "'redelivered_attempts' - 'last_crash') || jsonb_build_object('retried_after_upgrade', "
            "CAST(:at AS text), 'lost_before_upgrade', COALESCE(finalize_ctx->'redelivered_attempts', "
            "'[]'::jsonb)) WHERE id = :id AND status = 'failed'"), {"at": _now().isoformat(), "id": run_id})
        enqueue_job(connection, project, "code.task", {"run_id": run_id},
                    task_id=run.get("task_id"), priority=JOB_PRIORITY_INTERACTIVE)
        emit_event(connection, project, "code_task.retried_after_upgrade", ACTOR, "code_task_run",
                   run_id, {"reason": "every attempt was lost on an older BOSS"})
        return True, "Started it once more on this BOSS version."
    if move == "requeue_lost":
        moved = connection.execute(text(
            "UPDATE jobs SET lease_expires_at = now() - interval '1 second', updated_at = now() "
            "WHERE id = :j AND status IN ('leased', 'running') AND lease_expires_at < now()"),
            {"j": job.get("id")}).rowcount if job.get("id") else 0
        return bool(moved), ("Handed it back to the queue; the next free worker slot takes it."
                             if moved else "Its job was already taken back.")
    if move == "resume_under_grant":
        from .person_wait import verify_and_resume

        got = verify_and_resume(connection, settings, None, run_id=run_id)
        return bool(got.get("resumed")), ("Resumed it under the grant that now covers it."
                                          if got.get("resumed") else "No grant covers it yet.")
    if move == "stop_crash_loop":
        if job.get("id") and job.get("status") in ("leased", "running", "queued", "failed_retryable"):
            connection.execute(text(
                "UPDATE jobs SET lease_expires_at = LEAST(COALESCE(lease_expires_at, now()), now()), "
                "attempt = GREATEST(attempt, max_attempts) WHERE id = :j"), {"j": job["id"]})
            done = JobLeaseService(settings).retire_lost_lease(
                connection, job["id"], actor=ACTOR,
                reason="BOSS crashed on every attempt and stopped retrying"
                + (f" (at {(ev.get('last_crash') or {}).get('where')})"
                   if (ev.get("last_crash") or {}).get("where") else "") + ": " + _clip(
                    (ev.get("last_crash") or {}).get("message") or "no crash text reached BOSS", 300))
            if done is None and job.get("status") in ("queued", "failed_retryable"):
                connection.execute(text("UPDATE jobs SET status = 'cancelled', updated_at = now() "
                                        "WHERE id = :j AND status IN ('queued', 'failed_retryable')"),
                                   {"j": job["id"]})
        crash = ev.get("last_crash") or {}
        msg = ("BOSS crashed on every attempt and stopped retrying: "
               + _clip(crash.get("message") or job.get("last_error") or "the attempts never reported", 300))
        connection.execute(text(
            "UPDATE code_task_runs SET status = 'failed', error = :e, updated_at = now() "
            "WHERE id = :id AND status IN ('running', 'queued', 'repairing')"), {"e": msg, "id": run_id})
        emit_event(connection, project, "code_task.failed", ACTOR, "code_task_run", run_id,
                   {"reason": "crash_loop", "error": msg})
        return True, "Stopped re-running it (each attempt crashed the same way) and marked it failed."
    return False, ""


CARD_ACTION = "stuck_work_needs_person"

#: How long a queued job may wait with no worker activity anywhere before "no worker is taking
#: work from the queue" is TRUE (the precheck's sandbox.worker uses the same 10/15 minutes).
STARVED_QUEUED_MINUTES = 10
STARVED_IDLE_MINUTES = 15


def queue_starved(connection: Any, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """IS THE QUEUE STARVED RIGHT NOW? BOSS checks this itself instead of asking a person to
    restart a worker (Recipe box, 2026-11-19: "No worker is taking work from the queue. Restart
    BOSS's worker" sat in Needs you while the worker was healthy and the queue empty).

    Starved = a job has waited queued and unleased for STARVED_QUEUED_MINUTES AND no worker has
    shown a sign of life (a heartbeat, a live lease, or a job it finished) for
    STARVED_IDLE_MINUTES, install-wide (the worker is not project-scoped). Returns the evidence
    ({"queued": n, "last_activity": at}) when starved, else None. Never raises: a queue BOSS cannot
    read is not proof of a dead worker."""
    now = now or _now()
    try:
        with connection.begin_nested():
            row = connection.execute(text(
                "SELECT (SELECT count(*) FROM jobs WHERE status = 'queued' AND lease_owner IS NULL "
                "        AND COALESCE(run_after, created_at) < :queued_before) AS queued, "
                "       GREATEST((SELECT max(heartbeat_at) FROM jobs), "
                "                (SELECT max(updated_at) FROM jobs WHERE status IN "
                "                 ('succeeded', 'completed', 'failed', 'deadlettered')), "
                "                (SELECT max(lease_expires_at) FROM jobs WHERE lease_owner IS NOT NULL "
                "                 AND lease_expires_at > :now)) AS last_activity"),
                {"queued_before": now - timedelta(minutes=STARVED_QUEUED_MINUTES),
                 "now": now}).mappings().first()
    except Exception:  # noqa: BLE001 — unreadable is "not proven starved"
        log.debug("queue_starved: could not read the queue", exc_info=True)
        return None
    queued = int((row or {}).get("queued") or 0)
    last = _aware((row or {}).get("last_activity"))
    if not queued:
        return None
    if last is not None and now - last <= timedelta(minutes=STARVED_IDLE_MINUTES):
        return None
    return {"queued": queued, "last_activity": last.isoformat() if last else None}


#: BOSSAPP-885: the causes a manager AGENT can act on — the build itself stopped moving (BOSS's
#: bounded fixes did not get it going). Platform causes (a crash loop, no worker, a budget cap, a
#: grant, a review) need a person and keep going straight to one.
CHAIN_CAUSES = ("capped", "quiet")


def _raise_card(connection: Any, run_id: str, ev: Mapping[str, Any], tri: Mapping[str, Any],
                nxt: str, headline: str, *, chain: bool = True) -> Optional[str]:
    """ONE card per cause per project: a second build stuck the same way joins the first card.
    A person-wait build already has its card (person_wait) and gets no second one.

    BOSSAPP-885: a build the org chart's chain holds (an open takeover offer) gets no card; a
    live build stalled for a CHAIN_CAUSES reason is offered to its agent's manager first, and the
    card is raised only when that chain falls through (raise_card_after_chain)."""
    from .core import create_blocking_decision
    from .decision_actions import OPEN_STATUSES
    from . import org_chain

    pw = ev.get("person_wait") or {}
    if pw.get("decision_id"):
        return str(pw["decision_id"])
    run = ev.get("run") or {}
    project = run.get("project_id")
    cause_code = str(tri.get("cause_code") or "")
    if cause_code == "no_worker" and queue_starved(connection) is None:
        # BOSS CAN CHECK THIS ITSELF: a worker is taking work (or nothing waits in the queue),
        # so a person is never told to restart one.
        return None
    if chain:
        if org_chain.open_for_run(connection, run_id) is not None:
            return None
        if cause_code in CHAIN_CAUSES and run.get("status") in LIVE_STATUSES and project:
            offer = org_chain.escalate_first(
                connection, None, project_id=project, origin="stuck_work", run_id=run_id,
                reason=cause_code, question=card_question(run.get("title"), tri.get("cause"), nxt),
                fallback={"tri": {k: tri.get(k) for k in ("cause_code", "cause", "why_not")},
                          "next": nxt, "headline": headline, "title": run.get("title"),
                          "project_id": project})
            if offer is not None:
                return None
    row = connection.execute(text(
        "SELECT id FROM decisions WHERE project_id = :p AND status = ANY(:open_statuses) "
        "AND recommendation->>'action' = :a AND recommendation->>'cause_code' = :c "
        "ORDER BY created_at LIMIT 1"), {"p": project, "a": CARD_ACTION, "c": cause_code,
                                   "open_statuses": sorted(OPEN_STATUSES)}).scalar()
    if row:
        connection.execute(text(
            "UPDATE decisions SET recommendation = jsonb_set(recommendation, '{run_ids}', "
            "COALESCE(recommendation->'run_ids', '[]'::jsonb) || CAST(:r AS jsonb)), "
            "updated_at = now() WHERE id = :id AND NOT (COALESCE(recommendation->'run_ids', "
            "'[]'::jsonb) @> CAST(:r AS jsonb))"), {"r": json.dumps([run_id]), "id": row})
        return str(row)
    # ONE line that names the work, what happened and the recommended answer; the diagnosis
    # (stuck → checked → cause → tried → next) and why only a person can answer ride with it.
    question = card_question(run.get("title"), tri.get("cause"), nxt)
    return create_blocking_decision(
        connection, project, None, question,
        {"action": CARD_ACTION, "run_id": run_id, "run_ids": [run_id], "cause_code": cause_code,
         "cause": tri.get("cause"), "why": headline, "next": nxt, "recommended": nxt,
         "why_not": tri.get("why_not"), "why_a_person": tri.get("why_not"),
         "title": run.get("title")},
        {}, cause_code, default_action="hold")


def raise_card_after_chain(connection: Any, run_id: str, fallback: Mapping[str, Any]) -> Optional[str]:
    """The org chain fell through (BOSSAPP-885): raise the card the diagnosis would have raised,
    and put its id on the run's diagnosis."""
    run = _load(connection, run_id) or {}
    ev = {"run": {"project_id": run.get("project_id") or fallback.get("project_id"),
                  "title": run.get("title") or fallback.get("title"), "status": run.get("status")},
          "person_wait": {}}
    card = _raise_card(connection, run_id, ev, dict(fallback.get("tri") or {}),
                       str(fallback.get("next") or ""), str(fallback.get("headline") or ""),
                       chain=False)
    if card:
        connection.execute(text(
            "UPDATE code_task_runs SET finalize_ctx = jsonb_set(COALESCE(finalize_ctx, '{}'::jsonb), "
            "'{diagnosis,card_id}', to_jsonb(CAST(:c AS text))) WHERE id = :id "
            "AND finalize_ctx->'diagnosis' IS NOT NULL"), {"c": card, "id": run_id})
    return card


def card_question(title: Any, cause: Any, nxt: Any) -> str:
    """"<work>: <what happened>. <recommended answer>" in one line of at most 280 characters."""
    work = _short_title(title) or "A build"
    said = _clip(str(cause or "").rstrip("."), 120)
    return _clip(f"{work}: {said}. {str(nxt or '').strip()}" if said else
                 f"{work}: {str(nxt or '').strip()}", 280)


def diagnose(connection: Any, settings: Any, run_id: str, *, adapter: Any = None,
             use_model: bool = True, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """Investigate one build, take the safe move, and write what was found on the run.
    Returns the diagnosis (also at `finalize_ctx.diagnosis`), or None for an unknown run."""
    from .core import emit_event

    now = now or _now()
    ev = evidence(connection, run_id, now=now)
    if not ev:
        return None
    tri = triage(ev)
    sig = signature(ev, tri)
    turn = _agent_turn(connection, settings, ev, tri, adapter=adapter) if use_model else {}
    chosen = turn.get("action") if turn.get("decided") and turn.get("action") in (tri.get("moves") or []) \
        else tri.get("pick")
    by = ({"agent": AGENT, **{k: v for k, v in (turn.get("by") or {}).items() if v}}
          if turn.get("decided") else {"agent": AGENT, "source": "BOSS's rules (no model answered)"
                                       if use_model else "BOSS's rules"})
    done, tried = (False, "")
    run_row = _load(connection, run_id) or {}
    fixes = int(_as_dict(run_row.get("finalize_ctx")).get("shepherd_fixes") or 0)
    if MOVES.get(str(chosen), {}).get("acts") and fixes >= MAX_FIXES_PER_ITEM \
            and chosen != "stop_crash_loop":
        # BOUNDED: never a fourth fix on the same build. Stop and say why it is not fixed.
        tri = {**tri, "cause_code": "capped", "why_not": WHY_NOT["capped"],
               "next": f"BOSS tried {fixes} fixes and it still does not move. Recommended: open "
                       "its log, then retry it or cancel it.", "who": "you"}
        chosen = "ask_person"
        tried = f"Stopped after {fixes} fixes; none got it moving."
    if MOVES.get(str(chosen), {}).get("acts"):
        try:
            with connection.begin_nested():
                done, tried = _act(connection, settings, run_id, str(chosen), ev)
        except Exception as exc:  # noqa: BLE001
            done, tried = False, f"Tried to {MOVES[str(chosen)]['label'].lower()} and failed: {type(exc).__name__}"
    elif chosen == "wait":
        tried = "Nothing to do: it frees up by itself."
    if done:
        fixes += 1
        # The fix restarts the progress clock (progress_clock): the build is judged again only
        # once it has had STUCK_MINUTES to show it moves.
        connection.execute(text(
            "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
            "jsonb_build_object('shepherd_fixes', CAST(:n AS int), 'shepherd_fixed_at', "
            "CAST(:at AS text)) WHERE id = :id"),
            {"n": fixes, "id": run_id, "at": now.isoformat()})
        try:
            from .run_terminal import on_status_written

            on_status_written(connection, run_id)
        except Exception:  # noqa: BLE001
            pass
    if not tried:
        tried = {"ask_person": "Nothing BOSS can safely do moves it."}.get(str(chosen), "Looked only.")
    nxt, who = tri.get("next") or "", tri.get("who") or "you"
    needs_person = (chosen == "ask_person" or who == "you") and not (done and who == "boss")
    if chosen == "stop_crash_loop":
        needs_person = True
    headline = _clip(turn.get("reason") or f"{tri.get('cause')}. {tri.get('proof')}", 300)
    # A card only when work is HALTED on a person: an ended build is over (its page and this
    # diagnosis say why); a card for each of 150 old failures would bury the ones that matter.
    ended = (ev.get("run") or {}).get("status") in ENDED_STATUSES
    # THE SHEPHERD GIVING UP IS ALWAYS A CARD (BOSSAPP-1309): it fixed this build, the build
    # still ended, and its ask_person ("retry it or cancel it") was written with card_id null —
    # an ask nobody was shown. An old failure it never touched stays card-free.
    gave_up = chosen == "ask_person" and (fixes > 0 or tri.get("cause_code") == "capped")
    halted = needs_person and (not ended or gave_up or tri.get("cause_code") in (
        "crash_loop", "no_grant", "review"))
    card = _raise_card(connection, run_id, ev, tri, nxt, headline) if halted else None
    project = (ev.get("run") or {}).get("project_id")
    from .project_experience.common import href as _href

    links = {"log": _href(project, area="code_tasks", build=run_id, logs="build"),
             "run": _href(project, area="code_tasks", build=run_id)}
    diag = {
        "at": now.isoformat(), "signature": sig, "trigger": (ev.get("wait_reason") or {}).get("code")
        or (ev.get("run") or {}).get("status"),
        "headline": headline, "cause": tri.get("cause"), "cause_code": tri.get("cause_code"),
        "proof": _clip(tri.get("proof"), 300), "chosen": chosen, "acted": done, "tried": tried,
        "next": nxt, "who": who, "needs_person": needs_person, "card_id": card, "by": by,
        "why_not_fixed": tri.get("why_not") if needs_person else "", "links": links,
        "fixes": fixes, "max_fixes": MAX_FIXES_PER_ITEM,
        "steps": _steps(ev, tri, chosen=str(chosen), tried=tried, nxt=nxt, who=who),
        "cost_usd_micros": int(turn.get("cost_usd_micros") or 0),
    }
    if halted and card is None:
        # BOSSAPP-885: no card because the org chart's chain holds it — say who has it.
        from . import org_chain

        offer = org_chain.open_for_run(connection, run_id)
        if offer is not None:
            diag["chain_offer"] = {"id": offer["id"], "offered_to": offer["offered_to"],
                                   "deadline": str(offer.get("deadline") or "")}
            diag["who"] = offer["offered_to"]
    connection.execute(text(
        "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
        "jsonb_build_object('diagnosis', CAST(:d AS jsonb)) WHERE id = :id"),
        {"d": json.dumps(diag, default=str), "id": run_id})
    emit_event(connection, (ev.get("run") or {}).get("project_id"), "code_task.diagnosed", ACTOR,
               "code_task_run", run_id,
               {"cause_code": tri.get("cause_code"), "chosen": chosen, "acted": done,
                "needs_person": needs_person, "card_id": card, "by": by})
    return diag


def due(connection: Any, *, now: Optional[datetime] = None, limit: int = 20) -> list[str]:
    """Builds that need an investigation now: live and not moving for STUCK_MINUTES, failed or
    blocked in the last day, or paused on a person -- and either never diagnosed, diagnosed
    under other facts, or diagnosed long ago while still stuck."""
    from . import projects_archive

    now = now or _now()
    horizon = now - timedelta(minutes=STUCK_MINUTES)
    rows = connection.execute(text(
        "SELECT c.id, c.status, c.phase, c.finalize_ctx->'diagnosis' AS diag, c.updated_at, "
        "c.created_at, c.finalize_ctx->>'shepherd_fixed_at' AS fixed_at, "
        "c.finalize_ctx->>'retried_after_upgrade' AS retried_at, (SELECT max(t.created_at) FROM agent_turns t WHERE t.code_task_run_id = c.id) "
        "AS last_turn FROM code_task_runs c WHERE ("
        "  (c.status IN ('running', 'queued', 'repairing') AND c.created_at < :h)"
        "  OR (c.status IN ('failed', 'blocked') AND c.updated_at > :day)"
        "  OR c.status = 'waiting_on_person') AND " + projects_archive.live_sql("c.project_id")
        + " ORDER BY c.updated_at DESC LIMIT 200"),
        {"h": horizon, "day": now - timedelta(days=1)}).mappings().all()
    out: list[str] = []
    for r in rows:
        diag = _as_dict(r["diag"])
        if r["status"] in LIVE_STATUSES:
            last = progress_clock({"created_at": r["created_at"],
                                   "finalize_ctx": {"shepherd_fixed_at": r["fixed_at"],
                                                    "retried_after_upgrade": r["retried_at"]}},
                                  r["last_turn"])
            if r["phase"] not in ("queued", "provisioning") and (now - last) < timedelta(minutes=STUCK_MINUTES):
                continue  # an agent took a turn recently: working
            if r["phase"] in ("queued", "provisioning") and (now - last) < timedelta(minutes=STUCK_MINUTES):
                continue
        at = _aware(diag.get("at"))
        if diag and at is not None and r["status"] in ENDED_STATUSES:
            # Ended: one investigation per ending (a later retry that fails again is a new one).
            upd = _aware(r["updated_at"])
            if upd is None or at >= upd - timedelta(minutes=5):
                continue
        if diag and at is not None:
            same = str(diag.get("signature") or "").split("|")[1:] == [str(r["status"]), str(r["phase"])]
            if same and (r["status"] not in LIVE_STATUSES or now - at < timedelta(minutes=REDIAGNOSE_MINUTES)):
                continue
        out.append(str(r["id"]))
        if len(out) >= limit:
            break
    return out


def sweep(engine: Any, settings: Any, *, now: Optional[datetime] = None, adapter: Any = None,
          max_turns: int = MAX_TURNS_PER_SWEEP) -> dict[str, Any]:
    """The always-on pass (monitor tick, every minute): investigate what is due, a few model
    turns at most per pass; the rest are diagnosed by BOSS's rules now and by the agent on a
    later pass. One build's failure never stops the others."""
    from ..db import begin

    now = now or _now()
    report = {"diagnosed": 0, "acted": 0, "cards": 0, "errors": 0, "recovered": 0,
              "withdrawn": 0}
    # FIRST, WHAT MOVED AGAIN: a diagnosis or a "stuck" card about work that is moving now is
    # stale the moment it moves; it never waits beside a build that is visibly progressing.
    # Then the same rule for incidents: nothing stays acknowledged and idle (acked_idle).
    def recovery() -> int:
        with begin(engine) as c:
            return len(clear_recovered(c, now=now))

    def withdrawn() -> int:
        from .cleared_causes import withdraw_cleared

        with begin(engine) as c:
            return len(withdraw_cleared(c, actor=ACTOR))

    def acked() -> int:
        from . import acked_idle

        with begin(engine) as c:
            return len(acked_idle.sweep(c, now=now))

    for key, step in (("recovered", recovery), ("withdrawn", withdrawn), ("acked_idle", acked)):
        try:
            report[key] = step()
        except Exception:  # noqa: BLE001 — one pass's failure never stops the others
            log.exception("stuck-work %s pass failed", key)
            report["errors"] += 1
    with begin(engine) as c:
        ids = due(c, now=now)
    for i, rid in enumerate(ids):
        try:
            with begin(engine) as c:
                d = diagnose(c, settings, rid, adapter=adapter, use_model=i < max_turns, now=now)
            if d:
                report["diagnosed"] += 1
                report["acted"] += 1 if d.get("acted") else 0
                report["cards"] += 1 if d.get("card_id") else 0
        except Exception:  # noqa: BLE001
            log.exception("stuck-work diagnosis failed run_id=%s", rid)
            report["errors"] += 1
    return report


def clear_recovered(connection: Any, *, now: Optional[datetime] = None) -> list[str]:
    """Builds whose diagnosis is stale because they moved again (moved_since): the diagnosis is
    kept as `last_diagnosis` (with when and why it cleared) and leaves every surface; an event
    says so. Returns the run ids cleared."""
    from .core import emit_event

    now = now or _now()
    rows = connection.execute(text(
        "SELECT id, project_id, status, phase, created_at, " + lean_finalize_ctx() + " FROM code_task_runs "
        "WHERE finalize_ctx ? 'diagnosis' AND status IN ('running', 'queued', 'repairing', "
        "'completed') ORDER BY updated_at DESC LIMIT 200")).mappings().all()
    out: list[str] = []
    for r in rows:
        diag = _as_dict(_as_dict(r["finalize_ctx"]).get("diagnosis"))
        if not moved_since(connection, r, diag.get("at")):
            continue
        why = ("it finished" if r["status"] == "completed" else
               f"an agent took a turn after it (now {str(r['phase'] or r['status']).replace('_', ' ')})")
        kept = {**diag, "cleared_at": now.isoformat(), "cleared_because": f"It moved again: {why}."}
        connection.execute(text(
            "UPDATE code_task_runs SET finalize_ctx = (finalize_ctx - 'diagnosis') || "
            "jsonb_build_object('last_diagnosis', CAST(:d AS jsonb)) WHERE id = :id"),
            {"d": json.dumps(kept, default=str), "id": r["id"]})
        emit_event(connection, r["project_id"], "code_task.recovered", ACTOR, "code_task_run",
                   r["id"], {"was": diag.get("cause_code"), "because": why})
        out.append(str(r["id"]))
    return out


def public_diagnosis(finalize_ctx: Any, *, connection: Any = None,
                     run: Optional[Mapping[str, Any]] = None) -> Optional[dict[str, Any]]:
    """The diagnosis a surface shows: the five steps and the headline, nothing internal. Given
    the connection and the run, a diagnosis the build has since moved past is not shown (the
    sweep clears it within a minute; the page never waits for that)."""
    d = _as_dict(_as_dict(finalize_ctx).get("diagnosis"))
    if not d:
        return None
    if connection is not None and run is not None:
        try:
            with connection.begin_nested():
                if moved_since(connection, run, d.get("at")):
                    return None
        except Exception:  # noqa: BLE001 — the page still renders
            log.warning("moved_since failed", exc_info=True)
    return {k: d.get(k) for k in ("at", "headline", "cause", "chosen", "acted", "tried", "next",
                                  "who", "needs_person", "card_id", "by", "steps",
                                  "why_not_fixed", "links", "fixes", "max_fixes")}


# ───────────────────────────── 3. on the agents' work items and cards ─────────────────────────────


def runs_of_item(connection: Any, work_item_id: str) -> list[dict[str, Any]]:
    """The builds an always-on agent's work item started (directly, or through a workflow run it
    launched), newest first."""
    rows = connection.execute(text(
        "SELECT " + run_columns("c") + " FROM code_task_runs c WHERE c.id IN (SELECT ref FROM work_item_links "
        "WHERE work_item_id = :w AND kind IN ('code_task', 'code_task_run', 'build')) "
        "OR c.finalize_ctx->>'workflow_run_id' IN (SELECT ref FROM work_item_links "
        "WHERE work_item_id = :w AND kind = 'workflow_run') ORDER BY c.created_at DESC LIMIT 10"),
        {"w": work_item_id}).mappings().all()
    return [dict(r) for r in rows]


def item_status(connection: Any, work_item_id: str) -> dict[str, Any]:
    """What an agent's work item is waiting on now (its newest unfinished build's reason) and the
    Shepherd's diagnosis of it. {} when it launched no build or every build ended well."""
    try:
        with connection.begin_nested():
            runs = runs_of_item(connection, work_item_id)
            for run in runs:
                if str(run.get("status")) in ("completed", "cancelled", "simulated"):
                    continue
                why = wait_reason(connection, run)
                return {"why": why, "diagnosis": public_diagnosis(run.get("finalize_ctx"),
                                                                  connection=connection, run=run),
                        "run_id": run["id"], "run_title": _short_title(run.get("title"))}
    except Exception:  # noqa: BLE001 — an item without a reason still renders
        log.warning("item_status failed work_item_id=%s", work_item_id, exc_info=True)
    return {}


def card_diagnosis(connection: Any, decision: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The diagnosis a Needs-you card carries: of the build it names (a grant ask, a stuck-work
    card), or of the build its agent's work item launched (a squad that says it is stuck)."""
    rec = _as_dict(decision.get("recommendation"))
    try:
        with connection.begin_nested():
            for rid in [rec.get("run_id"), *(rec.get("run_ids") or [])]:
                if rid:
                    run = _load(connection, str(rid))
                    if run:
                        d = public_diagnosis(run.get("finalize_ctx"), connection=connection,
                                             run=run)
                        if d:
                            return d
            items = [rec.get("work_item_id")] + [e.get("work_item_id")
                                                 for e in rec.get("batch") or [] if isinstance(e, dict)]
            for wid in [w for w in items if w]:
                st = item_status(connection, str(wid))
                if st.get("diagnosis"):
                    return st["diagnosis"]
    except Exception:  # noqa: BLE001
        log.warning("card_diagnosis failed", exc_info=True)
    return None


# ───────────────────────────── 4. the Stalled work board ─────────────────────────────

BOARD_DAYS = 2


def _entry(run: Mapping[str, Any], diag: Mapping[str, Any]) -> dict[str, Any]:
    return {"run_id": run["id"], "title": _short_title(run.get("title")), "status": run.get("status"),
            "project_id": run.get("project_id"), "at": diag.get("at"),
            "cause": diag.get("cause"), "next": diag.get("next"), "who": diag.get("who"),
            "tried": diag.get("tried"), "why_not_fixed": diag.get("why_not_fixed") or "",
            "fixes": int(diag.get("fixes") or 0), "max_fixes": int(diag.get("max_fixes") or MAX_FIXES_PER_ITEM),
            "card_id": diag.get("card_id"), "links": diag.get("links") or {},
            "steps": diag.get("steps") or [], "by": diag.get("by") or {}}


def board(connection: Any, project_id: Optional[str] = None, *,
          now: Optional[datetime] = None) -> dict[str, Any]:
    """What the Shepherd is doing about stalled work (Agents at work › Stalled work): what it
    FIXED (it acted and the build moved on), what it is TRYING (it acted; the build has not moved
    yet), and what NEEDS A PERSON (the one card each, with why BOSS cannot fix it). One project,
    or every project when `project_id` is None (the Shepherd scans them all)."""
    now = now or _now()
    rows = connection.execute(text(
        "SELECT " + run_columns() + " FROM code_task_runs WHERE (finalize_ctx->'diagnosis' IS NOT NULL "
        "OR finalize_ctx->'last_diagnosis' IS NOT NULL) AND (CAST(:p AS TEXT) IS NULL OR project_id = :p) AND updated_at > :since "
        "ORDER BY updated_at DESC LIMIT 200"),
        {"p": project_id, "since": now - timedelta(days=BOARD_DAYS)}).mappings().all()
    out: dict[str, list[dict[str, Any]]] = {"fixed": [], "trying": [], "needs_person": []}
    for r in rows:
        run = dict(r)
        ctx = _as_dict(run.get("finalize_ctx"))
        diag = _as_dict(ctx.get("diagnosis"))
        status = str(run.get("status") or "")
        if not diag:
            # Cleared because it moved again (clear_recovered): the Shepherd's fix worked when
            # it acted; otherwise it recovered by itself. Either way, it is not stalled.
            last = _as_dict(ctx.get("last_diagnosis"))
            if last and status != "cancelled" and (last.get("acted") or ctx.get("shepherd_fixes")):
                out["fixed"].append({**_entry(run, last), "cleared": last.get("cleared_because")})
            continue
        e = _entry(run, diag)
        if status == "cancelled":
            continue
        # Classified by the build's state NOW, not by what the diagnosis said then: a build the
        # grant resumed is no longer a person's problem.
        if status == "completed":
            if diag.get("acted") or _as_dict(run.get("finalize_ctx")).get("retried_after_upgrade"):
                out["fixed"].append(e)
            continue
        if status in LIVE_STATUSES:
            why = wait_reason(connection, run, now=now)
            if why and why["who"] in ("you", "stuck"):
                e["next"] = e["next"] or why["words"]
                out["needs_person"].append(e)
            elif why is None and diag.get("acted"):
                out["fixed"].append(e)
            else:
                out["trying"].append(e)
            continue
        person = diag.get("needs_person") or status in (WAITING_ON_PERSON, "blocked")
        out["needs_person" if person else "trying"].append(e)
    return {"owner": AGENT, "scans": "every project", "every_minutes": 1,
            "max_fixes": MAX_FIXES_PER_ITEM, **out,
            "counts": {k: len(v) for k, v in out.items()}}


# ───────────────────────────── 5. a workflow run with no build to explain it ─────────────────────────────


def workflow_wait_reason(connection: Any, wfr_id: str, *,
                         now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """What a workflow run waits for when no build carries it: a person's gate, a step whose
    worker went quiet, a failed step's own words, or plainly nothing. None while a step works."""
    now = now or _now()
    run = connection.execute(text(
        "SELECT id, status, error, blocked_reason, updated_at FROM workflow_runs WHERE id = :w"),
        {"w": wfr_id}).mappings().first()
    if run is None or run["status"] in ("completed", "cancelled"):
        return None
    steps = [dict(r) for r in connection.execute(text(
        "SELECT s.step_id, s.status, s.step_kind, s.run_after, s.lease_expires_at, s.last_error, "
        "s.updated_at, "
        "d.status AS decision_status, d.question FROM workflow_step_runs s LEFT JOIN decisions d "
        "ON d.id = s.decision_id WHERE s.workflow_run_id = :w ORDER BY s.created_at"),
        {"w": wfr_id}).mappings().all()]

    def out(code: str, who: str, words: str, detail: str = "", since: Any = None) -> dict[str, Any]:
        s = _aware(since)
        return {"code": code, "who": who, "words": words, "detail": detail,
                "since": s.isoformat() if s else None, "eta_minutes": None}

    def err(v: Any) -> str:
        d = _as_dict(v)
        return str(d.get("message") or d.get("error") or (v if isinstance(v, str) else "") or "")

    if run["status"] in ("failed", "deadlettered", "blocked"):
        failed = next((s for s in reversed(steps) if s["status"] in ("failed", "deadlettered")), None)
        said = run["error"] or run["blocked_reason"] or (err(failed["last_error"]) if failed else "")
        where = f"step {failed['step_id']}: " if failed else ""
        return out(run["status"], "you", ("Blocked: " if run["status"] == "blocked" else "Failed: ")
                   + _clip(where + (said or "it stopped without saying why"), 140),
                   _clip(said, 300), run["updated_at"])
    from .decision_actions import OPEN_STATUSES

    gate = next((s for s in steps if s.get("decision_status") in OPEN_STATUSES), None)
    if gate:
        return out("person", "you", f"Waiting for you: {_clip(gate.get('question') or gate['step_id'], 120)}",
                   "", gate["updated_at"])
    # WAITING ON THE ENVIRONMENT (environment_blockers, BOSSAPP-1561): a step parked on no
    # internet, a login, a limit or the disk says so — what, since when, and the fix.
    # Read whole, the blocker found in Python: run data encryption seals the step output, so an
    # in-SQL key read would match ciphertext (design §5).
    parked = None
    for (raw,) in connection.execute(text(
            "SELECT output FROM workflow_step_runs WHERE workflow_run_id = :w "
            "AND status = 'ready' ORDER BY updated_at DESC"), {"w": wfr_id}).all():
        output = json.loads(raw) if isinstance(raw, str) else raw
        blocker = output.get("env_blocker") if isinstance(output, dict) else None
        if isinstance(blocker, dict) and "resumed_at" not in blocker:
            parked = blocker
            break
    if isinstance(parked, dict) and parked.get("cause"):
        from .environment_blockers import wait_reason_for

        return wait_reason_for(parked)
    if run["status"] == "waiting" and str(run["blocked_reason"] or "").startswith(
            "Waiting on disk space · "):
        from .environment_blockers import DISK_FULL, wait_reason_for

        held = next((e for e in _active_blockers(connection) if e.get("cause") == DISK_FULL), None)
        if held:
            return wait_reason_for(held)
    for s in steps:
        lease = _aware(s.get("lease_expires_at"))
        if s["status"] in ("running", "leased") and lease is not None and lease < now:
            return out("lost", "boss", f"Step {s['step_id']}: its worker stopped answering "
                       f"{span_words(_mins((now - lease).total_seconds()))} ago", "", lease)
        if s["status"] in ("running", "leased"):
            return None
    # A TIMER STEP IS A WAIT BY DESIGN (a 7-day grace period, workflow_catalogue): it waits
    # until its own wake time (no model needed), never "Stuck" for being quiet meanwhile.
    timer = next((s for s in steps if s["status"] == "waiting" and s.get("step_kind") == "timer"
                  and _aware(s.get("run_after")) is not None and _aware(s.get("run_after")) > now),
                 None)
    if timer is not None:
        left = _mins((_aware(timer["run_after"]) - now).total_seconds())
        return out("timer", "boss", f"Waiting on its timer: {timer['step_id']} ends in "
                   f"{span_words(left)}", "", timer["updated_at"])
    project = connection.execute(text("SELECT project_id FROM workflow_runs WHERE id = :w"),
                                 {"w": wfr_id}).scalar()
    needs = _needs_model(connection, project, run["updated_at"])
    if needs is not None:
        return needs                      # not "Waiting at meeting": waiting for a model
    quiet = _mins((now - (_aware(run["updated_at"]) or now)).total_seconds())
    waiting = [s["step_id"] for s in steps if s["status"] == "waiting"]
    if quiet >= STUCK_MINUTES * 4:
        return out("quiet", "stuck", f"Stuck: nothing has moved for {span_words(quiet)}",
                   f"Waiting at {', '.join(waiting)}" if waiting else "No step is running.",
                   run["updated_at"])
    if waiting:
        return out("waiting_step", "boss", f"Waiting at {', '.join(waiting[:2])}", "", run["updated_at"])
    return None


def _active_blockers(connection: Any) -> list[dict[str, Any]]:
    from .environment_blockers import active

    try:
        return active(connection)
    except Exception:  # noqa: BLE001 — a row with no reason still renders
        return []
