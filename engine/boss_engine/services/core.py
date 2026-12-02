from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union
from uuid import uuid4

from ..config import Settings
from ..ports import sql


DATA_BOUNDARIES = {"public", "internal", "confidential", "restricted", "local-only"}
logger = logging.getLogger(__name__)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def stable_dedupe_key(kind: str, *parts: Any) -> str:
    """A dedupe key derived from WHAT the work is, so a repeat actually collides.

    `tasks.dedupe_key` is checked before every INSERT and the check works. Seven call sites
    passed `make_id(...)` — a fresh random id — so the value could never match an earlier row
    and the whole mechanism silently did nothing. Clicking "Send to PRD meeting" twice made two
    meetings, two tasks and two code tasks from one outcome.

    A dedupe key is an IDENTITY, not an id. It must be a pure function of the inputs that make
    two requests "the same request": the discovery run and the outcome index, or the directive
    text. Anything freshly generated is by construction unique and therefore useless here.

    Long or unstable parts are hashed so the key stays bounded and a directive's whitespace
    does not create a second identity.
    """
    import hashlib

    material = "\u241f".join(str(p or "").strip() for p in parts)
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"{kind}:{digest}"


def make_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:20]}"


def json_hash(payload: Union[dict, list, str]) -> str:
    normalized = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()


def normalize_data_boundary(value: Optional[str] = None) -> str:
    boundary = (value or "internal").strip().lower()
    if boundary not in DATA_BOUNDARIES:
        raise ValueError(
            "data_boundary must be one of: "
            + ", ".join(sorted(DATA_BOUNDARIES))
        )
    return boundary


def emit_event(
    connection: Any,
    project_id: str,
    event_type: str,
    actor: str,
    entity_type: str,
    entity_id: str,
    data: dict,
) -> str:
    """Emit through the configured edition sink, with Postgres compatibility."""

    from ..ports import get_engine_ports
    from .build_services import scrub

    data = scrub(data)       # a run's build-service password is never an event's content

    ports = get_engine_ports()
    if ports is not None:
        event_id = ports.events.emit(
            connection,
            project_id,
            event_type,
            actor,
            entity_type,
            entity_id,
            data,
        )
    else:
        event_id = _emit_event_postgres(
            connection,
            project_id,
            event_type,
            actor,
            entity_type,
            entity_id,
            data,
        )
    _after_event(connection, event_type, entity_type, entity_id, data)
    _wakeup_event_hook(connection, project_id, event_type, entity_type, entity_id, data)
    _ticket_sync_hook(connection, project_id, event_id, event_type, entity_type, entity_id, data)
    return event_id


#: Event prefixes that can wake an active monitor early (BOSSAPP-777): status changes on a
#: watched run, step, code task, self-fix, or Shepherd escalation. Never re-entered on wakeup.*.
_WAKEUP_EVENT_PREFIXES = (
    "workflow.run_",
    "workflow.step_",
    "code_task.",
    "self_fix.",
    "shepherd.",
)
_WAKEUP_SKIP_EVENTS = frozenset({
    "code_task.build_profile",
    "code_task.swallowed_error",
    "code_task.quiet",
})


def _wakeup_event_hook(
    connection: Any,
    project_id: str,
    event_type: str,
    entity_type: str,
    entity_id: str,
    data: dict,
) -> None:
    """Wake active monitors early when a watched run/step/code_task/self_fix changes or escalates."""
    if not event_type or event_type.startswith("wakeup."):
        return
    if event_type in _WAKEUP_SKIP_EVENTS or not event_type.startswith(_WAKEUP_EVENT_PREFIXES):
        return
    if not project_id or connection is None:
        return
    candidates: list[str] = []
    for raw in (
        entity_id,
        (data or {}).get("run_id"),
        (data or {}).get("task_ref"),
        (data or {}).get("self_fix_id"),
        (data or {}).get("workflow_run_id"),
        (data or {}).get("code_task_run_id"),
        (data or {}).get("escalation_id"),
    ):
        val = str(raw or "").strip()
        if val and val not in candidates:
            candidates.append(val)
    if not candidates:
        return
    nested = None
    try:
        from . import agent_wakeups

        if hasattr(connection, "begin_nested"):
            nested = connection.begin_nested()
        for cid in candidates:
            agent_wakeups.wake_early_for_entity(
                connection,
                project_id=project_id,
                entity_id=cid,
                reason=f"event {event_type} on {entity_type}:{cid}",
                event_type=event_type,
            )
        if nested is not None:
            nested.commit()
    except Exception as error:  # noqa: BLE001 — never fail the event write
        if nested is not None:
            from ..db import release_failed_savepoint

            release_failed_savepoint(nested, error, connection=connection)


#: The event families a ticket write-back can follow (services/ticket_sync.HOOKED_EVENTS is
#: the exact list); checked first so every other event costs one string comparison.
_TICKET_SYNC_PREFIXES = ("workflow.", "code_task.", "software_factory.", "deployment.")


def _ticket_sync_hook(connection: Any, project_id: str, event_id: str, event_type: str,
                      entity_type: str, entity_id: str, data: dict) -> None:
    """A run started from a ticket mirrors its lifecycle onto that ticket (BOSSAPP-1047 B2).
    Queued here and sent after the writer's transaction commits; never raising."""
    if not event_type.startswith(_TICKET_SYNC_PREFIXES):
        return
    try:
        from .ticket_sync import notify

        notify(connection, project_id, event_id, event_type, entity_type, entity_id, data)
    except Exception:  # noqa: BLE001 — a ticket system never undoes or fails what it follows
        logger.warning("ticket sync hook failed for %s", event_type, exc_info=True)


def _last_event_data(connection: Any, project_id: str, event_type: str) -> Any:
    """This project's latest event of a type, or None — inside a savepoint, so a store that
    cannot answer never aborts the caller's transaction."""
    nested = None
    try:
        if hasattr(connection, "begin_nested"):
            nested = connection.begin_nested()
        row = connection.execute(
            sql("SELECT data FROM events WHERE project_id = :p AND event_type = :t "
                "ORDER BY created_at DESC LIMIT 1"),
            {"p": project_id, "t": event_type}).first()
        if nested is not None:
            nested.commit()
        return row[0] if row is not None else None
    except Exception as error:  # noqa: BLE001 — an unanswerable check never swallows the event
        if nested is not None:
            from ..db import release_failed_savepoint

            release_failed_savepoint(nested, error, connection=connection)
        return None


def emit_if_changed(
    connection: Any,
    project_id: str,
    event_type: str,
    actor: str,
    entity_type: str,
    entity_id: str,
    data: dict,
    *,
    compare: tuple[str, ...],
) -> Optional[str]:
    """Emit only when ``data``'s ``compare`` fields differ from this project's last event of the
    same type. Returns the new event id, or None when nothing changed.

    A sweep that reports the same state every two minutes is not news: on 2026-10-13 five
    metatron events were written 943 times each and captain.coordinated 2,191 times, almost all
    "nothing new", burying the events that did say something. The volatile parts of a payload (a
    receipt id, a tick id) are left out of ``compare``; the meaning is in it.

    A store that cannot answer the question (no SQL) emits, exactly as before.
    """
    wanted = {k: data.get(k) for k in compare}
    last = _last_event_data(connection, project_id, event_type)
    if isinstance(last, str):
        try:
            last = json.loads(last)
        except ValueError:
            last = None
    if isinstance(last, dict) and {k: last.get(k) for k in compare} == json.loads(
            json.dumps(wanted, default=str)):
        return None
    return emit_event(connection, project_id, event_type, actor, entity_type, entity_id, data)


#: Events that finish a unit of work, or change one that finished (scorecards._EVENT_UNITS and
#: its decision events). Checked before anything is imported: every other event costs a lookup.
_SCORECARD_PREFIXES = ("workflow.run_", "workflow.step_", "workflow.compensation_completed",
                       "code_task.", "meeting.completed", "discovery.", "decision.")


def _after_event(connection: Any, event_type: str, entity_type: str, entity_id: str,
                 data: dict) -> None:
    """A terminal event writes its unit's run scorecard (services/scorecards.py), in a
    savepoint, never raising: the scorecard never undoes or fails what it records."""
    if not event_type.startswith(_SCORECARD_PREFIXES):
        return
    if getattr(getattr(connection, "dialect", None), "name", "") != "postgresql":
        return
    try:
        from .scorecards import on_event

        on_event(connection, event_type, entity_type, entity_id, data or {})
    except Exception:  # noqa: BLE001
        logger.warning("scorecard hook failed for %s", event_type, exc_info=True)
    if entity_type == "code_task_run":
        # A BUILD THAT TURNED TERMINAL records its profile and scorecard now, whichever path
        # wrote the status (services/run_terminal.py) — not only when its runner returns.
        try:
            from .run_terminal import on_event as _on_terminal

            _on_terminal(connection, event_type, entity_type, entity_id)
        except Exception:  # noqa: BLE001
            logger.warning("terminal-run hook failed for %s", event_type, exc_info=True)


def has_event(connection: Any, entity_id: str, event_type: str) -> bool:
    """Has this event already been recorded for this entity?

    Exists so a step that must happen ONCE per entity can ask, without the caller reaching for
    SQL. The pipeline modules are held to the ports layer — `test_pipeline_hot_paths_have_no_
    direct_database_imports_or_text_calls` fails the build if they import sqlalchemy or call
    `text(` — and "have I done this already" is a legitimate question that had no home.

    Written for the deferred-findings follow-up, which was guarded against recursion and not
    against repetition: sixteen identical tasks, because the finalisation path can run more
    than once for the same run. The event the spawn already writes is the natural key.
    """
    row = connection.execute(
        sql("SELECT 1 FROM events WHERE entity_id = :e AND event_type = :k LIMIT 1"),
        {"e": entity_id, "k": event_type},
    ).first()
    return row is not None


def _queue_chat_cards(connection: Any, decision_id: str) -> None:
    """A new decision is queued to the project's two-way chat endpoints (BOSSAPP-834,
    services/chat_channels.on_decision_created) — in a savepoint, never raising: a chat channel
    never undoes or fails the decision it announces. Every decision.created passes through this
    writer (create_blocking_decision calls it directly, not emit_event)."""
    try:
        from .chat_channels import on_decision_created

        with connection.begin_nested():
            on_decision_created(connection, decision_id)
    except Exception:  # noqa: BLE001
        logger.warning("chat card queue failed for %s", decision_id, exc_info=True)


def _session_killed_for_idle(exc: BaseException) -> bool:
    """True when Postgres ended this session for idling inside a transaction.

    Matched on the driver class and sqlstate only. The wrapper's message quotes
    the INSERT parameters, and those can say anything.
    """
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if type(current).__name__ == "IdleInTransactionSessionTimeout":
            return True
        if getattr(current, "sqlstate", None) == "25P03":
            return True
        pending.append(getattr(current, "__cause__", None))
        pending.append(getattr(current, "__context__", None))
        orig = getattr(current, "orig", None)
        if isinstance(orig, BaseException):
            pending.append(orig)
    return False


def _end_killed_session(connection: Any) -> None:
    """Roll the dead transaction back and drop the connection Postgres closed."""
    try:
        connection.rollback()
    except Exception:  # noqa: BLE001 - the session is already gone
        logger.debug("rollback after idle-in-transaction timeout failed")
    invalidate = getattr(connection, "invalidate", None)
    if invalidate is None:
        return
    try:
        invalidate()
    except Exception:  # noqa: BLE001 - the caller still closes its own connection
        logger.debug("invalidate after idle-in-transaction timeout failed")


def _write_event(
    connection: Any,
    project_id: str,
    event_type: str,
    actor: str,
    entity_type: str,
    entity_id: str,
    data: dict,
) -> str:
    event_id = make_id("evt")
    is_pg = getattr(getattr(connection, "dialect", None), "name", "") == "postgresql"
    data_expr = "CAST(:data AS JSONB)" if is_pg else ":data"
    connection.execute(
        sql(
            f"""
            INSERT INTO events (
                id, project_id, event_type, actor, entity_type, entity_id,
                data, created_at
            )
            VALUES (
                :id, :project_id, :event_type, :actor, :entity_type, :entity_id,
                {data_expr}, clock_timestamp()
            )
            """
        ),
        {
            "id": event_id,
            "project_id": project_id,
            "event_type": event_type,
            "actor": actor,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "data": json.dumps(data),
        },
    )
    if event_type == "decision.created" and entity_type == "decision":
        _queue_chat_cards(connection, entity_id)
    try:
        # Imported lazily to keep the hot event writer source-compatible and to
        # avoid a module cycle through jobs.enqueue_job -> core.emit_event.
        from .event_dispatch import dispatch_event, is_dispatchable_event

        if not is_dispatchable_event(event_type):
            return event_id
        # Isolate dispatcher SQL in a savepoint.  A broken subscription or
        # enqueue must never poison the business transaction that wrote the
        # canonical event.
        with connection.begin_nested():
            dispatch_event(
                connection,
                event_id=event_id,
                project_id=project_id,
                event_type=event_type,
                actor=actor,
                entity_type=entity_type,
                entity_id=entity_id,
                data=data,
            )
    except Exception as exc:  # noqa: BLE001 - fail open for the canonical write
        logger.exception(
            "event_dispatch.failed",
            extra={
                "project_id": project_id,
                "event_id": event_id,
                "event_type": event_type,
                "entity_type": entity_type,
                "entity_id": entity_id,
            },
        )
        try:
            with connection.begin_nested():
                connection.execute(
                    sql(
                        """
                        INSERT INTO events (
                            id, project_id, event_type, actor,
                            entity_type, entity_id, data
                        )
                        VALUES (
                            :id, :project_id, 'job.dispatch_failed', 'system',
                            'event', :entity_id, CAST(:data AS JSONB)
                        )
                        """
                    ),
                    {
                        "id": make_id("evt"),
                        "project_id": project_id,
                        "entity_id": event_id,
                        "data": json.dumps(
                            {
                                "source_event_type": event_type,
                                "source_entity_type": entity_type,
                                "source_entity_id": entity_id,
                                "error": str(exc),
                            }
                        ),
                    },
                )
        except Exception:  # noqa: BLE001 - structured log is the last resort
            logger.exception(
                "event_dispatch.failure_event_write_failed",
                extra={
                    "project_id": project_id,
                    "event_id": event_id,
                    "event_type": event_type,
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                },
            )
    return event_id


def _emit_event_postgres(
    connection: Any,
    project_id: str,
    event_type: str,
    actor: str,
    entity_type: str,
    entity_id: str,
    data: dict,
) -> str:
    try:
        return _write_event(
            connection, project_id, event_type, actor,
            entity_type, entity_id, data)
    except Exception as exc:  # noqa: BLE001 - only an idle-killed session is recovered
        if not _session_killed_for_idle(exc):
            raise
        # The caller's transaction is already dead, so the insert never landed.
        # End it, then commit the event on a short transaction. A live transaction
        # still writes on the caller: the project row may not be committed yet.
        _end_killed_session(connection)
        engine = getattr(connection, "engine", None)
        if engine is None:
            raise
        logger.warning(
            "event insert recovered after idle-in-transaction timeout",
            extra={"project_id": project_id, "event_type": event_type})
        with engine.begin() as fresh:
            return _write_event(
                fresh, project_id, event_type, actor,
                entity_type, entity_id, data)


def record_policy_eval(
    connection: Any,
    project_id: str,
    boundary: str,
    decision: str,
    *,
    action: Optional[str] = None,
    reason: Optional[str] = None,
    detail: Optional[dict] = None,
) -> str:
    """Append a durable record of a policy evaluation at any enforcement boundary (spec §13:
    policy_eval_log). `decision` is allow | deny | defer. This is the audit trail behind
    'policy violation attempts (tracked and blocked)' and replay/'why did we do that'."""
    eval_id = make_id("pev")
    connection.execute(
        sql(
            """
            INSERT INTO policy_eval_log (id, project_id, boundary, action, decision, reason, detail)
            VALUES (:id, :p, :b, :a, :d, :r, CAST(:det AS JSONB))
            """
        ),
        {"id": eval_id, "p": project_id, "b": boundary, "a": action, "d": decision,
         "r": reason, "det": json.dumps(detail or {})},
    )
    return eval_id


def attach_decision_reason(recommendation: dict | None, reason: str | None) -> dict:
    """Copy the blocking reason onto the recommendation so inbox JSON can expose it.

    The decisions table has no reason column; create_blocking used to emit the
    string only on the decision.created event. Sealed validation and the CEO
    inbox need it on the card.
    """
    rec = dict(recommendation or {})
    text = str(reason or "").strip()
    if text:
        rec.setdefault("reason_code", text)
        rec.setdefault("reason", text)
    return rec


def decision_reason_from_payload(recommendation: dict | None, fallback: str | None = None) -> str | None:
    rec = recommendation if isinstance(recommendation, dict) else {}
    for key in ("reason_code", "reason"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    text = str(fallback or "").strip()
    return text or None


#: The answers a blocking decision was stored with before they followed its kind.
_DEFAULT_OPTIONS = [{"action": "approve", "label": "Approve and retry"},
                    {"action": "reject", "label": "Keep blocked"}]


def _offered_options(question: str, rec: Any, risk_tier: Any) -> list[dict[str, str]]:
    """THE STORED ANSWERS ARE THE OFFERED ONES (BOSSAPP-946): a merge question was stored with
    "Approve and retry / Keep blocked" whatever it was, and every reader of `options` (the API,
    MCP, an agent) saw a merge offered as a retry. They come from decision_actions — the list
    every surface draws its buttons from — falling back to the old pair only when it gives none."""
    try:
        from .decision_actions import allowed_actions

        acts = allowed_actions({"status": "pending", "question": question,
                                "recommendation": rec if isinstance(rec, dict) else {},
                                "risk_tier": risk_tier})
        out = [{"action": a["action"], "label": a["label"]} for a in acts
               if a.get("action") in ("approve", "reject")]
        return out or list(_DEFAULT_OPTIONS)
    except Exception:  # noqa: BLE001 — a decision is never refused for its button words
        return list(_DEFAULT_OPTIONS)


def create_blocking_decision(
    connection: Any,
    project_id: str,
    task_id: Optional[str],
    question: str,
    recommendation: dict,
    cost_summary: dict,
    reason: str,
    *,
    risk_tier: int = 2,
    default_action: str = "hold",
) -> str:
    """Create a hold-default decision through the configured edition sink."""

    from ..ports import get_engine_ports

    ports = get_engine_ports()
    if ports is not None:
        return ports.decisions.create_blocking(
            connection,
            project_id,
            task_id,
            question,
            recommendation,
            cost_summary,
            reason,
            risk_tier=risk_tier,
            default_action=default_action,
        )
    return _create_blocking_decision_postgres(
        connection,
        project_id,
        task_id,
        question,
        recommendation,
        cost_summary,
        reason,
        risk_tier=risk_tier,
        default_action=default_action,
    )


#: One cause's open card (_create_blocking_decision_postgres): everything but its head. Its
#: SUBJECT is part of the cause: "Merge community PR #9?" asks about o/a's PR and o/b's PR alike,
#: and the repository and number say which.
_SUBJECT_KEYS = ("pull_request_url", "github_repository", "github_pr_number", "repository",
                 "number")
_SAME_CAUSE_SQL = """
    project_id = :project_id
    AND question = :question
    AND status = 'pending'
    AND task_id IS NOT DISTINCT FROM :task_id
    AND recommendation->>'workflow_run_id' IS NOT DISTINCT FROM :gate_run
    AND (CAST(:gate_run AS TEXT) IS NULL
         OR recommendation->>'step_id' IS NOT DISTINCT FROM :gate_step)
    AND recommendation->>'deployment_run_id' IS NOT DISTINCT FROM :subject_run
    AND recommendation->>'interrupt_id' IS NOT DISTINCT FROM :interrupt
    AND recommendation->>'pull_request_url' IS NOT DISTINCT FROM :s_pull_request_url
    AND recommendation->>'github_repository' IS NOT DISTINCT FROM :s_github_repository
    AND recommendation->>'github_pr_number' IS NOT DISTINCT FROM :s_github_pr_number
    AND recommendation->>'repository' IS NOT DISTINCT FROM :s_repository
    AND recommendation->>'number' IS NOT DISTINCT FROM :s_number
    AND (CAST(:merge_review AS boolean) = false
         OR (recommendation->>'action' = 'review_pull_request'
             AND recommendation->>'pull_request_url' IS NOT DISTINCT FROM :pr_url
             AND recommendation->>'run_id' IS NOT DISTINCT FROM :review_run))
"""


def _create_blocking_decision_postgres(
    connection: Any,
    project_id: str,
    task_id: Optional[str],
    question: str,
    recommendation: dict,
    cost_summary: dict,
    reason: str,
    *,
    risk_tier: int = 2,
    default_action: str = "hold",
) -> str:
    # ONE OPEN DECISION PER CAUSE, not one per occurrence.
    #
    # Every escalation raised a brand-new row, so a run that failed the same way thirty times
    # put thirty identical items in the queue: "Model capacity exhausted…" x30 and "Missing
    # active reservation for PR proposal" x14, all unanswerable and all saying the same thing.
    # That is not a display bug -- they are distinct rows -- and it buries the decisions that
    # a person actually has to make underneath repeats of one they cannot act on anyway.
    #
    # A repeat is evidence the cause is ongoing, so it extends the deadline and counts the
    # occurrence on the decision already open. Approving or resolving it clears the cause; the
    # next occurrence after that legitimately opens a new one.
    #
    # A STEP'S GATE IS ITS RUN'S, NOT ITS WORDS'. A decision that gates a workflow step carries
    # the run and step it belongs to (run_decisions.open_step_decision), and they are part of the
    # cause: two runs of one workflow at the same Approval gate ask the same question, and
    # merging them handed both runs ONE card, so one Approve released both. A decision with no
    # run identity merges exactly as before (NULL IS NOT DISTINCT FROM NULL).
    rec_in = recommendation if isinstance(recommendation, dict) else {}
    gate_run = str(rec_in.get("workflow_run_id") or "").strip() or None
    gate_step = (str(rec_in.get("step_id") or "").strip() or None) if gate_run else None
    # A DEPLOY'S APPROVAL IS ITS RUN'S. Two deploy requests for one app ask the same question
    # ("Deploy HelpDesk to 192.0.2.202 · staging"), and merging them handed both runs one
    # decision: the approval queued one, and the other sat at "Needs you" forever.
    subject_run = str(rec_in.get("deployment_run_id") or "").strip() or None
    # AN INTERRUPT IS ITS OWN CAUSE (AP-P2, kernel/interrupts.py): two tools of one step that
    # each wait on a person ask two questions, answered one by one and resumed together. Merged
    # on their words, one Approve would answer both, bound to only one of their arguments.
    interrupt = str(rec_in.get("interrupt_id") or "").strip() or None
    # A DECISION ABOUT A COMMIT IS THAT COMMIT'S (ENT-BUILD-01). A merge card raised for one head
    # absorbed the repair's later occurrence and kept showing — and binding its approval to — the
    # head whose checks had failed. Any card that names a head is merged only with a repeat for
    # the same head; a new head is a new question. Empty and absent read as one value.
    head = str(rec_in.get("head_sha") or "").strip() or None
    cause_params = {
        "project_id": project_id, "question": question, "task_id": task_id,
        "gate_run": gate_run, "gate_step": gate_step, "subject_run": subject_run,
        "interrupt": interrupt, "merge_review": rec_in.get("action") == "review_pull_request",
        "pr_url": rec_in.get("pull_request_url"), "head": head,
        "review_run": rec_in.get("run_id"),
        # ->> reads text: a subject's number is compared as the text JSON holds.
        **{f"s_{k}": (None if rec_in.get(k) is None else
                      str(rec_in[k]) if isinstance(rec_in[k], (str, int)) and
                      not isinstance(rec_in[k], bool) else json.dumps(rec_in[k]))
           for k in _SUBJECT_KEYS}}
    existing = connection.execute(
        sql(
            "SELECT id, recommendation FROM decisions WHERE " + _SAME_CAUSE_SQL
            + " AND NULLIF(btrim(recommendation->>'head_sha'), '') IS NOT DISTINCT FROM :head"
            " ORDER BY created_at DESC LIMIT 1"
        ),
        cause_params,
    ).mappings().first()
    if existing:
        prior = existing["recommendation"] or {}
        if isinstance(prior, str):
            try:
                prior = json.loads(prior)
            except ValueError:
                prior = {}
        occurrences = int(prior.get("occurrences") or 1) + 1
        merged = {**prior, "occurrences": occurrences}
        connection.execute(
            sql(
                """
                UPDATE decisions
                   SET deadline_at = :deadline_at,
                       recommendation = CAST(:recommendation AS JSONB),
                       updated_at = NOW()
                 WHERE id = :id
                """
            ),
            {
                "id": existing["id"],
                "deadline_at": now_utc() + timedelta(hours=24),
                "recommendation": json.dumps(merged),
            },
        )
        return str(existing["id"])

    decision_id = make_id("dec")
    deadline_at = now_utc() + timedelta(hours=24)
    rec = attach_decision_reason(recommendation, reason)
    connection.execute(
        sql(
            """
            INSERT INTO decisions (
                id, project_id, task_id, question, recommendation, options, risk_tier,
                cost_summary, deadline_at, default_action, status
            )
            VALUES (
                :id, :project_id, :task_id, :question, CAST(:recommendation AS JSONB),
                CAST(:options AS JSONB), :risk_tier, CAST(:cost_summary AS JSONB), :deadline_at,
                :default_action, 'pending'
            )
            """
        ),
        {
            "id": decision_id,
            "project_id": project_id,
            "task_id": task_id,
            "question": question,
            "recommendation": json.dumps(rec),
            "options": json.dumps(_offered_options(question, rec, risk_tier)),
            "risk_tier": risk_tier,
            "cost_summary": json.dumps(cost_summary),
            "deadline_at": deadline_at,
            "default_action": default_action,
        },
    )
    _emit_event_postgres(
        connection,
        project_id,
        "decision.created",
        "system",
        "decision",
        decision_id,
        {
            "reason": reason,
            "deadline_at": deadline_at.isoformat(),
            "default_action": default_action,
            "risk_tier": risk_tier,
        },
    )
    # THE NEWEST HEAD'S CARD IS THE CAUSE'S ONE CARD. A card for another head of the same cause
    # (a community PR asked again on every push, a sync or deploy re-raised for a new commit)
    # asks about a commit that is no longer the one in question: it is withdrawn, naming this
    # card, so only the current head can be approved. (A card naming no head merges with its
    # head-less repeats above, so only a card for a head can supersede.)
    superseded = [] if head is None else connection.execute(
        sql(
            "UPDATE decisions SET status = 'withdrawn', resolution_note = :note, "
            "updated_at = NOW() WHERE " + _SAME_CAUSE_SQL + " AND id <> :new_id "
            "AND NULLIF(btrim(recommendation->>'head_sha'), '') IS DISTINCT FROM :head "
            "RETURNING id"
        ),
        {**cause_params, "new_id": decision_id,
         "note": f"Superseded by {decision_id}: it asks the same question for a newer head."},
    ).scalars().all()
    for old_id in superseded:
        _emit_event_postgres(connection, project_id, "decision.withdrawn", "system", "decision",
                             str(old_id), {"superseded_by": decision_id,
                                           "reason": "head_moved"})
    # DEV AUTONOMY'S ONE CHOKE POINT (services/autonomy_gate.py, BOSSAPP-1441): the card is
    # classified and, when BOSS answers it in development, decided after this commits with the
    # same follow-on a person's Approve runs. It never fails the producer.
    # A BUILD'S CARD RAISED AFTER ITS RUN ENDED (run_decisions.withdraw_build_card_of_ended_run):
    # a build that finalizes after its workflow run was rejected or cancelled raises its merge
    # card after every withdrawal ran; it is closed here, at birth, instead of waiting forever.
    if (recommendation or {}).get("action") == "review_pull_request":
        try:
            from .run_decisions import withdraw_build_card_of_ended_run

            with connection.begin_nested():
                if withdraw_build_card_of_ended_run(
                        connection, {"id": decision_id, "project_id": project_id,
                                     "status": "pending", "recommendation": recommendation},
                        actor="system"):
                    return decision_id
        except Exception:  # noqa: BLE001 — the boot sweep closes what this could not
            pass
    from . import autonomy_gate

    autonomy_gate.on_created(connection, project_id, decision_id)
    return decision_id


def _artifact_json_default(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def create_artifact(
    connection: Any,
    settings: Settings,
    project_id: str,
    task_id: Optional[str],
    artifact_type: str,
    title: str,
    content: dict,
    created_by_job_id: Optional[str] = None,
    data_boundary: Optional[str] = None,
) -> str:
    # PLAIN JSON FROM HERE ON: a timestamp in the content (a run report's step times) becomes ISO
    # text for the file, the row and its hash alike, never a TypeError that dead-letters the
    # step that wrote it (every Fast Fix report, core smoke 2026-11-29).
    content = json.loads(json.dumps(content, default=_artifact_json_default))
    boundary_source = data_boundary or content.get("data_boundary")
    if not boundary_source and task_id:
        row = connection.execute(
            sql("SELECT data_boundary FROM tasks WHERE id = :task_id"),
            {"task_id": task_id},
        ).mappings().first()
        boundary_source = row["data_boundary"] if row else None
    boundary = normalize_data_boundary(boundary_source)
    artifact_id = make_id("art")
    artifact_dir = settings.artifact_root / project_id
    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = artifact_dir / f"{artifact_id}.json"
    artifact_path.write_text(json.dumps(content, indent=2), encoding="utf-8")
    connection.execute(
        sql(
            """
            INSERT INTO artifacts (
                id, project_id, task_id, artifact_type, title, uri, content,
                content_hash, created_by_job_id, data_boundary
            )
            VALUES (
                :id, :project_id, :task_id, :artifact_type, :title, :uri,
                CAST(:content AS JSONB), :content_hash, :created_by_job_id,
                :data_boundary
            )
            """
        ),
        {
            "id": artifact_id,
            "project_id": project_id,
            "task_id": task_id,
            "artifact_type": artifact_type,
            "title": title,
            "uri": str(artifact_path),
            "content": json.dumps(content),
            "content_hash": json_hash(content),
            "created_by_job_id": created_by_job_id,
            "data_boundary": boundary,
        },
    )
    emit_event(
        connection,
        project_id,
        "artifact.created",
        "system",
        "artifact",
        artifact_id,
        {"artifact_type": artifact_type, "title": title, "data_boundary": boundary},
    )
    return artifact_id


def expires_at(minutes: int) -> datetime:
    return now_utc() + timedelta(minutes=minutes)
