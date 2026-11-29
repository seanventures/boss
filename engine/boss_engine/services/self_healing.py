"""Self-healing v1 coordination: escalation routing, verified closure, and recovery helpers.

BOSSAPP-777: BOSS agents and Shepherd recover BOSS's own work across five capabilities:
  1. Wake    — monitors across every live project, plus early event-driven wakeups.
  2. Route   — every new `shepherd_escalations` row routes to the owning agent's thread
               as an immediate wake (code/build/self-fix -> Engineering Captain;
               deploys -> Deployment Manager; otherwise creator).
  3. Act     — governed, logged recovery tools for Engineering Captain.
  4. Approve — time-boxed revocable delegate approval within hard limits, tier-3 PR prep
               for protected-path self-fixes, and install-completion wakeups.
  5. Verify  — recovery closes an escalation ONLY after re-running or re-checking the
               exact failed item and recording the verified result in the thread and on
               the escalation.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping, Optional

from sqlalchemy import text

from .core import emit_event, make_id, now_utc

log = logging.getLogger(__name__)

ENGINEERING_CAPTAIN = "engineering_captain"
DEPLOYMENT_MANAGER = "deployment_manager"


class VerificationRequiredError(ValueError):
    """Raised when someone tries to close a recovery escalation without a passing check."""


def _as_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _is_postgres(connection: Any) -> bool:
    dialect = getattr(connection, "dialect", None) or getattr(
        getattr(connection, "bind", None), "dialect", None
    )
    return getattr(dialect, "name", "") == "postgresql"


def _json_param(connection: Any, value: Any) -> str:
    return json.dumps(value, default=str)


def _json_cast(connection: Any, name: str) -> str:
    return f"CAST(:{name} AS JSONB)" if _is_postgres(connection) else f":{name}"


def owner_for_escalation(
    connection: Any,
    project_id: str,
    task_ref: str,
    evidence: Optional[Mapping[str, Any]] = None,
) -> str:
    """Resolve the owning agent role for a Shepherd escalation.

    - Code tasks / builds / self-fixes / workflow builds -> ``engineering_captain``
    - Deployments / release targets -> ``deployment_manager``
    - Otherwise -> creator (when recorded in evidence or entity), falling back to ``ceo``
    """
    ev = dict(evidence or {})
    explicit = str(ev.get("owner_role") or "").strip()
    if explicit:
        return explicit

    ref = str(task_ref or "").strip()
    kind_hints = " ".join(
        str(ev.get(k) or "").lower()
        for k in ("kind", "job_kind", "entity_type", "reason", "step_kind", "category")
    )

    if (
        ref.startswith(("dep_", "sdep_", "depl_"))
        or ev.get("deployment_id")
        or any(tok in kind_hints for tok in ("deploy", "canary", "health_check", "promotion"))
    ):
        return DEPLOYMENT_MANAGER

    if (
        ref.startswith(("crun_", "sfx_", "wfr_"))
        or ev.get("self_fix_id")
        or ev.get("code_task_run_id")
        or ev.get("build_run_id")
        or any(
            tok in kind_hints
            for tok in (
                "code.task",
                "code_task",
                "self_fix",
                "build",
                "preview",
                "retry_is_pointless",
                "harness_blocked",
                "budget_hold_starved",
            )
        )
    ):
        return ENGINEERING_CAPTAIN

    if ref.startswith("job_") and connection is not None:
        try:
            with connection.begin_nested():
                row = connection.execute(
                    text("SELECT kind, payload FROM jobs WHERE id = :id"),
                    {"id": ref},
                ).mappings().first()
            if row:
                jkind = str(row["kind"] or "").lower()
                if "deploy" in jkind:
                    return DEPLOYMENT_MANAGER
                if any(tok in jkind for tok in ("code.", "self_fix", "workflow", "build", "preview")):
                    return ENGINEERING_CAPTAIN
        except Exception:  # noqa: BLE001
            pass

    creator = str(ev.get("created_by") or ev.get("creator") or ev.get("actor") or "").strip()
    if creator and creator not in ("shepherd", "system", "sys_worker"):
        return creator
    return "ceo"


def _find_or_create_owner_thread(
    connection: Any,
    *,
    project_id: str,
    owner_role: str,
) -> Optional[str]:
    """Return an active conversation thread for `(project_id, owner_role)`, creating one if needed."""
    ext_ref = f"selfheal:{owner_role}:{project_id}"
    row = connection.execute(
        text(
            "SELECT id FROM agent_threads "
            "WHERE project_id = :p AND agent_role = :r AND status = 'active' "
            "ORDER BY updated_at DESC LIMIT 1"
        ),
        {"p": project_id, "r": owner_role},
    ).first()
    if row is not None:
        return str(row[0])

    thread_id = make_id("thr")
    now = now_utc()
    connection.execute(
        text(
            "INSERT INTO agent_threads "
            "(id, project_id, actor, surface, external_ref, status, agent_role, created_at, updated_at) "
            "VALUES (:id, :p, :actor, 'chat', :ext, 'active', :role, :now, :now)"
        ),
        {
            "id": thread_id,
            "p": project_id,
            "actor": owner_role,
            "ext": ext_ref,
            "role": owner_role,
            "now": now,
        },
    )
    return thread_id


def route_escalation_to_owner(
    connection: Any,
    *,
    project_id: str,
    escalation_id: str,
    task_ref: str,
    question: str,
    evidence: Optional[Mapping[str, Any]] = None,
    options: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Route a newly created `shepherd_escalations` row to the owning agent's thread as a wake.

    Best-effort inside a nested savepoint so minimal test schemas without agent_threads or
    agent_wakeups never fail an escalation insert.
    """
    from . import agent_wakeups

    owner = owner_for_escalation(connection, project_id, task_ref, evidence)
    now = now_utc()

    try:
        with connection.begin_nested():
            # First wake any existing active monitor watching this entity.
            woken_ids = agent_wakeups.wake_early_for_entity(
                connection,
                project_id=project_id,
                entity_id=task_ref,
                reason=f"shepherd escalation {escalation_id}: {question[:200]}",
                event_type="shepherd.escalation_opened",
            )

            thread_id = _find_or_create_owner_thread(
                connection, project_id=project_id, owner_role=owner
            )
            if not thread_id:
                return None

            # Record the escalation wake message in the owning agent's thread.
            msg_id = make_id("msg")
            msg_body = (
                f"[Shepherd Escalation {escalation_id}] Entity `{task_ref}` needs recovery.\n"
                f"Issue: {question}\n"
                f"Verify the fix against `{task_ref}` before closing `{escalation_id}`."
            )
            try:
                with connection.begin_nested():
                    connection.execute(
                        text(
                            "INSERT INTO agent_messages "
                            "(id, thread_id, role, agent_role, content, created_at) "
                            "VALUES (:id, :t, 'user', :role, :content, :now)"
                        ),
                        {
                            "id": msg_id,
                            "t": thread_id,
                            "role": owner,
                            "content": msg_body,
                            "now": now,
                        },
                    )
            except Exception:  # noqa: BLE001 — optional table in minimal fixtures
                pass

            # Ensure an active wakeup row is due immediately on the owner's thread.
            existing_wake = connection.execute(
                text(
                    "SELECT id FROM agent_wakeups "
                    "WHERE project_id = :p AND thread_id = :t AND kind = 'monitor' "
                    "  AND status = 'active' LIMIT 1"
                ),
                {"p": project_id, "t": thread_id},
            ).scalar()

            if existing_wake:
                wakeup_id = str(existing_wake)
                connection.execute(
                    text(
                        "UPDATE agent_wakeups SET next_wake_at = :now, updated_at = :now "
                        "WHERE id = :id"
                    ),
                    {"id": wakeup_id, "now": now},
                )
            else:
                wakeup_id = make_id("wake")
                connection.execute(
                    text(
                        "INSERT INTO agent_wakeups ("
                        "  id, project_id, kind, thread_id, actor, prompt, exit_condition,"
                        "  interval_seconds, next_wake_at, max_cycles, status, created_by,"
                        "  created_at, updated_at"
                        ") VALUES ("
                        "  :id, :p, 'monitor', :t, :actor, :pr, :ec,"
                        "  300, :now, 6, 'active', 'shepherd', :now, :now"
                        ")"
                    ),
                    {
                        "id": wakeup_id,
                        "p": project_id,
                        "t": thread_id,
                        "actor": owner,
                        "pr": (
                            f"Recover shepherd escalation {escalation_id} for {task_ref}: "
                            f"{question[:400]}"
                        ),
                        "ec": f"escalation {escalation_id} is verified and closed",
                        "now": now,
                    },
                )

            # Stamp routing metadata onto the escalation's evidence.
            merged_ev = _as_dict(evidence)
            merged_ev.update(
                {
                    "routed_to": owner,
                    "routed_thread_id": thread_id,
                    "routed_wakeup_id": wakeup_id,
                    "woken_monitors": woken_ids,
                }
            )
            connection.execute(
                text(
                    f"UPDATE shepherd_escalations SET evidence = {_json_cast(connection, 'ev')} "
                    "WHERE id = :id"
                ),
                {"id": escalation_id, "ev": _json_param(connection, merged_ev)},
            )

            try:
                emit_event(
                    connection,
                    project_id,
                    "shepherd.escalation_routed",
                    "shepherd",
                    "shepherd_escalation",
                    escalation_id,
                    {
                        "escalation_id": escalation_id,
                        "task_ref": task_ref,
                        "owner_role": owner,
                        "thread_id": thread_id,
                        "wakeup_id": wakeup_id,
                    },
                )
            except Exception:  # noqa: BLE001 — events table may be absent in minimal fixtures
                pass

            return {
                "escalation_id": escalation_id,
                "owner_role": owner,
                "thread_id": thread_id,
                "wakeup_id": wakeup_id,
                "woken_monitors": woken_ids,
            }
    except Exception:  # noqa: BLE001 — never abort open_question if wakeup/thread tables absent
        log.debug(
            "self_healing: could not route escalation %s (tables may be absent)",
            escalation_id,
            exc_info=True,
        )
        return None


def verify_and_close_escalation(
    connection: Any,
    *,
    project_id: str,
    escalation_id: str,
    actor: str,
    verification_check: Mapping[str, Any],
    result_summary: str,
    thread_id: Optional[str] = None,
) -> dict[str, Any]:
    """Close a Shepherd escalation ONLY after re-running or re-checking the exact failed item.

    Records the verified result on the escalation row AND in the owning agent's thread.
    Refuses with ``VerificationRequiredError`` if the check did not pass or did not check
    the escalated item.
    """
    row = connection.execute(
        text(
            "SELECT id, project_id, task_ref, status, question, evidence "
            "FROM shepherd_escalations WHERE id = :id AND project_id = :p"
        ),
        {"id": escalation_id, "p": project_id},
    ).mappings().first()
    if row is None:
        raise LookupError(f"no escalation {escalation_id!r} in project {project_id!r}")

    task_ref = str(row["task_ref"] or "")
    evidence = _as_dict(row["evidence"])
    check = dict(verification_check or {})
    check_kind = str(check.get("check_kind") or check.get("kind") or "").strip()
    target_id = str(check.get("target_id") or "").strip()
    original_ref = str(check.get("for_task_ref") or check.get("original_task_ref") or "").strip()
    passed = check.get("passed") is True
    summary = str(result_summary or "").strip()
    now = now_utc()

    if not check_kind or not target_id:
        raise VerificationRequiredError(
            "verification_check must include non-empty check_kind and target_id proving "
            "the exact failed item was re-run or re-checked"
        )
    if task_ref and target_id != task_ref and original_ref != task_ref:
        raise VerificationRequiredError(
            f"verification target {target_id!r} does not match escalated item {task_ref!r} "
            "(pass for_task_ref matching the escalated item when verifying a successor run)"
        )
    if not summary:
        raise VerificationRequiredError("result_summary is required to record the verified outcome")

    attempt_record = {
        "passed": passed,
        "check_kind": check_kind,
        "target_id": target_id,
        "original_task_ref": task_ref,
        "summary": summary[:1000],
        "detail": check.get("detail"),
        "verified_by": actor,
        "verified_at": now.isoformat(),
    }

    if not passed:
        evidence["last_verification_attempt"] = attempt_record
        connection.execute(
            text(
                f"UPDATE shepherd_escalations SET evidence = {_json_cast(connection, 'ev')} "
                "WHERE id = :id"
            ),
            {"id": escalation_id, "ev": _json_param(connection, evidence)},
        )
        try:
            emit_event(
                connection,
                project_id,
                "shepherd.escalation_verification_failed",
                actor,
                "shepherd_escalation",
                escalation_id,
                {"escalation_id": escalation_id, "task_ref": task_ref, **attempt_record},
            )
        except Exception:  # noqa: BLE001
            pass
        raise VerificationRequiredError(
            f"escalation {escalation_id} cannot be closed because verification check "
            f"{check_kind!r} on {target_id!r} did not pass"
        )

    evidence["verification"] = attempt_record
    connection.execute(
        text(
            "UPDATE shepherd_escalations "
            "SET status = 'answered', answer = 'verified_recovered', answered_by = :by, "
            f"    answered_at = :now, evidence = {_json_cast(connection, 'ev')} "
            "WHERE id = :id"
        ),
        {
            "id": escalation_id,
            "by": actor,
            "now": now,
            "ev": _json_param(connection, evidence),
        },
    )

    resolved_thread = str(thread_id or evidence.get("routed_thread_id") or "").strip() or None
    if resolved_thread:
        try:
            with connection.begin_nested():
                connection.execute(
                    text(
                        "INSERT INTO agent_messages "
                        "(id, thread_id, role, agent_role, content, created_at) "
                        "VALUES (:id, :t, 'assistant', :role, :content, :now)"
                    ),
                    {
                        "id": make_id("msg"),
                        "t": resolved_thread,
                        "role": actor,
                        "content": (
                            f"[Verified Recovery — {escalation_id}] "
                            f"Re-checked `{target_id}` ({check_kind}): {summary}"
                        ),
                        "now": now,
                    },
                )
        except Exception:  # noqa: BLE001
            pass

    # Complete any active monitor wakeup that was tracking this escalation.
    try:
        with connection.begin_nested():
            connection.execute(
                text(
                    "UPDATE agent_wakeups SET status = 'completed', last_result = :r, "
                    "updated_at = :now "
                    "WHERE project_id = :p AND status = 'active' "
                    "  AND (prompt LIKE :pat OR exit_condition LIKE :pat)"
                ),
                {
                    "p": project_id,
                    "pat": f"%{escalation_id}%",
                    "r": f"Verified and closed: {summary[:1800]}",
                    "now": now,
                },
            )
    except Exception:  # noqa: BLE001
        pass

    try:
        emit_event(
            connection,
            project_id,
            "shepherd.escalation_verified_closed",
            actor,
            "shepherd_escalation",
            escalation_id,
            {
                "escalation_id": escalation_id,
                "task_ref": task_ref,
                "thread_id": resolved_thread,
                "verification": attempt_record,
            },
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "escalation_id": escalation_id,
        "task_ref": task_ref,
        "status": "answered",
        "answer": "verified_recovered",
        "thread_id": resolved_thread,
        "verification": attempt_record,
    }


__all__ = [
    "DEPLOYMENT_MANAGER",
    "ENGINEERING_CAPTAIN",
    "VerificationRequiredError",
    "owner_for_escalation",
    "route_escalation_to_owner",
    "verify_and_close_escalation",
]
