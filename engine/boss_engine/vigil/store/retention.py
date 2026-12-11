"""Retention for the Vigil store: expired run folders are deleted, audited, and their index rows
marked (BOSSAPP-1675; DESIGN §4.3).

* Default 21 days from when the run's data was made; an org admin sets the default and a ceiling
  (at most 90, settings_store); a task may ask for less, never more. The expiry is fixed on the
  index row when the run starts (runs.open_run).
* ONE SWEEPER PER PASS: every API process runs the loop, and `api_processes.holds` lets exactly
  one of them sweep (lease `vigil.retention` in ha_scheduler_leases; another takes over within
  the lease's ttl when the holder stops). Nothing about it is kept in memory.
* Each run is deleted under its row's lock (SELECT … FOR UPDATE): a legal hold set at the same
  moment either lands first (and the run is skipped) or waits for the deletion.
* A legal hold is never deleted. A folder already gone is not an error: the row is marked and the
  audit event says nothing was left (idempotent).
* Each deletion writes one `vigil.run.deleted` event (events table, kept as audit evidence by
  telemetry_retention): the folder URI, file count, bytes, checksum and time. Never content.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from . import StoreError, VigilStore, store_for_uri

_log = logging.getLogger("boss.vigil.retention")

#: The sweep's lease (api_processes.holds).
LEASE = "vigil.retention"
ACTOR = "boss:vigil-retention"
EVENT = "vigil.run.deleted"
BATCH = 200

_STARTED = threading.Event()


def sweep(engine: Any, settings: Any, *, now: Optional[datetime] = None,
          store: Optional[VigilStore] = None, limit: int = BATCH) -> dict[str, Any]:
    """Delete every expired, un-held run folder (up to `limit` per pass). Returns what it did:
    {deleted: [run ids], already_gone: n, files: n, skipped: [{run_id, reason}]}."""
    from ...db import background
    from ...services.core import emit_event

    when = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {"deleted": [], "already_gone": 0, "files": 0, "skipped": []}
    with background():
        with engine.begin() as c:
            ids = c.execute(text(
                "SELECT run_id FROM vigil_runs WHERE deleted_at IS NULL AND NOT legal_hold "
                "AND expires_at <= :now ORDER BY expires_at LIMIT :l"),
                {"now": when, "l": int(limit)}).scalars().all()
        for run_id in ids:
            try:
                with engine.begin() as c:
                    row = c.execute(text(
                        "SELECT run_id, org_id, project_id, task_id, store_uri, file_count, bytes, "
                        "checksum, expires_at FROM vigil_runs WHERE run_id = :r "
                        "AND deleted_at IS NULL AND NOT legal_hold AND expires_at <= :now "
                        "FOR UPDATE SKIP LOCKED"), {"r": run_id, "now": when}).mappings().first()
                    if row is None:      # held, deleted or being changed since the list
                        continue
                    chosen, prefix = store_for_uri(settings, row["store_uri"], store=store)
                    removed = chosen.delete_folder(prefix)
                    c.execute(text(
                        "UPDATE vigil_runs SET deleted_at = :now, status = 'deleted' "
                        "WHERE run_id = :r"), {"now": when, "r": run_id})
                    emit_event(c, row["project_id"], EVENT, ACTOR, "vigil_run", run_id, {
                        "folder": row["store_uri"], "task_id": row["task_id"],
                        "org_id": row["org_id"], "file_count": int(row["file_count"]),
                        "files_deleted": int(removed), "bytes": int(row["bytes"]),
                        "checksum": row["checksum"], "expired_at": row["expires_at"].isoformat(),
                        "deleted_at": when.isoformat(), "reason": "retention",
                        "already_gone": removed == 0})
                out["deleted"].append(run_id)
                out["files"] += int(removed)
                out["already_gone"] += int(removed == 0)
            except StoreError as error:
                # Left for the next pass: never marked deleted while its files may still exist.
                out["skipped"].append({"run_id": run_id, "reason": str(error)[:200]})
                _log.warning("vigil retention: run %s not deleted: %s", run_id, error)
    return out


def tick(engine: Any, settings: Any, *, lease_s: float,
         store: Optional[VigilStore] = None) -> Optional[dict[str, Any]]:
    """One pass: sweep when this process holds the retention lease. None when another does."""
    from ...services.api_processes import holds

    if not holds(engine, LEASE, ttl_seconds=lease_s):
        return None
    return sweep(engine, settings, store=store)


def start(engine: Any, settings: Any) -> bool:
    """The sweeper: one daemon thread per API process, every BOSS_VIGIL_RETENTION_MINUTES
    (default 60; 0 = off); the lease makes one process sweep."""
    minutes = int(getattr(settings, "vigil_retention_minutes", 60) or 0)
    if minutes <= 0 or _STARTED.is_set():
        return False
    _STARTED.set()
    pause = max(60, minutes * 60)

    def loop() -> None:
        time.sleep(90)  # let the API finish booting first
        while True:
            try:
                tick(engine, settings, lease_s=pause * 3)
            except Exception:  # noqa: BLE001 — the loop must outlive one bad pass
                _log.warning("vigil retention pass failed", exc_info=True)
            time.sleep(pause)

    threading.Thread(target=loop, name="boss-vigil-retention", daemon=True).start()
    return True
