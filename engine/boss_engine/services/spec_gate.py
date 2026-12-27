"""A panel's PRD decision when a WORKFLOW builds what it specs.

A meeting convened by a workflow step raises the PRD decision ("publish this PRD", with
`start_code_task`). Approving one used to start a build from the decision itself
(decisions._start_code_task_after_prd) — correct for a panel convened on its own, and a second
build when the workflow that convened it has a Build step of its own. On wfr_723213d8 (Minor
Feature v6, 2026-10-19) the run's build crun_e18a3a67 was already running while dec_eb911c56
waited; approving it would have started another build on the same branch, racing the first.

So, for a decision whose panel a workflow convened:

- `workflow_build_for_prd` says which run governs it, whether that run builds, and the build it
  already started. The approval then never starts one: the run's own Build step builds the spec
  once it is approved (runner._hold_for_spec holds the panel's step until then).
- `mark_gate_skipped` is for a run that went past the spec without it (started before the hold
  existed): the card says the build is already running and offers only Acknowledge or Reject
  (decision_actions.allowed_actions reads the mark).
"""
from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .core import emit_event

#: Where the mark lives on the decision's recommendation.
SKIPPED_KEY = "spec_gate_skipped"

def _builds(connection: Connection, run_id: str) -> bool:
    """Whether the run's workflow has a step that writes code (workflow_asks.BUILD_CAPABILITIES)."""
    from . import workflows
    from .workflow_asks import BUILD_CAPABILITIES

    try:
        steps = workflows._run_spec(connection, run_id).get("steps") or []
    except Exception:  # noqa: BLE001 — an unreadable run is not one known to build
        return False
    return any(str((s.get("binding") or {}).get("capability") or "") in BUILD_CAPABILITIES
               for s in steps if isinstance(s, dict))


def run_build(connection: Connection, run_id: str) -> Optional[dict[str, Any]]:
    """The newest build this workflow run started that is not dead, or None."""
    row = connection.execute(text(
        "SELECT id, status FROM code_task_runs WHERE finalize_ctx->>'workflow_run_id' = :r "
        "AND status NOT IN ('failed', 'cancelled') ORDER BY created_at DESC LIMIT 1"),
        {"r": run_id}).mappings().first()
    return {"id": str(row["id"]), "status": str(row["status"])} if row else None


def workflow_build_for_prd(connection: Connection, decision_id: str,
                           task_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The workflow run that convened this PRD decision's panel AND builds it, or None.

    Read from the panel itself: `meeting_runs.decision_id` names the decision, and its
    `finalize_ctx.origin.step_run_id` the workflow step that convened it. A panel convened from
    the composer (the panel path, where the build is what then starts a workflow) has no step,
    and its approval starts the build exactly as before.

    By the panel's task too: an AUTO-approved PRD is approved inside the panel's finalize,
    before `meeting_runs.decision_id` is written.
    """
    row = connection.execute(text(
        "SELECT s.workflow_run_id FROM meeting_runs m "
        "JOIN workflow_step_runs s ON s.id = m.finalize_ctx->'origin'->>'step_run_id' "
        "WHERE m.decision_id = :d OR (m.decision_id IS NULL AND m.task_id = :t) "
        "ORDER BY (m.decision_id = :d) DESC NULLS LAST, m.created_at DESC LIMIT 1"),
        {"d": decision_id, "t": task_id or ""}).mappings().first()
    if not row or not row["workflow_run_id"]:
        return None
    run_id = str(row["workflow_run_id"])
    if not _builds(connection, run_id):
        return None
    return {"workflow_run_id": run_id, "build": run_build(connection, run_id)}


def _incremental_build_version_id(connection: Connection, project_id: str) -> Optional[str]:
    """The published version of the `incremental_build` catalogue workflow for this project —
    the version `workflows.start_run` would start, mirroring the lookup the catalogue itself
    uses to repoint a mapping (workflow_catalogue._repoint_default)."""
    row = connection.execute(text(
        "SELECT v.id FROM workflow_versions v "
        "  JOIN workflow_definitions d ON d.id = v.workflow_definition_id "
        " WHERE v.project_id = :p AND d.workflow_key = 'incremental_build' "
        "   AND v.status = 'published' "
        " ORDER BY (v.id = d.active_version_id) DESC, v.created_at DESC LIMIT 1"),
        {"p": project_id}).first()
    return str(row[0]) if row else None


def staged_plan_for_decision(connection: Connection, decision_row: dict[str, Any],
                             recommendation: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Parse this PRD decision's plan ONCE, at approval, and route on its stage count.

    - unreadable (`parse_stage_plan` returns a question) -> the question is recorded on the
      decision and nothing starts.
    - over `staged_build_max_stages` -> a refusal naming the ceiling is recorded and nothing
      starts.
    - exactly 1 stage -> None, so the caller falls through to today's single-code-task /
      decomposed-build routing unchanged.
    - 2 or more stages -> a staged `incremental_build` run is started (idempotently, keyed on
      this decision), seeded with the plan already parsed here (`stage_plan` on the run's
      input) so the run's own `spec_review` never re-parses the PRD or re-convenes a meeting.
    """
    from . import prd_stage_plan
    from ..config import get_settings

    settings = get_settings()
    if not getattr(settings, "staged_build_enabled", True):
        return None  # staged routing off at the install level -> today's routing unchanged

    args = recommendation.get("args") or {}
    prd_markdown = str(args.get("markdown") or "")
    decision_id = str(decision_row["id"])
    project_id = decision_row["project_id"]
    task_id = decision_row.get("task_id")

    plan = prd_stage_plan.parse_stage_plan(prd_markdown)
    if plan.question:
        connection.execute(text(
            "UPDATE decisions SET resolution_note = CONCAT_WS(E'\\n\\n', "
            "NULLIF(resolution_note, ''), CAST(:why AS TEXT)), updated_at = now() "
            "WHERE id = :d"), {"d": decision_id, "why": plan.question[:1000]})
        emit_event(connection, project_id, "code_task.not_started", "system", "task",
                   str(task_id or ""), {"decision_id": decision_id,
                                        "reason": "staged_plan_unreadable",
                                        "question": plan.question})
        return {"question": plan.question}

    ceiling = int(getattr(settings, "staged_build_max_stages", 20) or 20)
    refusal = prd_stage_plan.enforce_ceiling(len(plan.stages), ceiling)
    if refusal:
        connection.execute(text(
            "UPDATE decisions SET resolution_note = CONCAT_WS(E'\\n\\n', "
            "NULLIF(resolution_note, ''), CAST(:why AS TEXT)), updated_at = now() "
            "WHERE id = :d"), {"d": decision_id, "why": refusal[:1000]})
        emit_event(connection, project_id, "code_task.not_started", "system", "task",
                   str(task_id or ""), {"decision_id": decision_id,
                                        "reason": "staged_plan_over_ceiling",
                                        "refusal": refusal})
        return {"refusal": refusal}

    if len(plan.stages) < 2:
        return None

    version_id = _incremental_build_version_id(connection, project_id)
    if not version_id:
        refusal = (f"This PRD's plan has {len(plan.stages)} stages, but this project has no "
                   "staged build workflow installed to run them — approving starts nothing.")
        connection.execute(text(
            "UPDATE decisions SET resolution_note = CONCAT_WS(E'\\n\\n', "
            "NULLIF(resolution_note, ''), CAST(:why AS TEXT)), updated_at = now() "
            "WHERE id = :d"), {"d": decision_id, "why": refusal[:1000]})
        emit_event(connection, project_id, "code_task.not_started", "system", "task",
                   str(task_id or ""), {"decision_id": decision_id,
                                        "reason": "staged_workflow_not_installed",
                                        "refusal": refusal})
        return {"refusal": refusal}

    from . import workflows

    stage_plan_payload = {
        "source": plan.source,
        "stages": [{"index": s.index, "title": s.title, "scope": s.scope,
                   "acceptance_tests": s.acceptance_tests, "dependencies": s.dependencies}
                  for s in plan.stages],
    }
    title_raw = str(args.get("title") or "Staged build")
    title = title_raw[5:].strip() if title_raw.startswith("PRD: ") else title_raw
    run_input = {
        "title": title,
        "directive": prd_markdown or f"Implement the approved staged plan: {title}",
        "stage_plan": stage_plan_payload,
        **({"repository": args["repository"]} if args.get("repository") else {}),
    }
    run = workflows.start_run(
        connection, project_id=project_id, actor="system", input_data=run_input,
        dedupe_key=f"prd-staged:{decision_id}",
        workflow_version_id=version_id, selector_kind=None, selector_value=None)
    emit_event(connection, project_id, "code_task.staged_run_started", "system", "workflow_run",
               str(run.get("id") or ""), {"decision_id": decision_id,
                                          "workflow_run_id": run.get("id"),
                                          "stage_count": len(plan.stages),
                                          "duplicate": bool(run.get("duplicate"))})
    return {"workflow_run_id": run.get("id"), "stage_count": len(plan.stages)}


def skipped_sentence(build_run_id: str) -> str:
    return (f"The workflow did not wait for this spec: its build {build_run_id} is already "
            "running from the panel's PRD. Approving starts nothing — it records that you "
            "accept the spec. Rejecting records that you do not; the build is not stopped by "
            "this card (cancel it in Factory if it should not go on).")


def mark_gate_skipped(connection: Connection, *, run_id: str) -> list[str]:
    """Mark every still-open PRD decision of this run's panels as skipped by its build.

    Called while a build step of the run is in flight. A run that held its spec has no open PRD
    decision by then, so this marks only a run that went past one. Returns the decisions marked.
    """
    build = run_build(connection, run_id)
    if not build:
        return []
    rows = connection.execute(text(
        "SELECT d.id FROM workflow_step_runs s "
        "JOIN meeting_runs m ON m.finalize_ctx->'origin'->>'step_run_id' = s.id "
        "JOIN decisions d ON d.id = m.decision_id "
        "WHERE s.workflow_run_id = :r AND d.status IN ('pending', 'delegated', 'expired') "
        f"AND d.recommendation->'{SKIPPED_KEY}' IS NULL"),
        {"r": run_id}).scalars().all()
    for decision_id in rows:
        mark = {SKIPPED_KEY: {"run_id": run_id, "build_run_id": build["id"],
                              "said": skipped_sentence(build["id"])}}
        connection.execute(text(
            "UPDATE decisions SET recommendation = COALESCE(recommendation, '{}'::jsonb) "
            "|| CAST(:m AS JSONB), updated_at = now() WHERE id = :d"),
            {"d": decision_id, "m": json.dumps(mark)})
    return [str(d) for d in rows]
