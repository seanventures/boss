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

* `executing` / `run_once` — a run already executing in any API process (its claim on
  code_task_runs.executor_process) is never started a second time (and so never torn down by a
  second execution's cleanup);
* `stall_horizon_seconds` — how long silence must last before it can be a stall: the
  configured agent timeout plus grace, never a fixed window shorter than one agent turn;
* `progressing` — the run is in flight and has produced an agent turn or a state change
  within that horizon (or is executing in a live API process);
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
# Who executes a run: a row, not a memory (BOSSAPP-1642)
# ------------------------------------------------------------------------------------------ #
#
# WHO EXECUTES A RUN IS code_task_runs.executor_process: the api_processes id of the process that
# claimed it (services/api_processes: a heartbeat, and on one node the pid itself, say whether
# that process is alive). With N API worker processes a redelivered job may land on any of them;
# the claim, made under the run row's lock, is what makes it JOIN the live execution instead of
# starting a second pipeline whose cleanup ends the first one's agent (crun_1839849d). An owner
# that died leaves its claim behind; a claim whose owner is not alive is free, and the next
# delivery takes it. The answer of the execution is written back (executor_result) so a delivery
# that waited in another process returns it.
#
# `_HERE` only holds this process's own executions' waiters (threads of this process wait on an
# Event of this process); it never decides whether a run executes.

#: How often a delivery waiting on another process's execution looks again.
JOIN_POLL_SECONDS = 2.0
#: The claim's heartbeat: the executing process renews executor_since this often and, when the
#: renewal finds the claim is no longer its own, says so loudly (it is never silently shared).
#: A claim is free ONLY when its owner process is not alive (api_processes.is_alive: pid and its
#: start on this node, the heartbeat elsewhere, never on a stale beat before this process has
#: settled): a database outage never hands a live build to a second executor.
EXECUTOR_BEAT_SECONDS = 60.0
#: A run in one of these has nothing executing, whatever its claim says.
ENDED = ("completed", "failed", "cancelled", "superseded")
#: A release that failed is tried again this often, for at most RELEASE_RETRY_FOR seconds (the
#: stale horizon frees it after that anyway).
RELEASE_RETRY_SECONDS = 2.0
RELEASE_RETRY_FOR = 900.0


class _Execution:
    __slots__ = ("done", "result", "error", "stopped")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None
        #: Set once a lost claim's stop has ended the run's processes here.
        self.stopped = threading.Event()


class JoinedExecutionFailed(RuntimeError):
    """The execution a delivery joined in another API process ended with an error."""


class ClaimLost(RuntimeError):
    """This process no longer holds the run's claim (another process executes it now): the
    execution here is stopped and writes nothing more for the run."""


# ── A LOST CLAIM STOPS THE EXECUTION HERE (BOSSAPP-1642) ────────────────────────────────────
#
# A process cut off from the database long enough is judged dead by a settled sibling on another
# node, which claims the run and starts its own pipeline. When the cut-off process's heartbeat
# comes back and finds the claim gone (_beat), it must not carry on beside the new executor:
#   * every process this process runs for the run is ended, and no new one may start
#     (owned_process.terminate_owner(run_id, reason="cancel"));
#   * every database WRITE made under the execution (statements issued in its context: the
#     pipeline's thread and what copies its context) is refused with ClaimLost from then on, so
#     no result, status, event or PR change of the old execution lands; reads still work so it
#     can unwind.
# _LOST_HERE holds this process's own executions that lost their claim (process state: whether a
# run is claimed is code_task_runs.executor_process).

_LOST_HERE: set[str] = set()
#: The lost claims whose stop is under way in this process (one stop per run).
_STOPPING: set[str] = set()
_RUN_IN_CONTEXT: "contextvars.ContextVar[Optional[str]]"
import contextvars as _contextvars

_RUN_IN_CONTEXT = _contextvars.ContextVar("boss_executing_run", default=None)
_GUARD_INSTALLED = False
_BOSS_DATABASE: Optional[str] = None
#: Statements that write nothing (a SELECT or VALUES is checked for side-effect functions).
_READS = frozenset({"select", "values", "show", "explain", "set", "reset", "begin", "commit",
                    "rollback", "savepoint", "release", "start", "fetch", "declare", "close",
                    "listen", "unlisten", "discard", "end", "abort"})


def _boss_database() -> str:
    """The name of BOSS's own database: the guard and the fence act only on connections to it
    (an admin engine on `postgres`, a build's own test database, are not the run's)."""
    global _BOSS_DATABASE
    if _BOSS_DATABASE is None:
        try:
            from ..db import get_engine

            _BOSS_DATABASE = str(get_engine().url.database or "")
        except Exception:  # noqa: BLE001
            return ""
    return _BOSS_DATABASE


def _is_write(statement: Any, context: Any) -> bool:
    """Does this statement change anything? SQLAlchemy's own word for a compiled INSERT,
    UPDATE or DELETE; for text, the statement itself: a data-modifying CTE (`WITH … AS (UPDATE …)`)
    is a write, a SELECT is one only when it calls a function with a side effect."""
    import re

    if context is not None and any(getattr(context, flag, False)
                                   for flag in ("isinsert", "isupdate", "isdelete")):
        return True
    code = re.sub(r"--[^\n]*|/\*.*?\*/", " ", str(statement or ""), flags=re.S)
    code = re.sub(r"'(?:[^']|'')*'", "''", code).strip().lower()
    head = code.split(None, 1)[0] if code else ""
    if head == "with":
        return bool(re.search(r"\b(insert|update|delete|merge)\b", code))
    if head in ("select", "values"):
        return bool(re.search(r"\b(pg_notify|nextval|setval)\s*\(", code))
    return head not in _READS


def claim_lost(run_id: str) -> bool:
    with _LOCK:
        return str(run_id) in _LOST_HERE


def _claim_lock_key(run_id: str) -> str:
    return f"boss.run_claim:{run_id}"


def _fence(cursor, run_id: str, *, lock: bool = True) -> None:
    """Before the first statement of each transaction of the execution: take the run's claim
    lock SHARED for the transaction and check the claim is still this process's. A claim
    (`_claim`) takes the lock EXCLUSIVE, so a takeover waits for the old executor's transactions
    in flight, and every transaction after it finds the claim gone (and is refused its writes).
    Advisory, not a row lock: the pipeline's own nested transactions that lock the run's row
    never wait on it."""
    from .api_processes import current_id

    cur = cursor.connection.cursor()
    try:
        if lock:
            cur.execute("SELECT pg_advisory_xact_lock_shared(hashtext(%s))",
                        (_claim_lock_key(run_id),))
        cur.execute("SELECT executor_process FROM code_task_runs WHERE id = %s", (run_id,))
        row = cur.fetchone()
    finally:
        cur.close()
    if row is not None and row[0] != current_id():
        threading.Thread(target=_stop_lost, args=(run_id,), name=f"boss-claim-lost-{run_id}",
                         daemon=True).start()
        with _LOCK:
            _LOST_HERE.add(run_id)


def _refuse_writes_of_a_lost_claim(conn, cursor, statement, parameters, context, executemany):
    run_id = _RUN_IN_CONTEXT.get()
    if not run_id:
        return
    try:
        if str(conn.engine.url.database or "") != _boss_database():
            return                    # not BOSS's database: not the run's claim to fence
    except Exception:  # noqa: BLE001
        return
    write = _is_write(statement, context)
    with _LOCK:
        lost = run_id in _LOST_HERE
    if not lost:
        txn = conn.get_transaction()
        autocommit = (txn is None or str(conn.get_execution_options().get("isolation_level") or
                                         "").upper() == "AUTOCOMMIT")
        if autocommit:
            # Every statement is its own transaction: no lock outlives it, so each WRITE checks
            # the claim right before it runs.
            if write:
                _fence(cursor, run_id, lock=False)
        else:
            fenced = conn.info.get("boss_claim_fenced")
            if not (fenced and fenced[0] == run_id and fenced[1] is txn):
                # (holding the transaction object itself: an id() could be reused by the next)
                conn.info["boss_claim_fenced"] = (run_id, txn)
                _fence(cursor, run_id)
        with _LOCK:
            lost = run_id in _LOST_HERE
    if lost and write:
        raise ClaimLost(f"run {run_id}: this process lost its claim; the write is refused")


def _install_write_guard() -> None:
    global _GUARD_INSTALLED
    if _GUARD_INSTALLED:
        return
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    event.listen(Engine, "before_cursor_execute", _refuse_writes_of_a_lost_claim)
    _GUARD_INSTALLED = True


def _stop_lost(run_id: str, stopped: Optional[threading.Event] = None) -> None:
    """The claim is gone: no more writes from the execution, and its processes end now.
    `stopped` (and the execution's own) is set once they have: run_once waits for it."""
    import logging

    with _LOCK:
        if run_id in _STOPPING:
            return
        _STOPPING.add(run_id)
        _LOST_HERE.add(run_id)
        live = _HERE.get(run_id)
    stopped = stopped or (live.stopped if live is not None else None)
    try:
        # SAID ON THE RUN, from outside the execution's context (its own writes are refused).
        from ..db import get_engine
        from .api_processes import current_id
        from .core import emit_event

        with get_engine().begin() as c:
            holder = c.execute(sql("SELECT project_id, executor_process FROM code_task_runs "
                                   "WHERE id = :r"), {"r": run_id}).first()
            if holder is not None:
                emit_event(c, holder[0], "code_task.executor_claim_lost", "boss",
                           "code_task_run", run_id,
                           {"process": current_id(), "now_held_by": holder[1]})
    except Exception:  # noqa: BLE001 — the log above says it
        logging.getLogger("boss.run_liveness").warning("claim-lost event not recorded",
                                                       exc_info=True)
    try:
        from . import owned_process

        ended = owned_process.terminate_owner(run_id, reason="cancel")
        logging.getLogger("boss.run_liveness").error(
            "executor_claim_lost run_id=%s — stopped this process's execution (%s process(es) "
            "ended); its writes are refused", run_id, ended.get("ended"))
    except Exception:  # noqa: BLE001 — the write guard still holds
        logging.getLogger("boss.run_liveness").exception("could not end the run's processes")
    finally:
        if stopped is not None:
            stopped.set()
        if live is not None:
            live.stopped.set()


_LOCK = threading.Lock()
_HERE: dict[str, _Execution] = {}
#: One lock per run being claimed in this process, so the database claim never runs under the
#: process-wide _LOCK (it would block every run_once, and /redelivered holds the row then takes
#: _LOCK). Pruned of unused locks past _MAX_RUN_LOCKS.
_RUN_LOCKS: dict[str, threading.Lock] = {}
_MAX_RUN_LOCKS = 1024


def _run_lock(run_id: str) -> threading.Lock:
    with _LOCK:
        lock = _RUN_LOCKS.get(run_id)
        if lock is None:
            if len(_RUN_LOCKS) >= _MAX_RUN_LOCKS:
                for key in [k for k, v in _RUN_LOCKS.items() if not v.locked() and k not in _HERE]:
                    del _RUN_LOCKS[key]
            lock = _RUN_LOCKS[run_id] = threading.Lock()
        return lock


def executing_ids() -> list:
    """The runs THIS process is executing now (host_suspend puts a freeze on their timeline)."""
    with _LOCK:
        return list(_HERE)


def _claim_row(connection, run_id: str) -> tuple[Optional[str], Optional[str]]:
    """(the claim's owner or None, the run's status or None)."""
    row = connection.execute(sql("SELECT executor_process, status FROM code_task_runs WHERE id = :r"),
                             {"r": str(run_id)}).first()
    return (row[0], row[1]) if row is not None else (None, None)


def executor_of(connection, run_id: str) -> Optional[str]:
    """The live API process executing `run_id`, or None (no claim, an ended run, or its owner is
    gone)."""
    from .api_processes import current_id, is_alive, live_ids

    owner, status = _claim_row(connection, run_id)
    if not owner or status in ENDED:
        return None
    if owner == current_id():
        with _LOCK:
            return owner if str(run_id) in _HERE else None
    return owner if is_alive(owner, live_ids(connection)) else None


def executing(connection, run_id: str) -> bool:
    """Is `run_id` executing in any live API process (this one or a sibling)?"""
    return executor_of(connection, run_id) is not None


#: Taking over a dead owner's claim waits at most this long for the claim lock (the old
#: executor's transactions in flight, if it is in fact alive) before it waits as a joiner.
TAKEOVER_LOCK_TRIES, TAKEOVER_LOCK_PAUSE = 10, 0.2


def _claim(engine, run_id: str) -> tuple[str, Optional[str]]:
    """("mine", None) this call executes it; ("other", owner) a live sibling does (or one whose
    transactions still hold the claim lock).

    NO LOCK FOR A LIVE OWNER: the claim is read and its owner's liveness checked first; a
    delivery or a join for a run a live process executes takes no lock at all, so it never waits
    behind (or holds up) that execution's transactions. Only taking a claim over (none, ours left
    behind, or a dead owner's) takes the claim lock EXCLUSIVE, by a bounded try."""
    import time as _time

    from .api_processes import current_id, is_alive, live_ids

    me = current_id()
    with engine.begin() as c:
        row = c.execute(sql("SELECT executor_process FROM code_task_runs WHERE id = :r"),
                        {"r": run_id}).first()
        if row is None:
            return "mine", None          # no row to claim: nothing a sibling could duplicate
        owner = row[0]
        if owner and owner != me and is_alive(owner, live_ids(c)):
            return "other", owner
    for _attempt in range(TAKEOVER_LOCK_TRIES):
        with engine.begin() as c:
            got = c.execute(sql("SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                            {"k": _claim_lock_key(run_id)}).scalar()
            if got:
                # Under the lock: the claim as it is now (another delivery may have taken it).
                c.execute(sql("SET LOCAL lock_timeout = '30s'"))
                row = c.execute(sql("SELECT executor_process FROM code_task_runs WHERE id = :r "
                                    "FOR UPDATE"), {"r": run_id}).first()
                if row is None:
                    return "mine", None
                owner = row[0]
                if owner and owner != me and is_alive(owner, live_ids(c)):
                    return "other", owner
                c.execute(sql("UPDATE code_task_runs SET executor_process = :p, "
                              "executor_since = now(), executor_result = NULL WHERE id = :r"),
                          {"p": me, "r": run_id})
                return "mine", None
        _time.sleep(TAKEOVER_LOCK_PAUSE)
    if owner:
        # Its transactions still hold the lock: it is executing after all. Wait as a joiner.
        return "other", owner
    raise RuntimeError(f"run {run_id}: its claim lock stayed busy with no owner recorded; the "
                       "delivery is retried")


def _release_once(engine, run_id: str, answer: str) -> None:
    from .api_processes import current_id

    with engine.begin() as c:
        c.execute(sql(
            "UPDATE code_task_runs SET executor_process = NULL, executor_since = NULL, "
            "executor_result = CAST(:a AS jsonb) WHERE id = :r AND executor_process = :p"),
            {"a": answer, "r": run_id, "p": current_id()})


def _release(engine, run_id: str, result: Any, error: Optional[BaseException]) -> None:
    """Give the claim up with the execution's answer. NEVER FIRE-AND-FORGET: a release that
    fails is retried in the background (and the stale horizon frees it in the end), so one
    database blip never leaves the run "executing" across the fleet."""
    import json
    import logging
    import time

    answer = json.dumps({"error": f"{type(error).__name__}: {error}"[:2000]} if error is not None
                        else {"result": result}, default=str)
    try:
        _release_once(engine, run_id, answer)
        return
    except Exception:  # noqa: BLE001
        logging.getLogger("boss.run_liveness").warning(
            "release of run %s failed; retrying", run_id, exc_info=True)

    def _retry() -> None:
        until = time.monotonic() + RELEASE_RETRY_FOR
        while time.monotonic() < until:
            time.sleep(RELEASE_RETRY_SECONDS)
            try:
                _release_once(engine, run_id, answer)
                return
            except Exception:  # noqa: BLE001
                continue

    threading.Thread(target=_retry, name=f"boss-release-{run_id}", daemon=True).start()


def _beat(engine, run_id: str, stop: threading.Event,
          stopped: Optional[threading.Event] = None) -> None:
    """Renew the claim while the execution runs (a missed beat is caught up by the next). A
    renewal that finds the claim is no longer ours is said LOUDLY (log + run event) and the beat
    stops: two executors of one run must never go unnoticed."""
    import logging

    from .api_processes import current_id

    while not stop.wait(EXECUTOR_BEAT_SECONDS):
        try:
            with engine.begin() as c:
                kept = c.execute(sql(
                    "UPDATE code_task_runs SET executor_since = now() WHERE id = :r "
                    "AND executor_process = :p RETURNING project_id"),
                    {"r": run_id, "p": current_id()}).first()
                if kept is None:
                    holder = c.execute(sql("SELECT project_id, executor_process FROM "
                                           "code_task_runs WHERE id = :r"), {"r": run_id}).first()
                    logging.getLogger("boss.run_liveness").error(
                        "executor_claim_lost run_id=%s now_held_by=%s — this process no longer "
                        "holds the run's claim", run_id, holder[1] if holder else None)
                    _stop_lost(run_id, stopped)
                    return
        except Exception:  # noqa: BLE001 — the next beat tries again
            continue


def _wait_for_other(engine, run_id: str) -> tuple[bool, Any]:
    """Wait while a live sibling holds `run_id`'s claim. (True, answer) when it released the run
    with its answer; (False, None) when the claim is free without one (its owner died, its
    heartbeat stopped, the run ended): the caller claims it."""
    import time

    from .api_processes import is_alive, live_ids

    while True:
        time.sleep(JOIN_POLL_SECONDS)
        with engine.begin() as c:
            row = c.execute(sql("SELECT executor_process, executor_result, status FROM "
                                "code_task_runs WHERE id = :r"), {"r": run_id}).first()
            if row is None:
                return True, {}
            if not row[0]:
                return True, row[1] or {}
            if row[2] in ENDED:
                # ENDED IS RELEASED: the run finished (its release may still be on its way); its
                # answer, or its status, never a claim to run it again.
                return True, row[1] or {"result": {"status": row[2], "done": True}}
            if not is_alive(row[0], live_ids(c)):
                return False, None


def run_once(engine, run_id: str, execute, *, on_join=None) -> Any:
    """Run `execute()` for `run_id` unless an API process is already executing it.

    A redelivered job for a run that is still executing — in this process or in a sibling —
    JOINS the live execution: it waits for it and returns its answer. It never starts a second
    pipeline, and so never reaches the second pipeline's cleanup, which ends every process the
    run owns. An execution whose process died (or whose claim went stale) is taken over by the
    next delivery."""
    run_id = str(run_id)
    while True:
        with _LOCK:
            local = _HERE.get(run_id)
        where = "here" if local is not None else None
        if where is None:
            with _run_lock(run_id):
                with _LOCK:
                    local = _HERE.get(run_id)
                if local is not None:
                    where = "here"
                else:
                    where, owner = _claim(engine, run_id)
                    if where == "mine":
                        with _LOCK:
                            live = _HERE[run_id] = _Execution()
                        break
        _joined(on_join)
        if where == "here":
            local.done.wait()
            if local.error is not None:
                raise local.error
            return local.result
        released, answer = _wait_for_other(engine, run_id)
        if released:
            if isinstance(answer, dict) and "error" in answer:
                raise JoinedExecutionFailed(str(answer["error"]))
            return answer.get("result") if isinstance(answer, dict) else answer
        # its owner died, or its claim went stale: claim it (once more round the loop)
    _install_write_guard()
    with _LOCK:
        _LOST_HERE.discard(run_id)
    stop, stopped = threading.Event(), threading.Event()
    beat = threading.Thread(target=_beat, args=(engine, run_id, stop, stopped),
                            name=f"boss-executor-beat-{run_id}", daemon=True)
    beat.start()
    token = _RUN_IN_CONTEXT.set(run_id)
    try:
        live.result = execute()
        if claim_lost(run_id):
            raise ClaimLost(f"run {run_id}: this process lost its claim while it executed")
        return live.result
    except BaseException as error:
        live.error = error
        if claim_lost(run_id) and not isinstance(error, ClaimLost):
            raise ClaimLost(f"run {run_id}: this process lost its claim ({error})") from error
        raise
    finally:
        _RUN_IN_CONTEXT.reset(token)
        stop.set()
        if claim_lost(run_id):
            # its processes are ended before it answers (by the beat's stop or the fence's)
            live.stopped.wait(60)
        else:
            _release(engine, run_id, live.result, live.error)
        with _LOCK:
            if _HERE.get(run_id) is live:
                _HERE.pop(run_id, None)
            _LOST_HERE.discard(run_id)
            _STOPPING.discard(run_id)
        live.done.set()


def _joined(on_join) -> None:
    if on_join is not None:
        try:
            on_join()
        except Exception:  # noqa: BLE001 — telemetry never decides the outcome
            pass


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
                          executing=executing(connection, run_id),
                          runner_alive=runner_alive(connection, run_id))


def executing_now(connection, run_id: str) -> bool:
    """The run's attempt is executing right now: in a live API process of this BOSS (its claim,
    code_task_runs.executor_process), or in a boss-runner that reports its turn alive. A worker
    restart drops only the worker's request; the attempt goes on and the next worker's redelivery
    joins it (REC-34)."""
    if executing(connection, run_id):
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
