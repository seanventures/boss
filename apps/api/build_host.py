"""The build host of one long job (boss_engine.services.build_host, G18 / Phase 0b-A).

    python -m apps.api.build_host <run_id>              a code task (#639's form)
    python -m apps.api.build_host <kind> <id>           code.task, discovery.run,
                                                        self_fix.build, investigation.run
    (the lease arrives as JSON on stdin)

Started by the build-runner service (BOSS_BUILD_HOST=runner) or by the API itself
(BOSS_BUILD_HOST=detached), in a session of its own, so neither an API worker kill nor an api
container restart ends the job. It builds the same control-plane objects the API does (settings,
the database engine and its ports, the job service) and runs the same function the step endpoint
runs, as a registered API process so the run's claim (code_task_runs.executor_process) is live.
"""
from __future__ import annotations

import logging
import sys
from typing import Any


def _executor(kind: str, key: str, engine: Any, settings: Any):
    from boss_engine.db import background
    from boss_engine.services.jobs import JobLeaseService

    def code_task(lease: dict) -> Any:
        from boss_engine.services.code_task_service import run_code_task

        job_id = str(lease.get("job_id") or "")
        with background():
            return run_code_task(engine, settings, JobLeaseService(settings), key,
                                 fencing_token=lease.get("fencing_token") or None,
                                 **({"job_id": job_id} if job_id else {}))

    def discovery(lease: dict) -> Any:
        from boss_engine.services.discovery_service import execute_discovery_job

        with background():
            return execute_discovery_job(settings, run_id=key, job_id=lease.get("job_id"),
                                         worker_id=lease.get("worker_id"),
                                         lease_token=lease.get("lease_token"))

    def self_fix(lease: dict) -> Any:
        from boss_engine.services import self_fix_build

        with background():
            return self_fix_build.execute_job(engine, settings, self_fix_id=key,
                                              job_id=lease.get("job_id"),
                                              worker_id=lease.get("worker_id"),
                                              lease_token=lease.get("lease_token"),
                                              note=lease.get("note") or "")

    def investigation(lease: dict) -> Any:
        from boss_engine.services.debug_session import run_investigation

        held = ({k: lease.get(k) for k in ("job_id", "worker_id", "lease_token")}
                if lease.get("job_id") and lease.get("worker_id") and lease.get("lease_token")
                else None)
        with background():
            return run_investigation(engine, settings, investigation_id=key, lease=held)

    return {"code.task": code_task, "discovery.run": discovery, "self_fix.build": self_fix,
            "investigation.run": investigation}[kind]


def main(argv: list[str] | None = None) -> int:
    from boss_engine.services import build_host

    args = [a.strip() for a in (sys.argv[1:] if argv is None else argv)]
    if len(args) == 1 and args[0]:
        kind, key = "code.task", args[0]
    elif len(args) == 2 and args[0] in build_host.KINDS and args[1]:
        kind, key = args
    else:
        print("usage: python -m apps.api.build_host <run_id> | <kind> <id>", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    from boss_engine.config import get_settings
    from boss_engine.db import get_engine
    from boss_engine.ports import configure_engine_ports
    from boss_engine.services import api_processes

    from .app.bootstrap_ports import build_ports

    settings = get_settings()
    engine = get_engine(
        settings, idle_in_transaction_seconds=settings.api_db_idle_in_transaction_seconds)
    configure_engine_ports(build_ports(settings, engine))
    api_processes.start(engine)

    def on_crash(exc: BaseException) -> str:
        if kind != "code.task":
            return f"{type(exc).__name__}: {exc}"
        from boss_engine.services import stuck_work

        try:
            return stuck_work.record_step_crash(engine, key, exc)
        except Exception:  # noqa: BLE001 — the crash is still answered
            return f"{type(exc).__name__}: {exc}"

    return build_host.child_main(build_host.name_for(kind, key),
                                 _executor(kind, key, engine, settings), on_crash=on_crash,
                                 pass_lease=True)


if __name__ == "__main__":
    raise SystemExit(main())
