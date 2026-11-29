"""Who may read a run's sealed content, and the audit of every read (BOSSAPP-1522 part 2,
docs/design/RUN_DATA_ENCRYPTION.md §13).

Seeing a run — its status, timings, costs and metadata — is the run's own read permission
(`code_task:read`, `workflow_run:read`). Opening what it PRODUCED, sealed at rest (a build's
files and diff, step outputs, run inputs, trace payloads), is `run_content:read`: Owner, Admin
and Operator, not Viewer, Auditor or a read-only key. Transcripts and the run brief are not
sealed in this version (operator decision 2026-11-29) and are not gated here.

Every decrypting read is audited as `run_data.decrypted` in the security stream: actor, scope,
table and column, never the content. One event per (actor, scope, column) per COALESCE_S, with
the count, so a page that opens two hundred values writes one row, not two hundred. A run's own
work (the worker opening its run's files to resume) is a SYSTEM read: audited once per job by
the caller with `system=True`, and needs no permission.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Optional

PERMISSION = "run_content:read"

#: The future switch for transcripts and the run brief (design §2, §5.3). OFF in this version, by
#: the operator's decision of 2026-11-29: encryption must not break search of the logs across
#: runs. Turning it on would seal agent_turns.content and the brief and disable search inside them
#: across runs; that path is a documented follow-up, so setting it today changes nothing but a
#: warning at boot.
TRANSCRIPTS_ENV = "BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS"
COALESCE_S = 600.0
#: The coalescing window's memory: bounded, oldest out first.
COALESCE_MAX = 2048

_seen: "OrderedDict[tuple[str, str, str, str], float]" = OrderedDict()
_seen_lock = threading.Lock()


def transcripts_encrypted(environ: Optional[dict] = None) -> bool:
    """Always False in this version (see TRANSCRIPTS_ENV). Asked on, it warns once and stays off."""
    import logging
    import os

    env = os.environ if environ is None else environ
    if (env.get(TRANSCRIPTS_ENV) or "").strip().lower() in ("1", "on", "true", "yes"):
        global _warned
        if not _warned:
            _warned = True
            logging.getLogger(__name__).warning(
                "[run-data] %s is set, but sealing transcripts and briefs is not available in this "
                "version: they stay plaintext so search across runs keeps working", TRANSCRIPTS_ENV)
    return False


_warned = False


def may_read(ctx: Any, project_id: str, *, db: Any = None) -> bool:
    """Whether this caller may open a run's sealed content in `project_id`."""
    from . import authz
    from .scope import ResolvedScope

    scope = ResolvedScope.in_project(ctx.principal.org_id, project_id)
    return bool(authz.check(ctx, PERMISSION, scope, db=db).allowed)


def caller_may_read(db: Any, project_id: str) -> tuple[bool, str]:
    """(allowed, actor id) for the request or run this code serves. No verified caller (a legacy
    path with identity off) is allowed, as the route's own permit already decided. In shadow mode
    a deny is recorded by authz.check and not enforced, like every other permission."""
    from . import lineage

    ctx = lineage.current_context()
    if ctx is None:
        return True, "unauthenticated"
    actor = str(getattr(ctx.principal, "id", "") or "unknown")
    if may_read(ctx, project_id, db=db):
        return True, actor
    try:
        from ..config import get_settings

        if str(get_settings().authz_mode or "").strip().lower() == "shadow":
            return True, actor
    except Exception:  # noqa: BLE001 — no settings: enforce
        pass
    return False, actor


def _org_of(db: Any, project_id: str) -> Optional[str]:
    from sqlalchemy import text

    return db.execute(text("SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                           "WHERE p.id = :p"), {"p": project_id}).scalar()


def record_read(db: Any, *, actor_principal_id: str, scope_kind: str, scope_id: str, project_id: str,
                table: str, column: str, count: int = 1, system: bool = False,
                actor_kind: Optional[str] = None) -> bool:
    """Audit one decrypting read (coalesced). Returns whether an event was written now. Written in
    the caller's transaction: a read whose audit cannot be written fails with it (D22). Raises
    RunDataKeyError("audit_unavailable") when the project has no org to audit in: the caller
    must then not show the content (fail closed)."""
    from . import audit

    key = (actor_principal_id, f"{scope_kind}:{scope_id}", table, column)
    now = time.monotonic()
    with _seen_lock:
        last = _seen.get(key)
        if last is not None and now - last < COALESCE_S:
            return False
    org = _org_of(db, project_id)
    if not org:
        # FAIL CLOSED: a read that cannot be audited is not a read.
        from .run_data_keys import RunDataKeyError

        raise RunDataKeyError("audit_unavailable")
    audit.record(audit.SecurityEvent(
        org_id=org, event_type="run_data.decrypted", outcome=audit.Outcome.SUCCESS,
        actor_principal_id=actor_principal_id, actor_kind=actor_kind or ("system" if system else None),
        target_type=scope_kind, target_id=scope_id, scope=f"project:{project_id}",
        details={"table": table, "column": column, "count": int(count), "system": bool(system),
                 "coalesced_seconds": int(COALESCE_S)}), db=db)
    with _seen_lock:            # marked only once the event is in the caller's transaction
        _seen[key] = now
        _seen.move_to_end(key)
        while len(_seen) > COALESCE_MAX:
            _seen.popitem(last=False)
    return True


def forget() -> None:
    """Tests only: start a fresh coalescing window."""
    with _seen_lock:
        _seen.clear()


__all__ = ["COALESCE_S", "PERMISSION", "TRANSCRIPTS_ENV", "caller_may_read", "forget", "may_read", "record_read",
           "transcripts_encrypted"]
