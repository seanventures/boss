"""Run data encryption's background work (BOSSAPP-1522 part 2, docs/design/RUN_DATA_ENCRYPTION.md §11).

The worker calls this on its idle path; the API owns the work, like every other sweep. Each call
seals one bounded batch of legacy rows (build files still plaintext in finalize_ctx) in its own
transaction and re-wraps one batch of data keys while a rotation is in progress. Resumable: the
rows are the state. Does nothing with run data encryption off.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter

from boss_engine.identity import P, permit

from ..db import begin

router = APIRouter(tags=["run-data"])

MIGRATE_BATCH = 200


@router.post("/v1/run-data/migrate")
# The worker's call (worker protocol), like /v1/activity/retention/prune: a person never calls it.
@permit(P.WORKER_LEASE)
def migrate_run_data(payload: Optional[dict] = None) -> dict[str, Any]:
    from apps.api.app.main import engine, require_worker_principal
    from boss_engine.db import background
    from boss_engine.identity import run_data_keys as rdk
    from boss_engine.services import build_files, trace_payloads

    require_worker_principal()
    if not build_files.encryption_on():
        return {"enabled": False}
    out: dict[str, Any] = {"enabled": True}
    with background():
        with begin(engine) as connection:
            out["build_files_sealed"] = build_files.migrate_batch(connection, limit=MIGRATE_BATCH)
        with begin(engine) as connection:
            out["trace_payloads_sealed"] = trace_payloads.migrate_batch(connection, limit=MIGRATE_BATCH)
        with begin(engine) as connection:
            step = rdk.rewrap_batch(connection)
            out["rewrapped"], out["rewrap_stalled"] = step.rewrapped, step.stalled
        with begin(engine) as connection:
            out["build_files_left"] = build_files.pending_migration(connection)
            out["trace_payloads_left"] = trace_payloads.pending_migration(connection)
    return out


__all__ = ["router"]
