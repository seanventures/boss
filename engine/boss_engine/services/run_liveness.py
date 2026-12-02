"""Is this code-task attempt alive and making progress? One answer, for every automatic remedy.

BOSS's own machinery killed a live build of the HelpDesk demo (crun_1839849d, 2026-10-11). The
implement stage had been streaming agent turns for an hour and a half when:

  1. the worker's job-runtime ceiling (a fixed 5400s for the WHOLE job) stopped renewing the
     lease of a build whose single implement turn may itself legitimately run 5400s;
  2. the lease expired, another worker slot reclaimed the job and POSTed /code-tasks/step for
     the same run into the same api process, which was still executing it;
  3. that second execution crashed on entry, and its `finally` ran
     `owned_process.terminate_owner(run_id)` — SIGTERM to every process the run owned,
     including the live agent of the FIRST execution. Three times, five minutes apart; the
     third ended the build with "claude code agent exited 143".

Every one of those remedies judged liveness on its own, by a clock, and none of them asked
whether the run was doing anything. This module is the one place that question is answered:

* `executing_here` / `join_or_claim` — a run already executing in this process is never
  started a second time (and so never torn down by a second execution's cleanup);
* `stall_horizon_seconds` — how long silence must last before it can be a stall: the
  configured agent timeout plus grace, never a fixed window shorter than one agent turn;
* `progressing` — the run is in flight and has produced an agent turn or a state change
  within that horizon (or is executing right here);
* `superseded_by` — a newer attempt of the same work exists (retry lineage, a person's
  workflow-step retry, or the same work fingerprint), so the old one is history.
"""
from __future__ import annotations

import threading
from typing import Any, Optional

from ..ports import sql

#: Slack on top of the agent timeout: provisioning, a gate run, a commit between turns.
GRACE_SECONDS = 600
#: Never judge a stall on less than this, whatever the agent timeout says.
MIN_HORIZON_SECONDS = 25 * 60
DEFAULT_AGENT_TIMEOUT_SECONDS = 2700

IN_FLIGHT = ("running", "queued")


def stall_horizon_seconds(settings: Any) -> int:
    """Silence shorter than this is a long agent turn, not a stall."""
    try:
        timeout = int(getattr(settings, "code_agent_timeout_seconds", 0) or 0)
    except (TypeError, ValueError):
        timeout = 0
    timeout = timeout or DEFAULT_AGENT_TIMEOUT_SECONDS
    return max(MIN_HORIZON_SECONDS, timeout + GRACE_SECONDS)


# ------------------------------------------------------------------------------------------ #
# Executions in THIS process
# ------------------------------------------------------------------------------------------ #

class _Execution:
    __slots__ = ("done", "result", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None


_LOCK = threading.Lock()
_EXECUTING: dict[str, _Execution] = {}


def executing_here(run_id: str) -> bool:
    with _LOCK:
        return str(run_id) in _EXECUTING


def executing_ids() -> list:
    """The runs this process is executing now (host_suspend puts a freeze on their timeline)."""
    with _LOCK:
        return list(_EXECUTING)


def run_once(run_id: str, execute, *, on_join=None) -> Any:
    """Run `execute()` for `run_id` unless this process is already executing it.

    A redelivered job for a run that is still executing here JOINS the live execution: it waits
    for it and returns its result. It never starts a second pipeline, and so never reaches the
    second pipeline's cleanup, which ends every process the run owns."""
    run_id = str(run_id)
    with _LOCK:
        live = _EXECUTING.get(run_id)
        owner = live is None
        if owner:
            live = _EXECUTING[run_id] = _Execution()
    if not owner:
        if on_join is not None:
            try:
                on_join()
            except Exception:  # noqa: BLE001 — telemetry never decides the outcome
                pass
        live.done.wait()
        if live.error is not None:
            raise live.error
        return live.result
    try:
        live.result = execute()
        return live.result
    except BaseException as error:
        live.error = error
        raise
    finally:
        with _LOCK:
            if _EXECUTING.get(run_id) is live:
                _EXECUTING.pop(run_id, None)
        live.done.set()


# ------------------------------------------------------------------------------------------ #
# Progress, from the database
# ------------------------------------------------------------------------------------------ #

def seconds_since_activity(connection, run_id: str) -> Optional[float]:
    """Seconds since the run last did anything observable: an agent turn or a state change."""
    row = connection.execute(sql("""
        SELECT EXTRACT(EPOCH FROM (now() - GREATEST(
                   r.updated_at,
                   COALESCE((SELECT max(t.created_at) FROM agent_turns t
                             WHERE t.code_task_run_id = r.id), r.updated_at))))
        FROM code_task_runs r WHERE r.id = :r"""), {"r": str(run_id)}).first()
    if row is None or row[0] is None:
        return None
    return max(0.0, float(row[0]))


def is_progressing(*, status: Optional[str], seconds_since_activity: Optional[float],
                   horizon_seconds: float, executing: bool = False, runner_alive: bool = False) -> bool:
    """Pure: an in-flight run that acted within the horizon (or is executing here, or whose turn a
    boss-runner still reports alive — BOSSAPP-828) is alive."""
    if executing:
        return True
    if runner_alive and str(status or "") in (*IN_FLIGHT, "repairing"):
        return True
    if str(status or "") not in IN_FLIGHT:
        return False
    return seconds_since_activity is not None and seconds_since_activity < horizon_seconds


def progressing(connection, settings: Any, run_id: str) -> bool:
    row = connection.execute(sql("SELECT status FROM code_task_runs WHERE id = :r"),
                             {"r": str(run_id)}).first()
    status = row[0] if row is not None else None
    return is_progressing(status=status,
                          seconds_since_activity=seconds_since_activity(connection, run_id),
                          horizon_seconds=stall_horizon_seconds(settings),
                          executing=executing_here(run_id),
                          runner_alive=runner_alive(connection, run_id))


def executing_now(connection, run_id: str) -> bool:
    """The run's attempt is executing right now: in this BOSS's own process, or in a boss-runner
    that reports its turn alive. A worker restart drops only the worker's request; the attempt
    goes on here and the next worker's redelivery joins it (REC-34)."""
    if executing_here(run_id):
        return True
    try:
        return bool(runner_alive(connection, run_id))
    except Exception:  # noqa: BLE001 — no registry answer is not proof of life
        return False


class StillExecuting(RuntimeError):
    """A remedy asked to replace the job of an attempt that is executing right now."""


def end_build_jobs(connection, run_id: str, *, reason: str,
                   detail: Optional[dict] = None) -> int:
    """THE ONE WAY a remedy ends a build's code.task jobs so a fresh one can take over (the
    Shepherd's restart, a retry on a new version, a manager's takeover, an approved resume).
    Raises StillExecuting, and ends nothing, while the attempt executes (executing_now):
    replacing a live execution's job is how REC-34 cancelled a build twice. The jobs are locked
    first, in id order (two remedies on one run never deadlock), and the check made under that
    lock, so a worker cannot claim one between the check and the cancel. Returns how many jobs were ended."""
    import json

    run_id = str(run_id)
    ids = [r[0] for r in connection.execute(sql(
        "SELECT id FROM jobs WHERE kind = 'code.task' AND payload->>'run_id' = :r AND status IN "
        "('queued', 'leased', 'running', 'failed_retryable') ORDER BY id FOR UPDATE"),
        {"r": run_id}).all()]
    if executing_now(connection, run_id):
        raise StillExecuting(run_id)
    if not ids:
        return 0
    return int(connection.execute(sql(
        "UPDATE jobs SET status = 'cancelled', lease_owner = NULL, lease_token_hash = NULL, "
        "lease_expires_at = NULL, updated_at = now(), last_error = CAST(:e AS jsonb) "
        "WHERE id = ANY(:ids) AND status IN ('queued', 'leased', 'running', 'failed_retryable')"),
        {"ids": ids, "e": json.dumps({"message": reason, **(detail or {})})}).rowcount or 0)


def runner_alive(connection, run_id: str) -> bool:
    """THE RECLAIM PATH ASKS THE RUNNER REGISTRY FIRST (BOSSAPP-828): a run whose turn a boss-runner
    still owns and reports alive is not dead, however long the API that started it has been gone.
    Its stage is re-attached to that turn (runner_dispatch), never re-run from the checkpoint."""
    from . import runner_registry

    return runner_registry.alive(connection, run_id)


#: A run left `repairing` (or `running`) at phase 'done' handed its work on or finished every
#: stage: no worker will touch it again. With no live job it is at rest after the same grace the
#: shepherd's sweep gives an orphan (shepherd_service.ORPHAN_AFTER_MINUTES), not after a whole
#: agent turn's horizon.
HANDED_OFF_GRACE_SECONDS = 20 * 60
#: Statuses a list may call "Running". `queued` is waiting, not working (its own bucket).
WORKING = ("running", "repairing")

#: SQL (alias `c` = code_task_runs): when the run last did anything observable, and whether a job
#: that could advance it is live. The one read every list uses to call a build Running or Stalled.
LAST_ACTIVITY_SQL = ("GREATEST(c.updated_at, COALESCE((SELECT max(t.created_at) FROM agent_turns t "
                     "WHERE t.code_task_run_id = c.id), c.updated_at))")


def live_job_sql(alias: str = "c") -> str:
    from .jobs import run_job_match_sql

    return (f"EXISTS (SELECT 1 FROM jobs j WHERE {run_job_match_sql('code_task_runs', alias + '.id')} "
            "AND j.status IN ('queued','running','leased'))")


def waiting_for_worker_sql(alias: str = "c") -> str:
    """SQL (alias = code_task_runs): THE ONE "queued, not running" (enterprise validation OBS-02).
    True for a build that is queued, or in flight but not started (phase queued) while no worker
    holds its job: it has a queued job and none leased or running. Every surface that labels or
    counts running work reads this, so a build waiting for the heavy slot or a worker is never
    "Running" on one screen and "Queued" on another. A build that has started (any later phase)
    keeps its own state: its job handed back for a moment is a pause, not a queue."""
    from .jobs import run_job_match_sql

    match = run_job_match_sql("code_task_runs", f"{alias}.id")
    return (f"({alias}.status = 'queued' OR ({alias}.status IN ('running', 'repairing') AND "
            f"COALESCE({alias}.phase, '') IN ('queued', '') AND "
            f"EXISTS (SELECT 1 FROM jobs j WHERE {match} AND j.status IN ('queued', "
            "'failed_retryable')) AND "
            f"NOT EXISTS (SELECT 1 FROM jobs j WHERE {match} AND j.status IN ('leased', "
            "'running'))))")


def workflow_waits_for_worker_sql(run_ref: str) -> str:
    """SQL: the workflow run `run_ref` (an id expression) has live builds and every one of them
    waits for a worker (waiting_for_worker_sql). The Live board and the project card read this
    one rule, so a run whose only build is queued is never Running on either."""
    live = ("cw.finalize_ctx->>'workflow_run_id' = " + run_ref +
            " AND cw.status IN ('running', 'queued', 'repairing')")
    return (f"(EXISTS (SELECT 1 FROM code_task_runs cw WHERE {live}) AND NOT EXISTS ("
            f"SELECT 1 FROM code_task_runs cw WHERE {live} AND NOT {waiting_for_worker_sql('cw')}))")


def executing_sql(alias: str = "c") -> str:
    """SQL (alias = code_task_runs): the build is working (running or repairing) and not waiting
    for a worker (waiting_for_worker_sql). The Running count of every surface."""
    return f"({alias}.status IN ('running', 'repairing') AND NOT {waiting_for_worker_sql(alias)})"


def stalled_since(*, status: Optional[str], phase: Optional[str], last_activity: Any,
                  live_job: bool, now: Any, horizon_seconds: float,
                  executing: bool = False) -> Any:
    """When a build that claims to work stopped moving, or None while it is genuinely active.

    Pure, and THE rule for "is this Running?" on every list (Project › Work, the Factory floor):

    * not `running`/`repairing` → None (its own state says what it is);
    * phase 'done' with no live job (a repair round handed to the next attempt, or a run whose
      status was never closed) → stalled once quiet for HANDED_OFF_GRACE_SECONDS;
    * otherwise → stalled once silent past the stall horizon (`progressing`'s rule), job or not.
    """
    if str(status or "") == "waiting_on_environment" and last_activity is not None:
        # PARKED ON THE ENVIRONMENT (BOSSAPP-1561): waiting, not stalled, while its job is there
        # to resume it; with no live job (a park that hit its except path) it is stalled, so it
        # can never wait for ever (environment_blockers._unstick_orphans hands it back).
        if live_job:
            return None
        return last_activity if (now - last_activity).total_seconds() >= horizon_seconds else None
    if executing or str(status or "") not in WORKING or last_activity is None:
        return None
    quiet = (now - last_activity).total_seconds()
    if str(phase or "") == "done" and not live_job:
        return last_activity if quiet >= HANDED_OFF_GRACE_SECONDS else None
    return last_activity if quiet >= horizon_seconds else None


# ------------------------------------------------------------------------------------------ #
# Supersession: a newer attempt of the same work exists
# ------------------------------------------------------------------------------------------ #

#: SQL predicate, `r` the run judged and `n` a candidate newer run: same lineage (retry_code_task),
#: same workflow step (a person pressed Retry on the step), or the same work fingerprint.
SUPERSEDES_SQL = """
    n.project_id = r.project_id AND n.id <> r.id AND n.created_at > r.created_at
    AND (
        COALESCE(n.finalize_ctx->>'root_run_id', n.id)
            = COALESCE(r.finalize_ctx->>'root_run_id', r.id)
        OR n.finalize_ctx->>'parent_run_id' = r.id
        OR (r.finalize_ctx->'origin'->>'step_run_id' IS NOT NULL
            AND n.finalize_ctx->'origin'->>'step_run_id'
                = r.finalize_ctx->'origin'->>'step_run_id')
        OR (r.spec->>'work_fingerprint' IS NOT NULL
            AND n.spec->>'work_fingerprint' = r.spec->>'work_fingerprint')
    )
"""


def superseded_by(connection, run_id: str) -> Optional[str]:
    """The newest later attempt of this run's work, or None.

    Two questions, one answer. A later attempt in the run's lineage (SUPERSEDES_SQL), OR an
    in-flight run doing the SAME WORK by the rule start_code_task dedupes on
    (code_task_service.in_flight_same_work: the work fingerprint, then the same app in the same
    repo). With only the first, a failed build of an older workflow run (crun_37f4ccef) was not
    "superseded" by the live crun_247435e1 — different fingerprint, same app — so the shepherd
    retried it every two minutes and every retry was deduped onto the live run (2026-10-13).
    A run still in flight is superseded only by NEWER same work, never by an older keeper.
    """
    row = connection.execute(sql(f"""
        SELECT n.id FROM code_task_runs r JOIN code_task_runs n ON {SUPERSEDES_SQL}
        WHERE r.id = :r ORDER BY n.created_at DESC LIMIT 1"""), {"r": str(run_id)}).first()
    if row is not None:
        return str(row[0])
    return same_work_in_flight(connection, run_id)


def same_work_in_flight(connection, run_id: str) -> Optional[str]:
    """The in-flight run start_code_task would dedupe this run's work onto, other than itself."""
    from .code_task_service import in_flight_same_work

    me = connection.execute(sql(
        "SELECT project_id, status, title, created_at, spec->>'work_fingerprint' AS fp, "
        "spec->>'repo' AS repo, finalize_ctx->>'parent_run_id' AS parent, "
        "finalize_ctx->>'root_run_id' AS root FROM code_task_runs WHERE id = :r"),
        {"r": str(run_id)}).mappings().first()
    if me is None:
        return None
    # The same lineage rule start_code_task dedupes a continuation on: a retry or follow-up is
    # only ever the same work as a run of its own lineage.
    lineage_root = (str(me["root"] or me["parent"]) if me["parent"] else None)
    other = in_flight_same_work(connection, me["project_id"], fingerprint=me["fp"],
                                repo=me["repo"], title=me["title"], exclude=str(run_id),
                                lineage_root=lineage_root)
    if not other:
        return None
    if str(me["status"] or "") in IN_FLIGHT:
        newer = connection.execute(sql(
            "SELECT 1 FROM code_task_runs WHERE id = :o AND created_at > :t"),
            {"o": other, "t": me["created_at"]}).first()
        if newer is None:
            return None
    return str(other)
