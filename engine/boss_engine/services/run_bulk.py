"""Bulk stop, run-again and purge of workflow runs, by filter (BOSSAPP-1519).

Cancelling or removing runs was one at a time: forty runs left by a broken template were forty
Stops and forty Removes, each with its own confirm dialog. This acts on every run a filter
(services/run_tags.RunFilter) selects in ONE project, in three steps the console and `boss runs`
share:

1. PLAN (`plan`): which runs match, which of them the action applies to and why the rest are
   left out — the same per-run decision the run's own buttons come from
   (workflow_run_actions.decide), so a bulk action can never do what the single button refuses.
2. CONFIRM: the caller sends back the plan's `selection`, a digest of exactly which runs it
   showed. If the runs selected now are not those (a run finished, one was untagged and another
   tagged), nothing is done and the caller is shown the new plan instead.
3. ACT: each run goes through the one operation that exists for it (`cancel_run`, `delete_run`),
   in its own savepoint, so one refusal never undoes the rest and every guard those enforce
   still holds.

BOUNDED: at most MAX_BATCH runs per call (MAX_RERUN for run-again, which starts paid work); the
plan says when more match, and the caller repeats. A purge or stop needs a filter that narrows
something — "every run" is never one click — and a purge needs a reason.

A PURGE IS RECORDED in the organisation's hash-chained security log (identity/audit.py), as
`workflow_run.purged` with the ids, counts, filter, reason and who, appended at the commit of the
transaction that deleted them: kept or rolled back with the deletes, never one without the other.
Runs tagged `hold` are never purged (the hold guard); there is no other retention rule on runs.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from typing import Any, Optional

from sqlalchemy.engine import Connection

from .run_tags import RunFilter, matching_ids, tags_of

logger = logging.getLogger(__name__)

MAX_BATCH = 100
#: Run-again starts paid work for every run it selects: a smaller batch.
MAX_RERUN = 20
#: A run carrying this tag (any value) is never purged: a hold is removed on purpose first.
HOLD_TAG = "hold"
#: How many left-out runs a plan names (with why); the count covers all of them.
SHOWN_REFUSALS = 20
#: How a sentence says each action was done to a run.
_DONE_WORD = {"cancel": "stopped", "rerun": "run again", "purge": "purged"}
#: Pages of refused runs a plan reads past before it stops looking (each page is one batch).
MAX_PAGES = 5

#: Each bulk action, the run action that decides it, and the run states it can apply to (so a
#: batch is not spent on runs the action could never touch).
ACTIONS: dict[str, tuple[str, frozenset[str]]] = {}


def _actions() -> dict[str, tuple[str, frozenset[str]]]:
    if not ACTIONS:
        from .workflow_run_actions import (
            ACTIVE_RUN_STATES, CLOSED_RUN_STATES, FINISHED_RUN_STATES, STOPPED_RUN_STATES)

        ACTIONS.update({
            "cancel": ("stop", ACTIVE_RUN_STATES | STOPPED_RUN_STATES),
            "rerun": ("rerun", CLOSED_RUN_STATES),
            "purge": ("remove", FINISHED_RUN_STATES),
        })
    return ACTIONS


class BulkRefused(ValueError):
    """The request itself is refused (no filter, no reason, unknown action)."""


class SelectionChanged(ValueError):
    """The runs the plan selects now are not the ones the caller confirmed. `plan` is the plan
    now, with its own `selection` to confirm instead."""

    def __init__(self, plan: dict[str, Any]):
        super().__init__(
            f"The selection changed since it was shown: {plan['count']} run(s) now, and not "
            "the same ones you confirmed. Nothing was done; check the new list and confirm again.")
        self.plan = plan


def selection_of(run_ids: list[str]) -> str:
    """THE CONFIRMATION: a digest of exactly which runs a plan would act on. A count alone let
    a purge confirmed for A and B delete B and C after A was untagged and C tagged — same
    count, different runs — and at the batch cap every count is the cap."""
    return hashlib.sha256("\n".join(sorted(run_ids)).encode()).hexdigest()[:32]


def batch_limit(action: str, limit: Optional[int] = None) -> int:
    cap = MAX_RERUN if action == "rerun" else MAX_BATCH
    return max(1, min(cap, int(limit or cap)))


def plan(connection: Connection, project_id: str, f: RunFilter, action: str, *,
         limit: Optional[int] = None) -> dict[str, Any]:
    """What `action` would do to the runs `f` selects in this project, without doing it.

    `matched` counts every run the filter selects; `count` is how many this call would act on
    (`run_ids`), at most `limit`; `remaining` is how many more a repeat would reach; `refused`
    names up to SHOWN_REFUSALS of the rest, each with the sentence its own button would show."""
    from .workflow_run_actions import ENABLED, decide, load_runs

    if action not in _actions():
        raise BulkRefused(f"unknown bulk action {action!r}; one of {', '.join(sorted(_actions()))}")
    if f.is_empty() and action in ("cancel", "purge"):
        raise BulkRefused("Name what to act on: a tag, a status, a workflow or selected runs. "
                          "A bulk stop or purge of every run is not offered.")
    key, states = _actions()[action]
    cap = batch_limit(action, limit)
    _all, matched = matching_ids(connection, project_id, f, cap=0)
    applicable = sorted(set(f.statuses) & states) if f.statuses else sorted(states)
    candidates = replace(f, statuses=applicable)
    eligible: list[str] = []
    refused: list[dict[str, str]] = []
    refused_count = 0
    # Read in pages of the cap until it is full or the matches run out: a run the action
    # refuses (a removal while a branch still works) must not use up the batch.
    seen = 0
    total_candidates = None
    # Statuses asked for that the action never applies to leave nothing to consider — not an
    # empty status list, which would mean every status.
    for _page in range(MAX_PAGES if applicable else 0):
        if len(eligible) >= cap:
            break
        ids, total_candidates = matching_ids(connection, project_id, candidates, cap=seen + cap)
        page = ids[seen:]
        if not page:
            break
        seen += len(page)
        loaded = load_runs(connection, project_id, page)
        holds = _holds(connection, project_id, page) if action == "purge" else {}
        for run_id in page:
            if run_id in holds:
                refused_count += 1
                if len(refused) < SHOWN_REFUSALS:
                    refused.append({"id": run_id, "reason": f"it is on hold ({HOLD_TAG}="
                                    f"{holds[run_id]}); remove the {HOLD_TAG} tag to purge it"})
                continue
            run, steps = loaded.get(run_id, (None, None))
            verdict = decide(run, steps, {}, key) if run is not None else None
            if verdict is not None and verdict["state"] == ENABLED and len(eligible) < cap:
                eligible.append(run_id)
            elif verdict is not None and verdict["state"] != ENABLED:
                refused_count += 1
                if len(refused) < SHOWN_REFUSALS:
                    refused.append({"id": run_id, "reason": str(verdict["reason"])})
    total_candidates = int(total_candidates or 0)
    # Runs the filter matched in states this action never applies to (a purge of a running run).
    out_of_state = matched - total_candidates
    return {
        "action": action, "project_id": project_id, "filter": f.public(),
        "matched": matched, "count": len(eligible), "run_ids": eligible, "limit": cap,
        "selection": selection_of(eligible),
        "remaining": max(0, total_candidates - refused_count - len(eligible)),
        "refused_count": refused_count + out_of_state,
        "refused": refused,
        **({"not_applicable": {"count": out_of_state,
                               "reason": (f"only {', '.join(applicable)} runs can be "
                                          f"{_DONE_WORD[action]}")
                               if applicable else
                               f"none of the statuses asked for can be {_DONE_WORD[action]}"}}
           if out_of_state else {}),
    }


def _holds(connection: Connection, project_id: str, run_ids: list[str]) -> dict[str, str]:
    from sqlalchemy import text

    rows = connection.execute(
        text("SELECT id, tags FROM workflow_runs WHERE project_id = :p AND id = ANY(:ids) "
             "AND tags ? :hold"),
        {"p": project_id, "ids": run_ids, "hold": HOLD_TAG},
    ).all()
    return {row[0]: tags_of(row[1]).get(HOLD_TAG, "") for row in rows}


def confirmed(connection: Connection, project_id: str, f: RunFilter, action: str,
              selection: Optional[str], limit: Optional[int]) -> dict[str, Any]:
    """The plan now, if it selects exactly the runs the caller confirmed (`selection`, from the
    preview); else SelectionChanged carrying the new plan."""
    if not selection:
        raise BulkRefused("Confirm first: send `selection` from the preview, which names exactly "
                          "the runs it showed.")
    current = plan(connection, project_id, f, action, limit=limit)
    if str(selection) != current["selection"]:
        raise SelectionChanged(current)
    return current


def _each(connection: Connection, run_ids: list[str], fn) -> tuple[list[str], list[dict]]:
    from .workflows import WorkflowError

    done: list[str] = []
    refused: list[dict[str, str]] = []
    for run_id in run_ids:
        try:
            with connection.begin_nested():
                fn(run_id)
            done.append(run_id)
        except WorkflowError as error:
            refused.append({"id": run_id, "reason": str(error)})
    return done, refused


def cancel(connection: Connection, project_id: str, f: RunFilter, *, actor: str,
           reason: str, selection: Optional[str], limit: Optional[int] = None) -> dict[str, Any]:
    """Stop every run the confirmed plan names — each through `cancel_run`, which stops the
    work it started too, not only the bookkeeping."""
    from .workflows import cancel_run

    current = confirmed(connection, project_id, f, "cancel", selection, limit)
    why = (reason or "").strip() or "stopped in bulk"
    done, refused = _each(connection, current["run_ids"], lambda run_id: cancel_run(
        connection, project_id, run_id, actor, reason=why[:500]))
    return {"action": "cancel", "cancelled": done, "count": len(done), "refused": refused,
            "remaining": current["remaining"], "filter": current["filter"]}


def purge(connection: Connection, project_id: str, f: RunFilter, *, actor: str, reason: str,
          selection: Optional[str], auth: Any = None,
          limit: Optional[int] = None) -> dict[str, Any]:
    """Delete every run the confirmed plan names (`delete_run`, its guards intact), and record
    the purge in the org's security log at this transaction's commit."""
    from sqlalchemy import text

    from .workflows import WorkflowConflictError, delete_run

    why = (reason or "").strip()
    if len(why) < 3:
        raise BulkRefused("Say why these runs are being purged: it is kept in the audit log.")
    # The organisation the record goes to, BEFORE anything is deleted: a purge that cannot be
    # recorded does not happen.
    org_id = _org_for_audit(connection, project_id)
    current = confirmed(connection, project_id, f, "purge", selection, limit)

    def _delete(run_id: str) -> None:
        # THE HOLD, AGAIN, UNDER THE ROW LOCK: one placed after the preview stops the delete.
        tags = connection.execute(
            text("SELECT tags FROM workflow_runs WHERE id = :id AND project_id = :p FOR UPDATE"),
            {"id": run_id, "p": project_id}).scalar()
        held = tags_of(tags).get(HOLD_TAG)
        if held is not None:
            raise WorkflowConflictError(
                f"it is on hold ({HOLD_TAG}={held}); remove the {HOLD_TAG} tag to purge it")
        delete_run(connection, project_id, run_id, actor)

    done, refused = _each(connection, current["run_ids"], _delete)
    if done:
        _audit(connection, project_id, org_id, auth=auth, details={
            "run_ids": done, "deleted": len(done), "refused": len(refused),
            "matched": current["matched"], "filter": current["filter"], "reason": why[:500],
            "actor": actor,
        })
    return {"action": "purge", "deleted": done, "count": len(done), "refused": refused,
            "remaining": current["remaining"], "filter": current["filter"], "audited": bool(done)}


def _org_for_audit(connection: Connection, project_id: str) -> str:
    """The PROJECT's organisation — the chain its runs belong to, whoever purges them. Never the
    caller's: a record on another org's chain is a record nobody auditing this project reads."""
    from ..multirepo.common import org_of_project

    org_id = org_of_project(connection, project_id)
    if not org_id:
        raise BulkRefused("This project belongs to no organisation, so a purge could not be "
                          "recorded in its audit log. Nothing was deleted.")
    return str(org_id)


def _audit(connection: Connection, project_id: str, org_id: str, *, auth: Any,
           details: dict[str, Any]) -> None:
    """`workflow_run.purged` on the project's org chain, appended right before COMMIT (so the
    org's chain lock is held for the instant of the commit, not the whole purge) and in the same
    transaction as the deletes."""
    from .. import db as _db
    from ..identity import audit
    from ..identity.permissions_gen import P

    fields = dict(target_type="project", target_id=project_id,
                  permission=P.WORKFLOW_RUN_DELETE.value, scope=f"project:{project_id}",
                  details=details)
    if auth is not None:
        event = replace(audit.SecurityEvent.from_context(auth, "workflow_run.purged",
                                                         audit.Outcome.SUCCESS, **fields),
                        org_id=str(org_id))
    else:
        event = audit.SecurityEvent(org_id=str(org_id), event_type="workflow_run.purged",
                                    outcome=audit.Outcome.SUCCESS, **fields)
    # Checked now, so a refused event fails the purge here rather than at COMMIT.
    audit.prepare(event)
    _db.at_commit(connection, lambda conn: audit.record(event, db=conn))


__all__ = ["HOLD_TAG", "MAX_BATCH", "MAX_RERUN", "BulkRefused", "SelectionChanged",
           "batch_limit", "cancel", "confirmed", "plan", "purge", "selection_of"]
