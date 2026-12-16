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
  telemetry_retention) AND the same event in the org's security audit log (identity audit,
  hash-chained; it survives the project's deletion): the folder URI, file count, bytes, checksum
  and time. Never content. A project delete audits each run folder it removes the same way
  (`audit_deletion`, reason `project_deleted`).
* ORPHAN FOLDERS: a run whose transaction rolled back after its files were written leaves a folder
  with no index row. A folder with no live index row whose newest file is older than the hard
  retention ceiling (90 days) plus ORPHAN_MARGIN is deleted and audited (reason `orphan`).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from . import StoreError, VigilStore, store_for_uri, store_from_settings

_log = logging.getLogger("boss.vigil.retention")

#: The sweep's lease (api_processes.holds).
LEASE = "vigil.retention"
ACTOR = "boss:vigil-retention"
EVENT = "vigil.run.deleted"
BATCH = 200
#: An orphan folder is deleted once its newest file is older than the ceiling plus this.
ORPHAN_MARGIN_DAYS = 7

_STARTED = threading.Event()


def sweep(engine: Any, settings: Any, *, now: Optional[datetime] = None,
          store: Optional[VigilStore] = None, limit: int = BATCH) -> dict[str, Any]:
    """Delete every expired, un-held run folder (up to `limit` per pass). Returns what it did:
    {deleted: [run ids], already_gone: n, files: n, skipped: [{run_id, reason}]}."""
    from ...db import background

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
                    audit_deletion(c, org_id=row["org_id"], project_id=row["project_id"],
                                   run_id=run_id, folder=row["store_uri"],
                                   task_id=row["task_id"], file_count=int(row["file_count"]),
                                   files_deleted=int(removed), size=int(row["bytes"]),
                                   checksum=row["checksum"], reason="retention", when=when,
                                   expired_at=row["expires_at"].isoformat())
                out["deleted"].append(run_id)
                out["files"] += int(removed)
                out["already_gone"] += int(removed == 0)
            except StoreError as error:
                # Left for the next pass: never marked deleted while its files may still exist.
                out["skipped"].append({"run_id": run_id, "reason": str(error)[:200]})
                _log.warning("vigil retention: run %s not deleted: %s", run_id, error)
        orphans = sweep_orphans(engine, settings, now=when, store=store)
    out["orphans"] = orphans["deleted"]
    out["files"] += orphans["files"]
    out["skipped"] += orphans["skipped"]
    return out


def audit_deletion(connection: Any, *, org_id: str, project_id: Optional[str], run_id: str,
                   folder: str, task_id: Optional[str], file_count: Optional[int],
                   files_deleted: Optional[int], size: Optional[int], checksum: Optional[str],
                   reason: str, when: datetime, expired_at: Optional[str] = None,
                   auth: Any = None) -> None:
    """One deletion of a run folder, audited twice: `vigil.run.deleted` in the project's events
    (when the project is still there) and in the org's security audit log (which outlives the
    project). The folder, counts, checksum and time; never content. In the caller's transaction."""
    from ...identity import audit
    from ...services.core import emit_event

    details = {"folder": folder, "task_id": task_id, "file_count": file_count,
               "files_deleted": files_deleted, "bytes": size, "checksum": checksum,
               "expired_at": expired_at, "deleted_at": when.isoformat(), "reason": reason,
               "already_gone": files_deleted == 0 if files_deleted is not None else None}
    if project_id and connection.execute(text("SELECT 1 FROM projects WHERE id = :p"),
                                         {"p": project_id}).first() is not None:
        emit_event(connection, project_id, EVENT, ACTOR, "vigil_run", run_id,
                   {**details, "org_id": org_id})
    if connection.execute(text("SELECT 1 FROM orgs WHERE id = :o"), {"o": org_id}).first() is None:
        return
    fields = dict(target_type="vigil_run", target_id=run_id, scope=f"org:{org_id}",
                  details={**details, "project_id": project_id})
    if auth is not None:
        event = audit.SecurityEvent.from_context(auth, EVENT, audit.Outcome.SUCCESS, **fields)
    else:
        event = audit.SecurityEvent(org_id=str(org_id), event_type=EVENT,
                                    outcome=audit.Outcome.SUCCESS, actor_kind="system",
                                    **{**fields, "details": {**fields["details"], "actor": ACTOR}})
    audit.record(event, db=connection)


def sweep_orphans(engine: Any, settings: Any, *, now: Optional[datetime] = None,
                  store: Optional[VigilStore] = None) -> dict[str, Any]:
    """Delete run folders with no live index row whose newest file is older than the retention
    ceiling plus ORPHAN_MARGIN_DAYS (a rolled-back run, a project deleted while its folder could
    not be removed). Audited with reason `orphan`."""
    from datetime import timedelta

    from ...db import background
    from ..settings_store import RETENTION_HARD_MAX_DAYS

    when = now or datetime.now(timezone.utc)
    cutoff = (when - timedelta(days=RETENTION_HARD_MAX_DAYS + ORPHAN_MARGIN_DAYS)).timestamp()
    out: dict[str, Any] = {"deleted": [], "files": 0, "skipped": []}
    try:
        chosen = store or store_from_settings(settings)
        folders = [(p, t) for p, t in chosen.folders() if t < cutoff]
    except StoreError as error:
        out["skipped"].append({"run_id": None, "reason": str(error)[:200]})
        return out
    with background():
        for prefix, _newest in folders:
            uri = chosen.uri(prefix)
            org_id, task_id, _period, run_id = prefix.split("/")
            try:
                with engine.begin() as c:
                    c.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                              {"k": f"vigil.folder:{uri}"})
                    live = c.execute(text(
                        "SELECT 1 FROM vigil_runs WHERE store_uri = :u AND deleted_at IS NULL"),
                        {"u": uri}).first()
                    if live is not None:
                        continue
                    removed = chosen.delete_folder(prefix)
                    if removed:
                        audit_deletion(c, org_id=org_id, project_id=None, run_id=run_id,
                                       folder=uri, task_id=task_id, file_count=None,
                                       files_deleted=removed, size=None, checksum=None,
                                       reason="orphan", when=when)
                if removed:
                    out["deleted"].append(run_id)
                    out["files"] += removed
            except StoreError as error:
                out["skipped"].append({"run_id": run_id, "reason": str(error)[:200]})
                _log.warning("vigil retention: orphan folder %s not deleted: %s", uri, error)
    return out


#: How often the leased pass closes ended runs when retention sweeping itself is off.
CLOSE_ONLY_MINUTES = 10


def tick(engine: Any, settings: Any, *, lease_s: float,
         store: Optional[VigilStore] = None, sweep_files: bool = True
         ) -> Optional[dict[str, Any]]:
    """One pass: sweep when this process holds the retention lease (and sweeping is on), then
    close the index rows of runs whose workflow ended. None when another process holds it."""
    from ...services.api_processes import holds

    if not holds(engine, LEASE, ttl_seconds=lease_s):
        return None
    out = sweep(engine, settings, store=store) if sweep_files else {"swept": False}
    # Under the same lease (S4): close the runs whose workflow ended without finishing them,
    # so no GET has to write (vigil.tasks.reconcile_all).
    try:
        from ..tasks import reconcile_all

        closed = reconcile_all(engine, settings)
        if isinstance(out, dict):
            out["runs_closed"] = closed
    except Exception:  # noqa: BLE001 — the next pass tries again
        _log.warning("vigil: closing ended runs failed", exc_info=True)
    # ...and settle the health-skill jobs left without an outcome (an ended run is finished; one
    # stale for hours is failed with why), so no GET writes (#550 review).
    try:
        from ..skills import sweep_all_stale

        failed = sweep_all_stale(engine)
        if isinstance(out, dict):
            out["skill_jobs_failed"] = failed
    except Exception:  # noqa: BLE001 — the next pass tries again
        _log.warning("vigil: sweeping stale skill jobs failed", exc_info=True)
    # ...and keep Vigil's agents able to run with no setup (v1.5.3, vigil/access.py): their
    # Passports on their preset (an upgrade moves `baseline` to `vigil`) and every Operations MCP
    # server granted, never re-adding one a person took off.
    try:
        from ..access import sync_all

        granted = sync_all(engine)
        if isinstance(out, dict):
            out["vigil_access_grants"] = granted
    except Exception:  # noqa: BLE001 — the next pass tries again
        _log.warning("vigil: keeping the agents' access up to date failed", exc_info=True)
    return out


def start(engine: Any, settings: Any) -> bool:
    """The sweeper: one daemon thread per API process, every BOSS_VIGIL_RETENTION_MINUTES
    (default 60; 0 = no file sweeping, but ended runs are still closed every 10 minutes); the
    lease makes one process do it."""
    minutes = int(getattr(settings, "vigil_retention_minutes", 60) or 0)
    if _STARTED.is_set():
        return False
    _STARTED.set()
    # Retention off (0) still closes ended runs' index rows, every CLOSE_ONLY_MINUTES.
    sweep_files = minutes > 0
    pause = max(60, (minutes if sweep_files else CLOSE_ONLY_MINUTES) * 60)

    def loop() -> None:
        time.sleep(90)  # let the API finish booting first
        while True:
            try:
                tick(engine, settings, lease_s=pause * 3, sweep_files=sweep_files)
            except Exception:  # noqa: BLE001 — the loop must outlive one bad pass
                _log.warning("vigil retention pass failed", exc_info=True)
            time.sleep(pause)

    threading.Thread(target=loop, name="boss-vigil-retention", daemon=True).start()
    return True
