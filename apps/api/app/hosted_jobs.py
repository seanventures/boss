"""The step endpoints' one door to the build host (boss_engine.services.build_host, Phase 0b-A).

Every long job the worker hands the API (code.task, discovery.run, self_fix.build,
investigation.run) goes through `run` whenever `hosts(request)`: in the build-runner service
(BOSS_BUILD_HOST=runner, the compose default) or in a build host of the api container
(detached). Otherwise (off) the endpoint runs the job inline itself. A worker re-asking after the API went away sends X-Boss-Rejoin: the request then only
JOINS the job's live build (or returns its answer) and never starts one, so a rejoin spends no
attempt; a redelivery under a newer lease that joins gets its attempt back (on_rejoin).
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from fastapi import HTTPException

from boss_engine.services import build_host
from boss_engine.services.log_safe import log_safe

LOGGER = logging.getLogger("boss.api.hosted_jobs")

REJOIN_HEADER = "x-boss-rejoin"


def wants_rejoin(request: Any) -> bool:
    try:
        return str(request.headers.get(REJOIN_HEADER) or "").strip() in ("1", "true", "yes")
    except Exception:  # noqa: BLE001
        return False


def hosts(request: Any) -> bool:
    """Does this request go through `run` (a build host, or a re-ask that only joins one)? When
    not, the endpoint runs its job inline, in the request, as before."""
    return build_host.detached() or wants_rejoin(request)


def refund(engine: Any, settings: Any) -> Callable[[dict[str, Any]], Any]:
    def on_rejoin(lease: dict[str, Any]) -> Any:
        from boss_engine.db import begin
        from boss_engine.services.jobs import JobLeaseService

        token = str(lease.get("fencing_token") or lease.get("lease_token") or "")
        with begin(engine) as connection:
            return JobLeaseService(settings).refund_rejoined_attempt(
                connection, str(lease.get("job_id") or ""), token)

    return on_rejoin


def run(kind: str, key: str, lease: dict[str, Any], *, request: Any, engine: Any,
        settings: Any) -> Any:
    """The job's answer, wherever it runs. A crashed build host answers 500 in its own words."""
    on_rejoin = refund(engine, settings)
    try:
        if wants_rejoin(request):
            answer = build_host.rejoin(kind, key, lease, on_rejoin=on_rejoin)
            if answer is None:
                # Nothing of this job is running: the worker handles the lost call as before.
                return {"rejoined": False, "status": "not_running", "done": False}
            return _after(kind, key, answer, engine, settings)
        return _after(kind, key, build_host.run_hosted(kind, key, lease, on_rejoin=on_rejoin),
                      engine, settings)
    except build_host.BadHostedJob as exc:
        LOGGER.warning("hosted_job_refused kind=%s key=%s — %s", log_safe(kind), log_safe(key),
                       log_safe(exc))
        raise HTTPException(status_code=400, detail="the job's id or lease is not well formed"
                            ) from exc
    except build_host.BuildHostCrashed as exc:
        LOGGER.error("build_host_crashed kind=%s key=%s — %s", log_safe(kind), log_safe(key),
                     log_safe(exc))
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _after(kind: str, key: str, answer: Any, engine: Any, settings: Any) -> Any:
    """What a short-lived build host handed back to the control plane: a code task's
    auto-preview, which outlives the build and is served from this container."""
    if kind == "code.task":
        try:
            from boss_engine.services.governed_code_task_service import start_handed_off_preview

            # The validated id (build_host.job_for: identifier characters only).
            start_handed_off_preview(engine, settings, build_host.job_for(kind, key).key)
        except Exception:  # noqa: BLE001 — a preview never changes the build's answer
            LOGGER.warning("handed-off preview of %s not started", log_safe(key), exc_info=True)
    return answer


__all__: list[Optional[str]] = ["run", "hosts", "wants_rejoin", "refund", "REJOIN_HEADER"]
