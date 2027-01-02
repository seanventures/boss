"""A REPAIR BOSS STARTED FOR AN UNMERGED CHANGE ENDS WHEN THAT CHANGE IS MERGED.

THE CASE (laptop first-run recording, 2027-01-02). Idea Wall's first build opened PR #1 and its
preview failed, so BOSS started a fix build ("· retry 1", crun_6725a16a). It queued behind the
one build slot. The person then merged #1 as it was. The fix build stayed queued, then held the
only slot while three requested builds waited, and the workflow read "Build · failed / BOSS is
fixing it" for a change that was merged and working. Word of the Day did the same ("· retry 2",
crun_a4bbaefb, started 90 s before its #1 merged, kept building afterwards). Three were
cancelled by hand.

THE RULE. An attempt BOSS itself starts (retry_code_task(automatic=True)) while the lineage's
change is still unmerged is marked `moot_on_merge`. When a merge is recorded on the lineage
(pr_merge.record), every live attempt of that lineage carrying the mark, that the merge does not
hold, is stopped through the one Stop path (code_task_service.cancel_run) and marked
`cancelled_moot_by_merge` with the merged sha. A person's own attempt is never stopped here:
what they asked for after, or beside, the merge is theirs. A workflow step waiting on an attempt
stopped this way follows the merged attempt instead (MERGED_RUN;
workflow_capability_runner.resume_awaited): the change landing, not a failure.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

#: finalize_ctx key: BOSS started this attempt to repair a change that was not merged yet.
MARK = "moot_on_merge"
#: finalize_ctx key on an attempt stopped because its change merged: the merged sha.
CANCELLED = "cancelled_moot_by_merge"
#: finalize_ctx key on that attempt: the attempt whose merge stopped it (a step follows it).
MERGED_RUN = "moot_merged_run_id"
#: The attempt's statuses that are still working (or waiting) on the lineage's branch.
_LIVE = ("running", "waiting_on_environment", "queued")


def mark(*, automatic: bool, recheck: bool, prev: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The finalize_ctx entry for a new attempt: {MARK: True} when BOSS starts it on a change
    that is not merged, else {}."""
    if not automatic or recheck:
        return {}
    from .pr_merge import recorded_sha

    return {} if recorded_sha(prev or {}) else {MARK: True}


def _ctx(finalize_ctx: Any) -> Mapping[str, Any]:
    if isinstance(finalize_ctx, str):
        try:
            finalize_ctx = json.loads(finalize_ctx)
        except ValueError:
            return {}
    return finalize_ctx if isinstance(finalize_ctx, Mapping) else {}


def was_cancelled_by_merge(finalize_ctx: Any) -> str:
    """The merged sha when this attempt was stopped because its change merged, else ""."""
    return str(_ctx(finalize_ctx).get(CANCELLED) or "").strip()


def merged_run_of(finalize_ctx: Any) -> str:
    """The merged attempt that stopped this one, "" when it was not stopped by a merge."""
    ctx = _ctx(finalize_ctx)
    return str(ctx.get(MERGED_RUN) or "").strip() if ctx.get(CANCELLED) else ""


def words(ref: str = "") -> str:
    """What the stopped attempt and the step waiting on it say."""
    change = ref or "Its change"
    return (f"{change} was merged, so this repair BOSS started before the merge was no longer "
            "needed and was stopped.")


def stop_moot_attempts(connection: Any, run_id: str, sha: str) -> list[str]:
    """A merge `sha` was recorded on attempt `run_id`: stop every live attempt of its lineage
    that BOSS started before the merge (MARK) and the merge does not hold. Returns the ids
    stopped. Never raises: a merge is recorded whatever this does."""
    if not run_id or not sha or not hasattr(connection, "begin_nested"):
        return []
    try:
        with connection.begin_nested():
            row = connection.execute(text(
                "SELECT project_id, pull_request_url, pull_request_number, "
                "COALESCE(finalize_ctx->>'root_run_id', id) AS root "
                "FROM code_task_runs WHERE id = :i"), {"i": run_id}).mappings().first()
            if not row:
                return []
            live = connection.execute(text(
                "SELECT id, project_id, pull_request_url, finalize_ctx, decision_id "
                "FROM code_task_runs WHERE project_id = :p AND id <> :i "
                "AND (id = :r OR finalize_ctx->>'root_run_id' = :r) "
                "AND status = ANY(:live) AND finalize_ctx->>:mark = 'true'"),
                {"p": row["project_id"], "i": run_id, "r": row["root"], "live": list(_LIVE),
                 "mark": MARK}).mappings().all()
    except Exception:  # noqa: BLE001 — unread: nothing is stopped
        log.debug("moot attempts of %s unread", run_id, exc_info=True)
        return []
    from . import pr_merge
    from .code_task_service import CancelRefused, cancel_run
    from .repo_links import change_ref

    ref = ""
    try:
        ref = (change_ref(row["pull_request_url"], row["pull_request_number"])
               if row["pull_request_url"] else "")
    except Exception:  # noqa: BLE001 — words only
        ref = ""
    merge = {"merged_sha": sha, "pull_request_url": row["pull_request_url"] or ""}
    stopped: list[str] = []
    for attempt in live:
        if pr_merge.covers(dict(attempt), merge):
            continue                      # the merge holds this attempt's own work
        attempt_id = str(attempt["id"])
        try:
            with connection.begin_nested():
                connection.execute(text(
                    "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, "
                    "'{}'::jsonb) || jsonb_build_object(CAST(:k AS TEXT), CAST(:s AS TEXT), "
                    "CAST(:mk AS TEXT), CAST(:m AS TEXT)) WHERE id = :i"),
                    {"i": attempt_id, "k": CANCELLED, "s": sha, "mk": MERGED_RUN, "m": run_id})
                cancel_run(connection, attempt_id, str(attempt["project_id"]), actor="boss",
                           reason=words(ref))
            stopped.append(attempt_id)
        except CancelRefused:
            continue                      # already ending: nothing to stop
        except Exception:  # noqa: BLE001 — one attempt never blocks the others
            log.warning("moot attempt %s not stopped after merge of %s", attempt_id, run_id,
                        exc_info=True)
    if stopped:
        from .core import emit_event

        emit_event(connection, str(row["project_id"]), "code_task.moot_attempts_stopped",
                   "boss", "code_task_run", run_id,
                   {"merged_sha": sha, "stopped": stopped})
    return stopped


__all__ = ["CANCELLED", "MARK", "MERGED_RUN", "mark", "merged_run_of", "stop_moot_attempts", "was_cancelled_by_merge",
           "words"]
