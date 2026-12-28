"""The build host of one governed build (boss_engine.services.build_host, G18).

    python -m apps.api.build_host <run_id>        (the lease arrives as JSON on stdin)

Started by POST /v1/code-tasks/step when BOSS_BUILD_HOST=detached, in a session of its own, so
the uvicorn worker that started it can die without ending the build. It builds the same
control-plane objects the API does (settings, the database engine and its ports, the job
service) and runs the same `run_code_task`, as a registered API process so the run's claim on
code_task_runs.executor_process is live while it builds.
"""
from __future__ import annotations

import logging
import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or not args[0].strip():
        print("usage: python -m apps.api.build_host <run_id>", file=sys.stderr)
        return 2
    run_id = args[0].strip()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    from boss_engine.config import get_settings
    from boss_engine.db import background, get_engine
    from boss_engine.ports import configure_engine_ports
    from boss_engine.services import api_processes, build_host
    from boss_engine.services.jobs import JobLeaseService

    from .app.bootstrap_ports import build_ports

    settings = get_settings()
    engine = get_engine(
        settings, idle_in_transaction_seconds=settings.api_db_idle_in_transaction_seconds)
    configure_engine_ports(build_ports(settings, engine))
    api_processes.start(engine)

    def execute(job_id: str, fencing_token: str):
        from boss_engine.services.code_task_service import run_code_task

        with background():
            return run_code_task(engine, settings, JobLeaseService(settings), run_id,
                                 fencing_token=fencing_token or None,
                                 **({"job_id": job_id} if job_id else {}))

    def on_crash(exc: BaseException) -> str:
        from boss_engine.services import stuck_work

        try:
            return stuck_work.record_step_crash(engine, run_id, exc)
        except Exception:  # noqa: BLE001 — the crash is still answered
            return f"{type(exc).__name__}: {exc}"

    return build_host.child_main(run_id, execute, on_crash=on_crash)


if __name__ == "__main__":
    raise SystemExit(main())
