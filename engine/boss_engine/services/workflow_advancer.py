"""THE WORKFLOW ADVANCER (BOSSAPP-1508, BOSSAPP-1509): a product workflow run moves the moment
something it waits on settles, not on the worker's next 20-second tick.

Measured before it (30 days on the laptop): step to step 21 s p50, an approval to its workflow
running again 9 s p50, a 16-way fan-out's last branch five minutes after the first — the
worker called the run-capabilities tick every 20 s and `tick_per_step` moved at most ONE step
per run per tick, executing it inline in that one request, so a step that thought for minutes
held every other run behind it.

HOW IT MOVES NOW
  * WAKE. Postgres announces every change a run depends on at commit, on `boss_workflow_wake`
    (db/schema.sql: a step row added or changing status, a run changing status — a child run's
    end wakes its parent —, and every table a waiting step's work lives in: builds, panels,
    previews, deployments, decisions, scans, CI, …). One listener per API process feeds this
    advancer, the same PgListener the jobs long-poll uses. A NOTIFY is transactional, so a
    rolled-back change wakes nobody. Inside the process a step that finishes wakes its run
    directly, without waiting for its own note.
  * PASS. A woken run gets a pass: one short transaction that does everything the tick did for it
    (resume finished work, release timers, gates and child runs that are over, open gates) and
    then CLAIMS EVERY READY STEP it has room for — the 16 branches of a fan-out together — and
    commits. A pass holds `pg_try_advisory_xact_lock` on its run, so there is one orchestrator
    per run across API processes; a second waits 250 ms and looks again.
  * EXECUTE. Each claimed step runs on a step thread in a transaction of its own, holding its own
    row (FOR UPDATE) for the whole attempt — so no other advancer, tick or reaper can claim it
    again — and records its outcome with the run's row held (`_hold_run`), so two branches that
    finish at once never both miss the join. Steps run in two lanes with their own slots: `fast`
    (no model in the call) and `slow` (a model, an agent, a customer's step), so a step that
    thinks for fifteen minutes never takes the room a no-op step needs.
  * LOOP. A step's end, or a pass that changed anything, wakes the run again: it goes on until
    nothing new is ready. A run whose pass ran away (a bug that changes a status every pass) is
    slowed to one pass per RECHECK_SECONDS and said once in the log.
  * TIMERS AND BACKOFFS wake at their due time (a delayed wake, not a 20 s quantum); work that is
    only ever SEEN by looking (CI in GitHub, an app's recovery, a self-fix, a merge in GitHub) is
    looked at every RECHECK_SECONDS, the old tick's cadence, so nothing moves slower than before.
  * SAFETY SWEEP. The worker still calls run-capabilities, every 60 s while this advancer hears
    its events and every 20 s while its listener is down (`sweep_seconds`; a system finding says
    so). The endpoint then only hands it every live run, all of them, paged (`sweep`). A run the
    sweep finds with work due that no event moved is counted and recorded as an
    `engine.sweep_found_work` event and a system finding — non-zero means an event path broke.
  * RESTART. Lease owners are `advancer-<host>-<pid>-<nonce>`, unique per process start. At boot
    and on every sweep, a step leased by any advancer that this one can lock (FOR UPDATE SKIP
    LOCKED: a live executor holds its row) is one whose executor died — handed back at once,
    not when its lease lapses up to 15 minutes later (`reclaim_dead`).
  * CANCEL. cancel_run skips a step row its executor holds; the executor finds the run cancelled
    when it takes the run's row to record, rolls its attempt back whole and cancels the step
    (RunEnded). A deadlock or lock timeout on that row is waited out in a savepoint.

Exactly once: a step is claimed by `workflows.claim_step` (FOR UPDATE SKIP LOCKED, the run row
held), executed under its own row lock and recorded only if it is still leased to this advancer
at the attempt it claimed. A step whose execution transaction is lost is handed back to `ready`
exactly as the tick's rolled-back claim was, counted against the step's lost-transaction limit,
and retried RETRY_SECONDS later (never in a hot loop).

Memory and connections: every structure here is bounded (MAX_TRACKED runs pending or timed,
MAX_LOOKUPS queued lookups, fixed thread pools); nothing is cached past a pass. The API's advancer
has its own connection pool sized to its threads, so it never starves the API's requests; a
capability's own tools still use the API's. A slow-lane step (a model thinking inside the API
process) starts only with SLOW_STEP_HEADROOM_MB to spare above admission's memory reserve.
"""
from __future__ import annotations

import heapq
import json
import logging
import os
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from sqlalchemy import text

log = logging.getLogger("boss.workflow.advancer")

CHANNEL = "boss_workflow_wake"
#: The event a sweep records for each run with due work no event moved (ONE_RUN_ENGINE §4).
SWEEP_FOUND_WORK = "engine.sweep_found_work"
FINDING_NOT_LISTENING = "workflow_events_not_heard"
FINDING_SWEEP_FOUND_WORK = "workflow_sweep_found_work"
#: How often a run whose wait can only be SEEN (CI, recovery, self-fix, GitHub) is looked at:
#: the old tick's cadence, so no such wait is slower than it was.
RECHECK_SECONDS = 20.0
#: How long a run whose pass or step rolled back waits before it is tried again.
RETRY_SECONDS = 20.0
#: A pass that cannot take its run's lock (another process's pass holds it) looks again after this.
CONTENDED_SECONDS = 0.25
#: The worker's safety sweep while this advancer runs (DELIVERY_WORKFLOW_INTERVAL_SECONDS was 20).
SWEEP_SECONDS = 60
#: A step ready this long before the sweep saw it, and not claimed, was missed by the events.
MISSED_GRACE_SECONDS = 5.0
#: Pass threads (orchestration only: a pass claims and commits, it never runs a step).
PASS_THREADS = 4
#: Most runs tracked at once (pending + timed wakes). Past it a wake is dropped and the sweep
#: catches the run within SWEEP_SECONDS.
MAX_TRACKED = 10_000
#: More passes than this for one run inside RUNAWAY_WINDOW seconds is a loop, not progress.
RUNAWAY_PASSES = 200
RUNAWAY_WINDOW = 10.0
#: Every advancer's lease owner starts with this, then host, pid and a nonce per process start
#: (a container restart reuses host and pid, and a dead advancer's leases must not look live).
OWNER_PREFIX = "advancer-"
#: A slow-lane step (a model thinking inside the API process) starts only with this much memory
#: to spare above admission's reserve; otherwise it waits RECHECK_SECONDS (admission.sample).
SLOW_STEP_HEADROOM_MB = 512
#: Most awaited-work lookups queued off the listener thread; past it a note is dropped (counted)
#: and the recheck or the sweep finds the run.
MAX_LOOKUPS = 1000
#: Live runs read per page by the boot pass and the sweep (all pages are read).
LIVE_RUNS_PAGE = 500
#: BOSSAPP-1539: durable advancer liveness & executing-grace windows for multi-process HA.
ADVANCER_HEARTBEAT_SECONDS = 5.0
ADVANCER_TTL_SECONDS = 25.0
EXECUTING_GRACE_SECONDS = 20.0
DURABLE_POLL_SECONDS = 5.0
#: Parent run statuses that must never have a reclaimed/handed-back step returned to `ready`.
_CLOSED_RUN_STATUSES = frozenset({"cancelled", "completed", "rejected", "compensated"})
#: Control-step kinds: released by a pass, never claimed.
_CONTROL_KINDS = ("condition", "parallel", "join", "bounded_loop", "for_each", "decision",
                  "timer", "subworkflow", "hook")


def _is_postgres(obj: Any) -> bool:
    dialect = getattr(getattr(obj, "dialect", None), "name", "")
    return str(dialect).startswith("postgres")


def request_advance(connection: Any, run_id: str) -> None:
    """Mark `workflow_runs.advance_requested_at` durably (BOSSAPP-1539, ONE_RUN_ENGINE §4.2)."""
    if not run_id:
        return
    now_sql = "clock_timestamp()" if _is_postgres(connection) else "CURRENT_TIMESTAMP"
    connection.execute(
        text(f"UPDATE workflow_runs SET advance_requested_at = {now_sql} WHERE id = :r"),
        {"r": run_id},
    )


def wake_runs_with_ready_steps(connection: Any, *, reason: str) -> list[str]:
    """Wake every live product run that has a step ready to claim. For a switch whose lifting
    changes no step or run row, so the schema's triggers announce nothing.

    WHY. `workflows.claim_step` refuses to claim while the install-wide work hold is on
    (work_hold, Infra Agent). The step just stays `ready`, so nothing changes and no event
    fires. When the hold lifted, no event fired either. An approved production deploy then sat
    `ready` until the worker's 60 s sweep, and that sweep reported it as "an event path is
    broken". Seen 2026-12-01 when the console's storage watch held the onboarding chain at 6 %
    free disk. Each run is marked durably (`request_advance`, polled every
    DURABLE_POLL_SECONDS) and announced on `boss_workflow_wake` at commit, so the advancer that
    hears it passes the run at once. Returns the woken run ids."""
    if not _is_postgres(connection):
        return []
    rows = connection.execute(text(
        """
        SELECT DISTINCT r.id, r.project_id FROM workflow_runs r
        JOIN workflow_definitions d ON d.id = r.workflow_definition_id
        JOIN workflow_step_runs s ON s.workflow_run_id = r.id
        WHERE COALESCE(d.namespace, 'system') = 'product'
          AND r.status IN ('running', 'waiting')
          AND s.status = 'ready' AND s.step_kind NOT IN :control
        LIMIT :n
        """).bindparams(_expanding("control")),
        {"control": list(_CONTROL_KINDS), "n": MAX_TRACKED}).mappings().all()
    woken = []
    for row in rows:
        run_id = str(row["id"])
        request_advance(connection, run_id)
        connection.execute(text("SELECT pg_notify(:ch, :note)"), {
            "ch": CHANNEL, "note": json.dumps({"run": run_id, "project_id": row["project_id"],
                                               "why": reason[:80]})})
        woken.append(run_id)
    return woken


def _held_from_claiming(connection: Any) -> bool:
    """Is every step claim refused right now by the install-wide work hold? A ready step it
    keeps is held, not missed: the sweep must not report it as a broken event path."""
    try:
        from . import work_hold

        return work_hold.active(connection, "workflow.step", fresh=True)
    except Exception:  # noqa: BLE001 — unknown: count as before
        return False


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default


def enabled() -> bool:
    """On unless BOSS_WORKFLOW_ADVANCER=0 (then the worker's tick runs steps as before)."""
    return str(os.environ.get("BOSS_WORKFLOW_ADVANCER", "1")).strip().lower() not in (
        "0", "false", "off", "no")


class _Lanes:
    """Step slots per lane, counted under the advancer's lock."""

    def __init__(self, fast: int, slow: int) -> None:
        self.size = {"fast": fast, "slow": slow}
        self.busy = {"fast": 0, "slow": 0}

    def free(self, lane: str) -> int:
        return self.size[lane] - self.busy[lane]


class _Dispatch:
    """What a pass hands `_advance_one_run`: room in the lanes, and the steps it claimed."""

    def __init__(self, advancer: "Advancer") -> None:
        self.advancer = advancer
        self.claimed: list[tuple[dict, dict, str]] = []
        self.reserved: list[str] = []
        self.starved = False

    def reserve(self, spec_step: dict) -> Optional[str]:
        from .workflow_capability_runner import step_lane

        lane = step_lane(spec_step)
        if self.advancer._reserve(lane):
            self.reserved.append(lane)
            return lane
        self.starved = True
        return None

    def release(self, lane: str) -> None:
        self.reserved.remove(lane)
        self.advancer._release(lane)

    def void(self) -> None:
        """The pass's claims rolled back: give back every slot it took."""
        for lane in list(self.reserved):
            self.release(lane)
        self.claimed.clear()

    def keep_claimed(self) -> None:
        """Slots of claimed steps pass to their executions; the rest go back."""
        held = [lane for _step, _spec, lane in self.claimed]
        for lane in held:
            self.reserved.remove(lane)
        for lane in list(self.reserved):
            self.release(lane)


class Advancer:
    """One per API process (`start_for_api`); tests and the latency budget make their own."""

    def __init__(self, engine: Any, *, ctx_factory: Callable[[], Any],
                 worker_id: Optional[str] = None, listen: bool = True,
                 begin: Optional[Callable[[], Any]] = None,
                 durable_poll_seconds: Optional[float] = None) -> None:
        self.engine = engine
        self.ctx_factory = ctx_factory
        self.worker_id = worker_id or (f"{OWNER_PREFIX}{socket.gethostname()}-{os.getpid()}-"
                                       f"{uuid.uuid4().hex[:8]}")
        self.listen = listen
        self._begin = begin or engine.begin
        self._durable_poll_seconds: Optional[float] = (
            durable_poll_seconds if durable_poll_seconds is not None
            else (DURABLE_POLL_SECONDS if listen else None)
        )
        self._last_heartbeat = 0.0
        self._last_durable_poll = 0.0
        self._cond = threading.Condition()
        self._dirty: dict[str, str] = {}            # run → why it was woken, oldest first
        self._inflight: set[str] = set()
        self._again: set[str] = set()               # woken while its pass ran
        self._timers: list[tuple[float, str]] = []  # (monotonic due, run) heap
        self._due: dict[str, float] = {}            # earliest due per run (heap entries may lag)
        self._starved: set[str] = set()
        self._passes_running = 0
        self._recent: dict[str, tuple[float, int]] = {}
        self._lanes = _Lanes(_env_int("BOSS_WORKFLOW_FAST_STEPS", 8),
                             _env_int("BOSS_WORKFLOW_SLOW_STEPS", 4))
        self._pass_pool: Optional[ThreadPoolExecutor] = None
        self._lookup_pool: Optional[ThreadPoolExecutor] = None
        self._lookups_queued = 0
        self._step_pool: Optional[ThreadPoolExecutor] = None
        self._scheduler: Optional[threading.Thread] = None
        self._listener: Any = None
        self._stopping = threading.Event()
        self.stats = {"notes": 0, "wakes": 0, "passes": 0, "claimed": 0, "steps": 0,
                      "rolled_back": 0, "dropped": 0, "contended": 0, "runaway": 0,
                      "sweeps": 0, "sweep_found_work": 0, "reclaimed": 0,
                      "reclaimed_cancelled": 0, "durable_wakes": 0,
                      "lookups_dropped": 0, "held_for_memory": 0}

    # ── lifecycle ────────────────────────────────────────────────────────────────────────────
    def _register_advancer(self) -> None:
        """Record this advancer as live in `workflow_advancers` (BOSSAPP-1539)."""
        from ..db import background

        try:
            with background(), self._begin() as c:
                now_sql = "clock_timestamp()" if _is_postgres(c) else "CURRENT_TIMESTAMP"
                c.execute(
                    text(
                        f"INSERT INTO workflow_advancers "
                        f"  (worker_id, hostname, pid, started_at, heartbeat_at, stopped_at) "
                        f"VALUES (:w, :h, :p, {now_sql}, {now_sql}, NULL) "
                        f"ON CONFLICT (worker_id) DO UPDATE "
                        f"SET heartbeat_at = {now_sql}, stopped_at = NULL"
                    ),
                    {"w": self.worker_id, "h": socket.gethostname(), "p": os.getpid()},
                )
            self._last_heartbeat = time.monotonic()
        except Exception:  # noqa: BLE001 — minimal test fixtures may omit workflow_advancers
            log.debug("could not register advancer %s", self.worker_id, exc_info=True)

    def _heartbeat_advancer(self) -> None:
        """Refresh this advancer's liveness heartbeat (BOSSAPP-1539)."""
        from ..db import background

        try:
            with background(), self._begin() as c:
                now_sql = "clock_timestamp()" if _is_postgres(c) else "CURRENT_TIMESTAMP"
                c.execute(
                    text(
                        f"UPDATE workflow_advancers "
                        f"SET heartbeat_at = {now_sql}, stopped_at = NULL "
                        f"WHERE worker_id = :w"
                    ),
                    {"w": self.worker_id},
                )
            self._last_heartbeat = time.monotonic()
        except Exception:  # noqa: BLE001
            log.debug("could not heartbeat advancer %s", self.worker_id, exc_info=True)

    def _deregister_advancer(self) -> None:
        """Mark this advancer stopped on graceful shutdown so peer reclaims happen at once."""
        from ..db import background

        try:
            with background(), self._begin() as c:
                now_sql = "clock_timestamp()" if _is_postgres(c) else "CURRENT_TIMESTAMP"
                c.execute(
                    text(
                        f"UPDATE workflow_advancers SET stopped_at = {now_sql} WHERE worker_id = :w"
                    ),
                    {"w": self.worker_id},
                )
                c.execute(
                    text(
                        "UPDATE workflow_step_runs SET executing_heartbeat_at = NULL "
                        "WHERE executing_owner = :w AND status IN ('leased', 'running')"
                    ),
                    {"w": self.worker_id},
                )
        except Exception:  # noqa: BLE001
            log.debug("could not deregister advancer %s", self.worker_id, exc_info=True)

    def start(self) -> "Advancer":
        self._stopping.clear()
        self._register_advancer()
        self._pass_pool = ThreadPoolExecutor(PASS_THREADS, thread_name_prefix="wf-pass")
        self._step_pool = ThreadPoolExecutor(sum(self._lanes.size.values()),
                                             thread_name_prefix="wf-step")
        self._lookup_pool = ThreadPoolExecutor(1, thread_name_prefix="wf-lookup")
        self._scheduler = threading.Thread(target=self._schedule_loop, daemon=True,
                                           name="wf-advance-scheduler")
        self._scheduler.start()
        if self.listen:
            self._start_listener()
        # WHAT A DEAD ADVANCER LEFT (a restart, an upgrade's SIGKILL mid-step): its claims are
        # handed back now, not when their leases lapse up to 15 minutes from now.
        try:
            self.reclaim_dead()
        except Exception:  # noqa: BLE001 — the sweep tries again
            log.warning("could not reclaim steps a stopped advancer held", exc_info=True)
        return self

    def stop(self, timeout: float = 30.0) -> None:
        self._stopping.set()
        with self._cond:
            self._cond.notify_all()
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:  # noqa: BLE001
                pass
        for pool in (self._pass_pool, self._step_pool, self._lookup_pool):
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
        if self._scheduler is not None:
            self._scheduler.join(timeout=timeout)
        self._deregister_advancer()

    def _start_listener(self) -> None:
        try:
            from .event_stream import Hub, PgListener, libpq_dsn

            if not str(self.engine.dialect.name).startswith("postgres"):
                raise RuntimeError("NOTIFY needs Postgres")
            hub = Hub()
            hub.listen(_Every(), self._on_note)
            listener = PgListener(libpq_dsn(self.engine), hub, channel=CHANNEL, poll=1.0)
            listener.name = "wf-advance-listener"
            listener.start()
            self._listener = listener
            # NOTHING BETWEEN BOOT AND THE FIRST LISTEN IS LOST: once the listener is connected,
            # every live run gets a pass (PgListener resyncs only on a RE-connect).
            def _after_first_listen() -> None:
                while not self._stopping.is_set():
                    if listener.ready.wait(1.0):
                        self._wake_live_runs()
                        return
            threading.Thread(target=_after_first_listen, daemon=True,
                             name="wf-advance-first-listen").start()
            listener.ready.wait(5.0)
        except Exception:  # noqa: BLE001 — without notes the sweep still moves every run
            log.warning("workflow advancer: NOTIFY listener not started; the sweep moves runs",
                        exc_info=True)

    # ── waking ───────────────────────────────────────────────────────────────────────────────
    def _on_note(self, note: dict) -> None:
        self.stats["notes"] += 1
        if note.get("__resync__"):
            # Notes were lost while the listener reconnected: every live run gets a pass.
            threading.Thread(target=self._wake_live_runs, daemon=True,
                             name="wf-advance-resync").start()
            return
        if note.get("run"):
            self.wake(str(note["run"]), "event")
        elif note.get("awaited") and note.get("id"):
            # OFF THE LISTENER THREAD: a lookup that waits on the database must never hold up
            # the notes behind it.
            with self._cond:
                if self._lookups_queued >= MAX_LOOKUPS or self._lookup_pool is None:
                    self.stats["lookups_dropped"] += 1
                    return
                self._lookups_queued += 1
            try:
                self._lookup_pool.submit(self._wake_awaiting, str(note["id"]),
                                         f"settled:{note['awaited']}")
            except RuntimeError:                   # shutting down
                with self._cond:
                    self._lookups_queued -= 1

    def _wake_awaiting(self, awaited_id: str, cause: str) -> None:
        try:
            for run_id in self._runs_awaiting(awaited_id):
                self.wake(run_id, cause)
        finally:
            with self._cond:
                self._lookups_queued -= 1

    def _runs_awaiting(self, awaited_id: str) -> list[str]:
        """The runs with a step waiting on this decision or piece of work."""
        from ..db import background

        try:
            with background(), self.engine.connect() as c:
                return [str(r[0]) for r in c.execute(text(
                    "SELECT DISTINCT workflow_run_id FROM workflow_step_runs "
                    "WHERE (decision_id = :i AND decision_id IS NOT NULL) "
                    "   OR (status IN ('waiting', 'failed') AND output->'await'->>'id' = :i) "
                    "LIMIT 100"), {"i": awaited_id}).all()]
        except Exception:  # noqa: BLE001 — the recheck or the sweep finds it
            log.debug("could not find the runs waiting on %s", awaited_id, exc_info=True)
            return []

    def wake(self, run_id: str, cause: str = "event", *, after: float = 0.0) -> None:
        """Give the run a pass now, or `after` seconds from now (the earliest asked wins)."""
        if not run_id or self._stopping.is_set():
            return
        with self._cond:
            self.stats["wakes"] += 1
            if after <= 0:
                if run_id in self._inflight:
                    self._again.add(run_id)
                elif run_id not in self._dirty:
                    if len(self._dirty) >= MAX_TRACKED:
                        self._dropped()
                        return
                    self._dirty[run_id] = cause
                self._cond.notify()
                return
            due = time.monotonic() + after
            known = self._due.get(run_id)
            if known is not None and known <= due:
                return
            if known is None and len(self._due) >= MAX_TRACKED:
                self._dropped()
                return
            self._due[run_id] = due
            heapq.heappush(self._timers, (due, run_id))
            self._cond.notify()

    def _dropped(self) -> None:
        """A wake past MAX_TRACKED: counted, said every 1,000th time; the sweep finds the run."""
        self.stats["dropped"] += 1
        if self.stats["dropped"] % 1000 == 1:
            log.warning("workflow advancer is tracking %d runs; %d wake(s) dropped so far, the "
                        "safety sweep moves those runs", MAX_TRACKED, self.stats["dropped"])

    def wake_live_runs_soon(self) -> None:
        """At boot every live run gets a pass (whatever was due while the API was down)."""
        threading.Thread(target=self._wake_live_runs, daemon=True, name="wf-advance-boot").start()

    def _wake_live_runs(self) -> None:
        try:
            # BOSSAPP-1539: durable `advance_requested_at` is the source of truth for pending
            # advances — prioritize those before general live runs.
            seen: set[str] = set()
            for run_id in self.pending_advance_runs():
                seen.add(run_id)
                self.wake(run_id, "durable_advance")
            for run_id in self.live_runs():
                if run_id not in seen:
                    self.wake(run_id, "resync")
        except Exception:  # noqa: BLE001 — the sweep gives them a pass instead
            log.debug("could not list live runs", exc_info=True)

    def pending_advance_runs(self, project_ids: Optional[list[str]] = None, *,
                             limit: int = LIVE_RUNS_PAGE) -> list[str]:
        """Runs with durable `advance_requested_at IS NOT NULL` (BOSSAPP-1539, ONE_RUN_ENGINE §4.2).

        Survives missed in-memory NOTIFYs and process restarts: oldest requested first.
        """
        from ..db import background

        with background(), self.engine.connect() as c:
            if _is_postgres(c):
                rows = c.execute(text(
                    """
                    SELECT r.id FROM workflow_runs r
                    JOIN workflow_definitions d ON d.id = r.workflow_definition_id
                    WHERE COALESCE(d.namespace, 'system') = 'product'
                      AND r.advance_requested_at IS NOT NULL
                      AND r.status IN ('running', 'waiting', 'failed')
                      AND (CAST(:projects AS TEXT[]) IS NULL OR r.project_id = ANY(:projects))
                    ORDER BY r.advance_requested_at ASC, r.id ASC
                    LIMIT :n
                    """), {"projects": project_ids, "n": limit}).all()
            elif project_ids:
                rows = c.execute(text(
                    """
                    SELECT r.id FROM workflow_runs r
                    JOIN workflow_definitions d ON d.id = r.workflow_definition_id
                    WHERE COALESCE(d.namespace, 'system') = 'product'
                      AND r.advance_requested_at IS NOT NULL
                      AND r.status IN ('running', 'waiting', 'failed')
                      AND r.project_id IN :projects
                    ORDER BY r.advance_requested_at ASC, r.id ASC
                    LIMIT :n
                    """).bindparams(_expanding("projects")),
                    {"projects": list(project_ids), "n": limit}).all()
            else:
                rows = c.execute(text(
                    """
                    SELECT r.id FROM workflow_runs r
                    JOIN workflow_definitions d ON d.id = r.workflow_definition_id
                    WHERE COALESCE(d.namespace, 'system') = 'product'
                      AND r.advance_requested_at IS NOT NULL
                      AND r.status IN ('running', 'waiting', 'failed')
                    ORDER BY r.advance_requested_at ASC, r.id ASC
                    LIMIT :n
                    """), {"n": limit}).all()
            return [str(r[0]) for r in rows]

    def poll_pending_advances(self, project_ids: Optional[list[str]] = None) -> list[str]:
        """Read `advance_requested_at IS NOT NULL` and wake every pending run (BOSSAPP-1539)."""
        try:
            runs = self.pending_advance_runs(project_ids)
        except Exception:  # noqa: BLE001 — minimal test fixtures may lack advance_requested_at
            log.debug("could not poll pending advances", exc_info=True)
            return []
        self._last_durable_poll = time.monotonic()
        for run_id in runs:
            self.stats["durable_wakes"] += 1
            self.wake(run_id, "durable_advance")
        return runs

    def live_runs(self, project_ids: Optional[list[str]] = None) -> list[str]:
        """EVERY live product run (and every failed one a retry may revive), paged by id — not
        the oldest 500: a pass that changes nothing leaves `updated_at` alone, so an ordering by
        it starved the same runs at the back of the list on every sweep."""
        from ..db import background

        found: list[str] = []
        after = ""
        while True:
            with background(), self.engine.connect() as c:
                page = [str(r[0]) for r in c.execute(text(
                    """
                    SELECT r.id FROM workflow_runs r
                    JOIN workflow_definitions d ON d.id = r.workflow_definition_id
                    WHERE COALESCE(d.namespace, 'system') = 'product' AND r.id > :after
                      AND (CAST(:projects AS TEXT[]) IS NULL OR r.project_id = ANY(:projects))
                      AND (r.status IN ('running', 'waiting')
                           OR (r.status = 'failed' AND EXISTS (
                                 SELECT 1 FROM workflow_step_runs s
                                 WHERE s.workflow_run_id = r.id AND s.status = 'failed'
                                   AND (s.output->'await'->>'kind' = 'code_task'
                                        OR s.output ? 'recovery_resume_on_update'))))
                    ORDER BY r.id LIMIT :n
                    """), {"projects": project_ids, "after": after,
                           "n": LIVE_RUNS_PAGE}).all()]
            found += page
            if len(page) < LIVE_RUNS_PAGE:
                return found
            after = page[-1]

    # ── scheduling ───────────────────────────────────────────────────────────────────────────
    def _schedule_loop(self) -> None:
        while not self._stopping.is_set():
            now_mono = time.monotonic()
            if now_mono - self._last_heartbeat >= ADVANCER_HEARTBEAT_SECONDS:
                self._heartbeat_advancer()
            if (self._durable_poll_seconds is not None
                    and now_mono - self._last_durable_poll >= self._durable_poll_seconds):
                self.poll_pending_advances()
            picked: list[tuple[str, str]] = []
            with self._cond:
                now = time.monotonic()
                while self._timers and self._timers[0][0] <= now:
                    due, run_id = heapq.heappop(self._timers)
                    if self._due.get(run_id) != due:
                        continue                   # superseded by an earlier wake
                    del self._due[run_id]
                    if run_id in self._inflight:
                        self._again.add(run_id)
                    else:
                        self._dirty.setdefault(run_id, "timer")
                for run_id in list(self._dirty):
                    if self._passes_running >= PASS_THREADS:
                        break
                    if run_id in self._inflight:
                        continue
                    cause = self._dirty.pop(run_id)
                    self._inflight.add(run_id)
                    self._passes_running += 1
                    picked.append((run_id, cause))
                if not picked:
                    wait = 1.0
                    if self._timers:
                        wait = max(0.0, min(wait, self._timers[0][0] - now))
                    if self._durable_poll_seconds is not None:
                        until_poll = self._durable_poll_seconds - (now - self._last_durable_poll)
                        wait = max(0.0, min(wait, until_poll))
                    self._cond.wait(wait)
                    continue
            for run_id, cause in picked:
                try:
                    assert self._pass_pool is not None
                    self._pass_pool.submit(self._run_pass, run_id, cause)
                except RuntimeError:               # shutting down
                    self._pass_done(run_id)

    def _pass_done(self, run_id: str) -> None:
        with self._cond:
            self._inflight.discard(run_id)
            self._passes_running -= 1
            if run_id in self._again:
                self._again.discard(run_id)
                self._dirty.setdefault(run_id, "again")
            self._cond.notify()

    def _reserve(self, lane: str) -> bool:
        with self._cond:
            if self._lanes.free(lane) <= 0:
                return False
        if lane == "slow" and not _memory_for_a_slow_step():
            # A MODEL STEP THINKS INSIDE THE API PROCESS: it starts only with room to spare.
            self.stats["held_for_memory"] += 1
            return False
        with self._cond:
            if self._lanes.free(lane) <= 0:
                return False
            self._lanes.busy[lane] += 1
            return True

    def _release(self, lane: str) -> None:
        with self._cond:
            self._lanes.busy[lane] -= 1
            starved, self._starved = list(self._starved), set()
        for run_id in starved:
            self.wake(run_id, "slot")

    def _runaway(self, run_id: str) -> bool:
        now = time.monotonic()
        with self._cond:
            start, count = self._recent.get(run_id, (now, 0))
            if now - start > RUNAWAY_WINDOW:
                start, count = now, 0
            self._recent[run_id] = (start, count + 1)
            if len(self._recent) > MAX_TRACKED:
                for key in [k for k, (s, _n) in self._recent.items() if now - s > RUNAWAY_WINDOW]:
                    self._recent.pop(key, None)
            return count + 1 > RUNAWAY_PASSES

    # ── a pass ───────────────────────────────────────────────────────────────────────────────
    def _run_pass(self, run_id: str, cause: str) -> None:
        try:
            if self._runaway(run_id):
                self.stats["runaway"] += 1
                if self.stats["runaway"] % 100 == 1:
                    log.warning("workflow run %s passed %d times in %.0f s; slowed to one pass "
                                "every %.0f s", run_id, RUNAWAY_PASSES, RUNAWAY_WINDOW,
                                RECHECK_SECONDS)
                self.wake(run_id, "runaway", after=RECHECK_SECONDS)
                return
            self.advance(run_id, cause)
        except Exception:  # noqa: BLE001 — one run never stops the advancer
            log.warning("workflow advancer pass for %s failed; retried in %.0f s", run_id,
                        RETRY_SECONDS, exc_info=True)
            self.wake(run_id, "retry", after=RETRY_SECONDS)
        finally:
            self._pass_done(run_id)

    def advance(self, run_id: str, cause: str = "event") -> list[dict]:
        """One pass over one run (see the module docstring). Returns what it did."""
        from ..db import background
        from . import projects_archive
        from . import workflow_capability_runner as runner

        self.stats["passes"] += 1
        dispatch = _Dispatch(self)
        performed: list[dict] = []
        plan: dict[str, Any] = {}
        more_requested = False
        try:
            with background(), self._begin() as c:
                is_pg = _is_postgres(c)
                if is_pg and not c.execute(text("SELECT pg_try_advisory_xact_lock(hashtextextended("
                                                "'workflow-advance:' || :r, 0))"),
                                           {"r": run_id}).scalar():
                    self.stats["contended"] += 1
                    self.wake(run_id, "contended", after=CONTENDED_SECONDS)
                    return []
                run = c.execute(text(
                    "SELECT r.id, r.actor, r.status, r.project_id, r.advance_requested_at, "
                    "       d.workflow_key, d.namespace "
                    "FROM workflow_runs r JOIN workflow_definitions d "
                    "ON d.id = r.workflow_definition_id WHERE r.id = :r"),
                    {"r": run_id}).mappings().first()
                if run is None or str(run["namespace"] or "system") != "product":
                    return []
                requested_seen = run.get("advance_requested_at")
                project_id = str(run["project_id"])
                if projects_archive.is_archived(c, project_id):
                    return []
                if run["status"] == "failed":
                    # A FAILED RUN IS ONLY EVER REVIVED (runner._revivable_runs): a live later
                    # attempt at the work it waited on reopens its step. Nothing else.
                    performed = runner.resume_awaited(c, project_id=project_id, run_id=run_id,
                                                      worker_id=self.worker_id)
                elif run["status"] in ("running", "waiting"):
                    runner._advance_one_run(c, self.ctx_factory(), dict(run),
                                            project_id=project_id, worker_id=self.worker_id,
                                            performed=performed, dispatch=dispatch)
                plan = _next_wakes(c, run_id) if is_pg else {"due_in": None, "looks": False}
                # BOSSAPP-1539: clear durable `advance_requested_at` ONLY if no newer request
                # arrived while this pass ran. If a newer request landed, keep it set and re-wake.
                if requested_seen is not None:
                    c.execute(
                        text(
                            "UPDATE workflow_runs SET advance_requested_at = NULL "
                            "WHERE id = :r AND advance_requested_at <= :seen"
                        ),
                        {"r": run_id, "seen": requested_seen},
                    )
                still_set = c.execute(
                    text("SELECT advance_requested_at FROM workflow_runs WHERE id = :r"),
                    {"r": run_id},
                ).scalar()
                more_requested = still_set is not None and run["status"] in ("running", "waiting")
        except BaseException:
            dispatch.void()
            raise
        dispatch.keep_claimed()
        for claimed, spec_step, lane in dispatch.claimed:
            self.stats["claimed"] += 1
            assert self._step_pool is not None
            try:
                self._step_pool.submit(self._execute, dict(run), claimed, spec_step, lane)
            except RuntimeError:                   # shutting down: hand the claim back
                self._hand_back(claimed)
                self._release(lane)
        if dispatch.starved:
            with self._cond:
                self._starved.add(run_id)
                room = any(self._lanes.free(lane) > 0 for lane in self._lanes.size)
            # A SLOT FREED BETWEEN THE REFUSAL AND THE LINE ABOVE wakes nobody: look again now
            # if there is room (and in a while if it was memory, not a slot, that refused it).
            self.wake(run_id, "slot", after=0.0 if room else RECHECK_SECONDS)
        if more_requested:
            self.wake(run_id, "durable_advance")
        if any(p.get("outcome") in ("skipped", "rolled_back") for p in performed):
            self.wake(run_id, "retry", after=RETRY_SECONDS)
        if plan.get("due_in") is not None:
            self.wake(run_id, "due", after=max(0.0, float(plan["due_in"])) + 0.01)
        if plan.get("looks"):
            self.wake(run_id, "recheck", after=RECHECK_SECONDS)
        return performed

    # ── a step ───────────────────────────────────────────────────────────────────────────────
    def _execute(self, run: dict, claimed: dict, spec_step: dict, lane: str) -> None:
        from ..db import TransactionLost, background
        from . import workflows
        from . import workflow_capability_runner as runner

        run_id = str(run["id"])
        retry = False
        try:
            with background():
                try:
                    with self._begin() as c:
                        is_pg = _is_postgres(c)
                        # OF s: the STEP's row only. A bare FOR UPDATE on this join locked the
                        # RUN's row too, for the whole attempt, so cancel_run (which takes the
                        # run first) waited on a step that was thinking — the executor must
                        # only take the run's row when it records (`_hold_run`).
                        for_upd = " FOR UPDATE OF s" if is_pg else ""
                        held = c.execute(text(
                            "SELECT s.status, s.lease_owner, s.attempt, s.lease_expires_at, r.status AS run_status "
                            "FROM workflow_step_runs s "
                            "JOIN workflow_runs r ON r.id = s.workflow_run_id "
                            f"WHERE s.id = :i{for_upd}"), {"i": claimed["id"]}).mappings().first()
                        if (held is None or held["status"] not in ("leased", "running")
                                or held["lease_owner"] != self.worker_id
                                or int(held["attempt"] or 0) != int(claimed.get("attempt") or 0)):
                            return                 # no longer ours (reclaimed, cancelled)
                        # The transaction holds the step row through settlement. Its lease must
                        # be live when we take the lock; no competing attempt can claim it while held.
                        lease_checked_at = workflows.now_utc() if is_pg else None
                        if lease_checked_at and held["lease_expires_at"] and held["lease_expires_at"] < lease_checked_at:
                            return
                        if str(held.get("run_status") or "") in _CLOSED_RUN_STATUSES:
                            raise runner.RunEnded(f"run {run_id} ended ({held.get('run_status')})")
                        now_sql = "clock_timestamp()" if is_pg else "CURRENT_TIMESTAMP"
                        c.execute(text(
                            f"UPDATE workflow_step_runs "
                            f"SET executing_owner = :w, executing_heartbeat_at = {now_sql} "
                            f"WHERE id = :i"), {"w": self.worker_id, "i": claimed["id"]})
                        spec_steps = {s["id"]: s for s in
                                      workflows._run_spec(c, run_id).get("steps", [])}
                        performed: list[dict] = []
                        runner._run_claimed_step(c, self.ctx_factory(), run, claimed,
                                                 spec_steps.get(claimed["step_id"]) or spec_step,
                                                 spec_steps, project_id=str(run["project_id"]),
                                                 worker_id=self.worker_id, performed=performed,
                                                 **({"locked_lease_at": lease_checked_at} if is_pg else {}))
                        self.stats["steps"] += 1
                except runner.RunEnded:
                    # Cancelled while it ran: its attempt rolled back whole; the step is cancelled
                    # now, as cancel_run would have, had the step not been running.
                    self._cancel_claim(claimed)
                except TransactionLost as lost:
                    retry = True
                    self.stats["rolled_back"] += 1
                    log.warning("workflow step %s of run %s rolled back: %s", claimed["id"],
                                run_id, lost)
                    self._hand_back(claimed)
                    runner._count_lost_transaction(self._begin, project_id=str(run["project_id"]),
                                                   worker_id=self.worker_id,
                                                   step_run_id=claimed["id"], lost=lost)
                except Exception:  # noqa: BLE001 — its claim goes back; tried again later
                    retry = True
                    self.stats["rolled_back"] += 1
                    log.warning("workflow step %s of run %s rolled back", claimed["id"], run_id,
                                exc_info=True)
                    self._hand_back(claimed)
        finally:
            self._release(lane)
            if retry:
                self.wake(run_id, "retry", after=RETRY_SECONDS)
            else:
                self.wake(run_id, "step")

    def _cancel_claim(self, claimed: dict) -> None:
        from ..db import background
        from . import workflow_concurrency as _wf_conc

        try:
            with background(), self._begin() as c:
                now_sql = "clock_timestamp()" if _is_postgres(c) else "CURRENT_TIMESTAMP"
                c.execute(text(
                    "UPDATE workflow_step_runs SET status = 'cancelled', lease_owner = NULL, "
                    "lease_expires_at = NULL, heartbeat_at = NULL, "
                    "executing_owner = NULL, executing_heartbeat_at = NULL, "
                    f"completed_at = {now_sql}, updated_at = {now_sql} "
                    "WHERE id = :i AND status IN ('leased', 'running') AND lease_owner = :w "
                    "AND attempt = :a"),
                    {"i": claimed["id"], "w": self.worker_id,
                     "a": int(claimed.get("attempt") or 0)})
                if claimed.get("project_id"):
                    _wf_conc.release_step_slot(
                        c, project_id=str(claimed["project_id"]), step_run_id=str(claimed["id"])
                    )
        except Exception:  # noqa: BLE001 — reclaimed as dead by the next sweep, under a closed run
            log.warning("could not cancel step %s of a cancelled run", claimed.get("id"),
                        exc_info=True)

    def reclaim_dead(self, *, grace_seconds: float = EXECUTING_GRACE_SECONDS,
                     advancer_ttl_seconds: float = ADVANCER_TTL_SECONDS) -> list[str]:
        """Hand back every step a dead advancer leased (BOSSAPP-1539).

        * NEVER steals a step owned by a live advancer (checked via row lock `FOR UPDATE SKIP
          LOCKED`, fresh `executing_heartbeat_at`, AND live `workflow_advancers` liveness row),
          closing both the claim→execute and rollback→hand-back race windows across API processes.
        * NEVER counts restart-caused reclaims against a step's `transactions_lost` limit, so
          repeated upgrades during a long step never non-retryably blame the step.
        * NEVER transitions a step back to `ready` under a cancelled or closed parent run;
          instead it cancels the orphaned step cleanly.
        """
        from ..db import background
        from . import workflow_concurrency as _wf_conc

        reclaimed_active: list[dict[str, Any]] = []
        reclaimed_cancelled: list[dict[str, Any]] = []
        with background(), self._begin() as c:
            is_pg = _is_postgres(c)
            has_advancers_tbl = _has_table(c, "workflow_advancers")
            if is_pg:
                adv_clause = (
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM workflow_advancers a "
                    "  WHERE a.worker_id = s.lease_owner "
                    "    AND a.stopped_at IS NULL "
                    "    AND a.heartbeat_at >= now() - make_interval(secs => :ttl)"
                    ") "
                    if has_advancers_tbl
                    else ""
                )
                rows = [dict(r) for r in c.execute(text(
                    "SELECT s.id, s.workflow_run_id, s.project_id, r.status AS run_status "
                    "FROM workflow_step_runs s "
                    "JOIN workflow_runs r ON r.id = s.workflow_run_id "
                    "WHERE s.status IN ('leased', 'running') AND s.lease_owner LIKE :prefix "
                    "  AND s.lease_owner <> :me "
                    "  AND (s.executing_heartbeat_at IS NULL "
                    "       OR s.executing_heartbeat_at < now() - make_interval(secs => :grace)) "
                    f"{adv_clause}"
                    "FOR UPDATE OF s SKIP LOCKED LIMIT 500"),
                    {"prefix": OWNER_PREFIX + "%", "me": self.worker_id,
                     "grace": float(grace_seconds), "ttl": float(advancer_ttl_seconds)}).mappings()]
            else:
                adv_clause = (
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM workflow_advancers a "
                    "  WHERE a.worker_id = s.lease_owner "
                    "    AND a.stopped_at IS NULL "
                    "    AND a.heartbeat_at >= datetime('now', '-' || CAST(:ttl AS TEXT) || ' seconds')"
                    ") "
                    if has_advancers_tbl
                    else ""
                )
                rows = [dict(r) for r in c.execute(text(
                    "SELECT s.id, s.workflow_run_id, s.project_id, r.status AS run_status "
                    "FROM workflow_step_runs s "
                    "JOIN workflow_runs r ON r.id = s.workflow_run_id "
                    "WHERE s.status IN ('leased', 'running') AND s.lease_owner LIKE :prefix "
                    "  AND s.lease_owner <> :me "
                    "  AND (s.executing_heartbeat_at IS NULL "
                    "       OR s.executing_heartbeat_at < datetime('now', '-' || CAST(:grace AS TEXT) || ' seconds')) "
                    f"{adv_clause}"
                    "LIMIT 500"),
                    {"prefix": OWNER_PREFIX + "%", "me": self.worker_id,
                     "grace": int(grace_seconds), "ttl": int(advancer_ttl_seconds)}).mappings()]

            now_sql = "clock_timestamp()" if is_pg else "CURRENT_TIMESTAMP"
            max_fn = "GREATEST" if is_pg else "MAX"
            for row in rows:
                run_status = str(row.get("run_status") or "")
                if run_status in _CLOSED_RUN_STATUSES:
                    c.execute(text(
                        "UPDATE workflow_step_runs SET status = 'cancelled', lease_owner = NULL, "
                        "lease_expires_at = NULL, heartbeat_at = NULL, "
                        "executing_owner = NULL, executing_heartbeat_at = NULL, "
                        "attempt_timeout_at = NULL, "
                        f"completed_at = COALESCE(completed_at, {now_sql}), "
                        f"updated_at = {now_sql} WHERE id = :i"),
                        {"i": row["id"]})
                    reclaimed_cancelled.append(row)
                else:
                    c.execute(text(
                        "UPDATE workflow_step_runs SET status = 'ready', lease_owner = NULL, "
                        "lease_expires_at = NULL, heartbeat_at = NULL, "
                        "executing_owner = NULL, executing_heartbeat_at = NULL, "
                        "attempt_timeout_at = NULL, "
                        f"attempt = {max_fn}(attempt - 1, 0), updated_at = {now_sql} WHERE id = :i"),
                        {"i": row["id"]})
                    request_advance(c, str(row["workflow_run_id"]))
                    reclaimed_active.append(row)
                _wf_conc.release_step_slot(
                    c, project_id=str(row["project_id"]), step_run_id=str(row["id"])
                )
        if not reclaimed_active and not reclaimed_cancelled:
            return []
        self.stats["reclaimed"] += len(reclaimed_active)
        self.stats["reclaimed_cancelled"] += len(reclaimed_cancelled)
        if reclaimed_active:
            log.warning("workflow advancer handed back %d step(s) a stopped advancer held "
                        "(restart reclaim; not counted as lost transactions)",
                        len(reclaimed_active))
        if reclaimed_cancelled:
            log.info("workflow advancer cancelled %d orphaned step(s) under closed run(s)",
                     len(reclaimed_cancelled))
        for row in reclaimed_active:
            self.wake(str(row["workflow_run_id"]), "reclaimed")
        return sorted({str(r["workflow_run_id"]) for r in reclaimed_active})

    def listening(self) -> bool:
        return bool(self._listener is not None and self._listener.ready.is_set())

    def sweep_seconds(self) -> float:
        """The worker's safety-sweep cadence: 60 s while NOTIFY is heard, the old 20 s tick
        while it is not (an approval must never wait a minute because a listener is down)."""
        return float(SWEEP_SECONDS if self.listening() else RECHECK_SECONDS)

    def _hand_back(self, claimed: dict) -> None:
        """A claim whose execution rolled back is `ready` again, at the attempt it had — or
        `cancelled` if its parent run has already ended (BOSSAPP-1539)."""
        from ..db import background
        from . import workflow_concurrency as _wf_conc

        try:
            with background(), self._begin() as c:
                is_pg = _is_postgres(c)
                now_sql = "clock_timestamp()" if is_pg else "CURRENT_TIMESTAMP"
                max_fn = "GREATEST" if is_pg else "MAX"
                info = c.execute(
                    text(
                        "SELECT s.workflow_run_id, s.project_id, r.status AS run_status "
                        "FROM workflow_step_runs s "
                        "JOIN workflow_runs r ON r.id = s.workflow_run_id "
                        "WHERE s.id = :i"
                    ),
                    {"i": claimed["id"]},
                ).mappings().first()
                if info and str(info.get("run_status") or "") in _CLOSED_RUN_STATUSES:
                    c.execute(text(
                        "UPDATE workflow_step_runs SET status = 'cancelled', lease_owner = NULL, "
                        "lease_expires_at = NULL, heartbeat_at = NULL, "
                        "executing_owner = NULL, executing_heartbeat_at = NULL, "
                        "attempt_timeout_at = NULL, "
                        f"completed_at = COALESCE(completed_at, {now_sql}), "
                        f"updated_at = {now_sql} "
                        "WHERE id = :i AND status IN ('leased', 'running') AND lease_owner = :w "
                        "AND attempt = :a"),
                        {"i": claimed["id"], "w": self.worker_id,
                         "a": int(claimed.get("attempt") or 0)})
                else:
                    res = c.execute(text(
                        "UPDATE workflow_step_runs SET status = 'ready', lease_owner = NULL, "
                        "lease_expires_at = NULL, heartbeat_at = NULL, "
                        "executing_owner = NULL, executing_heartbeat_at = NULL, "
                        "attempt_timeout_at = NULL, "
                        f"attempt = {max_fn}(attempt - 1, 0), updated_at = {now_sql} "
                        "WHERE id = :i AND status IN ('leased', 'running') AND lease_owner = :w "
                        "AND attempt = :a"),
                        {"i": claimed["id"], "w": self.worker_id,
                         "a": int(claimed.get("attempt") or 0)})
                    if res.rowcount and info:
                        request_advance(c, str(info["workflow_run_id"]))
                if info:
                    _wf_conc.release_step_slot(
                        c, project_id=str(info["project_id"]), step_run_id=str(claimed["id"])
                    )
        except Exception:  # noqa: BLE001 — its lease expires and it is reclaimed
            log.warning("could not hand back step %s; it is reclaimed when its lease ends",
                        claimed.get("id"), exc_info=True)

    # ── the safety sweep ─────────────────────────────────────────────────────────────────────
    def sweep(self, project_ids: Optional[list[str]] = None) -> dict[str, Any]:
        """The worker's 60 s safety net: count every live run with work that is due and that no
        event moved (`missed`, recorded as a `workflow.advance_missed` event), then give every
        live run a pass — which also re-checks waits only a look can end."""
        from ..db import background
        from .core import emit_event

        self.stats["sweeps"] += 1
        try:
            self.reclaim_dead()
        except Exception:  # noqa: BLE001 — the next sweep tries again
            log.warning("could not reclaim steps a stopped advancer held", exc_info=True)
        pending_req: list[str] = []
        try:
            pending_req = self.pending_advance_runs(project_ids)
        except Exception:  # noqa: BLE001
            log.debug("could not list pending advance runs during sweep", exc_info=True)
        runs = list(dict.fromkeys([*pending_req, *self.live_runs(project_ids)]))
        missed: list[dict[str, Any]] = []
        if runs:
            with background(), self._begin() as c:
                # A READY STEP THE WORK HOLD KEEPS IS HELD, NOT MISSED: the hold's release wakes
                # its run (wake_runs_with_ready_steps). A due timer is still a miss.
                held = _held_from_claiming(c)
                rows = c.execute(text(
                    """
                    SELECT s.workflow_run_id AS run_id, r.project_id, s.step_id, s.step_kind,
                           s.status
                    FROM workflow_step_runs s JOIN workflow_runs r ON r.id = s.workflow_run_id
                    WHERE s.workflow_run_id = ANY(:runs)
                      AND r.status IN ('running', 'waiting')
                      AND s.updated_at < now() - make_interval(secs => :grace)
                      AND (
                        (s.status = 'ready' AND NOT :held
                         AND s.run_after < now() - make_interval(secs => :grace))
                        OR (s.status = 'waiting' AND s.step_kind = 'timer'
                            AND s.run_after < now() - make_interval(secs => :grace))
                      )
                    """), {"runs": runs, "grace": MISSED_GRACE_SECONDS,
                                         "held": held}).mappings().all()
                with self._cond:
                    busy = set(self._inflight) | set(self._dirty)
                seen: set[str] = set()
                for row in rows:
                    run_id = str(row["run_id"])
                    if run_id in busy or run_id in seen:
                        continue
                    seen.add(run_id)
                    missed.append(dict(row))
                    emit_event(c, str(row["project_id"]), SWEEP_FOUND_WORK, "system",
                               "workflow_run", run_id,
                               {"step_id": row["step_id"], "step_kind": row["step_kind"],
                                "status": row["status"]})
        self.stats["sweep_found_work"] += len(missed)
        if missed:
            log.warning("workflow safety sweep found %d run(s) with due work no event moved: %s",
                        len(missed), ", ".join(m["run_id"] for m in missed[:5]))
        self._report_health(missed)
        for run_id in runs:
            self.wake(run_id, "sweep")
        return {"advancer": True, "swept": len(runs), "found_work": len(missed),
                "sweep_seconds": self.sweep_seconds(), "stats": self.snapshot()}

    def _report_health(self, missed: list[dict[str, Any]]) -> None:
        """System findings (system_doctor): a listener that is not connected, and a sweep that
        found work no event moved. Each is raised while it holds and resolved when it clears
        (the doctor resolves a finding nobody re-raises within its two clear minutes)."""
        from ..db import background
        from . import system_doctor

        found = []
        if self.listen and not self.listening():
            found.append({
                "kind": FINDING_NOT_LISTENING, "severity": "warn",
                "title": "Workflows are not hearing their events",
                "detail": ("The workflow advancer's database listener is not connected, so runs "
                           "move on the 20-second sweep instead of at once. BOSS reconnects by "
                           "itself; if this stays, restart the API."),
                "evidence": {"state": "not_listening", "worker_id": self.worker_id}})
        if missed:
            found.append({
                "kind": FINDING_SWEEP_FOUND_WORK, "severity": "warn",
                "title": "A workflow waited for the safety sweep",
                "detail": (f"{len(missed)} run(s) had work due that no event moved; the sweep "
                           "moved them. An event path is broken: tell BOSS's maintainers."),
                "evidence": {"state": "found_work", "runs": [m["run_id"] for m in missed[:20]]}})
        try:
            with background(), self._begin() as c:
                if found:
                    system_doctor.raise_findings(c, found)
                if not (self.listen and not self.listening()):
                    system_doctor.resolve_finding(c, FINDING_NOT_LISTENING)
        except Exception:  # noqa: BLE001 — a finding never stops the sweep
            log.debug("could not record the advancer's findings", exc_info=True)

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {**self.stats, "pending": len(self._dirty), "timed": len(self._due),
                    "inflight": len(self._inflight),
                    "lanes": {lane: {"size": self._lanes.size[lane],
                                     "busy": self._lanes.busy[lane]}
                              for lane in self._lanes.size},
                    "listening": self.listening()}


def _memory_for_a_slow_step() -> bool:
    """Room for one more model step inside the API: admission's spare memory above its reserve,
    and the machine not already under pressure. Unreadable (not Linux): yes, as admission does."""
    try:
        from . import admission

        cap = admission.sample()
        if cap.total_mb <= 0 or "memory" in cap.unknown:
            return True
        return admission.level_of(cap) < admission.L2 and cap.spare_mb >= SLOW_STEP_HEADROOM_MB
    except Exception:  # noqa: BLE001
        return True


def _next_wakes(connection: Any, run_id: str) -> dict[str, Any]:
    """When the run must be looked at again with no event: the next due timer or backoff (and a
    lapsed lease, for a step whose executor died), and whether it has a wait only a look can end."""
    row = connection.execute(text(
        """
        SELECT
          EXTRACT(EPOCH FROM (LEAST(
            MIN(run_after) FILTER (WHERE status IN ('ready', 'waiting') AND run_after > now()),
            MIN(lease_expires_at) FILTER (WHERE status IN ('leased', 'running')
                                            AND lease_expires_at > now()))
            - clock_timestamp())) AS due_in,
          bool_or(status = 'waiting' AND step_kind NOT IN :control) AS looks
        FROM workflow_step_runs WHERE workflow_run_id = :r
        """).bindparams(_expanding("control")),
        {"r": run_id, "control": list(_CONTROL_KINDS)}).mappings().first() or {}
    due = row.get("due_in")
    return {"due_in": float(due) if due is not None else None, "looks": bool(row.get("looks"))}


def _expanding(name: str) -> Any:
    from sqlalchemy import bindparam

    return bindparam(name, expanding=True)


def _has_table(connection: Any, table_name: str) -> bool:
    try:
        if _is_postgres(connection):
            return bool(connection.execute(
                text("SELECT to_regclass(:t) IS NOT NULL"), {"t": table_name}
            ).scalar())
        return connection.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"),
            {"t": table_name},
        ).first() is not None
    except Exception:  # noqa: BLE001
        return False


class _Every:
    def matches(self, note: dict) -> bool:
        return True


# ── the API's one advancer ───────────────────────────────────────────────────────────────────
_ADVANCER: Optional[Advancer] = None
_LOCK = threading.Lock()


def start_for_api(engine: Any, *, begin_with: Optional[Callable[[Any], Any]] = None
                  ) -> Optional[Advancer]:
    """Start this process's advancer (idempotent), unless BOSS_WORKFLOW_ADVANCER=0 or under
    pytest (a test drives the tick or its own advancer).

    ITS OWN POOL, sized to its threads (passes + both lanes + 2): the API's pool (5 + 10 by
    default) is the requests' — sixteen advancer threads drawing on it would starve sign-ins.
    `begin_with(engine)` opens a transaction the way the API does (apps/api/app/db.begin)."""
    global _ADVANCER
    if not enabled() or "PYTEST_CURRENT_TEST" in os.environ:
        return None
    with _LOCK:
        if _ADVANCER is None:
            from sqlalchemy import create_engine

            from ..context import EngineContext

            size = (PASS_THREADS + _env_int("BOSS_WORKFLOW_FAST_STEPS", 8)
                    + _env_int("BOSS_WORKFLOW_SLOW_STEPS", 4) + 2)
            from ..db import pool_shape

            own = create_engine(engine.url, future=True, pool_pre_ping=True,
                                **pool_shape(size, 2))
            _ADVANCER = Advancer(own, ctx_factory=EngineContext.create,
                                 begin=(lambda: begin_with(own)) if begin_with else None).start()
            _ADVANCER.wake_live_runs_soon()
        return _ADVANCER


def running() -> Optional[Advancer]:
    return _ADVANCER


def stop_for_api() -> None:
    global _ADVANCER
    with _LOCK:
        if _ADVANCER is not None:
            _ADVANCER.stop()
            try:
                _ADVANCER.engine.dispose()
            except Exception:  # noqa: BLE001
                pass
            _ADVANCER = None


__all__ = ["ADVANCER_HEARTBEAT_SECONDS", "ADVANCER_TTL_SECONDS", "Advancer", "CHANNEL",
           "DURABLE_POLL_SECONDS", "EXECUTING_GRACE_SECONDS", "RECHECK_SECONDS", "SWEEP_SECONDS",
           "enabled", "request_advance", "running", "start_for_api", "stop_for_api"]
