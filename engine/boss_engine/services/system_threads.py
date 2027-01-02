"""The threads that keep the host healthy (stability spec §4).

WHERE (perf/loops-off-api, background_loops.py): an API worker process starts only its own
process care (the heartbeat, the Stop watch, its own children, memory and clock, the drain); the
API's scheduler process (apps/api/scheduler.py, beside the workers in the same container) starts
everything below, once, each still under its DB lease. Started with no role, a process runs both.

They run in the API because that is where builds run: the worker's loop blocks for the whole of
a job and is blind while one runs, which is exactly when the host needs watching.

* the heartbeat: this API process in api_processes, so siblings know it is alive and the jobs
  below run on ONE process each by lease (api_processes, BOSSAPP-1643);
* the ownership ledger (owned_process → owned_resources rows);
* the stop watch: Stop ends the build's processes within seconds (stop_watch);
* the reaper: expired, idle and orphaned previews, orphaned process trees, unclaimed temp
  directories, BOSS's unowned containers and images, the disk prune, table retention
  (resource_reaper);
* the Claude login refresher: the ONE owner that refreshes the Claude CLI's own login, well
  before it expires, so no `claude` process ever refreshes (and wipes) it (claude_login);
* the skill-source sync (skill_sources): upstream skill changes become versions or consents;
* Operation Vigil's retention (vigil/store/retention.py): expired run folders deleted, audited,
  one sweeper by lease (BOSSAPP-1675);
* the system doctor: signals → findings → safe automatic fixes, choices on a card, the
  degradation rung admission and Metatron obey (system_doctor);
* the backup scheduler: hourly verified pg_dumps with tiered retention, one holder by DB lease
  (backup_scheduler, BOSSAPP-838);
* the memory trim: freed memory back to the machine every minute (memory_trim, BOSSAPP-1506);
* the extension scheduler: extensions' scheduled jobs and event feeds, one firing per DB lease
  (extensions/jobs.py, BOSSAPP-861).

Each is registered in `system_services` (AP-P3, D7): they are services, not agents, and the
Health screen lists them in one place.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

_log = logging.getLogger("boss.system_threads")


def start_all(engine: Any, settings: Any, *, shared: Optional[bool] = None) -> dict[str, bool]:
    """Start this process's system threads. Process care always (background_loops.CARE: its
    heartbeat, Stop watch, own children, clock, memory, drain); the install-wide loops only when
    `shared` (default: background_loops.runs_shared_loops(), False in an API worker process,
    whose scheduler process runs them; perf/loops-off-api)."""
    if shared is None:
        from .background_loops import runs_shared_loops

        shared = runs_shared_loops()
    started: dict[str, bool] = {}
    try:
        # FIRST: this process says it is alive (api_processes), so the jobs below that ask "is
        # the owner of this still running?" and "do I hold this job's lease?" have an answer.
        from . import api_processes

        api_processes.start(engine)
        started["heartbeat"] = True
    except Exception:  # noqa: BLE001
        _log.warning("API process heartbeat not started", exc_info=True)
        started["heartbeat"] = False
    try:
        from . import owned_process
        from .resource_ledger import DbLedger

        owned_process.set_ledger(DbLedger(engine))
        started["ledger"] = True
    except Exception:  # noqa: BLE001 — a backstop must never stop the API booting
        _log.warning("ownership ledger not enabled", exc_info=True)
        started["ledger"] = False
    try:
        from . import stop_watch

        stop_watch.start(engine)
        started["stop_watch"] = True
    except Exception:  # noqa: BLE001
        _log.warning("stop watch not started", exc_info=True)
        started["stop_watch"] = False
    if shared:
        try:
            # A Metatron turn nobody will finish (its runner's process died, its tool wait ran out)
            # is ended by one process, by lease (metatron_turns.start_sweeper, BOSSAPP-1642).
            from . import metatron_turns

            metatron_turns.start_sweeper(engine)
            started["metatron_turn_sweep"] = True
        except Exception:  # noqa: BLE001
            _log.warning("metatron turn sweep not started", exc_info=True)
            started["metatron_turn_sweep"] = False
    try:
        # A deploy drains instead of killing builds mid-turn (drain.py). Needs the main thread,
        # which the API's lifespan runs on.
        from .drain import install_sigterm_drain

        started["drain_on_sigterm"] = install_sigterm_drain(engine, settings)
    except Exception:  # noqa: BLE001
        _log.warning("drain-on-SIGTERM not installed", exc_info=True)
        started["drain_on_sigterm"] = False
    try:
        from . import resource_reaper

        resource_reaper.start(engine, settings, shared=shared)
        started["reaper"] = True
    except Exception:  # noqa: BLE001
        _log.warning("reaper not started", exc_info=True)
        started["reaper"] = False
    if shared:
        try:
            from . import claude_login

            claude_login.start()
            started["claude_login"] = True
        except Exception:  # noqa: BLE001
            _log.warning("Claude login refresher not started", exc_info=True)
            started["claude_login"] = False
        try:
            from . import codex_login

            codex_login.start()
            started["codex_login"] = True
        except Exception:  # noqa: BLE001
            _log.warning("Codex login refresher not started", exc_info=True)
            started["codex_login"] = False
        try:
            # Environment blockers (BOSSAPP-1561): re-probe what parked work waits on (network, DNS,
            # a login, a usage limit's reset, free disk, a host that slept) and wake it when clear.
            from . import environment_blockers

            environment_blockers.start(engine, settings)
            started["environment_blockers"] = True
        except Exception:  # noqa: BLE001
            _log.warning("environment blocker watch not started", exc_info=True)
            started["environment_blockers"] = False
    try:
        # A HOST THAT SLEPT IS NOT A STALLED BUILD (host_suspend): a frozen process is said on
        # the timeline of every build it was executing.
        from . import host_suspend

        host_suspend.start(engine)
        started["host_suspend"] = True
    except Exception:  # noqa: BLE001
        _log.warning("host suspension watch not started", exc_info=True)
        started["host_suspend"] = False
    if shared:
        try:
            from . import system_doctor

            system_doctor.start(engine, settings)
            started["system_doctor"] = True
        except Exception:  # noqa: BLE001
            _log.warning("system doctor not started", exc_info=True)
            started["system_doctor"] = False
        try:
            # The storage watch (Infra Agent, BOSSAPP-1157): host readings → forecast → one incident
            # per host; the deterministic cleanup executor advances on its tick; the install-wide
            # work hold auto-releases when stuck. Layer 1 runs whether or not the agent is up.
            from . import storage_watch

            if getattr(settings, "storage_watch_enabled", True):
                storage_watch.start(engine, settings)
                started["storage_watch"] = True
            else:
                started["storage_watch"] = False
        except Exception:  # noqa: BLE001
            _log.warning("storage watch not started", exc_info=True)
            started["storage_watch"] = False
        try:
            # Telemetry retention (ST-8, BOSSAPP-1153): events in monthly partitions, per-table
            # windows, batched deletes. Every API process starts it; an advisory lock lets one sweep.
            from . import telemetry_retention

            if getattr(settings, "telemetry_retention_enabled", True):
                telemetry_retention.start(engine, settings)
                started["telemetry_retention"] = True
            else:
                started["telemetry_retention"] = False
        except Exception:  # noqa: BLE001
            _log.warning("telemetry retention not started", exc_info=True)
            started["telemetry_retention"] = False
        try:
            # Scheduled self-backups (BOSSAPP-838): every API process starts it; the DB lease lets
            # exactly one of them back up.
            from . import backup_scheduler

            if getattr(settings, "backup_schedule_enabled", False):
                backup_scheduler.start(engine, settings)
                started["backup_scheduler"] = True
            else:
                started["backup_scheduler"] = False
        except Exception:  # noqa: BLE001
            _log.warning("backup scheduler not started", exc_info=True)
            started["backup_scheduler"] = False
        try:
            # Skill sources (BOSSAPP-841): upstream changes become new versions or parked consents.
            from . import skill_sources

            skill_sources.start(engine, settings)
            started["skill_sources"] = True
        except Exception:  # noqa: BLE001
            _log.warning("skill source sync not started", exc_info=True)
            started["skill_sources"] = False
        try:
            # Operation Vigil's retention (BOSSAPP-1675): expired run folders deleted and audited;
            # every API process runs the loop, the lease `vigil.retention` lets one of them sweep.
            from ..vigil.store import retention as vigil_retention

            started["vigil_retention"] = vigil_retention.start(engine, settings)
        except Exception:  # noqa: BLE001
            _log.warning("vigil retention not started", exc_info=True)
            started["vigil_retention"] = False
        try:
            # Extensions (BOSSAPP-861): scheduled jobs and event feeds; every API process ticks, the
            # DB lease lets exactly one of them fire each.
            from ..extensions import jobs as extension_jobs

            if getattr(settings, "extensions_scheduler_enabled", True):
                extension_jobs.start(engine, settings)
                started["extension_scheduler"] = True
            else:
                started["extension_scheduler"] = False
        except Exception:  # noqa: BLE001
            _log.warning("extension scheduler not started", exc_info=True)
            started["extension_scheduler"] = False
        try:
            # Ticket systems (BOSSAPP-1047 B2): the inbound poller, answered pick-up/change cards and
            # the write-back catch-up; every API process ticks, the DB lease fires each job once.
            from . import ticket_sync

            if getattr(settings, "ticket_sync_scheduler_enabled", True):
                ticket_sync.start(engine, settings)
                started["ticket_sync"] = True
            else:
                started["ticket_sync"] = False
        except Exception:  # noqa: BLE001
            _log.warning("ticket sync scheduler not started", exc_info=True)
            started["ticket_sync"] = False
        try:
            # Event intake (P9a, BOSSAPP-1093): the inbox processor — every API process runs one;
            # rows are claimed SKIP LOCKED so two processes are competing consumers, never a race.
            from . import event_intake

            if getattr(settings, "intake_processor_enabled", True):
                event_intake.start(engine, settings)
                started["intake_processor"] = True
            else:
                started["intake_processor"] = False
        except Exception:  # noqa: BLE001
            _log.warning("event intake processor not started", exc_info=True)
            started["intake_processor"] = False
        try:
            # The chat reply outbox (P9a-6, BOSSAPP-1098): woken by NOTIFY at commit, so a reply goes
            # out milliseconds after an agent writes it; every API process runs one (SKIP LOCKED).
            from . import chat_reply

            if getattr(settings, "chat_outbox_sender_enabled", True):
                chat_reply.start(engine, settings)
                started["chat_outbox_sender"] = True
            else:
                started["chat_outbox_sender"] = False
        except Exception:  # noqa: BLE001
            _log.warning("chat outbox sender not started", exc_info=True)
            started["chat_outbox_sender"] = False
        try:
            # Slack Socket Mode (P9a-3): one leased consumer per socket connection, install-wide.
            from ..connectors.intake.slack import socket_mode

            if getattr(settings, "intake_processor_enabled", True):
                socket_mode.start(engine, settings)
                started["slack_socket_mode"] = True
            else:
                started["slack_socket_mode"] = False
        except Exception:  # noqa: BLE001
            _log.warning("slack socket mode not started", exc_info=True)
            started["slack_socket_mode"] = False
        try:
            # The reflection agent's schedule (BOSSAPP-888): paused by default — a tick does work
            # only for a project that turned reflection on, and it only ever proposes.
            from . import reflection

            reflection.start(engine, settings)
            started["reflection"] = True
        except Exception:  # noqa: BLE001
            _log.warning("reflection schedule not started", exc_info=True)
            started["reflection"] = False
    try:
        # Freed memory back to the machine (BOSSAPP-1506): without it every thread's malloc
        # arena kept its high-water mark and the API grew to 5 GB in a day (memory_trim).
        from . import memory_trim

        started["memory_trim"] = memory_trim.start()
    except Exception:  # noqa: BLE001
        _log.warning("memory trim not started", exc_info=True)
        started["memory_trim"] = False
    # D7 (AP-P3): these are system services, not agents — each in the one registry the Health
    # screen lists beside the bots (system_services.py). Never stops the API booting.
    try:
        from . import system_services

        for key, ok in started.items():
            system_services.register(engine, key, started=bool(ok))
    except Exception:  # noqa: BLE001
        _log.warning("system services not registered", exc_info=True)
    return started
