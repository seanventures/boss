import argparse
import logging
import signal
import threading
import time
from typing import Any

from apps.api.app.db import database_is_reachable, get_engine
from boss_engine.services.self_observability import StallTracker

from .config import build_worker_credential_provider, get_worker_settings
from .control_plane import ControlPlaneClient
from . import runner
from .runner import run_worker_cycle


LOGGER = logging.getLogger("boss.worker")

#: Set when the container is asked to stop. A deploy recreates the worker, and Docker sends
#: SIGTERM then SIGKILLs after its grace period — with no handler at all, Python's default
#: terminated the process instantly, mid-job, with nothing logged about what was interrupted.
#:
#: This does NOT try to finish or hand back the running job. The lease reclaimer already covers
#: that: the lease expires within one TTL and the job is claimed again. Releasing it faster
#: from a signal handler means reaching into a main thread that is blocked deep inside
#: execute_job, and getting that wrong costs more than the minutes it saves. See R12.
#:
#: What it does buy: an idle worker stops immediately instead of sleeping out its poll
#: interval, and a busy one says exactly which job the deploy interrupted rather than
#: vanishing silently.
_STOPPING = False


def _request_stop(signum, _frame) -> None:
    global _STOPPING
    _STOPPING = True
    # And tell the RUNNER, whose lease-heartbeat thread is the only thing still able to act:
    # the main thread is blocked inside execute_job. It hands the running job back by
    # shortening the lease, so a deploy costs seconds of recovery instead of a full 300s TTL.
    runner.SHUTDOWN.set()
    LOGGER.info("worker_stop_requested signal=%s", signum)


def _install_signal_handlers() -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _request_stop)
        except (ValueError, OSError):
            # Not the main thread, or a platform without the signal — never fatal.
            LOGGER.debug("signal_handler_unavailable signal=%s", sig, exc_info=True)
QA_BENCHMARK_SWEEP_INTERVAL_SECONDS = 60
#: Hourly. Retention is a slow-moving fact — nothing ages out between two minutes — and the
#: delete is batched, so running it often would be pure lock churn on a table the console reads.
ACTIVITY_RETENTION_INTERVAL_SECONDS = 3600
#: Delivery workflows advance on the worker loop. Frequent enough that a customer watching a
#: workflow sees it move, cheap enough to run every idle pass: the endpoint returns immediately
#: when nothing is ready.
DELIVERY_WORKFLOW_INTERVAL_SECONDS = 20
# The shepherd watches in-flight work. Often enough that a duplicate is killed before it
# costs anything real, rare enough that it is never the busiest thing on the box.
SHEPHERD_WATCH_INTERVAL_SECONDS = 120
SHEPHERD_AUTOPILOT_INTERVAL_SECONDS = 180
METATRON_WATCH_INTERVAL_SECONDS = 60
FOCUSED_AGENT_INTERVAL_SECONDS = 60
AGENT_PROCESS_INTERVAL_SECONDS = 30
PROCESS_MANAGER_INTERVAL_SECONDS = 60
FACTORY_FLOW_INTERVAL_SECONDS = 45
#: How often to look for monitors and schedules that are due. A minute is fine: the wakeups
#: themselves carry the real timing, and this only decides how late a due one can be. Checking
#: more often would not make anything happen sooner — the minimum interval is 60s — and this
#: is the one sweep that can start model turns.
AGENT_WAKEUPS_INTERVAL_SECONDS = 60
_last_shepherd_watch_monotonic = 0.0
_last_shepherd_autopilot_monotonic = 0.0
_last_qa_benchmark_sweep_monotonic = 0.0
_last_activity_retention_monotonic = 0.0
_last_delivery_workflow_monotonic = 0.0
_delivery_workflow_interval: float = DELIVERY_WORKFLOW_INTERVAL_SECONDS
_last_metatron_watch_monotonic = 0.0
_last_focused_agent_monotonic = 0.0
_last_agent_process_monotonic = 0.0
_last_process_manager_monotonic = 0.0
_last_factory_flow_monotonic = 0.0
_last_agent_wakeups_monotonic = 0.0


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


#: How often the background thread asks the API to sweep. The sweep itself is due-gated per
#: target (health every 120 s, metrics at the app's declared interval, 15 s at the least), so
#: this only has to be shorter than the shortest interval an app may declare.
HEALTH_SWEEP_INTERVAL_SECONDS = 10
_last_health_sweep_monotonic = 0.0


def _sweep_deployment_health(client: ControlPlaneClient) -> None:
    """Take health samples and metrics scrapes of deployed apps, on the background thread.

    Monitoring reported every app as "unknown" because nothing ever probed one: the sweep was
    written, its docstring said "runs on the worker's idle path", and no caller was ever added.
    A monitoring feature that only samples when a human presses a button is not monitoring —
    uptime, latency and incidents all need a series, and a series needs a clock.

    NOT the idle path any more. On the idle path it stopped whenever the worker was busy — a
    build is forty-five minutes of busy — which is exactly when a release is going out and an
    app's error rate is worth watching. And a second copy on every lease slot's idle branch
    (runner.run_worker_cycle) ran it three times at once. One caller, one thread, busy or idle.

    Swallows everything. A stale dashboard is a small problem; a worker that dies taking health
    samples is a large one.
    """
    global _last_health_sweep_monotonic
    now = time.monotonic()
    if now - _last_health_sweep_monotonic < HEALTH_SWEEP_INTERVAL_SECONDS:
        return
    _last_health_sweep_monotonic = now
    try:
        client.sweep_deployment_health()
    except Exception:  # noqa: BLE001
        LOGGER.debug("health_sweep_failed", exc_info=True)


#: Add a server: the agent's clock for setups waiting on a key and for watched servers.
SERVERS_TICK_INTERVAL_SECONDS = 10
_last_servers_tick_monotonic = 0.0


def _servers_tick(client: ControlPlaneClient) -> None:
    """Advance server setups and read watched servers' health, on the background thread.
    Swallows everything: one unreachable machine never takes the worker down."""
    global _last_servers_tick_monotonic
    now = time.monotonic()
    if now - _last_servers_tick_monotonic < SERVERS_TICK_INTERVAL_SECONDS:
        return
    _last_servers_tick_monotonic = now
    try:
        client.servers_tick()
    except Exception:  # noqa: BLE001
        LOGGER.debug("servers_tick_failed", exc_info=True)


#: The monitor scheduler's tick (BOSSAPP-598): rule groups carry their own interval and phase,
#: so this only has to be shorter than the shortest one (15 s).
MONITOR_TICK_INTERVAL_SECONDS = 10
_last_monitor_tick_monotonic = 0.0


def _monitor_tick(client: ControlPlaneClient) -> None:
    """Evaluate due rule groups, run synthetics, triage, notify — on the background thread,
    out of the health sweep (spec R1.9). Swallows everything: monitoring never fails its caller."""
    global _last_monitor_tick_monotonic
    now = time.monotonic()
    if now - _last_monitor_tick_monotonic < MONITOR_TICK_INTERVAL_SECONDS:
        return
    _last_monitor_tick_monotonic = now
    try:
        client.monitoring_tick()
    except Exception:  # noqa: BLE001
        LOGGER.debug("monitor_tick_failed", exc_info=True)


def _run_shepherd_autopilot(client: ControlPlaneClient, settings) -> None:
    """Apply what the shepherd has already decided, on the idle path.

    Watching and proposing were wired long ago; applying never was. Without this tick the whole
    remedy ledger is bookkeeping — an operator still has to notice the failure and press the
    button, which is the opposite of what it exists for.

    Swallowed like the other sweeps: a shepherd that kills the worker is worse than one that
    misses a repair.
    """
    global _last_shepherd_autopilot_monotonic
    now = time.monotonic()
    if now - _last_shepherd_autopilot_monotonic < SHEPHERD_AUTOPILOT_INTERVAL_SECONDS:
        return
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.shepherd_autopilot(str(project_id))
        _last_shepherd_autopilot_monotonic = now
        applied = (result or {}).get("applied") or []
        if applied:
            LOGGER.info("shepherd_autopilot applied=%s deferred=%s",
                        len(applied), len((result or {}).get("deferred") or []))
    except Exception:  # noqa: BLE001
        _last_shepherd_autopilot_monotonic = now
        LOGGER.debug("shepherd_autopilot skipped", exc_info=True)


def _watch_running_tasks(client: ControlPlaneClient) -> None:
    """Let the Task Shepherd see work while it is still running.

    Everything the shepherd could do until now happened after a run had already failed, so
    the expensive cases — seven identical runs, a lease nobody holds, an hour wedged in one
    phase — were nobody's job. Running this on the idle path makes watching continuous
    instead of something a human remembers to do.

    Swallowed like the health sweep: a shepherd that kills the worker is worse than one that
    misses a duplicate.
    """
    global _last_shepherd_watch_monotonic
    now = time.monotonic()
    if now - _last_shepherd_watch_monotonic < SHEPHERD_WATCH_INTERVAL_SECONDS:
        return
    try:
        result = client.watch_running_tasks()
        _last_shepherd_watch_monotonic = now
        if result.get("acted") or result.get("escalated"):
            LOGGER.info("shepherd_watch acted=%s escalated=%s in_flight=%s",
                        len(result.get("acted") or []), len(result.get("escalated") or []),
                        result.get("in_flight"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("shepherd_watch_failed", exc_info=True)


def _report_host_stall(client, stalled_seconds: float) -> None:
    """Record that the machine stopped scheduling BOSS, so a slow run can be explained.

    Best effort and silent on failure: a diagnostic that breaks the loop it is diagnosing is
    worse than no diagnostic — and this fires precisely when the host is already in trouble.
    """
    try:
        client.report_host_stall(round(stalled_seconds, 2))
    except Exception:  # noqa: BLE001
        pass


def _tick_metatron_watch(client: ControlPlaneClient, settings) -> None:
    """The scheduled captain watch: observe and score goals; apply nothing.

    It used to be an always-on overwatch that APPLIED moves — the captain autopilot the operator
    retired (2026-10-23, BOSSAPP-759: "Why do we even have the captain autopilot? Retire it.").
    What remains is the observation, run as the BOSS agent's `captain_watch` action through the
    agent's own press path, so goals keep being scored and findings stay fresh for the agent and
    the console. Applying moves is a person's: /overwatch, or a press of the agent's offer.
    Swallowed like the shepherd: a watch that kills the worker is worse than none.
    """
    global _last_metatron_watch_monotonic
    now = time.monotonic()
    if now - _last_metatron_watch_monotonic < METATRON_WATCH_INTERVAL_SECONDS:
        return
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.tick_metatron_watch(str(project_id))
        _last_metatron_watch_monotonic = now
        findings = result.get("findings") if isinstance(result, dict) else None
        if findings:
            LOGGER.debug("metatron_watch findings=%s", len(findings))
    except Exception:  # noqa: BLE001
        LOGGER.debug("metatron_watch_failed", exc_info=True)


def _tick_focused_agents(client: ControlPlaneClient, settings) -> None:
    """Always-on focused agents. Fail-closed apply. Never kill the worker.

    AP-P3: with BOSS_BOTS_FOCUSED_AGENTS on (API side), the route this knocks on runs each due
    agent's duty cycle as a bot run (services/bots.py) — same answer, on the new primitive."""
    global _last_focused_agent_monotonic
    now = time.monotonic()
    if now - _last_focused_agent_monotonic < FOCUSED_AGENT_INTERVAL_SECONDS:
        return
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.tick_focused_agents(str(project_id))
        _last_focused_agent_monotonic = now
        ran = result.get("ran") if isinstance(result, dict) else None
        if ran:
            LOGGER.info("focused_agents ran=%s active=%s", len(ran), (result or {}).get("active"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("focused_agents_failed", exc_info=True)


#: How often to look for a due schedule. Not every poll: the poll is 15s and the finest
#: schedule BOSS offers is hourly, so checking four times a minute is three hundred queries an
#: hour to answer a question that changes once. A minute is well inside the resolution.
WORKFLOW_SCHEDULE_INTERVAL_SECONDS = 60
_last_workflow_schedule_monotonic = 0.0


def _tick_workflow_schedules(client: ControlPlaneClient, settings) -> None:
    """Start workflows whose schedule has come round. Never kill the worker."""
    global _last_workflow_schedule_monotonic
    now = time.monotonic()
    if now - _last_workflow_schedule_monotonic < WORKFLOW_SCHEDULE_INTERVAL_SECONDS:
        return
    try:
        # "" ticks every live project (BOSSAPP-1671), like the agent wakeups: a schedule made in
        # any project but the worker's default one used to never fire. The API checks the
        # worker's authority project by project and claims each due row once.
        result = client.tick_workflow_schedules("")
        _last_workflow_schedule_monotonic = now
        started = (result or {}).get("started") or []
        # Logged only when something happened. A line every minute saying "nothing was due"
        # is how a log stops being read.
        for entry in started:
            if entry.get("error"):
                LOGGER.warning("workflow_schedule_failed project=%s name=%s error=%s disabled=%s",
                               entry.get("project_id"), entry.get("name"), entry.get("error"),
                               entry.get("disabled"))
            else:
                LOGGER.info("workflow_schedule_started project=%s name=%s workflow=%s run=%s",
                            entry.get("project_id"), entry.get("name"),
                            entry.get("workflow_key"), entry.get("run_id"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("workflow_schedules_failed", exc_info=True)


#: Zero-token jobs (BOSSAPP-1672): the finest cadence is one minute, so asked once a minute.
ZERO_TOKEN_JOBS_INTERVAL_SECONDS = 60
_last_zero_token_jobs_monotonic = 0.0


def _tick_zero_token_jobs(client: ControlPlaneClient) -> None:
    """Run zero-token jobs whose cadence has come round. Never kill the worker."""
    global _last_zero_token_jobs_monotonic
    now = time.monotonic()
    if now - _last_zero_token_jobs_monotonic < ZERO_TOKEN_JOBS_INTERVAL_SECONDS:
        return
    _last_zero_token_jobs_monotonic = now
    try:
        result = client.tick_zero_token_jobs() or {}
        for entry in result.get("ran") or []:
            if entry.get("error"):
                LOGGER.warning("zero_token_job_failed project=%s job=%s error=%s",
                               entry.get("project_id"), entry.get("job_id"), entry.get("error"))
            else:
                LOGGER.info("zero_token_job_ran project=%s job=%s status=%s",
                            entry.get("project_id"), entry.get("job_id"), entry.get("status"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("zero_token_jobs_failed", exc_info=True)


#: Setup's daily re-check. Asked hourly; only rows whose last check is over a day old
#: are re-proved (`target: stale`), so a token that expired or was revoked overnight shows on
#: the Command Center without anybody opening the page.
SETUP_RECHECK_INTERVAL_SECONDS = 3600
_last_setup_recheck_monotonic = 0.0


def _tick_setup_checks(client: ControlPlaneClient, settings) -> None:
    """Re-check stale repository and model rows. Never kill the worker."""
    global _last_setup_recheck_monotonic
    now = time.monotonic()
    if now - _last_setup_recheck_monotonic < SETUP_RECHECK_INTERVAL_SECONDS:
        return
    _last_setup_recheck_monotonic = now
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        view = client.recheck_setup(str(project_id))
        LOGGER.info("setup_rechecked verdict=%s", ((view or {}).get("verdict") or {}).get("label"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("setup_recheck_failed", exc_info=True)


#: Hourly control-plane-only keep-alive for connected subscription logins (Codex et al.): a
#: login that just died is caught within the hour instead of a person finding it mid-build.
SUBSCRIPTION_KEEPALIVE_INTERVAL_SECONDS = 3600
_last_subscription_keepalive_monotonic = 0.0


def _tick_subscription_keepalive(client: ControlPlaneClient, settings) -> None:
    """Keep connected subscription logins (Codex et al.) alive. Never kill the worker."""
    global _last_subscription_keepalive_monotonic
    now = time.monotonic()
    if _last_subscription_keepalive_monotonic and (
        now - _last_subscription_keepalive_monotonic < SUBSCRIPTION_KEEPALIVE_INTERVAL_SECONDS
    ):
        return
    _last_subscription_keepalive_monotonic = now
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.tick_subscription_keepalive(str(project_id))
        LOGGER.info("subscription_keepalive_ticked checked=%s", (result or {}).get("checked"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("subscription_keepalive_failed", exc_info=True)


#: Improve BOSS and run scorecards (docs/product/RUN_SCORECARDS.md). Every 10 minutes the API
#: is asked; it does scorecard upkeep at most hourly and the one daily send only when due (a
#: random time each UTC day). No thread, no retry: a failed send waits for tomorrow.
IMPROVE_TICK_INTERVAL_SECONDS = 600
_last_improve_tick_monotonic = 0.0


def _tick_improve(client: ControlPlaneClient, settings) -> None:
    """Never kill the worker; never retry here."""
    global _last_improve_tick_monotonic
    now = time.monotonic()
    if now - _last_improve_tick_monotonic < IMPROVE_TICK_INTERVAL_SECONDS:
        return
    _last_improve_tick_monotonic = now
    try:
        got = client.improve_tick()
        LOGGER.debug("improve_tick send=%s", (got or {}).get("send"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("improve_tick_failed", exc_info=True)


#: Continuous learning → the Recommended roadmap, and the outcome sweep (BOSSAPP-911/912). Every
#: 10 minutes the API is asked; it runs the detectors for a project at most every 6 hours
#: (services/ambient/roadmap.RUN_EVERY) and honours the ambient stop and BOSS_AMBIENT_DISABLED.
AMBIENT_LEARNING_INTERVAL_SECONDS = 600
_last_ambient_learning_monotonic = 0.0


def _tick_ambient_learning(client: ControlPlaneClient) -> None:
    """Never kill the worker; never retry here."""
    global _last_ambient_learning_monotonic
    now = time.monotonic()
    if now - _last_ambient_learning_monotonic < AMBIENT_LEARNING_INTERVAL_SECONDS:
        return
    _last_ambient_learning_monotonic = now
    try:
        got = client.ambient_learning_tick()
        LOGGER.debug("ambient_learning %s", (got or {}).get("skipped") or "ran")
    except Exception:  # noqa: BLE001
        LOGGER.debug("ambient_learning_failed", exc_info=True)


#: Event-driven knowledge ingest (operator decision 2026-10-21): a finished run or a resolved
#: incident is queued by a database trigger and drained this often; every
#: KNOWLEDGE_SWEEP_INTERVAL_SECONDS the same call also sweeps for what the triggers missed.
#: Matches boss_engine.services.knowledge.ingest.QUEUE_POLL_SECONDS and SWEEP_SECONDS.
KNOWLEDGE_INGEST_INTERVAL_SECONDS = 30
KNOWLEDGE_SWEEP_INTERVAL_SECONDS = 600
_last_knowledge_ingest_monotonic = 0.0
_last_knowledge_sweep_monotonic = 0.0


def _tick_knowledge_ingest(client: ControlPlaneClient) -> None:
    """Drain the knowledge ingest queue. Never kill the worker."""
    global _last_knowledge_ingest_monotonic, _last_knowledge_sweep_monotonic
    now = time.monotonic()
    if now - _last_knowledge_ingest_monotonic < KNOWLEDGE_INGEST_INTERVAL_SECONDS:
        return
    _last_knowledge_ingest_monotonic = now
    sweep = now - _last_knowledge_sweep_monotonic >= KNOWLEDGE_SWEEP_INTERVAL_SECONDS
    if sweep:
        _last_knowledge_sweep_monotonic = now
    try:
        out = client.knowledge_ingest_tick(sweep=sweep)
        LOGGER.debug("knowledge_ingest %s", out)
    except Exception:  # noqa: BLE001
        LOGGER.debug("knowledge_ingest_failed", exc_info=True)


#: AUTONOMOUS AGENTS (BOSSAPP-904): the ambient tick — lease expiry, the signal sweep, the
#: Chief of Staff's triage — once a minute. It runs on the background thread: an alert that fires
#: during a 45-minute build must be triaged during it, not after. The API decides everything
#: (BOSS_AMBIENT_SIGNALS / BOSS_AMBIENT_COS, the stop, the envelope); this only knocks.
AMBIENT_TICK_INTERVAL_SECONDS = 60
_last_ambient_tick_monotonic = 0.0


def _tick_ambient(client: ControlPlaneClient) -> None:
    """Never kill the worker; never retry here (the next tick is a minute away)."""
    global _last_ambient_tick_monotonic
    now = time.monotonic()
    if now - _last_ambient_tick_monotonic < AMBIENT_TICK_INTERVAL_SECONDS:
        return
    _last_ambient_tick_monotonic = now
    try:
        out = client.ambient_tick() or {}
        triaged = {p: (r or {}).get("counts") for p, r in (out.get("projects") or {}).items()
                   if (r or {}).get("counts")}
        if triaged:
            LOGGER.info("ambient_tick mode=%s triaged=%s", out.get("mode"), triaged)
    except Exception:  # noqa: BLE001
        LOGGER.debug("ambient_tick_failed", exc_info=True)


CONTROL_PLANE_TOKEN_SWEEP_SECONDS = 60
_last_token_sweep_monotonic = 0.0


def _tick_control_plane_tokens() -> None:
    """Revoke this process's unscoped GitHub App tokens that are due (id-sec-final2): the list is
    in-process, so every process that mints one sweeps its own. Never kills the worker."""
    global _last_token_sweep_monotonic
    now = time.monotonic()
    if now - _last_token_sweep_monotonic < CONTROL_PLANE_TOKEN_SWEEP_SECONDS:
        return
    _last_token_sweep_monotonic = now
    try:
        from boss_engine.identity.github_setup import sweep_control_plane_tokens

        sweep_control_plane_tokens()
    except Exception:  # noqa: BLE001
        LOGGER.debug("control_plane_token_sweep_failed", exc_info=True)


def _tick_agent_processes(client: ControlPlaneClient, settings) -> None:
    global _last_agent_process_monotonic
    now = time.monotonic()
    if now - _last_agent_process_monotonic < AGENT_PROCESS_INTERVAL_SECONDS:
        return
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.tick_agent_processes(str(project_id))
        _last_agent_process_monotonic = now
        if isinstance(result, dict) and result.get("ran"):
            LOGGER.info("agent_processes ran=%s", result.get("ran"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("agent_processes_failed", exc_info=True)


def _tick_factory_flow(client: ControlPlaneClient, settings) -> None:
    """Observe factory/swarm stalls. Record findings. Never edit BOSS."""
    global _last_factory_flow_monotonic
    now = time.monotonic()
    if now - _last_factory_flow_monotonic < FACTORY_FLOW_INTERVAL_SECONDS:
        return
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.tick_factory_flow(str(project_id))
        _last_factory_flow_monotonic = now
        if isinstance(result, dict) and (result.get("recorded") or result.get("attached")):
            LOGGER.info(
                "factory_flow recorded=%s attached=%s stalled=%s",
                result.get("recorded"),
                result.get("attached"),
                result.get("stalled"),
            )
    except Exception:  # noqa: BLE001
        LOGGER.debug("factory_flow_failed", exc_info=True)


def _tick_agent_wakeups(client: ControlPlaneClient, settings) -> None:
    """Fire monitors and schedules whose time has come.

    Errors are swallowed like every other tick: a sweep that raises must not take the worker
    down, and the wakeup itself records its own failure against its own row.
    """
    global _last_agent_wakeups_monotonic
    # AP-P3: with BOSS_BOTS_WAKEUPS on (API side) each wake is a bot run (services/bots.py).
    now = time.monotonic()
    if now - _last_agent_wakeups_monotonic < AGENT_WAKEUPS_INTERVAL_SECONDS:
        return
    try:
        # "" sweeps every live project — a monitor armed outside the worker's own default
        # project (boss-platform, a customer project) must still fire.
        result = client.tick_agent_wakeups("")
        _last_agent_wakeups_monotonic = now
        if isinstance(result, dict) and result.get("ran"):
            by_project: dict[str, list[dict]] = {}
            for entry in result.get("ran") or []:
                by_project.setdefault(str(entry.get("project_id") or ""), []).append(entry)
            for project, entries in by_project.items():
                ok = sum(1 for e in entries if not e.get("error"))
                LOGGER.info("wake_tick_projects_ticked_total project=%s result=%s count=%d",
                            project, "ok" if ok == len(entries) else "partial", len(entries))
            LOGGER.info("wake_tick_duration_seconds %.3f", time.monotonic() - now)
    except Exception:  # noqa: BLE001
        LOGGER.debug("agent_wakeups_failed", exc_info=True)


#: THE BOT CLOCK (AP-P3): once a minute, the API fires every bot trigger that is due (cron and
#: monitor kinds; events and webhooks fire when they arrive) and mirrors the legacy mechanisms
#: whose migration flag is on. The runs it admits are `agent.run` jobs this worker leases.
BOT_CLOCK_INTERVAL_SECONDS = 60
_last_bot_clock_monotonic = 0.0


def _tick_bots(client: ControlPlaneClient) -> None:
    """Never kill the worker; the next tick is a minute away."""
    global _last_bot_clock_monotonic
    now = time.monotonic()
    if now - _last_bot_clock_monotonic < BOT_CLOCK_INTERVAL_SECONDS:
        return
    _last_bot_clock_monotonic = now
    try:
        out = client.tick_bots() or {}
        if out.get("fired"):
            LOGGER.info("bot_clock fired=%s skipped=%s", len(out["fired"]),
                        len(out.get("skipped") or []))
    except Exception:  # noqa: BLE001
        LOGGER.debug("bot_clock_failed", exc_info=True)


#: WORKER REGISTRATION (AP-P3 §4.4 "Scaling"): advertise this worker and its lease slots every
#: minute; the API's scaling signal counts live slots against queued agent runs.
WORKER_REGISTER_INTERVAL_SECONDS = 60
_last_register_monotonic = 0.0
_SLOTS = {"total": 1}


def _register_worker(client: ControlPlaneClient, settings) -> None:
    global _last_register_monotonic
    now = time.monotonic()
    if now - _last_register_monotonic < WORKER_REGISTER_INTERVAL_SECONDS:
        return
    _last_register_monotonic = now
    project_id = (getattr(settings, "default_project_id", None)
                  or getattr(settings, "project_id", None) or "boss-dogfood")
    try:
        import socket

        busy = sum(1 for t in threading.enumerate()
                   if t.name.startswith("lease-hb-") and t.is_alive())
        client.register_worker(str(project_id), settings.worker_id, runner.capabilities(),
                               slots=int(_SLOTS["total"]), busy_slots=min(busy, _SLOTS["total"]),
                               host=socket.gethostname())
    except Exception:  # noqa: BLE001 — an older API, or no permission: never kills the worker
        LOGGER.debug("worker_register_failed", exc_info=True)


def _tick_process_manager(client: ControlPlaneClient, settings) -> None:
    """Always-on Project Manager steward. Swallow errors. Never kill the worker."""
    global _last_process_manager_monotonic
    now = time.monotonic()
    if now - _last_process_manager_monotonic < PROCESS_MANAGER_INTERVAL_SECONDS:
        return
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        result = client.tick_process_manager(str(project_id))
        _last_process_manager_monotonic = now
        last_tick = result.get("last_tick") if isinstance(result, dict) else None
        if last_tick:
            LOGGER.info(
                "process_manager status=%s",
                last_tick.get("status") if isinstance(last_tick, dict) else last_tick,
            )
    except Exception:  # noqa: BLE001
        LOGGER.debug("process_manager_failed", exc_info=True)


def _sweep_qa_benchmark_evaluations(client: ControlPlaneClient) -> None:
    """Keep the benchmark evidence ledger current while the worker is idle.

    The service compares report hashes and emits an event only when durable evidence
    changed. It also reconciles a frozen measurement baseline only after the linked
    proposal is already rolled out, so invoking it at the poll interval cannot create
    a tuning change or an external side effect.
    """
    global _last_qa_benchmark_sweep_monotonic
    now = time.monotonic()
    if now - _last_qa_benchmark_sweep_monotonic < QA_BENCHMARK_SWEEP_INTERVAL_SECONDS:
        return
    try:
        client.sweep_qa_benchmark_evaluations()
        _last_qa_benchmark_sweep_monotonic = now
    except Exception:  # noqa: BLE001
        LOGGER.debug("qa_benchmark_sweep_failed", exc_info=True)


def _advance_delivery_workflows(client: ControlPlaneClient, settings) -> None:
    """Move customer delivery workflows forward.

    The runtime schedules and leases steps but has never executed one itself — an outside
    caller has always claimed and completed them. For customer workflows this is that caller.

    Swallowed like every other sweep: a workflow that cannot advance must not take the worker
    down with it, and the endpoint already isolates one failing run from the rest.
    """
    global _last_delivery_workflow_monotonic, _delivery_workflow_interval
    now = time.monotonic()
    if now - _last_delivery_workflow_monotonic < _delivery_workflow_interval:
        return
    # Same resolution as every other per-project tick in this file, so one worker
    # configuration drives them all consistently.
    project_id = (
        getattr(settings, "default_project_id", None)
        or getattr(settings, "project_id", None)
        or "boss-dogfood"
    )
    try:
        answer = client.run_delivery_capabilities(str(project_id))
        _last_delivery_workflow_monotonic = now
        # THE API'S ADVANCER MOVES RUNS ON EVENTS (BOSSAPP-1508): this call is then only its
        # safety sweep, at the cadence the API names. An API without it keeps the 20 s tick.
        sweep = (answer or {}).get("sweep_seconds") if isinstance(answer, dict) else None
        _delivery_workflow_interval = (float(sweep) if sweep
                                       else DELIVERY_WORKFLOW_INTERVAL_SECONDS)
    except Exception:  # noqa: BLE001
        LOGGER.debug("delivery_workflow_tick_failed", exc_info=True)



def _run_background_sweeps(settings, credential_provider: Any = None) -> None:
    """Sweeps that must keep running WHILE the worker is busy, on their own thread.

    `run_worker_cycle` blocks for the entire duration of a job — a governed code task is
    forty-five minutes of blocking — and every periodic sweep sat below it in the same loop,
    behind `if not ran_job`. So the two things whose whole purpose is to watch work in flight
    could only run when there was no work in flight.

    Measured on wfr_c8578ea1abbf4a1383cc: its `build` step waited 46m47s on a code task that had
    already finished, opened its pull request and passed its tests. Driving the same tick by
    hand completed the step in 6 seconds. Nothing was wrong with the tick; it was never called.

    Its own client, because the main loop is using the other one on another thread and an HTTP
    session shared across threads is a race nobody wants to debug at 2am. Daemon, so a stop
    signal does not wait on it.
    """
    provider = credential_provider or build_worker_credential_provider(settings)
    client = ControlPlaneClient(
        settings.control_plane_url,
        api_key=settings.api_key,
        credential_provider=provider,
    )
    try:
        while not _STOPPING:
            # Each of these keeps its own interval guard, so this loop can tick often and
            # cheaply without changing how frequently any individual sweep actually runs.
            try:
                _advance_delivery_workflows(client, settings)
                _watch_running_tasks(client)
                _sweep_deployment_health(client)
                _monitor_tick(client)
                _servers_tick(client)
                _tick_ambient(client)
                # Learning too: a 45-minute build must not hold the roadmap and outcomes back.
                _tick_ambient_learning(client)
                # AP-P3: bots fire on schedule while a build runs, and the worker says it is
                # alive (and how many slots it has) whether it is busy or not.
                _tick_bots(client)
                _register_worker(client, settings)
            except Exception:  # noqa: BLE001 — a sweep must never take the worker down
                LOGGER.debug("background_sweep_failed", exc_info=True)
            for _ in range(5):
                if _STOPPING:
                    break
                time.sleep(1)
    finally:
        client.close()


def _prune_activity_log(client: ControlPlaneClient) -> None:
    """Age out captured transcripts past the retention window.

    Per-turn capture writes hundreds of rows per build and BOSS builds continuously, so this is
    the one log in the system that grows without a natural bound. Deletes ROWS only — no files,
    no directories, and nothing that records what BOSS built.

    Swallowed like every other sweep: housekeeping that can kill the worker is worse than
    housekeeping that skips an hour.
    """
    global _last_activity_retention_monotonic
    now = time.monotonic()
    if now - _last_activity_retention_monotonic < ACTIVITY_RETENTION_INTERVAL_SECONDS:
        return
    try:
        client.prune_activity_log()
        _last_activity_retention_monotonic = now
    except Exception:  # noqa: BLE001
        LOGGER.debug("activity_retention_failed", exc_info=True)


#: How often an idle worker asks for one batch of run data migration (BOSSAPP-1522). Each call
#: is bounded (200 rows) and a no-op with encryption off; five minutes drains ~57k rows a day.
RUN_DATA_MIGRATE_INTERVAL_SECONDS = 300
_last_run_data_migrate_monotonic = 0.0


def _migrate_run_data(client: ControlPlaneClient) -> None:
    """Seal legacy run data and re-wrap data keys, one batch, on the idle path. Swallowed like
    every sweep: a migration that can kill the worker is worse than one that waits a tick."""
    global _last_run_data_migrate_monotonic
    now = time.monotonic()
    if now - _last_run_data_migrate_monotonic < RUN_DATA_MIGRATE_INTERVAL_SECONDS:
        return
    try:
        client.migrate_run_data()
        _last_run_data_migrate_monotonic = now
    except Exception:  # noqa: BLE001
        LOGGER.debug("run_data_migrate_failed", exc_info=True)


#: Never more lease threads than this, whatever admission measures (admission.MAX_JOB_SLOTS).
#: It was 4, so a workflow's sixteen parallel agent steps ran four at a time on any machine
#: (BOSSAPP-1512). Heavy builds stay bounded by "Builds at once" and the heavy slot at lease;
#: agents that only think by "Agents at once" (memory, pressure, cores); the job slots only
#: carry them. The extra lease threads start when the slots first need them, not up front.
MAX_WORKER_SLOTS = 16
#: How often an extra lease slot re-reads the saved job slots (Setup › Agent capacity).
SLOTS_RECHECK_SECONDS = 60.0


def worker_slots(client, settings) -> int:
    """Job slots, independently of heavy-build admission; older APIs use their build limit."""
    raw = str(getattr(settings, "worker_slots", "1") or "1").strip().lower()
    if raw != "auto":
        try:
            return max(1, min(MAX_WORKER_SLOTS, int(raw)))
        except ValueError:
            return 1
    try:
        response = client._client.get("/v1/system/health", timeout=10.0)
        response.raise_for_status()
        admission = (response.json() or {}).get("admission") or {}
        value = int(admission.get("worker_slots") or
                    admission.get("builds_at_once", {}).get("value") or 1)
    except Exception:  # noqa: BLE001 — an older API, or none yet: one slot, as before
        return 1
    return max(1, min(MAX_WORKER_SLOTS, value))


def _extra_lease_loop(settings, index: int, credential_provider: Any = None) -> None:
    """A second (third, …) lease loop: its own client and worker id, jobs only — the ticks and
    sweeps stay on the main loop."""
    slot_settings = settings.model_copy(update={"worker_id": f"{settings.worker_id}-s{index}"})
    provider = credential_provider or build_worker_credential_provider(slot_settings)
    client = ControlPlaneClient(
        slot_settings.control_plane_url,
        api_key=slot_settings.api_key,
        credential_provider=provider,
    )
    try:
        checked_at, desired_slots = 0.0, 1
        while not _STOPPING:
            # The saved slots, read at most once a minute: each read samples the host.
            if time.monotonic() - checked_at >= SLOTS_RECHECK_SECONDS:
                desired_slots, checked_at = worker_slots(client, settings), time.monotonic()
                _SLOTS["total"] = desired_slots
            if index >= desired_slots:
                time.sleep(10)
                continue
            try:
                ran = run_worker_cycle(client, slot_settings)
            except Exception:  # noqa: BLE001
                LOGGER.exception("worker_slot_cycle_failed worker_id=%s", slot_settings.worker_id)
                # A previous long poll may have waited, but this cycle failed.
                idle_wait(max(1, slot_settings.poll_interval_seconds))
                continue
            if not ran:
                idle_wait(idle_seconds(client, slot_settings))
    finally:
        client.close()


def ensure_lease_threads(started: list, settings, wanted: int, *,
                         target=None) -> list:
    """Start the extra lease threads `wanted` slots need (slot 0 is the main loop), never more
    than MAX_WORKER_SLOTS. Threads already started stay: one above the wanted count idles
    (_extra_lease_loop drains it), so lowering the slots never cuts a job."""
    run = target or _extra_lease_loop
    wanted = max(1, min(MAX_WORKER_SLOTS, int(wanted or 1)))
    while len(started) + 1 < wanted:
        index = len(started) + 1
        thread = threading.Thread(target=run, args=(settings, index),
                                  name=f"boss-worker-slot-{index}", daemon=True)
        started.append(thread)
        thread.start()
    return started


def idle_seconds(client: Any, settings: Any) -> float:
    """How long an idle cycle sleeps: nothing after a long-poll the API honoured (the request
    itself was the wait, P9a-5), else the poll interval (an older API, or the long-poll off)."""
    if bool(getattr(client, "long_polled", False)):
        return 0.0
    return float(getattr(settings, "poll_interval_seconds", 15) or 15)


def idle_wait(seconds: float, *, stopping=lambda: _STOPPING, sleep=time.sleep,
              clock=time.monotonic) -> tuple[float, float]:
    """Sleep `seconds` in one-second steps, stopping early when asked. Returns
    (planned, actual): how long the steps that ran were meant to take, and how long they did.
    Zero seconds (the API already held the poll) sleeps nothing."""
    planned = 0.0
    started = clock()
    if seconds <= 0:
        return planned, clock() - started
    for _ in range(max(1, int(seconds))):
        if stopping():
            break
        sleep(1)
        planned += 1.0
    return planned, clock() - started


def observe_idle_wait(tracker: StallTracker, seconds: float, **kw) -> float:
    """The stall clock: lateness of the idle wait, never time spent working (C5)."""
    planned, actual = idle_wait(seconds, **kw)
    if planned <= 0:
        return 0.0
    return tracker.observe(planned, actual, at=time.time(), source="worker.idle_wait")


def main() -> None:
    parser = argparse.ArgumentParser(description="BOSS worker shell")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Start, log readiness, and exit without entering the idle loop.",
    )
    parser.add_argument(
        "--drain-once",
        action="store_true",
        help="Poll once, execute at most one leased job, and exit.",
    )
    args = parser.parse_args()

    settings = get_worker_settings()
    configure_logging()
    # EVERY SLOT CAN HOLD A DATABASE CONNECTION: an agent run on this worker keeps one for its
    # whole drive (agent_run_worker commits at each checkpoint), so sixteen slots on the pool's
    # 5 + 10 left the sixteenth agent waiting on the pool. Overflow connections close when
    # returned; an operator's own BOSS_DB_MAX_OVERFLOW wins.
    import os

    os.environ.setdefault("BOSS_DB_MAX_OVERFLOW", str(10 + MAX_WORKER_SLOTS))

    engine = get_engine(settings)
    # BOSS'S OWN TELEMETRY (BOSSAPP-867): off unless OTEL_EXPORTER_OTLP_ENDPOINT, SENTRY_DSN or
    # BOSS_METRICS_PORT is set; the worker is where model calls happen, so its spans matter most.
    try:
        from boss_engine.config import get_settings as _engine_settings
        from boss_engine.services.self_telemetry import install as _install_telemetry

        _install_telemetry(_engine_settings(), engine=engine, service="boss-worker")
    except Exception:  # noqa: BLE001 — never block the worker on telemetry
        LOGGER.warning("self-telemetry unavailable", exc_info=True)
    db_ready = database_is_reachable(engine)
    if db_ready:
        # A BOSS_GITHUB_TOKEN already moved into the vault (Setup › Repo) is not read from this
        # process's environment under enforce: builds reach GitHub only through boss-egress.
        try:
            from boss_engine.identity import github_setup as _identity_github

            if _identity_github.forget_env_token_if_moved(engine, settings):
                settings.github_token = None
        except Exception:  # noqa: BLE001 — never block the worker on this
            pass
    # The worker is where the coding pipeline actually runs, so it is where the interesting
    # lines are written — which command took four minutes, how long a stage queued. Capturing
    # them only in the API would consolidate the half that matters least.
    if db_ready:
        try:
            from boss_engine.services.log_capture import install as _install_log_capture
            _install_log_capture(engine, service="worker")
        except Exception:  # noqa: BLE001 — never block the worker on a log handler
            LOGGER.warning("activity-log capture unavailable", exc_info=True)
        # This start's commit, image and container (install_history; never raises).
        from boss_engine.services.install_history import record_start

        record_start(engine, "worker")
        # The model router's OpenRouter catalogue (prices, tier suggestions), in Fixed too.
        from boss_engine.services.model_router.store import load_catalogue_at_boot

        load_catalogue_at_boot(engine)
    LOGGER.info(
        "worker_started worker_id=%s database_connected=%s control_plane_url=%s github_configured=%s openai_configured=%s",
        settings.worker_id,
        db_ready,
        settings.control_plane_url,
        bool(settings.github_token),
        bool(settings.openai_api_key),
    )

    if args.once:
        return

    _install_signal_handlers()
    credential_provider = build_worker_credential_provider(
        settings, db_factory=(engine.begin if db_ready else None)
    )
    if credential_provider is not None:
        # Mint the initial short-lived credential at startup so vault/signing issues fail loudly.
        credential_provider.current()
    client = ControlPlaneClient(
        settings.control_plane_url,
        api_key=settings.api_key,
        credential_provider=credential_provider,
    )
    try:
        if args.drain_once:
            run_worker_cycle(client, settings)
            return

        # WATCHING WORK IN FLIGHT CANNOT WAIT FOR THE WORKER TO BE IDLE. See
        # _run_background_sweeps: the main loop blocks for the whole of a job, so anything
        # sharing it only runs between jobs.
        threading.Thread(target=_run_background_sweeps, args=(settings, credential_provider),
                         name="boss-worker-sweeps", daemon=True).start()

        # MORE THAN ONE JOB AT A TIME, when the machine has room (stability spec §4b.2;
        # BOSSAPP-1512). A lease thread per slot the API measures, started when first needed
        # (ensure_lease_threads): an idle install never holds sixteen threads it does not use.
        total_slots = worker_slots(client, settings)
        _SLOTS["total"] = total_slots
        extra_slots: list[threading.Thread] = []
        ensure_lease_threads(extra_slots, settings, total_slots)

        # WAS BOSS ABLE TO RUN? Measured over the IDLE WAIT ONLY (stability spec C5).
        #
        # This used to time the whole loop — `now - last_cycle - poll_interval` — and a cycle
        # blocks for an entire job (a code task is one HTTP call with a two-hour timeout). So
        # every job's duration was reported as the HOST stalling: on boss-1, 35 `host.stalled`
        # events in 3.7 days, each one a build finishing (3553 s ↔ a code task that ran
        # 01:19→02:28), on a box with 13 GB free, zero swap and 2 s of memory pressure in total.
        # Host advice and retrospectives then blamed an idle machine. Only the sleep has a
        # known length; only its lateness is the host's.
        _stalls = StallTracker()
        slots_checked_at = time.monotonic()
        while not _STOPPING:
            try:
                ran_job = run_worker_cycle(client, settings)
            except Exception:
                LOGGER.exception(
                    "worker_cycle_failed worker_id=%s control_plane_url=%s",
                    settings.worker_id,
                    settings.control_plane_url,
                )
                idle_wait(max(1, settings.poll_interval_seconds))
                continue
            # Slots raised since start (Setup › Agent capacity, or more room measured): the
            # extra slots re-read the count each minute; start the threads they now need.
            if time.monotonic() - slots_checked_at >= SLOTS_RECHECK_SECONDS:
                # The main loop re-reads too: with one slot there is no extra thread to do it.
                _SLOTS["total"], slots_checked_at = worker_slots(client, settings), time.monotonic()
            ensure_lease_threads(extra_slots, settings, int(_SLOTS["total"]))
            _tick_metatron_watch(client, settings)
            _tick_focused_agents(client, settings)
            _tick_workflow_schedules(client, settings)
            _tick_zero_token_jobs(client)
            _tick_setup_checks(client, settings)
            _tick_subscription_keepalive(client, settings)
            _tick_knowledge_ingest(client)
            _tick_agent_processes(client, settings)
            _tick_process_manager(client, settings)
            _tick_factory_flow(client, settings)
            _tick_agent_wakeups(client, settings)
            _tick_improve(client, settings)
            _tick_control_plane_tokens()
            if _STOPPING:
                break
            if not ran_job:
                _run_shepherd_autopilot(client, settings)
                _sweep_qa_benchmark_evaluations(client)
                _prune_activity_log(client)
                _migrate_run_data(client)
                # _advance_delivery_workflows, _watch_running_tasks and
                # _sweep_deployment_health run on their own thread — see
                # _run_background_sweeps. Leaving them here too would double every call.
                # Interruptible sleep: an idle worker that is asked to stop should not hold the
                # deploy open for a full poll interval doing nothing. After a long-poll the API
                # honoured there is nothing to sleep: the held request was the wait (P9a-5).
                late = observe_idle_wait(_stalls, idle_seconds(client, settings))
                if late:
                    LOGGER.warning(
                        "host_stall worker_id=%s stalled_seconds=%.0f — BOSS was not scheduled; "
                        "this time is the machine's, not the pipeline's",
                        settings.worker_id, late)
                    _report_host_stall(client, late)
        # The extra slots hand their jobs back on stop like the main loop; give them the same
        # grace before the process exits under them.
        for t in extra_slots:
            t.join(timeout=50)
        LOGGER.info("worker_stopped worker_id=%s", settings.worker_id)
    finally:
        client.close()


if __name__ == "__main__":
    main()
