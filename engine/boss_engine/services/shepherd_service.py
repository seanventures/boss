"""Task Shepherd — Phase 1: observe, hypothesise, CHECK, classify, propose. Execute nothing.

Design: docs/product/TASK_SHEPHERD_DESIGN.md

Phase 1 exists so the reasoning can be judged before it is trusted with a budget. Every
conclusion lands in `shepherd_escalations` as "I would do X, because Y, costing ~$Z" for a
human to accept or reject. Nothing here calls a write tool.

The division of labour is deliberate and is the whole design:

    this module + task_shepherd.py   gather evidence, CHECK hypotheses against data,
                                     classify, apply the ledger, compute cost and bounds
    the model                        explain WHY, in language an operator can argue with

The model never decides whether to continue, never picks an action outside the ledger, and
never sets a price. It is asked to reason about evidence that has already been gathered, and
its output is narrative attached to a decision the code already made. That is what keeps an
"intelligent" shepherd from being an unbounded one.
"""
from __future__ import annotations

from .production import is_production_environment

import json
import logging
from typing import Any, Optional

from ..config import Settings
from ..ports import sql
from . import decision_actions
from .run_terminal import on_status_written
from .core import emit_event, make_id
from .jobs import JOB_PRIORITY_BACKGROUND
#: `r` is the row judged; `n` a newer attempt of the same work.
from .run_liveness import SUPERSEDES_SQL as _SUPERSEDES

logger = logging.getLogger(__name__)

#: Most repairs the autopilot will start in one tick. The first live run fired six at once
#: into a worker that drains one job at a time, and the operator's meeting waited behind them.
MAX_ACTIONS_PER_TICK = 2

#: Above this many queued/running jobs the autopilot does nothing at all. Repair work is never
#: more urgent than the work already in flight, and a backlog that grows every 180s is worse
#: than a repair that waits.
QUEUE_DEPTH_PAUSE = 3

#: Who the audit trail credits for an automatic remedy. "shepherd" everywhere else in this
#: module, kept as one constant so a reader grepping the events can find every automatic act.
SHEPHERD_ACTOR = "shepherd"
from .task_shepherd import (
    CLASS_NAMES, NOT_A_FAILURE, ShepherdState, Verdict, classify, escalation,
    estimate_cost, needs_operator_confirmation, next_step, task_budget,
)


# --------------------------------------------------------------------------- #
# Observe — gather the evidence a human would look at
# --------------------------------------------------------------------------- #

def open_question(c: Any, *, project_id: str, task_ref: str, question: str,
                  options: Any, evidence: Any) -> Optional[str]:
    """THE ONE WAY SHEPHERD ASKS (independent re-check R4). Never about a build that waits on a
    person (build_waits.build_waits_on_person: a plan, a merge, any open decision); never a
    second open question about the same build; never the same words twice in a project.
    Returns the new question's id, or None when it was not asked.

    BOSSAPP-777: every newly inserted escalation routes to the owning agent's thread as an
    immediate wake (code/build/self-fix -> Engineering Captain; deploy -> Deployment Manager;
    otherwise creator) and wakes any active monitor watching `task_ref`."""
    from .build_waits import build_waits_on_person
    from .self_healing import route_escalation_to_owner

    if task_ref:
        try:
            with c.begin_nested():
                if build_waits_on_person(c, task_ref):
                    return None
        except Exception:  # noqa: BLE001 — minimal fixtures without code_task_runs
            pass
    if c.execute(sql("SELECT 1 FROM shepherd_escalations WHERE status = 'open' AND "
                     "(task_ref = :t OR (project_id = :p AND question = :q)) LIMIT 1"),
                 {"t": task_ref, "p": project_id, "q": question}).first():
        return None
    esc_id = make_id("shesc")
    is_pg = getattr(getattr(c, "dialect", None), "name", "") == "postgresql"
    o_expr = "CAST(:o AS JSONB)" if is_pg else ":o"
    e_expr = "CAST(:e AS JSONB)" if is_pg else ":e"
    c.execute(sql(f"INSERT INTO shepherd_escalations (id, project_id, task_ref, question, options, "
                  f"evidence) VALUES (:id, :p, :t, :q, {o_expr}, {e_expr})"),
              {"id": esc_id, "p": project_id, "t": task_ref, "q": question,
               "o": json.dumps(options), "e": json.dumps(evidence, default=str)})
    route_escalation_to_owner(
        c,
        project_id=project_id,
        escalation_id=esc_id,
        task_ref=task_ref,
        question=question,
        evidence=evidence if isinstance(evidence, dict) else {"detail": evidence},
        options=options,
    )
    return esc_id

def signals(connection, run_id: str) -> dict[str, Any]:
    """Everything an engineer would check before forming an opinion, in one query pass.

    Chosen from what actually diagnosed the session's incidents: stage repetition revealed
    duplicate execution, lease-owner changes confirmed it, and phase-moving-backwards was the
    symptom that started it. A shepherd that cannot see these is guessing.
    """
    run = connection.execute(
        sql("SELECT id, project_id, status, phase, title, error, pull_request_url, "
            "state, finalize_ctx, state_version, owner_token, "
            "EXTRACT(EPOCH FROM (now() - created_at))/60 AS age_min, "
            "EXTRACT(EPOCH FROM (now() - updated_at))/60 AS idle_min "
            "FROM code_task_runs WHERE id = :id"), {"id": run_id}).mappings().first()
    if not run:
        return {}

    stages = connection.execute(
        sql("SELECT stage, count(*) AS calls, sum(cost_usd_micros)/1e6 AS usd, "
            "sum(turns) AS turns FROM llm_calls WHERE code_task_run_id = :id "
            "GROUP BY stage ORDER BY min(created_at)"), {"id": run_id}).mappings().all()

    fctx = run["finalize_ctx"] or {}
    if isinstance(fctx, str):
        try:
            fctx = json.loads(fctx)
        except Exception:  # noqa: BLE001
            fctx = {}

    # THE APP'S OWN START RECORD (app_start): when BOSS started the app and it exited, its own
    # error lines are the evidence the classification and the hypothesis cite.
    try:
        from . import app_start as _app_start

        start = _app_start.latest(connection, project_id=run["project_id"], run_id=run_id)
    except Exception:  # noqa: BLE001 — a missing record is no evidence, never a failure
        start = None

    repeated = {s["stage"]: int(s["calls"]) for s in stages if int(s["calls"]) > 1}
    spent = round(sum(float(s["usd"] or 0) for s in stages), 2)

    return {
        "run_id": run["id"],
        "project_id": run["project_id"],
        "status": run["status"],
        "phase": run["phase"],
        "title": run["title"],
        "error": run["error"] or "",
        "has_pr": bool(run["pull_request_url"]),
        "pull_request_url": run["pull_request_url"],
        "age_min": round(float(run["age_min"] or 0), 1),
        "idle_min": round(float(run["idle_min"] or 0), 1),
        "spent_usd": spent,
        "stages": [{"stage": s["stage"], "calls": int(s["calls"]),
                    "usd": round(float(s["usd"] or 0), 2)} for s in stages],
        # The tell for duplicate execution: the same stage completing more than once. This is
        # what two write_tests calls 29 seconds apart looked like in the data.
        "repeated_stages": repeated,
        # A burst here means two executions were writing the same run.
        "state_version": int(run["state_version"] or 0),
        "checkpointed": bool(fctx.get("work_branch")),
        "completed_stages": list(fctx.get("completed_stages") or []),
        "attempt": int(fctx.get("attempt") or 1),
        "recorded_failure_class": fctx.get("shepherd_class"),
        "failing_gates": list(fctx.get("advisory_failing_gates")
                              or fctx.get("failing_gates") or []),
        "app_start": start if start and not start.get("ok") else None,
    }


# --------------------------------------------------------------------------- #
# Check — a hypothesis must be tested, not asserted
# --------------------------------------------------------------------------- #
def check_hypothesis(sig: dict[str, Any], failure_class: int) -> tuple[bool, str]:
    """Confirm or refute the classification against a SECOND, independent observation.

    This step exists because of a specific mistake: during the session a run was declared "a
    zombie with 0 agents" from a single `ps` sample taken between stages. It was running fine.
    One observation is an impression; a hypothesis needs corroboration from a different signal
    than the one that suggested it.

    Returns (confirmed, what_was_checked). An unconfirmed hypothesis is not fatal — it lowers
    confidence and, for anything expensive, routes to a human.
    """
    from .task_shepherd import (
        DUPLICATE_EXECUTION, GATES_FAILED, NO_CODE, PR_STEP_FAILED, SPEND_CAP, STALE_BASE,
    )

    if failure_class == DUPLICATE_EXECUTION:
        rep = sig.get("repeated_stages") or {}
        if rep:
            return True, (f"corroborated: {', '.join(f'{k} ran {v}x' for k, v in rep.items())} "
                          "— a single execution cannot repeat a completed stage")
        return False, ("NOT corroborated: no stage ran more than once, so the error string is "
                       "the only evidence of duplication")

    if failure_class == SPEND_CAP:
        if sig.get("checkpointed"):
            return True, ("corroborated: work is checkpointed on the branch, so the cap "
                          "interrupted a run that was making progress")
        return False, ("NOT corroborated: nothing was checkpointed, so this may have failed "
                       "before doing any work")

    if failure_class == STALE_BASE:
        if sig.get("has_pr"):
            return True, "corroborated: a PR exists, so the work reached the merge step"
        return False, ("NOT corroborated: no PR was ever opened, so a stale BASE cannot be "
                       "the problem")

    # completed_stages only began being recorded on 2026-08-04. For a run that predates it the
    # field is empty because nothing was WRITING it, not because nothing happened — treating
    # that as evidence refutes correct classifications on every historical run. Absence of
    # instrumentation is not absence of the event.
    _instrumented = bool(sig.get("completed_stages")) or bool(sig.get("checkpointed"))

    if failure_class == PR_STEP_FAILED:
        if not _instrumented:
            return True, ("classification stands on the error text; this run predates stage "
                          "instrumentation, so the absence of completed_stages proves nothing")
        # Inverted on the first pass: "PR not created" means the step ran and FAILED, so the
        # absence of a PR is exactly what this class predicts. Asking for a PR as corroboration
        # would refute the hypothesis with its own definition.
        if not sig.get("has_pr") and sig.get("completed_stages"):
            return True, (f"corroborated: {len(sig['completed_stages'])} stage(s) completed but "
                          "no PR exists — the work was done and the PR call is what failed")
        if sig.get("has_pr"):
            return False, ("NOT corroborated: a PR exists, so the PR step did not fail")
        return False, ("NOT corroborated: no stage completed, so the run failed before it "
                       "could have reached the PR step")

    if failure_class == NO_CODE:
        if not _instrumented:
            return False, ("cannot corroborate: this run predates stage instrumentation, so "
                           "'nothing was built' cannot be distinguished from 'not recorded'")
        if not sig.get("completed_stages"):
            return True, "corroborated: no stage completed, consistent with nothing being built"
        return False, (f"NOT corroborated: {len(sig['completed_stages'])} stage(s) completed, "
                       "so something was built")

    if failure_class == GATES_FAILED:
        if sig.get("has_pr") and sig.get("failing_gates"):
            return True, ("corroborated: the PR shipped with findings attached — this is the "
                          "designed outcome, not a fault")
        return False, "NOT corroborated: expected a shipped PR carrying gate findings"

    return True, "no independent check defined for this class; classification stands on the error"


# --------------------------------------------------------------------------- #
# Propose — one step of reasoning, persisted
# --------------------------------------------------------------------------- #
def _shepherd_minutes(connection, run_id: str) -> float:
    """Minutes this shepherd has WORKED this task: since its first reasoning step, less the time
    the builds its remedies started sat in the job queue (BOSSAPP-1454). Zero if it has not
    started, however old the underlying failure is.

    A retry the shepherd starts is queued behind other work (JOB_PRIORITY_BACKGROUND, and on a
    one-slot host for hours): that wait is not the shepherd's effort, and counting it ended
    shepherds by "deadline" before their first remedy had run. The queue time is measured the
    way step recovery measures its repair builds' (step_recovery.runs_queued_seconds)."""
    first = connection.execute(
        sql("SELECT MIN(created_at) FROM shepherd_reasoning WHERE task_ref = :t"),
        {"t": run_id}).scalar()
    if first is None:
        return 0.0
    age = float(connection.execute(
        sql("SELECT EXTRACT(EPOCH FROM (now() - CAST(:f AS timestamptz)))"),
        {"f": first}).scalar() or 0.0)
    return max(0.0, age - remedies_queued_seconds(connection, run_id, since=first)) / 60.0


def remedies_queued_seconds(connection, run_id: str, *, since: Any = "epoch") -> float:
    """Seconds the builds this shepherd's remedies started for `run_id` waited in the queue
    (shepherd.acted events name them as `successor_run`), never more than the shepherd's age."""
    from .step_recovery import runs_queued_seconds

    try:
        with connection.begin_nested():
            successors = [str(r) for r in connection.execute(sql(
                "SELECT DISTINCT data->>'successor_run' FROM events "
                "WHERE event_type = 'shepherd.acted' AND entity_id = :t "
                "AND data->>'successor_run' IS NOT NULL"), {"t": run_id}).scalars() if r]
    except Exception:  # noqa: BLE001 — an unread list subtracts nothing
        return 0.0
    return runs_queued_seconds(connection, successors, since=since)


def propose(engine, settings: Settings, run_id: str, *,
            model_narrator: Optional[Any] = None) -> dict[str, Any]:
    """Run one shepherd step against a run and PERSIST the reasoning. Executes nothing.

    Returns the reasoning record. When the verdict is to stop for a human, an escalation is
    written too — one decision-shaped question with costed options.
    """
    from ..db import begin

    with begin(engine) as c:
        sig = signals(c, run_id)
        if not sig:
            return {"error": "no such run", "run_id": run_id}
        project_id = sig["project_id"]

        cls = classify(sig["error"], gates_failed=sig["failing_gates"],
                       has_pr=sig["has_pr"],
                       recorded_class=sig.get("recorded_failure_class"))
        from . import app_start as _app_start
        from .task_shepherd import APP_START_FAILED, UNKNOWN

        if cls == UNKNOWN and sig.get("app_start"):
            cls = APP_START_FAILED
        confirmed, check_note = check_hypothesis(sig, cls)

        budget = task_budget(c, project_id)
        used = {
            (int(r["failure_class"]), r["remedy_id"])
            for r in c.execute(
                sql("SELECT failure_class, remedy_id FROM shepherd_ledger "
                    "WHERE task_ref = :t AND status = 'used'"), {"t": run_id}).mappings()
        }
        history = [
            (int(r["failure_class"]), r["remedy_id"], r["outcome"] or "")
            for r in c.execute(
                sql("SELECT failure_class, remedy_id, outcome FROM shepherd_ledger "
                    "WHERE task_ref = :t ORDER BY created_at"), {"t": run_id}).mappings()
        ]
        state = ShepherdState(
            task_ref=run_id, budget_usd=budget, spent_usd=sig["spent_usd"],
            used_remedies=used, attempt_history=history,
            # NOT run age — the shepherd's own elapsed effort, which for a first
            # proposal is zero however old the failure is.
            shepherd_minutes=_shepherd_minutes(c, run_id),
        )
        verdict: Verdict = next_step(
            state, cls, succeeded=(sig["status"] == "completed" and sig["has_pr"]),
            failure_signature=(sig["error"] or "")[:120])

        # Cost is MEASURED for this project, never the constant.
        est = (estimate_cost(c, project_id, verdict.remedy, cls) if verdict.remedy
               and verdict.remedy.action else 0.0)
        confirm_needed = bool(verdict.remedy and verdict.remedy.action
                              and needs_operator_confirmation(verdict.remedy, state))

        observe = (f"{sig['status']} at {sig['phase']} after {sig['age_min']} min, "
                   f"${sig['spent_usd']} spent, attempt {sig['attempt']}"
                   f"{', PR open' if sig['has_pr'] else ', no PR'}")
        hypothesis = f"{CLASS_NAMES.get(cls, 'unknown')} ({sig['error'][:110]})"
        if cls == APP_START_FAILED and _app_start.quote(sig.get("app_start")):
            # The app's own words, not the run's summary of them.
            hypothesis = (f"{CLASS_NAMES[cls]}: {_app_start.quote(sig['app_start'])[:300]} "
                          f"(BOSS set {_app_start.env_line(sig['app_start'])[:300]})")
        rationale = verdict.reason
        if model_narrator is not None:
            # The model explains; it does not decide. It is handed the evidence and the
            # decision already made, and asked to argue it in language the operator can push
            # back on. Its output can never change the verdict, the remedy, or the cost.
            try:
                rationale = model_narrator(sig, cls, verdict, check_note) or rationale
            except Exception:  # noqa: BLE001 — narration must never break the step
                pass

        step_no = int(c.execute(
            sql("SELECT COALESCE(MAX(step_no), 0) + 1 FROM shepherd_reasoning "
                "WHERE task_ref = :t"), {"t": run_id}).scalar() or 1)
        rid = make_id("shrz")
        c.execute(
            sql("INSERT INTO shepherd_reasoning (id, project_id, task_ref, step_no, observe, "
                "signals, hypothesis, confidence, check_result, check_confirmed, "
                "failure_class, remedy_chosen, rationale, predicted_cost_usd_micros, "
                "predicted_outcome, stopped_because) VALUES (:id, :p, :t, :n, :o, "
                "CAST(:sg AS JSONB), :h, :cf, :cr, :cc, :fc, :rm, :ra, :pc, :po, :sb)"),
            {"id": rid, "p": project_id, "t": run_id, "n": step_no, "o": observe,
             "sg": json.dumps(sig, default=str), "h": hypothesis,
             "cf": 0.85 if confirmed else 0.45, "cr": check_note, "cc": confirmed,
             "fc": cls, "rm": (verdict.remedy.id if verdict.remedy else None),
             "ra": rationale, "pc": int(est * 1e6),
             "po": (verdict.remedy.describe if verdict.remedy else None),
             "sb": verdict.stopped_because})

        esc_id = None
        # Escalate when a human is required, when a deterministic failure loop is detected
        # (BOSSAPP-777: "retry is pointless"), when the spend is large enough to deserve assent,
        # or when the check did NOT corroborate an expensive action. An unconfirmed hypothesis
        # must not be acted on with money.
        if verdict.stopped_because in ("human", "loop") or confirm_needed or (
                not confirmed and est > 0):
            payload = escalation(run_id, cls, evidence={
                "observed": observe, "check": check_note, "confirmed": confirmed,
                "signals": {k: sig[k] for k in
                            ("phase", "age_min", "spent_usd", "repeated_stages",
                             "checkpointed", "has_pr") if k in sig},
                "error": sig["error"][:400],
                **({"reason": "retry_is_pointless"} if verdict.stopped_because == "loop" else {}),
            }, costs=({verdict.remedy.id: est} if verdict.remedy and est else None))
            question_text = (
                f"{payload['question']} Same deterministic failure repeated — retry is pointless."
                if verdict.stopped_because == "loop"
                else payload["question"]
            )
            esc_id = open_question(c, project_id=project_id, task_ref=run_id,
                                   question=question_text, options=payload["options"],
                                   evidence=payload["evidence"])

        # Phase 1 records what it WOULD do. The ledger row is marked available, never used —
        # nothing here spends anything.
        if verdict.remedy and verdict.remedy.action:
            c.execute(
                sql("INSERT INTO shepherd_ledger (id, project_id, task_ref, failure_class, "
                    "remedy_id, status) VALUES (:id, :p, :t, :fc, :rm, 'available') "
                    "ON CONFLICT (task_ref, failure_class, remedy_id) DO NOTHING"),
                {"id": make_id("shldg"), "p": project_id, "t": run_id, "fc": cls,
                 "rm": verdict.remedy.id})

        emit_event(c, project_id, "shepherd.proposed", "shepherd", "code_task_run", run_id,
                   {"class": cls, "class_name": CLASS_NAMES.get(cls),
                    "verdict": verdict.action, "remedy": verdict.remedy.id if verdict.remedy
                    else None, "confirmed": confirmed, "est_usd": est,
                    "escalation_id": esc_id, "step": step_no})

    return {
        "run_id": run_id, "step": step_no, "class": cls,
        "class_name": CLASS_NAMES.get(cls), "observe": observe,
        "hypothesis": hypothesis, "check": check_note, "confirmed": confirmed,
        "verdict": verdict.action, "stopped_because": verdict.stopped_because,
        "remedy": verdict.remedy.id if verdict.remedy else None,
        "remedy_action": verdict.remedy.action if verdict.remedy else None,
        "would_do": verdict.remedy.describe if verdict.remedy else None,
        "estimated_cost_usd": est, "budget_usd": budget,
        "needs_confirmation": confirm_needed, "escalation_id": esc_id,
        "rationale": rationale,
    }


#: Runs the sweep proposes for: ended without a PR, no open escalation, and NOT ALREADY
#: PROPOSED FOR SINCE THE RUN LAST CHANGED. The run's class, signals and remedy are a function
#: of its row, so a reasoning step written after `updated_at` already said everything a new one
#: would. Without that clause every sweep re-proposed every dead run: 3,330 shepherd.proposed on
#: 2026-10-13 (≈10 per sweep over 332 sweeps), 2,402 of them the same "stop" with no remedy,
#: crun_a3a733ed alone 704 reasoning steps for a run untouched since the day before.
_SWEEP_BASE = (
    "SELECT r.id FROM code_task_runs r "
    "WHERE r.project_id = :p AND r.status IN ('failed','blocked') "
    "  AND r.pull_request_url IS NULL "
    "  AND NOT EXISTS (SELECT 1 FROM shepherd_escalations e "
    "                  WHERE e.task_ref = r.id AND e.status = 'open') ")
SWEEP_CANDIDATES_SQL = (
    _SWEEP_BASE
    + "  AND NOT EXISTS (SELECT 1 FROM shepherd_reasoning s "
      "                  WHERE s.task_ref = r.id AND s.created_at >= r.updated_at) "
      "ORDER BY r.updated_at DESC LIMIT :l")
#: Runs ALREADY proposed for in their current state whose proposal carried a remedy: the
#: autopilot still considers them (a deep queue or the tick cap only deferred the remedy), but
#: nothing re-proposes them. A "stop" with no remedy is never among them.
STILL_ACTIONABLE_SQL = (
    _SWEEP_BASE
    + "  AND EXISTS (SELECT 1 FROM shepherd_reasoning s "
      "              WHERE s.task_ref = r.id AND s.created_at >= r.updated_at "
      "                AND s.step_no = (SELECT max(s2.step_no) FROM shepherd_reasoning s2 "
      "                                 WHERE s2.task_ref = r.id) "
      "                AND s.remedy_chosen IS NOT NULL "
      "                AND s.failure_class IS DISTINCT FROM :naf) "
      "ORDER BY r.updated_at DESC LIMIT :l")


def sweep(engine, settings: Settings, project_id: str, *, limit: int = 20) -> list[dict]:
    """Propose for every run that ended without a PR and has no open escalation.

    Deliberately excludes NOT_A_FAILURE, anything already escalated, anything superseded, and
    anything already proposed for in its current state (SWEEP_CANDIDATES_SQL) — a shepherd that
    re-raises the same question is noise, and an operator who learns to ignore it is worse
    than no shepherd at all.
    """
    from ..db import begin
    from . import run_liveness
    with begin(engine) as c:
        rows = c.execute(sql(SWEEP_CANDIDATES_SQL), {"p": project_id, "l": limit}).mappings().all()
        # A run another attempt has taken over is history: proposing a remedy for it is noise.
        rows = [r for r in rows if not run_liveness.superseded_by(c, r["id"])]
    out = []
    for row in rows:
        res = propose(engine, settings, row["id"])
        if res.get("class") != NOT_A_FAILURE:
            out.append(res)
    return out


# --------------------------------------------------------------------------- #
# Phase 2 — bounded autonomy
# --------------------------------------------------------------------------- #
# Only classes whose remedy is unambiguous AND whose failure is unmistakably the platform's
# fault. Everything else still escalates, however confident the shepherd feels. This list is
# the blast radius: it should grow only when calibration data justifies it (Phase 3), never
# because a remedy "usually works".
from .task_shepherd import (  # noqa: E402
    INFRASTRUCTURE as _INFRA, PR_STEP_FAILED as _PRSTEP, SPEND_CAP as _SPEND,
    TURN_CAP as _TURN,
)

AUTONOMOUS_CLASSES = frozenset({_SPEND, _TURN, _INFRA, _PRSTEP})


#: A job queued longer than this, with other work being claimed, is starved.
STARVED_AFTER_MINUTES = 12

#: BOSSAPP-777 blind spot (b): a job queued under budget_hold longer than this escalates as
#: starved work (so a task-less P0 self-fix or build is never silently deferred forever).
BUDGET_HOLD_STARVED_MINUTES = 10

#: Markers in jobs.last_error indicating a budget hold deferral.
BUDGET_HOLD_ERROR_MARKERS = (
    "budget_hold",
    "orange_defers_non_critical_work",
    "red_halts_non_p0_work",
    "red_freezes_infra_provisioning",
    "red_freezes_tier2_effects",
    "held — the budget is",
)


def _is_budget_hold_error(raw: Any) -> bool:
    if isinstance(raw, dict):
        text_val = " ".join(str(v or "") for v in raw.values())
    else:
        text_val = str(raw or "")
    low = text_val.lower()
    return any(m in low for m in BUDGET_HOLD_ERROR_MARKERS)


def escalate_budget_held_jobs(
    connection: Any,
    project_id: str,
    *,
    min_minutes: int = BUDGET_HOLD_STARVED_MINUTES,
) -> list[dict[str, Any]]:
    """BOSSAPP-777 blind spot (b): find jobs queued under budget_hold > `min_minutes` and
    escalate each as starved work (routed to the owning agent via `open_question`)."""
    from .core import now_utc
    from datetime import timedelta

    cutoff = now_utc() - timedelta(minutes=int(min_minutes))
    rows = connection.execute(
        sql(
            "SELECT id, kind, priority, payload, last_error, created_at, run_after "
            "FROM jobs WHERE project_id = :p AND status = 'queued' "
            "  AND created_at < :cutoff "
            "ORDER BY priority ASC, created_at ASC LIMIT 20"
        ),
        {"p": project_id, "cutoff": cutoff},
    ).mappings().all()

    escalated: list[dict[str, Any]] = []
    now = now_utc()
    for row in rows:
        if not _is_budget_hold_error(row["last_error"]):
            continue
        payload = _json_dict(row["payload"])
        task_ref = str(
            payload.get("self_fix_id")
            or payload.get("run_id")
            or row["id"]
        )
        created_at = row["created_at"]
        if isinstance(created_at, str):
            from datetime import datetime, timezone

            try:
                created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            except ValueError:
                created_at = now
        if created_at.tzinfo is None:
            from datetime import timezone

            created_at = created_at.replace(tzinfo=timezone.utc)
        waited_min = round(max(0.0, (now - created_at).total_seconds() / 60.0), 1)
        last_err = (
            row["last_error"].get("message")
            if isinstance(row["last_error"], dict)
            else str(row["last_error"] or "")
        )
        evidence = {
            "reason": "budget_hold_starved",
            "job_id": str(row["id"]),
            "job_kind": str(row["kind"]),
            "priority": int(row["priority"] or 0),
            "waited_min": waited_min,
            "last_error": str(last_err or "")[:400],
            **({"self_fix_id": str(payload["self_fix_id"])} if payload.get("self_fix_id") else {}),
            **({"run_id": str(payload["run_id"])} if payload.get("run_id") else {}),
        }
        esc_id = open_question(
            connection,
            project_id=project_id,
            task_ref=task_ref,
            question=(
                f"Starved work: job {row['id']} ({row['kind']}, priority {row['priority']}) "
                f"has been queued under budget_hold for {waited_min:.0f} minutes. "
                f"Raise its priority or propose a Pace/daily-cap change?"
            ),
            options=["raise priority", "propose pace/cap change", "wait"],
            evidence=evidence,
        )
        if esc_id:
            escalated.append({
                "escalation_id": esc_id,
                "job_id": str(row["id"]),
                "task_ref": task_ref,
                "kind": str(row["kind"]),
                "waited_min": waited_min,
            })
    return escalated


def escalate_if_deterministic_repeat(
    connection: Any,
    *,
    project_id: str,
    task_ref: str,
    error: str,
    identical_count: int,
    threshold: int = 3,
    evidence: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """BOSSAPP-777 blind spot (c): same deterministic failure >= 3x escalates as 'retry is pointless'."""
    if int(identical_count or 0) < int(threshold):
        return None
    ev = dict(evidence or {})
    ev.update({
        "reason": "retry_is_pointless",
        "identical_failures": int(identical_count),
        "error": str(error or "")[:400],
    })
    return open_question(
        connection,
        project_id=project_id,
        task_ref=task_ref,
        question=(
            f"Retry is pointless: {task_ref} failed {identical_count} times with the same "
            f"deterministic error ({str(error or '')[:160]}). Cancel this run and start a "
            f"fresh build on the default branch, or change approach?"
        ),
        options=["cancel and start fresh build", "diagnose", "abandon"],
        evidence=ev,
    )

#: A job holding a worker slot longer than this is wedged, not busy. Deliberately generous —
#: a real code task legitimately runs for over an hour.
WEDGED_AFTER_MINUTES = 120

#: NO PROGRESS is a better signal than elapsed time, and it is the one that was missing.
#: A run made a single llm_call at 16:56, wrote zero files, and sat in run_tests for 53
#: minutes — against a sandbox command timeout of 120 SECONDS, so nothing was actually
#: executing. Elapsed-time detection would not have touched it for two hours; "nothing has
#: happened since" caught it in twenty minutes. A long run that is still calling models or
#: still writing files is working, however long it takes.
NO_PROGRESS_MINUTES = 25

#: When SILENCE BECOMES VISIBLE — which is much earlier than when it is acted on.
#:
#: A run went quiet for 27m46s: no model call, no turn, no event, nothing. It recovered on its
#: own, so the 25-minute intervention above was arguably right not to have killed it. But for
#: those 27 minutes the console showed a phase counting up and no reason, and the honest reading
#: of a screen that says nothing is that nothing is happening.
#:
#: So quiet time is now REPORTED from five minutes and every five after, while the decision to
#: intervene stays exactly where it was. Saying "nothing has happened for 10 minutes" costs one
#: row and answers the question the blank could not.
QUIET_WARN_MINUTES = 5


#: Runs whose execution is a job. If the job is gone and the run still says it is working, the
#: run is lying — nothing will ever move it. Every one of these produced the same symptom at
#: some point today: a card that sits forever with no terminal state.
#:
#: (table, id column, the statuses that mean "still working")
_RUN_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # 'blocked' is included, and the no-live-job rule is what makes that safe.
    #
    # I excluded it earlier reasoning that blocked means "waiting on a human", which is a
    # legitimate resting state. That is true only WHILE A JOB EXISTS TO RESUME. A run blocked
    # on a decision whose job has gone can never proceed — approving the decision resumes
    # nothing — yet it renders as a live BLOCKED card, indistinguishable from a build that is
    # genuinely waiting for its operator. One such card sat next to a running build of the same
    # app and made the running one look blocked.
    ("code_task_runs", "id", ("running", "repairing", "queued", "blocked")),
    ("meeting_runs", "id", ("running", "queued")),
    ("discovery_runs", "id", ("running",)),
)

#: Grace period before a run with no job is called abandoned. Long enough that a run created
#: milliseconds before its job is never mistaken for an orphan.
ORPHAN_AFTER_MINUTES = 20


#: How many times a preview may fail for one run before the autopilot stops rebuilding it.
#:
#: `restart_preview` is the cheapest remedy, so it is tried FIRST — and the only thing that
#: suppressed it was an open escalation, which a preview failure never created. So it fired on
#: every 180s tick, forever: one run produced 28 consecutive failed previews over four hours,
#: each a full clone + npm install + build, every one the identical rollup parse error, all on
#: the single worker lane while the operator's real work queued behind them.
#:
#: Two is the limit because the SECOND identical failure is the evidence. The first can be a
#: cold cache or a lost port; a third attempt has never told us anything the second did not.
PREVIEW_MAX_ATTEMPTS = 2

#: How many attempts one LINEAGE may make before the shepherd stops retrying it.
#:
#: The per-run ledger cannot bound this. It refuses the same remedy on the same `task_ref`, and
#: `retry_code_task` mints a NEW run id for every attempt — so the child is a fresh task_ref with
#: an empty ledger and the same remedy applies again, and again. Bounded per instance, unbounded
#: per lineage. Unlike the preview loop this one SPENDS: $4-15 a link, unattended.
#:
#: MAX_ACTIONS_PER_TICK bounds the rate, not the total. The only thing preventing this today is
#: that autopilot defaults to off — a feature flag standing in for a limit.
#:
#: Three, because the second attempt is the one that carries the first's findings as feedback and
#: is therefore the one most likely to succeed; a fourth has never told us anything a third did not.
SHEPHERD_MAX_LINEAGE_ATTEMPTS = 3

#: A preview that has been 'starting' longer than this never came up. Previews are NOT
#: job-driven — start_preview runs inline — so the no-live-job rule cannot see them, and a row
#: left at 'starting' is what rendered "Starting preview…" forever. Generous: a cold npm
#: install plus a build legitimately takes minutes.
PREVIEW_STARTING_STALE_MINUTES = 25


def sweep_stale_previews(engine, settings: Settings, project_id: str, *,
                         actor: str = SHEPHERD_ACTOR,
                         dry_run: bool = False) -> dict[str, Any]:
    """Fail a preview stuck at 'starting'.

    The gap in sweep_abandoned_runs, and the same mistake in miniature: that sweeper
    enumerated the tables I had been looking at, and previews are governed by a different rule
    entirely. A preview has no job — start_preview builds and boots inline — so "no live job"
    is trivially true for EVERY preview and the no-job rule would have failed them all. Time is
    the only signal there is.
    """
    from ..db import begin

    with begin(engine) as c:
        rows = c.execute(
            sql("SELECT id FROM app_previews WHERE project_id = :p AND status = 'starting' "
                "  AND created_at < now() - (:m || ' minutes')::interval LIMIT 200"),
            {"p": project_id, "m": PREVIEW_STARTING_STALE_MINUTES}).mappings().all()
        ids = [r["id"] for r in rows]
        if ids and not dry_run:
            c.execute(
                sql("UPDATE app_previews SET status = 'failed', "
                    "error = COALESCE(error, :e), failure_kind = "
                    "COALESCE(failure_kind, 'never_started') WHERE id = ANY(:ids)"),
                {"ids": ids,
                 "e": (f"never left 'starting' after {PREVIEW_STARTING_STALE_MINUTES} minutes; "
                       "the process that was building it is gone")})
    return {"stale_previews": len(ids), "ids": ids[:10], "dry_run": dry_run}



#: Run tables that carry a `decision_id`. `discovery_runs` does NOT — and because the sweep's
#: per-table error handling swallows failures so one missing table cannot stop the rest, a
#: column reference that is wrong for one table would have SILENTLY DISABLED its sweep rather
#: than failing loudly. Kept as an explicit set, cross-checked against db/schema.sql by a test.
_TABLES_WITH_DECISIONS = frozenset({"code_task_runs", "meeting_runs"})


def _answerable_decision_clause(table: str) -> str:
    """SQL excluding runs that are waiting on a decision someone can still act on.

    A RUN WAITING ON AN ANSWERABLE DECISION IS NOT ABANDONED. Including 'blocked' in the sweep
    was justified as "approving a decision on a run whose job is gone resumes nothing". That
    premise was wrong: blocking on a plan gate ENDS the job by design (the handler returns
    done=True) and approving CREATES a new code.task job and flips the run back to running. So
    a run legitimately waiting for a person is indistinguishable from an orphan by the
    no-live-job rule alone, and the sweep would kill the very thing the operator was about to
    approve.

    `expired` is included in the answerable set because an expired decision is REOPENED by
    answering it (see R4) — a deadline nobody met must not also destroy the work.
    """
    if table not in _TABLES_WITH_DECISIONS:
        return ""
    # The answerable statuses are decision_actions', the set the Approvals inbox reads. This
    # was its own ('pending','delegated','expired'), which left out a pull request parked in
    # revision_requested: the inbox offered "Approve and merge" on it while this sweep could
    # close the run that approving would have resumed (review round 3). A revision_requested
    # whose proposer is revising is not abandoned either.
    statuses = ", ".join(f"'{s}'" for s in decision_actions.ATTENTION_CANDIDATE_STATUSES)
    return (" AND NOT EXISTS (SELECT 1 FROM decisions d "
            "                 WHERE d.id = r.decision_id "
            f"                   AND d.status IN ({statuses})) ")

def sweep_abandoned_runs(engine, settings: Settings, project_id: str, *,
                         actor: str = SHEPHERD_ACTOR) -> dict[str, Any]:
    """Close any run that claims to be working but has no job that could advance it.

    THE PLATFORM-LAYER FIX for a symptom that appeared three separate ways in one afternoon:
    a preview button stuck on "Starting…", a convene button stuck on "Convening…", and a
    meeting card reading "PANEL SITTING" two hours after its job had gone. Each was fixed in
    the UI where it surfaced, which is treating the symptom: the UI was faithfully rendering a
    row that said `running`, and the row was wrong.

    A run's execution IS its job. When the job is cancelled, deadlettered or lost with the
    process, nothing remains that can advance the run — so a run in a working state with no
    live job is not in progress, it is abandoned, and saying so is the whole fix. No UI branch
    is needed for a state the data no longer produces.

    Deliberately generic over the run tables rather than written for code tasks: fixing
    code_task_runs and not meeting_runs is exactly the miss that produced the third instance.
    """
    from ..db import begin
    from .jobs import run_job_match_sql

    closed: list[dict[str, Any]] = []
    for table, id_col, working in _RUN_TABLES:
        try:
            with begin(engine) as c:
                rows = c.execute(
                    sql(f"SELECT r.{id_col} AS id, r.phase AS phase, r.status AS status "
                        f"FROM {table} r "
                        f"WHERE r.project_id = :p AND r.status = ANY(:working) "
                        f"  AND r.updated_at < now() - (:m || ' minutes')::interval "
                        f"  AND NOT EXISTS (SELECT 1 FROM jobs j "
                        f"                  WHERE {run_job_match_sql(table, f'r.{id_col}')} "
                        f"                    AND j.project_id = r.project_id "
                        f"                    AND j.status IN ('queued','running','leased')) "
                        # A RUN WAITING ON AN ANSWERABLE DECISION IS NOT ABANDONED.
                        #
                        # Including 'blocked' in the sweep was justified as "approving a
                        # decision on a run whose job is gone resumes nothing". That premise
                        # was WRONG. Blocking on a plan gate ENDS the job by design (the
                        # handler returns done=True), and approving CREATES A NEW code.task
                        # job and flips the run back to running. So a run legitimately waiting
                        # for a person looks exactly like an orphan, and this swept it away
                        # after ORPHAN_AFTER_MINUTES - killing the very thing the operator was
                        # about to approve.
                        #
                        # The real distinction is not "has a job" but "can still be resumed".
                        # A decision that can still be acted on IS the resume path.
                        f"{_answerable_decision_clause(table)}"
                        f"LIMIT 200 FOR UPDATE OF r"),
                    {"p": project_id, "working": list(working),
                     "m": ORPHAN_AFTER_MINUTES}).mappings().all()
                # AN APPROVED PLAN IS RESUMED, NEVER CLOSED AS ABANDONED (BOSSAPP-1364). A run
                # whose plan a person approved, still at the plan gate with no job, is a resume
                # that did not take (it was fenced, or its job was lost) — not an orphan. The
                # person's Yes is the instruction: queue the resume again, or ask once.
                approved_of = _APPROVED_NOT_RESUMED.get(table)
                if approved_of is not None:
                    approved = approved_of(c, [r["id"] for r in rows])
                    rows = [r for r in rows if r["id"] not in approved]
                    resumed = sum(_resume_approved(c, project_id, rid) for rid in approved)
                    if approved:
                        closed.append({"table": table, "resumed": resumed,
                                       "asked": len(approved) - resumed, "count": 0})
                # THE PHASE SAYS WHICH TERMINAL STATE IS TRUE.
                #
                # Eight runs sat at status='running' with phase='done': they had finished
                # every stage and nothing ever moved the status. Closing those as `cancelled`
                # would replace one wrong answer with another and erase work that succeeded.
                # A run that reached its last phase COMPLETED; one that never left the first
                # was abandoned.
                # A run that ENDED blocked (phase done) is at rest, saying why: never relabel
                # it `completed`, which is what this did to a build its gates stopped.
                rows = [r for r in rows if not (str(r.get("status") or "") == "blocked"
                                                and str(r["phase"] or "") == "done")]
                done = [r["id"] for r in rows if str(r["phase"] or "") == "done"]
                stalled = [r["id"] for r in rows if str(r["phase"] or "") != "done"]
                # A FINISHED PHASE IS NOT A PASSED BUILD. A run left `repairing` handed its
                # work to a repair attempt (or never managed to start one): its own result is
                # failed checks, and calling it `completed` showed "Done · no PR" and let the
                # workflow above it offer a release for a build with four failed checks. Those,
                # and any run a template gate stopped, end BLOCKED with why (per table).
                not_passed = _FINISHED_NOT_PASSED.get(table)
                blocked = [r["id"] for r in rows if str(r["phase"] or "") == "done"
                           and not_passed is not None and not_passed(c, dict(r))]
                done = [i for i in done if i not in blocked]
                for rid in blocked:
                    _close_as_blocked(c, rid)
                done_blocked = len(blocked)
                if done:
                    complete_fn = _COMPLETE_WITH_REASON.get(table)
                    if complete_fn is not None:
                        complete_fn(c, done)
                    else:
                        c.execute(
                            sql(f"UPDATE {table} SET status = 'completed', updated_at = now() "
                                f"WHERE {id_col} = ANY(:ids)"), {"ids": done})
                if stalled:
                    c.execute(
                        sql(f"UPDATE {table} SET status = 'cancelled', "
                            f"error = COALESCE(error, :e), updated_at = now() "
                            f"WHERE {id_col} = ANY(:ids)"),
                        {"ids": stalled,
                         "e": "abandoned: no job remains that could advance this run"})
                if done or stalled or done_blocked:
                    closed.append({"table": table, "completed": len(done),
                                   "cancelled": len(stalled), "blocked": done_blocked,
                                   "count": len(done) + len(stalled) + done_blocked})
        except Exception as exc:  # noqa: BLE001 — one missing table must not stop the rest
            closed.append({"table": table, "error": f"{type(exc).__name__}"})

    total = sum(int(c.get("count") or 0) for c in closed)
    if total:
        with begin(engine) as c:
            emit_event(c, project_id, "shepherd.abandoned_runs_closed", actor,
                       "project", project_id, {"closed": closed})
    return {"project_id": project_id, "closed_total": total, "detail": closed}


#: How many times the Shepherd re-queues an approved plan's resume before asking a person.
APPROVED_RESUME_MAX_REQUEUES = 3


def _approved_but_not_resumed(connection, run_ids: list[str]) -> set[str]:
    """Runs still parked at their plan gate whose plan decision a person already APPROVED.

    Approving flips the run to running and queues its resume (decisions.resume_code_task);
    the resume's first move is to leave the gate. A run still at the gate with no job left is
    therefore an approval whose resume never took, whatever happened to that job."""
    if not run_ids:
        return set()
    rows = connection.execute(sql(
        "SELECT r.id FROM code_task_runs r JOIN decisions d ON d.id = r.decision_id "
        "WHERE r.id = ANY(:ids) AND r.phase = 'awaiting_plan_approval' "
        "  AND d.status = 'approved' "
        "  AND d.recommendation->>'action' = 'resume_code_task'"),
        {"ids": list(run_ids)}).all()
    return {str(r[0]) for r in rows}


#: What the Shepherd's one question about an approved plan that would not resume is keyed by.
APPROVED_RESUME_ASK = "approved_resume_did_not_take"


def _queue_approved_resume(connection, project_id: str, run_id: str, task_id: Any,
                           tries: int) -> None:
    """Queue an approved plan's resume as the approval itself does (decisions.resume_code_task)."""
    from .jobs import JOB_PRIORITY_INTERACTIVE, enqueue_job

    connection.execute(sql(
        "UPDATE code_task_runs SET status = 'running', "
        "finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
        "|| jsonb_build_object('approved_resume_requeues', CAST(:n AS INT)), "
        "updated_at = now() WHERE id = :i"), {"i": run_id, "n": tries})
    enqueue_job(connection, project_id, "code.task", {"run_id": run_id},
                task_id=task_id, priority=JOB_PRIORITY_INTERACTIVE)


def _resume_approved(connection, project_id: str, run_id: str) -> int:
    """Queue an approved run's resume again (1), or ask a person ONCE when it keeps failing to
    take (0). Never cancels it: a person said Yes to this work. Once the question is answered
    (answer_approved_resume) it is never asked again."""
    row = connection.execute(sql(
        "SELECT task_id, COALESCE((finalize_ctx->>'approved_resume_requeues')::int, 0) AS n, "
        "finalize_ctx->'approved_resume_asked' AS asked "
        "FROM code_task_runs WHERE id = :i"), {"i": run_id}).mappings().first()
    if row is None:
        return 0
    tries = int(row["n"] or 0)
    if tries >= APPROVED_RESUME_MAX_REQUEUES:
        if row["asked"] is None:
            esc = open_question(
                connection, project_id=project_id, task_ref=run_id,
                question=(f"This build's plan was approved, but it could not resume after "
                          f"{tries} tries. Retry it, or leave it?"),
                options=["retry", "leave"],
                evidence={"reason": APPROVED_RESUME_ASK, "requeues": tries})
            # Asked: recorded on the run, and its clock moves, so no sweep re-reads it as
            # silent work and nothing asks a second time.
            connection.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
                "|| jsonb_build_object('approved_resume_asked', jsonb_build_object("
                "'escalation', CAST(:e AS TEXT), 'answer', NULL)), updated_at = now() "
                "WHERE id = :i"), {"i": run_id, "e": esc})
        return 0
    _queue_approved_resume(connection, project_id, run_id, row["task_id"], tries + 1)
    emit_event(connection, project_id, "shepherd.approved_run_resumed", SHEPHERD_ACTOR,
               "code_task_run", run_id,
               {"why": "the plan was approved but its resume never took", "try": tries + 1})
    return 1


def answer_approved_resume(connection, escalation_id: str, answer: str, *, actor: str) -> bool:
    """A person answered the Shepherd's question about an approved plan that would not resume.
    "retry" starts over (the count resets, the resume is queued now); anything else ("leave")
    ends the build at rest, saying so. Either way the answer is kept on the run and the
    question is never asked again. False when the escalation is not that question."""
    esc = connection.execute(sql(
        "SELECT project_id, task_ref, evidence FROM shepherd_escalations WHERE id = :e"),
        {"e": escalation_id}).mappings().first()
    evidence = _json_dict((esc or {}).get("evidence"))
    if esc is None or evidence.get("reason") != APPROVED_RESUME_ASK:
        return False
    run_id, project_id = str(esc["task_ref"]), str(esc["project_id"])
    row = connection.execute(sql("SELECT task_id FROM code_task_runs WHERE id = :i"),
                             {"i": run_id}).mappings().first()
    if row is None:
        return False
    if answer == "retry":
        # BOSSAPP-1482: clear approved_resume_asked on 'retry' so if this retry job is lost
        # before claiming the run, Shepherd can re-queue and ask again instead of stalling.
        connection.execute(sql(
            "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
            "- 'approved_resume_asked' WHERE id = :i"), {"i": run_id})
        _queue_approved_resume(connection, project_id, run_id, row["task_id"], 0)
        emit_event(connection, project_id, "shepherd.approved_run_resumed", actor,
                   "code_task_run", run_id, {"why": "a person chose Retry", "try": 0})
    else:
        connection.execute(sql(
            "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
            "|| jsonb_build_object('approved_resume_asked', jsonb_build_object("
            "'escalation', CAST(:e AS TEXT), 'answer', CAST(:a AS TEXT), 'by', CAST(:by AS TEXT))) "
            "WHERE id = :i"), {"i": run_id, "e": escalation_id, "a": answer, "by": actor})
        connection.execute(sql(
            "UPDATE code_task_runs SET status = 'blocked', phase = 'done', error = :e, "
            "updated_at = now() WHERE id = :i"),
            {"i": run_id, "e": "Left by a person: the approved plan could not resume, and "
                                "they chose to leave it. Retry it to build from the plan."})
        on_status_written(connection, run_id)
    return True


def _code_task_not_passed(connection, row: dict) -> bool:
    from .run_fencing import template_hold

    return (str(row.get("status") or "") == "repairing"
            or template_hold(connection, str(row["id"])) is not None)


def _close_as_blocked(connection, run_id: str) -> None:
    """End a finished-but-not-passed run BLOCKED, saying why and what to do (never `completed`)."""
    from .run_fencing import template_hold

    row = connection.execute(sql(
        "SELECT status, error, finalize_ctx->>'review_repair_next_run' AS nxt "
        "FROM code_task_runs WHERE id = :i"), {"i": run_id}).mappings().first()
    held = template_hold(connection, run_id)
    nxt = str((row or {}).get("nxt") or "")
    alive = bool(nxt) and connection.execute(sql(
        "SELECT 1 FROM code_task_runs WHERE id = :n"), {"n": nxt}).first() is not None
    if held is not None and not alive:
        error = held["error"]
    elif alive:
        error = (f"Blocked: this attempt failed its checks; the repair continued in {nxt}. "
                 "Open that attempt for its outcome.")
    else:
        error = ("Blocked: the build failed its checks and its repair round never started, so "
                 "nothing is working on it. Open its Checks, then retry it with a note on what "
                 "to fix.")
    connection.execute(sql(
        "UPDATE code_task_runs SET status = 'blocked', phase = 'done', error = :e, "
        "finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
        "|| CASE WHEN CAST(:h AS jsonb) IS NULL THEN '{}'::jsonb "
        "        ELSE jsonb_build_object('template_hold', CAST(:h AS jsonb)) END, "
        "updated_at = now() WHERE id = :i"),
        {"e": error, "h": json.dumps(held) if held is not None else None, "i": run_id})
    on_status_written(connection, run_id)


#: Per run table: which of these runs are an approved plan whose resume never took?
_APPROVED_NOT_RESUMED = {"code_task_runs": _approved_but_not_resumed}

#: Per run table: is a run at its last phase nevertheless NOT passed (so it ends blocked)?
_FINISHED_NOT_PASSED = {"code_task_runs": _code_task_not_passed}


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _complete_code_task_runs(connection, done_ids: list[str]) -> None:
    """Close finished code_task_runs as completed with a real no_pull_request reason if no PR exists."""
    from . import pull_request_owed

    rows = connection.execute(
        sql("SELECT id, spec, state, finalize_ctx, pull_request_url "
            "FROM code_task_runs WHERE id = ANY(:ids)"),
        {"ids": done_ids},
    ).mappings().all()
    by_id = {str(r["id"]): dict(r) for r in rows}
    for run_id in done_ids:
        row = by_id.get(str(run_id))
        if not row:
            continue
        fctx = _json_dict(row.get("finalize_ctx"))
        pr_url = str(row.get("pull_request_url") or "").strip()
        existing_no_pr = fctx.get(pull_request_owed.KEY)
        has_explicit = (
            isinstance(existing_no_pr, dict)
            and str(existing_no_pr.get("reason") or "") not in ("", "unexplained")
        )
        if pr_url or has_explicit:
            connection.execute(
                sql("UPDATE code_task_runs SET status = 'completed', updated_at = now() WHERE id = :id"),
                {"id": run_id},
            )
            continue
        spec = _json_dict(row.get("spec"))
        state = _json_dict(row.get("state"))
        branch = str(fctx.get("work_branch") or fctx.get("branch") or state.get("branch") or "")
        why = pull_request_owed.owed(spec, fctx, branch=branch)
        if why is None:
            on = f" Its work is on branch {branch}." if branch else ""
            why = {
                "reason": "shepherd_completed",
                "words": (
                    "This build finished its stages without a live job to open its pull request, "
                    f"so the shepherd closed it as completed.{on}"
                ),
            }
        connection.execute(
            sql(f"UPDATE code_task_runs SET status = 'completed', updated_at = now(), "
                f"{pull_request_owed.record_clause()} WHERE id = :id"),
            {"id": run_id, "no_pr": pull_request_owed.record_value(why)},
        )


#: Per run table: custom completion updater when finishing without a live job.
_COMPLETE_WITH_REASON = {"code_task_runs": _complete_code_task_runs}


def _quiet_minutes(engine, job_id: str) -> float:
    """How long since this job's run last did anything. 0 when it is unknown."""
    from ..db import begin

    with begin(engine) as c:
        row = c.execute(
            sql("SELECT j.payload->>'run_id' AS run_id, "
                "       EXTRACT(EPOCH FROM (now() - COALESCE(("
                "         SELECT max(created_at) FROM llm_calls l "
                "         WHERE l.code_task_run_id = j.payload->>'run_id'), j.updated_at)))/60 "
                "       AS quiet_min "
                "FROM jobs j WHERE j.id = :i"), {"i": job_id}).mappings().first()
    if not row or not row["run_id"]:
        return 0.0
    return float(row["quiet_min"] or 0)


def report_quiet(engine, job_id: str) -> Optional[float]:
    """Put a run's silence in the Activity Log, long before anything is done about it.

    Observation only — it changes nothing about when the shepherd intervenes. It exists because
    a 27-minute blank in the log is indistinguishable from a dead system, and an operator
    watching one is right to conclude the product is wasting their time.

    Emitted at each five-minute step rather than on every sweep, so a genuinely long stage
    leaves a readable trail instead of a wall of identical rows.
    """
    from ..db import begin

    minutes = _quiet_minutes(engine, job_id)
    if minutes < QUIET_WARN_MINUTES:
        return None
    step = int(minutes // QUIET_WARN_MINUTES) * QUIET_WARN_MINUTES
    try:
        with begin(engine) as c:
            row = c.execute(
                sql("SELECT payload->>'run_id' AS run_id, payload->>'project_id' AS project_id "
                    "FROM jobs WHERE id = :i"), {"i": job_id}).mappings().first()
            if not row or not row.get("run_id"):
                return minutes
            project_id = row.get("project_id")
            if not project_id:
                project_id = c.execute(
                    sql("SELECT project_id FROM code_task_runs WHERE id = :r"),
                    {"r": row["run_id"]}).scalar()
            if not project_id:
                return minutes
            # One row per five-minute step. `emitted_step` makes the sweep idempotent: without
            # it a sweep every 30s would write the same warning sixty times.
            already = c.execute(
                sql("SELECT 1 FROM events WHERE project_id = :p AND entity_id = :r "
                    "AND event_type = 'code_task.quiet' "
                    "AND (data->>'quiet_minutes')::int = :s LIMIT 1"),
                {"p": project_id, "r": row["run_id"], "s": step}).first()
            if already:
                return minutes
            emit_event(
                c, project_id, "code_task.quiet", "shepherd", "code_task_run", row["run_id"],
                {"quiet_minutes": step,
                 "note": "no model call, turn or file since — the run may be installing "
                         "dependencies, running tests, or stuck",
                 "intervenes_at_minutes": NO_PROGRESS_MINUTES},
            )
    except Exception:  # noqa: BLE001 — reporting never breaks the sweep
        pass
    return minutes


def _made_no_progress(engine, job_id: str) -> bool:
    """Has this job's run done ANYTHING recently — a model call, or a file?

    The failure this exists for: one llm_call, zero files, 53 minutes in a stage whose command
    timeout is 120 seconds. By elapsed time it was young; by progress it had been dead for the
    better part of an hour. A long-running task that is still calling models is working.
    """
    from ..db import begin

    with begin(engine) as c:
        row = c.execute(
            sql("SELECT j.payload->>'run_id' AS run_id, "
                "       EXTRACT(EPOCH FROM (now() - COALESCE(("
                "         SELECT max(created_at) FROM llm_calls l "
                "         WHERE l.code_task_run_id = j.payload->>'run_id'), j.updated_at)))/60 "
                "       AS quiet_min "
                "FROM jobs j WHERE j.id = :i"), {"i": job_id}).mappings().first()
    if not row or not row["run_id"]:
        return False
    return float(row["quiet_min"] or 0) > NO_PROGRESS_MINUTES


def sweep_starved_work(engine, settings: Settings, project_id: str, *,
                       actor: str = SHEPHERD_ACTOR) -> dict[str, Any]:
    """Find work that is queued and not progressing, and unblock it.

    This is the sensor the taxonomy was missing. Every other check here is failure-triggered —
    it needs an error, a failed gate, a red health check. A job that is simply never claimed
    produces none of those, so a PRD meeting sat queued for two hours while every check in the
    system reported green.

    Works on the JOBS table, not on code_task_runs, and that is the point: jobs are where every
    kind of work meets — meetings, code tasks, previews, deployments, discovery, agent briefs.
    A sensor built on code_task_runs would have covered exactly the one kind that was not stuck.

    Two remedies, both free and both reversible:
      * the blockers are lower-value      -> demote them, and the queue drains in the order a
                                             person would expect
      * a blocker has held a slot for      -> cancel it; it is wedged, not busy
        hours
    """
    from ..db import begin
    from .jobs import JOB_PRIORITY_BACKGROUND, JobLeaseService

    with begin(engine) as c:
        budget_held_escalated = escalate_budget_held_jobs(
            c, project_id, min_minutes=BUDGET_HOLD_STARVED_MINUTES
        )
        starved = c.execute(
            sql("SELECT id, kind, priority, priority_score, "
                "       EXTRACT(EPOCH FROM (now() - created_at))/60 AS waited_min "
                "FROM jobs WHERE project_id = :p AND status = 'queued' "
                "  AND run_after <= now() "
                "  AND created_at < now() - (:m || ' minutes')::interval "
                "ORDER BY priority ASC, created_at ASC LIMIT 20"),
            {"p": project_id, "m": STARVED_AFTER_MINUTES}).mappings().all()
        holding = c.execute(
            sql("SELECT id, kind, priority, priority_score, "
                "       EXTRACT(EPOCH FROM (now() - updated_at))/60 AS running_min "
                "FROM jobs WHERE project_id = :p AND status IN ('running','leased') "
                "LIMIT 20"), {"p": project_id}).mappings().all()

    if not starved:
        return {"project_id": project_id, "starved": len(budget_held_escalated), "acted": [],
                "budget_held_escalated": budget_held_escalated,
                "note": ("budget-held starved jobs escalated" if budget_held_escalated
                         else "nothing has been waiting long enough to call starved")}

    best_waiting = min(int(r["priority"] or 999) for r in starved)
    acted: list[dict[str, Any]] = []
    lease = JobLeaseService(settings)

    for blocker in holding:
        # A blocker only counts if it OUTRANKS the waiting work. Something more important
        # running first is a queue working correctly, not a fault.
        outranks = (blocker["priority_score"] is not None
                    or int(blocker["priority"] or 999) <= best_waiting)
        if not outranks:
            continue
        wedged = float(blocker["running_min"] or 0) > WEDGED_AFTER_MINUTES
        if not wedged:
            # Report the silence first, at five-minute steps, whatever is decided below. The
            # 27-minute blank that prompted this recovered on its own — so intervention was
            # right to hold off, and the console was wrong to say nothing for 27 minutes.
            report_quiet(engine, blocker["id"])
            wedged = _made_no_progress(engine, blocker["id"])
        if wedged:
            with begin(engine) as c:
                res = lease.cancel_queued_job(
                    c, blocker["id"], force=True, actor=actor,
                    reason=(f"held a worker slot for {int(blocker['running_min'])} min while "
                            f"{len(starved)} job(s) waited"))
            acted.append({"job_id": blocker["id"], "kind": blocker["kind"],
                          "remedy": "cancel_wedged_blocker", "ok": res.get("ok")})
        elif blocker["priority_score"] is not None:
            # A priority_score overrides every band at once. Clearing it is the smallest
            # change that restores the ordering the bands describe.
            with begin(engine) as c:
                c.execute(sql("UPDATE jobs SET priority_score = NULL, "
                              "priority = GREATEST(priority, :b), updated_at = now() "
                              "WHERE id = :i"),
                          {"i": blocker["id"], "b": JOB_PRIORITY_BACKGROUND})
            acted.append({"job_id": blocker["id"], "kind": blocker["kind"],
                          "remedy": "demote_blockers", "ok": True})

    if acted:
        with begin(engine) as c:
            emit_event(c, project_id, "shepherd.unstarved", actor, "project", project_id,
                       {"starved": len(starved), "acted": acted})
    return {"project_id": project_id, "starved": len(starved) + len(budget_held_escalated),
            "waiting": [dict(r) | {"waited_min": round(float(r["waited_min"]), 1)}
                        for r in starved[:5]],
            "budget_held_escalated": budget_held_escalated,
            "acted": acted}


def autopilot(engine, settings: Settings, jobs, project_id: str, *,
              limit: int = 10, actor: str = "shepherd") -> dict[str, Any]:
    """Propose AND apply, for everything the confirmation gate says needs no human.

    `act()` had no caller anywhere in the codebase. `sweep` and `propose` only WROTE proposals,
    so the shepherd could diagnose every failure in the project and never once fix one — which
    is why nothing here has ever repaired itself. The remedy table, the cost estimates and
    `needs_operator_confirmation` were all already built; the loop that turns a decision into an
    action was the missing piece.

    Safety is delegated, not reinvented: a proposal that `propose()` marked `confirm_needed`
    (spend, or a remedy already spent on this run) is left for the operator exactly as before.
    Only the free, idempotent remedies fire unattended.
    """
    from ..db import begin

    candidates: list[str] = [p["run_id"] for p in sweep(engine, settings, project_id, limit=limit)
                             if p.get("run_id")]
    # Proposed on an earlier tick and not acted on yet (deferred, not refused): still candidates,
    # without being proposed again (SWEEP_CANDIDATES_SQL).
    from . import run_liveness
    with begin(engine) as c:
        for r in c.execute(sql(STILL_ACTIONABLE_SQL),
                           {"p": project_id, "l": limit, "naf": NOT_A_FAILURE}).mappings():
            if r["id"] not in candidates and not run_liveness.superseded_by(c, r["id"]):
                candidates.append(r["id"])

    # Runs whose PREVIEW failed are invisible to `sweep`, which only looks at runs that are
    # themselves failed/blocked with no PR. A preview failure happens on a run that SUCCEEDED —
    # it built, it opened a PR, and the thing it produced will not boot. That is precisely the
    # case the operator was staring at, and the sweep could not see it.
    with begin(engine) as c:
        rows = c.execute(
            sql("SELECT p.run_id, count(*) AS failures, "
                "       count(DISTINCT left(coalesce(p.error, ''), 120)) AS signatures "
                "FROM app_previews p "
                "JOIN code_task_runs r ON r.id = p.run_id "
                "WHERE r.project_id = :p AND p.status = 'failed' "
                "  AND NOT EXISTS (SELECT 1 FROM app_previews newer "
                "                  WHERE newer.run_id = p.run_id AND newer.created_at > p.created_at "
                "                  AND newer.status <> 'failed') "
                "  AND NOT EXISTS (SELECT 1 FROM shepherd_escalations e "
                "                  WHERE e.task_ref = p.run_id AND e.status = 'open') "
                "GROUP BY p.run_id ORDER BY max(p.created_at) DESC LIMIT :l"),
            {"p": project_id, "l": limit}).mappings().all()

        for row in rows:
            run_id = row["run_id"]
            if not run_id or run_liveness.superseded_by(c, run_id):
                continue
            # A REPEATED FAILURE IS EVIDENCE, NOT A REASON TO TRY AGAIN.
            #
            # Rebuilding is cheap per attempt and ruinous in aggregate: unbounded, it spent four
            # hours of the only worker lane re-proving one rollup error 28 times. Past the limit
            # the run stops being a candidate and becomes an escalation, which also makes the
            # NOT EXISTS clause above suppress it from here on — the loop closes itself.
            if row["failures"] >= PREVIEW_MAX_ATTEMPTS:
                open_question(
                    c, project_id=project_id, task_ref=run_id,
                    question=(f"This app failed to preview {row['failures']} times"
                              + ("" if row["signatures"] > 1 else " with the same error")
                              + ". Rebuilding it again will not change that. Fix the app, or "
                                "stop previewing this run?"),
                    options=["open a fix task", "stop previewing"],
                    evidence={"failed_previews": row["failures"],
                              "distinct_errors": row["signatures"],
                              "limit": PREVIEW_MAX_ATTEMPTS})
                continue
            if run_id not in candidates:
                candidates.append(run_id)

    # AN AUTONOMOUS REPAIRER MUST NOT STARVE THE QUEUE IT SHARES.
    #
    # The first live run fired six remedies at once. The worker drains ONE job at a time, so
    # those six code-task retries went in front of the operator's PRD meeting and pushed it
    # hours out — repair work crowding out the interactive work it exists to protect. Every
    # 180s tick added more, so the backlog grew faster than it drained.
    #
    # Two bounds. Depth: if real work is already waiting, this tick does nothing. Width: at
    # most MAX_ACTIONS_PER_TICK repairs even when the queue is clear, because a remedy that is
    # worth doing is still worth doing three minutes from now.
    # Starvation FIRST, and deliberately before the depth guard below. A deep queue is exactly
    # the condition in which something is starving, so skipping the check when the queue is
    # deep would blind the sensor in the only situation it exists for.
    # Sensors and cleanup are FREE and always run: they close rows that claim to be working,
    # unstick a starved queue, and cost nothing. Only the part that STARTS WORK is gated.
    unstarved = sweep_starved_work(engine, settings, project_id, actor=actor)
    # A run that cannot move is not progress. Closing it is what stops a card sitting forever.
    abandoned = sweep_abandoned_runs(engine, settings, project_id, actor=actor)
    # Previews need their own rule; see sweep_stale_previews.
    stale_previews = sweep_stale_previews(engine, settings, project_id, actor=actor)
    # Reclaiming disk costs nothing and must run whatever the spend gate says. A preview that
    # can never serve again is holding a full npm install; 31 failed previews had accumulated
    # before anything deleted one, on the same disk the code agent works on.
    try:
        from .preview_service import sweep_preview_workdirs
        workdirs = sweep_preview_workdirs(engine)
    except Exception:  # noqa: BLE001
        logger.debug("sweep_preview_workdirs_failed", exc_info=True)
        workdirs = {"reclaimed": 0, "bytes": 0}

    with begin(engine) as c:
        queue_depth = int(c.execute(
            sql("SELECT count(*) FROM jobs WHERE project_id = :p "
                "AND status IN ('queued','running')"), {"p": project_id}).scalar() or 0)
    if queue_depth > QUEUE_DEPTH_PAUSE:
        return {"project_id": project_id, "considered": len(candidates), "applied": [],
                "deferred": [], "escalated": [], "failed": [], "unstarved": unstarved,
                "abandoned": abandoned, "stale_previews": stale_previews,
                "reclaimed_workdirs": workdirs,
                "paused_because": f"{queue_depth} jobs already queued or running; repair work "
                                  "must not push ahead of the operator's work"}

    if not getattr(settings, "shepherd_autopilot_enabled", False):
        return {"project_id": project_id, "considered": len(candidates), "applied": [],
                "deferred": [], "escalated": [], "failed": [], "unstarved": unstarved,
                "abandoned": abandoned, "stale_previews": stale_previews,
                "reclaimed_workdirs": workdirs,
                "paused_because": "BOSS_SHEPHERD_AUTOPILOT_ENABLED is false — sensors and "
                                  "cleanup ran, but no work was started. Remedies that spend "
                                  "money are opt-in."}

    applied, deferred, escalated, failed = [], [], [], []
    for run_id in candidates[:limit]:
        if len(applied) >= MAX_ACTIONS_PER_TICK:
            deferred.append({"run_id": run_id, "remedy": None,
                             "reason": f"tick cap reached ({MAX_ACTIONS_PER_TICK})"})
            continue
        try:
            proposal = propose(engine, settings, run_id)
        except Exception as exc:  # noqa: BLE001 — one bad run must not stop the sweep
            failed.append({"run_id": run_id, "error": f"{type(exc).__name__}: {exc}"[:160]})
            continue
        if proposal.get("class") == NOT_A_FAILURE or not proposal.get("remedy"):
            continue
        # ESCALATE IS A QUESTION, NOT A REPAIR. It is the remedy whose whole content is "ask a
        # human", so running it through act() reports `applied` with a null outcome — a summary
        # claiming five repairs when two were questions nobody has answered. A shepherd that
        # overstates what it fixed is the same defect as one that fixes nothing quietly.
        if not proposal.get("remedy_action"):
            escalated.append({"run_id": run_id, "class": proposal.get("class_name"),
                              "question": proposal.get("check")})
            continue
        if proposal.get("needs_confirmation"):
            deferred.append({"run_id": run_id, "remedy": proposal.get("remedy"),
                             "reason": "needs operator confirmation"})
            continue
        try:
            result = act(engine, settings, jobs, run_id, actor=actor)
            if not result.get("acted"):
                deferred.append({"run_id": run_id, "remedy": proposal.get("remedy"),
                                 "reason": result.get("refused_because") or "recovery did not execute"})
                continue
            applied.append({"run_id": run_id, "remedy": proposal.get("remedy"),
                            "outcome": result.get("outcome")})
        except Exception as exc:  # noqa: BLE001
            failed.append({"run_id": run_id, "error": f"{type(exc).__name__}: {exc}"[:160]})
    return {"project_id": project_id, "considered": len(candidates),
            "applied": applied, "deferred": deferred, "escalated": escalated,
            "failed": failed, "unstarved": unstarved, "abandoned": abandoned,
            "stale_previews": stale_previews}


def act(engine, settings: Settings, jobs, run_id: str, *,
        actor: str = "shepherd", dry_run: bool = False) -> dict[str, Any]:
    """Propose, and then ACT only if every bound permits it.

    The refusals below are ordered cheapest-to-check first, and each one is a real incident:

      not autonomous      the class needs a human (approval, unknown, conflicts)
      not corroborated    the check failed — never spend on an unconfirmed diagnosis
      needs confirmation  the spend is large relative to this project's budget
      stop verdict        loop, budget, ledger or deadline already said no

    An executed remedy writes its ACTUAL cost and outcome back, which is what makes Phase 3
    calibration possible: a shepherd that cannot be measured cannot be trusted with more.
    """
    from ..db import begin

    p = propose(engine, settings, run_id)
    if p.get("error"):
        return p

    from . import run_liveness

    with begin(engine) as c:
        newer = run_liveness.superseded_by(c, run_id)
        live = run_liveness.progressing(c, settings, run_id)
    refusal = None
    if newer:
        refusal = f"superseded by {newer}: a newer attempt of this work already exists"
    elif live:
        refusal = "the run is making progress; automatic remedies never touch live work"
    elif p["class"] not in AUTONOMOUS_CLASSES:
        refusal = f"class {p['class']} ({p['class_name']}) is not in the autonomous set"
    elif not p["confirmed"]:
        refusal = "the hypothesis was not corroborated; not spending on an unconfirmed diagnosis"
    elif p["needs_confirmation"]:
        refusal = "the estimated spend is large relative to this project's budget"
    elif p["verdict"] != "act":
        refusal = f"bounded: {p['stopped_because']}"
    elif not p["remedy"]:
        refusal = "no actionable remedy"

    if refusal or dry_run:
        p["acted"] = False
        p["refused_because"] = refusal or "dry_run"
        return p

    from .task_shepherd import REMEDIES
    remedy = next((r for r in REMEDIES[p["class"]] if r.id == p["remedy"]), None)
    before = _spent(engine, run_id)
    outcome, new_run = "error", None
    try:
        from .code_task_service import RetryNeedsPerson, retry_code_task
        note = (f"Task Shepherd: {p['class_name']}. {p['check']} "
                f"Applying remedy {remedy.id!r}: {remedy.describe}.")
        no_access = (repo_access_blocker(engine, settings, run_id)
                     if remedy.action in ("retry_code_task", "extend_code_task",
                                          "create_code_task") else None)
        if no_access:
            # A build that cannot reach its repository fails the same way every time; a retry
            # only burns the build slot. Ask the operator to connect it instead.
            escalate_no_repo_access(engine, p.get("project_id"), run_id, no_access)
            outcome = f"no_action: no repository access — {no_access[:160]}"
        elif remedy.action in ("retry_code_task", "extend_code_task"):
            # BACKGROUND: a repair the system chose to do must never queue ahead of a person.
            # Eleven of these went in front of an operator's PRD meeting and it never started.
            # The ceiling is passed EXPLICITLY rather than left to the callee's default: an
            # automated repair and an operator pressing retry are the same function, and only
            # one of them should be stopped by a limit it cannot argue with.
            try:
                res = retry_code_task(engine, settings, jobs, run_id, fix_note=note,
                                      profile=("lean" if remedy.id == "reissue_lean" else None),
                                      job_priority=JOB_PRIORITY_BACKGROUND,
                                      attempt_ceiling=SHEPHERD_MAX_LINEAGE_ATTEMPTS,
                                      automatic=True)
                new_run = res.get("run_id")
                outcome = "started"
            except RetryNeedsPerson as withheld:
                _hand_to_person(engine, run_id, str(withheld))
                outcome = f"no_action: {str(withheld)[:200]}"
            except ValueError as exc:
                # Stopping silently would trade a spend loop for work nobody is told is stuck.
                # The escalation also engages the open-escalation guard in `sweep`, so the run
                # stops being a candidate and the loop closes itself.
                _escalate_exhausted_lineage(engine, p.get("project_id"), run_id, str(exc))
                outcome = f"no_action: {str(exc)[:200]}"
        elif remedy.action == "restart_preview":
            # The cheap remedy, tried first: clone/install/boot are idempotent.
            from .preview_service import start_preview
            res = start_preview(engine, settings, run_id)
            outcome = ("started" if str(res.get("status") or "") not in ("failed", "error")
                       else f"failed: {str(res.get('error') or 'preview failed again')[:160]}")
        elif remedy.action in ("demote_blocking_jobs", "cancel_wedged_jobs"):
            # Starvation is a property of the QUEUE, not of one run, so the remedy runs the
            # sweep rather than acting on this run alone. Wired here too because a remedy that
            # names an action and takes none is not a remedy — the guard that says so is what
            # caught these.
            result = sweep_starved_work(engine, settings,
                                        p.get("project_id") or _project_of(engine, run_id),
                                        actor=actor)
            outcome = "started" if result.get("acted") else "no_action: nothing was starving"
        elif remedy.action in ("redeploy_deployment", "preflight_target"):
            outcome = _act_on_deployment(engine, settings, run_id, remedy.action, actor)
        elif remedy.action == "create_code_task":
            # A REMEDY THAT NAMES AN ACTION AND TAKES NONE IS NOT A REMEDY.
            #
            # Every non-retry action fell through to "no_action": the delivery classes
            # (deploy, health check, canary) and the preview class all recorded a decision and
            # did nothing about it. The shepherd looked like it was working — ledger rows,
            # reasoning rows, predicted costs — while no fix was ever opened. Autonomy has to
            # end in an action or it is only bookkeeping.
            new_run = _open_fix_task(engine, settings, jobs, run_id, p, remedy, note)
            outcome = "started" if new_run else "failed: could not open fix task"
        else:
            outcome = "no_action"
    except Exception as exc:  # noqa: BLE001 — a failed remedy is data, not a crash
        outcome = f"failed: {type(exc).__name__}: {exc}"[:200]

    with begin(engine) as c:
        c.execute(
            sql("UPDATE shepherd_ledger SET status='used', used_at=now(), outcome=:o, "
                "cost_usd_micros=:cu WHERE task_ref=:t AND failure_class=:fc AND remedy_id=:rm"),
            {"o": outcome, "cu": int(max(0.0, _spent(engine, run_id) - before) * 1e6),
             "t": run_id, "fc": p["class"], "rm": p["remedy"]})
        c.execute(
            sql("UPDATE shepherd_reasoning SET actual_outcome=:o WHERE task_ref=:t "
                "AND step_no=:n"), {"o": outcome, "t": run_id, "n": p["step"]})
        emit_event(c, p.get("project_id") or _project_of(engine, run_id), "shepherd.acted",
                   actor, "code_task_run", run_id,
                   {"remedy": p["remedy"], "class": p["class"], "outcome": outcome,
                    "successor_run": new_run, "predicted_usd": p["estimated_cost_usd"]})
    p.update({"acted": True, "outcome": outcome, "successor_run": new_run})
    return p




def describe_undeployable(*, status: str, repo: str, targets: list) -> str:
    """Explain why an app cannot be deployed, in terms the operator can act on.

    Pure on purpose. This was inline inside a database branch, which meant the wording could
    only be exercised by reaching production -- and it reached production saying "this app has
    never been deployed, so there is no build to re-ship" to an operator who already knew the
    app had a staging target and no production one. Two different problems, one sentence, no
    options.

    Split out so every failure state can be driven from a table in the tests: no targets at all,
    staging but no production, a live target that exists but is not active, a build that never
    completed. The agent's answer is only as good as the facts it is handed.
    """
    envs = [str(t.get("environment") or "?").lower() for t in targets]
    live = [t for t in targets if is_production_environment(t.get("environment"))]

    if not targets:
        where = "This app has NO deployment targets configured at all."
        options = ("The only way forward is to create a target for the environment they want, "
                   "then deploy to it.")
    else:
        have = ", ".join(f"{t.get('environment')} ({t.get('status')})" for t in targets)
        where = f"This app HAS deployment targets: {have}."
        if not live:
            others = ", ".join(sorted({str(t.get("environment")) for t in targets}))
            where += (" There is no production/live target, so \"deploy to live\" has nowhere "
                      "to go yet.")
            options = (f"Real options: deploy to an environment that DOES have a target "
                       f"({others}), or create the missing production target first.")
        elif any(str(t.get("status") or "").lower() not in ("active", "ready") for t in live):
            bad = ", ".join(f"{t.get('environment')}={t.get('status')}" for t in live)
            where += f" The live target exists but is not usable ({bad})."
            options = ("Real options: fix or re-activate that target, or deploy to another "
                       "environment meanwhile.")
        else:
            options = ("A live target exists and looks usable, so the missing piece is the "
                       "deployment run itself.")

    build = ""
    if status and status.lower() not in ("completed", "succeeded", "passed"):
        build = (f" Note the build run is '{status}' — if no build ever completed, deploying "
                 "cannot work until one does, and that is a REBUILD, which costs money.")

    return (
        "no_action: there is no deployment run for this app yet, so there is nothing to "
        "re-ship" + (f" (its build run is {status})" if status else "")
        + f". Repo: {repo}. {where}{build} {options}"
        + " TELL THE OPERATOR THIS STATE PLAINLY — which environments exist, which do not, and "
          "what that means for what they asked. They can see the console; a bare 'not possible' "
          "reads as BOSS not knowing. Then lay out the real options and let them choose. Put "
          "each option they can actually take behind a propose_action BUTTON — an option "
          "described in prose is not an option they can take. "
          "DO NOT substitute a build for a deploy — they are different actions and one costs "
          "money."
    )


def redeploy_latest_deployment(engine, settings, run_id: str, actor: str) -> Optional[dict]:
    """Redeploy this build's latest deployment and return what the redeploy returned — the NEW
    deployment run's id included. None when the build was never deployed.

    `_act_on_deployment` reduces the outcome to "started" / "failed: …", which is all the
    shepherd's remedy needs. A workflow's `redeploy` step needs more: the id of the deployment
    it started, so it can WAIT for it. Without that the step went green on "started" while the
    deployment it had begun went on to fail its health check, unseen.
    """
    from ..db import begin
    from .delivery_pipeline import redeploy

    with begin(engine) as c:
        row = c.execute(
            sql("SELECT id FROM deployment_runs "
                "WHERE release_packet->>'code_task_run_id' = :i "
                "ORDER BY created_at DESC LIMIT 1"),
            {"i": run_id}).mappings().first()
    if not row:
        return None
    return redeploy(engine, settings, row["id"], actor=actor)


def _act_on_deployment(engine, settings, run_id: str, action: str, actor: str) -> str:
    """Carry out the two DEPLOY_FAILED remedies against this run's latest deployment.

    Both were declared when the delivery classes were added and neither was ever wired, so a
    failed deployment recorded a remedy and sat there. `redeploy_deployment` is safe to take
    unattended because transfer and docker steps are idempotent; `preflight_target` only reads.
    """
    from ..db import begin

    with begin(engine) as c:
        row = c.execute(
            # `deployment_target_id` is the column; `target_id` does not exist. Every caller of
            # this path — the shepherd's DEPLOY_FAILED remedy since it was written, and now the
            # redeploy tool — failed on it, silently, because the exception was swallowed into
            # "no deployment run for this task". BOSS found this itself when an operator finally
            # asked it to retry a deployment, and correctly reported it as a framework bug
            # rather than an application one.
            sql("SELECT id, deployment_target_id AS target_id FROM deployment_runs "
                "WHERE release_packet->>'code_task_run_id' = :i "
                "ORDER BY created_at DESC LIMIT 1"),
            {"i": run_id}).mappings().first()
    if not row:
        # THE MESSAGE IS THE GUARDRAIL.
        #
        # This said only "no deployment run for this task". Asked to deploy an app whose last
        # build had FAILED, the agent read that, silently called retry_code_task instead, and
        # started a build worth minutes and real money — then described it as "retried the
        # failed task, which will redeploy". The operator could not see that a build had begun.
        #
        # A distant instruction in the system prompt did not prevent it, so the correction goes
        # where the model is actually standing when it decides: in the result it just received.
        # SAY WHAT IS ACTUALLY THERE, NOT JUST WHAT IS MISSING.
        #
        # This returned one sentence -- "never deployed, no build to re-ship" -- and the agent
        # relayed exactly that. The operator already knew more than BOSS was saying: the app has
        # a STAGING target and no production one, which is a different problem with different
        # options. BOSS had even found that a turn earlier and then dropped it.
        #
        # A refusal the operator cannot act on is a dead end. The tool result now carries the
        # concrete state -- which environments exist, which are missing, what the build did --
        # so the agent has something to have a conversation about instead of a wall.
        status, repo, targets = "", "", []
        try:
            with begin(engine) as c:
                r = c.execute(
                    sql("SELECT status, project_id, spec->>'owner' AS owner, "
                        "       spec->>'repo' AS repo "
                        "FROM code_task_runs WHERE id = :i"),
                    {"i": run_id}).mappings().first() or {}
                status = str(r.get("status") or "")
                repo = f"{r.get('owner') or '?'}/{r.get('repo') or '?'}"
                if r.get("repo") and r.get("project_id"):
                    targets = [dict(t) for t in c.execute(
                        sql("SELECT environment, status, app_name FROM deployment_targets "
                            "WHERE project_id = :p AND repo = :r "
                            "ORDER BY environment"),
                        {"p": r["project_id"], "r": r["repo"]}).mappings().all()]
        except Exception:  # noqa: BLE001 — never let the explanation break the refusal
            pass

        return describe_undeployable(status=status, repo=repo, targets=targets)

    if action == "redeploy_deployment":
        from .delivery_pipeline import redeploy
        res = redeploy(engine, settings, row["id"], actor=actor)
        status = str(res.get("status") or "")
        return "started" if status not in ("failed", "error") else f"failed: {status}"

    # preflight_target — read-only: prove the host is reachable before shipping to it again.
    from .deployment_fleet import verify_host
    with begin(engine) as c:
        host_id = c.execute(sql("SELECT host_id FROM deployment_targets WHERE id = :i"),
                            {"i": row["target_id"]}).scalar()
        if not host_id:
            return "no_action: target has no host to preflight"
        report = verify_host(c, settings, host_id=host_id)
    problems = (report.get("last_preflight") or report).get("problems") or []
    return "started" if not problems else f"failed: {'; '.join(str(x) for x in problems)[:160]}"


def _open_fix_task(engine, settings, jobs, run_id: str, p: dict, remedy, note: str):
    """Open a scoped repair task against the run that failed, carrying the EVIDENCE.

    Not a retry of the original brief: that brief already succeeded on its own terms. What
    failed is downstream — the preview would not boot, the health gate went red, the canary
    regressed — so the task has to say what broke and hand over the log. A repair agent told
    only "it does not work" guesses, and guessing is how a Vite preview script ended up in a
    repo that has no Vite.
    """
    from ..db import begin
    from .code_task_service import start_code_task

    with begin(engine) as c:
        run = c.execute(
            sql("SELECT project_id, title, spec FROM code_task_runs WHERE id=:i"),
            {"i": run_id}).mappings().first()
    if not run:
        return None
    spec = run["spec"]
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except ValueError:
            spec = {}
    spec = spec or {}

    # STRUCTURED FINDINGS FIRST (BOSSAPP-960): the shepherd used to pass a one-line note and a
    # truncated blob; the fix task now gets the failing tests/errors parsed out of that blob in
    # the same FINDING grammar every other repair path speaks, with the raw output kept below.
    from .repair_findings import evidence_block

    evidence = evidence_block(str(p.get("evidence") or p.get("check") or ""))[:4000]
    instructions = (
        f"{note}\n\n"
        f"The change in run {run_id} merged or completed, but the step AFTER it failed: "
        f"{p.get('class_name')}.\n\n"
        f"EVIDENCE (the actual failure output):\n{evidence}\n\n"
        "Fix the APPLICATION so this step passes. Constraints:\n"
        "- Do NOT introduce a build system, framework or preview harness the repo does not "
        "already use. If a tool is missing, that is a finding to report, not a dependency to "
        "add.\n"
        "- Keep the change as small as the failure requires; do not refactor around it.\n"
        "- If the failure is environmental rather than a code defect, say so and change "
        "nothing."
    )
    try:
        with begin(engine) as c:
            return start_code_task(
                c, project_id=run["project_id"], task_id=None,
                title=f"Auto-repair: {p.get('class_name')} — {str(run['title'])[:90]}",
                instructions=instructions,
                acceptance_criteria=[
                    f"the {p.get('class_name')} that failed for {run_id} now passes",
                    "no new build system or framework was added to the repo",
                ],
                test_commands=list(spec.get("test_commands") or []),
                owner=spec.get("owner") or settings.target_github_owner,
                repo=spec.get("repo") or settings.target_github_repo,
                # The failed run's own base, else None: the pipeline resolves the project's
                # branch (build_base_branch), never a "main" placeholder.
                base_branch=spec.get("base_branch") or None,
                finalize_ctx={"source": "shepherd"},
                jobs=jobs, open_pr=True, job_priority=JOB_PRIORITY_BACKGROUND,
            )
    except Exception:  # noqa: BLE001 — a remedy that cannot start is data, not a crash
        return None


def _spent(engine, run_id: str) -> float:
    from ..db import begin
    with begin(engine) as c:
        v = c.execute(sql("SELECT COALESCE(SUM(cost_usd_micros),0)/1e6 FROM llm_calls "
                          "WHERE code_task_run_id=:i"), {"i": run_id}).scalar()
    return float(v or 0.0)


def _project_of(engine, run_id: str) -> str:
    from ..db import begin
    with begin(engine) as c:
        return c.execute(sql("SELECT project_id FROM code_task_runs WHERE id=:i"),
                         {"i": run_id}).scalar() or ""


# --------------------------------------------------------------------------- #
# Phase 3 — calibration. "Is it actually reasoning?" as a measurable question.
# --------------------------------------------------------------------------- #
def calibration(connection, project_id: str) -> dict[str, Any]:
    """Predicted vs actual, per remedy. The console's honesty panel.

    A shepherd that consistently under-estimates is not reasoning, it is pattern-matching with
    a confident tone — and under-estimating is the direction that starts work it cannot
    finish. Surfacing the ratio makes that impossible to hide behind a total.
    """
    rows = connection.execute(
        sql("""
            SELECT r.remedy_chosen AS remedy, r.failure_class,
                   count(*) AS n,
                   avg(r.predicted_cost_usd_micros)/1e6 AS predicted_usd,
                   avg(l.cost_usd_micros)/1e6 AS actual_usd,
                   count(*) FILTER (WHERE l.outcome = 'started') AS applied,
                   count(*) FILTER (WHERE r.check_confirmed) AS corroborated
            FROM shepherd_reasoning r
            LEFT JOIN shepherd_ledger l
                   ON l.task_ref = r.task_ref AND l.remedy_id = r.remedy_chosen
            WHERE r.project_id = :p AND r.remedy_chosen IS NOT NULL
            GROUP BY 1, 2 ORDER BY 3 DESC
        """), {"p": project_id}).mappings().all()
    out = []
    for r in rows:
        pred = float(r["predicted_usd"] or 0)
        actual = float(r["actual_usd"] or 0)
        out.append({
            "remedy": r["remedy"], "failure_class": int(r["failure_class"] or 0),
            "n": int(r["n"]), "predicted_usd": round(pred, 2),
            "actual_usd": round(actual, 2),
            "ratio": round(actual / pred, 2) if pred else None,
            "corroborated_pct": round(100.0 * int(r["corroborated"]) / int(r["n"]), 0),
        })
    return {"project_id": project_id, "remedies": out}


# --------------------------------------------------------------------------- #
# Phase 4 — watching work that is still running
# --------------------------------------------------------------------------- #
def _inflight_snapshots(connection, project_id: str, limit: int = 50, *,
                        horizon_seconds: Optional[float] = None) -> list:
    """Facts about every in-flight run in this project, in one pass.

    One query on purpose. Asking per-run invites a shepherd that is itself the slow thing on
    the box, and the duplicate check needs the whole set anyway — "is there an older run like
    this one" is not answerable a row at a time.
    """
    from . import run_liveness
    from .code_task_service import work_fingerprint
    from .shepherd_watch import ORPHAN_LEASE_MINUTES, RunSnapshot

    if horizon_seconds is None:
        horizon_seconds = run_liveness.stall_horizon_seconds(None)

    rows = connection.execute(
        sql("""
            SELECT r.id, r.project_id, r.status, r.phase, r.title,
                   r.spec->>'work_fingerprint' AS fp, r.spec AS spec,
                   r.error AS run_error,
                   COALESCE(r.finalize_ctx->>'root_run_id', r.id) AS root_run,
                   EXTRACT(EPOCH FROM (now() - r.created_at))/60.0 AS mins_running,
                   EXTRACT(EPOCH FROM (now() - r.updated_at))/60.0 AS mins_since_update,
                   r.created_at,
                   j.lease_owner, j.ever_leased, j.deferred_mins, j.ended_mins, j.last_error_msg,
                   EXTRACT(EPOCH FROM (now() - COALESCE(j.heartbeat_at, j.created_at)))/60.0
                     AS mins_since_heartbeat,
                   j.status AS job_status,
                   EXTRACT(EPOCH FROM (now() - GREATEST(r.updated_at, COALESCE(
                       (SELECT max(t.created_at) FROM agent_turns t
                        WHERE t.code_task_run_id = r.id), r.updated_at))))
                     AS secs_since_activity,
                   (SELECT n.id FROM code_task_runs n WHERE """ + _SUPERSEDES + """
                    ORDER BY n.created_at DESC LIMIT 1) AS superseded_by
            FROM code_task_runs r
            LEFT JOIN LATERAL (
                SELECT lease_owner, heartbeat_at, created_at, status,
                       EXTRACT(EPOCH FROM (run_after - now()))/60.0 AS deferred_mins,
                       EXTRACT(EPOCH FROM (now() - updated_at))/60.0 AS ended_mins,
                       last_error->>'message' AS last_error_msg,
                       (lease_owner IS NOT NULL OR heartbeat_at IS NOT NULL) AS ever_leased
                FROM jobs
                WHERE payload->>'run_id' = r.id ORDER BY created_at DESC LIMIT 1
            ) j ON TRUE
            WHERE r.project_id = :p
              AND (r.status IN ('running', 'queued')
                   -- Failures are in scope now. This clause read `status IN (running, queued)`,
                   -- so a run that DIED was outside the shepherd's field of view entirely: a
                   -- build killed by a SIGTERM at seventeen minutes stayed failed until a
                   -- person happened to look and ask why nothing had noticed. A watchdog that
                   -- cannot see failures is not watching for the thing most worth watching.
                   --
                   -- Bounded by age so a sweep does not re-litigate months of history every
                   -- two minutes; anything older than this is a person's to judge.
                   OR (r.status = 'failed'
                       AND r.updated_at > now() - interval '6 hours'))
            ORDER BY r.created_at ASC LIMIT :l
        """), {"p": project_id, "l": limit}).mappings().all()

    # The earliest in-flight run for each fingerprint is the keeper; every later one with the
    # same fingerprint is redundant. Rows arrive oldest-first, so first-seen wins.
    # Runs created before the fingerprint was introduced have none stored. Computing it here
    # from the same fields, with the same function, means the shepherd can still recognise the
    # backlog it was built for — otherwise the seven duplicates that prompted all of this
    # would be exactly the ones it could not see.
    fps: dict[str, Optional[str]] = {}
    for row in rows:
        fp = row["fp"]
        if not fp:
            spec = row["spec"] or {}
            if spec.get("instructions"):
                fp = work_fingerprint(
                    project_id=row["project_id"], owner=spec.get("owner") or "",
                    repo=spec.get("repo") or "", base_branch=spec.get("base_branch") or "",
                    title=row["title"] or "",
                    # Stored instructions carry the engine's appended deployability note;
                    # the note is identical for every task, so it cannot make two different
                    # specs collide, and stripping it is not worth a second code path.
                    instructions=spec.get("instructions") or "")
        fps[row["id"]] = fp

    first_by_fp = keepers_by_fingerprint(rows, fps)

    median, samples = _latency_baseline(connection, project_id)
    since_lease = _minutes_since_any_lease(connection, project_id)
    # How often the platform has already killed each piece of work, counted over the whole
    # lineage. A per-run count is always zero -- every retry is a new row -- so the cap that
    # stops an unbounded retry loop would never bind.
    platform_retries = {
        r[0]: int(r[1]) for r in connection.execute(sql("""
            SELECT COALESCE(finalize_ctx->>'root_run_id', id) AS root, count(*) - 1
            FROM code_task_runs
            WHERE project_id = :p AND status = 'failed'
            GROUP BY 1"""), {"p": project_id}).all()
    }
    identical_failures = {
        (str(r[0]), str(r[1])): int(r[2]) for r in connection.execute(sql("""
            SELECT COALESCE(finalize_ctx->>'root_run_id', id) AS root,
                   left(lower(trim(coalesce(error, ''))), 120) AS sig,
                   count(*) AS n
            FROM code_task_runs
            WHERE project_id = :p AND status = 'failed'
              AND trim(coalesce(error, '')) <> ''
            GROUP BY 1, 2"""), {"p": project_id}).all()
    }
    snaps = []
    for row in rows:
        fp = fps.get(row["id"])
        keeper = first_by_fp.get(fp) if fp else None
        err_sig = (row["run_error"] or "").strip().lower()[:120]
        snaps.append(RunSnapshot(
            run_id=row["id"], project_id=row["project_id"], status=row["status"],
            phase=row["phase"] or "", title=row["title"] or "",
            minutes_running=float(row["mins_running"] or 0.0),
            minutes_since_update=float(row["mins_since_update"] or 0.0),
            work_fingerprint=fp,
            duplicate_of=keeper if (keeper and keeper != row["id"]) else None,
            # "Has a worker" means one that is STILL THERE. The first version asked only
            # whether `lease_owner` was set, so a worker that died 37 days ago holding the
            # lease still counted as live — and ten runs wedged in `coding` since July fell
            # through to "stalled, ask a human" instead of "orphaned, take it back". A lease
            # is a claim with a heartbeat; without the heartbeat it is just a name.
            has_live_worker=(bool(row["lease_owner"]) and row["job_status"] == "running"
                             and row["mins_since_heartbeat"] is not None
                             and float(row["mins_since_heartbeat"]) < ORPHAN_LEASE_MINUTES),
            minutes_since_heartbeat=(float(row["mins_since_heartbeat"])
                                     if row["mins_since_heartbeat"] is not None else None),
            has_job=row["job_status"] is not None,
            job_status=row["job_status"],
            job_deferred_minutes=(float(row["deferred_mins"])
                                  if row["deferred_mins"] is not None else None),
            job_ended_minutes=(float(row["ended_mins"])
                               if row["ended_mins"] is not None else None),
            job_last_error=row["last_error_msg"],
            run_error=row["run_error"],
            # How many times this same work has already died on the platform. Counted across
            # the LINEAGE, not the row: each retry is a new run, so counting per-run would
            # always read zero and the cap would never bind.
            platform_retries=platform_retries.get(row["root_run"], 0),
            identical_failures=identical_failures.get((str(row["root_run"]), err_sig), 0)
            if err_sig else 0,
            was_leased=bool(row["ever_leased"]),
            minutes_since_any_lease=since_lease,
            median_minutes=median, sample_size=samples,
            progressing=run_liveness.is_progressing(
                status=row["status"],
                seconds_since_activity=(float(row["secs_since_activity"])
                                        if row["secs_since_activity"] is not None else None),
                horizon_seconds=horizon_seconds,
                executing=run_liveness.executing(connection, row["id"])),
            # The same "same work" rule as start_code_task's dedupe, for a dead run the lineage
            # SQL above did not cover (run_liveness.superseded_by).
            superseded_by=row["superseded_by"] or (
                run_liveness.same_work_in_flight(connection, row["id"])
                if row["status"] == "failed" else None),
        ))
    return snaps


def _minutes_since_any_lease(connection, project_id: str):
    """How long since ANY job here was claimed — the queue's pulse, not one run's.

    Distinguishes "this run is unlucky" from "nothing is consuming the queue". Without it a
    dead worker looks like eight independently unlucky tasks, and the shepherd proposes eight
    task-level remedies for one platform problem.
    """
    row = connection.execute(
        sql("SELECT EXTRACT(EPOCH FROM (now() - MAX(GREATEST("
            "  COALESCE(heartbeat_at, to_timestamp(0)), "
            "  COALESCE(updated_at, to_timestamp(0))))))/60.0 AS mins "
            "FROM jobs WHERE project_id = :p AND lease_owner IS NOT NULL"),
        {"p": project_id}).mappings().first()
    if row and row["mins"] is not None:
        return float(row["mins"])

    # Nothing here was EVER claimed. That is not "unknown" — it is the most starved a queue
    # can be, and reading the NULL as unknown is why ten runs queued for 37 days came back
    # "stalled, ask a human" instead of "nobody is consuming this queue". Fall back to the age
    # of the oldest waiting job: how long the queue has gone undrained.
    row = connection.execute(
        sql("SELECT EXTRACT(EPOCH FROM (now() - MIN(created_at)))/60.0 AS mins "
            "FROM jobs WHERE project_id = :p "
            "  AND status NOT IN ('completed','failed','cancelled')"),
        {"p": project_id}).mappings().first()
    return float(row["mins"]) if row and row["mins"] is not None else None


IN_FLIGHT_STATUSES = ("running", "queued")


def keepers_by_fingerprint(rows, fps: dict) -> dict:
    """For each piece of work, the run that is ALREADY DOING IT. Later ones are redundant.

    ONLY WORK THAT IS ACTUALLY IN FLIGHT CAN BE A KEEPER. The cancel this feeds says "identical
    work is already RUNNING", and its safety argument is that the earlier run has more banked
    and is still producing. Both are true only of a run in flight.

    This used to take the oldest row of each fingerprint, which was correct while the sweep
    selected `status IN ('running','queued')` and nothing else. When the query was widened so
    the shepherd could WATCH failures, this was left alone — and a failed run is usually the
    oldest. A dead run became the keeper, and every retry was cancelled on sight as a duplicate
    of work that had finished hours before.

    Retries are exactly what this breaks: a retry has the same fingerprint as the attempt it
    repeats, by construction. The button did nothing, five times in a row, and the reason
    appeared only in the cancelled row's error. Anything terminal — failed, completed,
    cancelled — is history, not a keeper.
    """
    first: dict = {}
    for row in rows:
        if row["status"] not in IN_FLIGHT_STATUSES:
            continue
        fp = fps.get(row["id"])
        if fp and fp not in first:
            first[fp] = row["id"]
    return first


def _latency_baseline(connection, project_id: str) -> tuple:
    """How long this project's finished runs actually take. Measured, never assumed.

    A constant here would flag every task in a slow repo and miss a wedged one in a fast
    project. Only successful runs count: a run that failed after four minutes is not evidence
    of how long the work takes.
    """
    row = connection.execute(
        sql("""
            SELECT count(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (
                     ORDER BY EXTRACT(EPOCH FROM (updated_at - created_at))/60.0
                   ) AS median_minutes
            FROM code_task_runs
            WHERE project_id = :p AND status = 'completed'
              AND updated_at > created_at
              AND created_at > now() - interval '30 days'
        """), {"p": project_id}).mappings().first()
    if not row or not row["n"]:
        return None, 0
    return (float(row["median_minutes"]) if row["median_minutes"] else None), int(row["n"])


def _cancel_run(connection, run_id: str, reason: str) -> int:
    """Stop a run and the job carrying it.

    Both, or neither matters: leaving the job queued means a worker picks up a cancelled run
    and does the work anyway, which is the whole cost we were trying not to pay.
    """
    changed = connection.execute(
        sql("UPDATE code_task_runs SET status='cancelled', phase='cancelled', "
            "error=:e, updated_at=now() WHERE id=:i AND status IN ('running','queued')"),
        {"i": run_id, "e": reason[:500]}).rowcount
    on_status_written(connection, run_id)
    connection.execute(
        sql("UPDATE jobs SET status='cancelled', updated_at=now() "
            "WHERE payload->>'run_id' = :i AND status IN ('queued','running')"),
        {"i": run_id})
    return changed


def _fail_run(connection, run_id: str, reason: str) -> int:
    """Stop claiming a run is alive when nothing can advance it.

    Not a cancellation — nobody chose to stop this; it was already over and the row had not
    noticed. Saying so is the whole value: a console listing ten runs as "Queued — running…"
    that will never move is worse than one listing ten failures, because the first invites
    waiting.
    """
    changed = connection.execute(
        sql("UPDATE code_task_runs SET status='failed', phase='abandoned', error=:e, "
            "updated_at=now() WHERE id=:i AND status IN ('running','queued')"),
        {"i": run_id, "e": reason[:500]}).rowcount
    on_status_written(connection, run_id)
    return changed


def _retry_run(engine, settings, jobs, run_id: str, reason: str) -> int:
    """Run the work again, as a new attempt in the same lineage.

    A retry is the one remedy the shepherd lacked, and the only correct response to work that
    died without a verdict: the run is terminal, so requeueing its job does nothing, and
    cancelling something already failed is meaningless.

    Reuses retry_code_task rather than reimplementing it, so an automatic attempt is the same
    object as an operator-pressed one -- same lineage, same branch, same resume logic that
    keeps whatever the killed attempt had already written.

    Returns 1 when a new attempt exists, 0 when it does not, so the caller can tell a real
    remedy from an announcement.
    """
    from ..db import begin
    from . import run_liveness
    from .code_task_service import RetryNeedsPerson, retry_code_task

    # Never retry what has already been retried: a newer attempt (lineage, a person's Retry on
    # the workflow step, the same work) is the live one, and a second retry only races it.
    with begin(engine) as c:
        newer = run_liveness.superseded_by(c, run_id)
    if newer:
        logger.info("shepherd: not retrying %s — superseded by %s", run_id, newer)
        return 0
    try:
        # No actor parameter: retry_code_task records lineage, not authorship. The
        # shepherd.retry event below is what attributes this to the shepherd.
        # BACKGROUND: an automatic retry never takes a build slot ahead of a person.
        # automatic=True: under the grant the person gave this build, or not at all — and never
        # a build that died before this BOSS started (crun_18eaa450: retried an hour after an
        # upgrade and refused, "No one's authority covers this build").
        result = retry_code_task(
            engine, settings, jobs, run_id,
            fix_note=f"Automatic retry by the task shepherd: {reason}",
            job_priority=JOB_PRIORITY_BACKGROUND,
            attempt_ceiling=SHEPHERD_MAX_LINEAGE_ATTEMPTS,
            automatic=True,
        )
    except RetryNeedsPerson as withheld:
        _hand_to_person(engine, run_id, str(withheld))
        return 0
    except Exception as error:  # noqa: BLE001
        logger.warning("shepherd: retry of %s failed: %s", run_id, error)
        return 0
    if (result or {}).get("created") is False:
        # DEDUPED, NOT RETRIED: the same work was already in flight and start_code_task returned
        # THAT run. Counting it as a new attempt is what retried crun_37f4ccef 17 times in half
        # an hour (each one a code_task.duplicate_suppressed). It is superseded; say so once.
        logger.info("shepherd: not retrying %s — the same work is already running as %s",
                    run_id, result.get("run_id"))
        return 0
    return 1 if (result or {}).get("run_id") else 0


def _requeue_run(connection, run_id: str) -> int:
    """Hand an orphaned run back to the queue: clear the dead lease, make it claimable.

    Returns the number of jobs actually freed. Zero means the remedy did not apply — a job
    nobody ever leased has nothing to put back — and the caller must NOT report that as a fix.
    """
    changed = connection.execute(
        sql("UPDATE jobs SET status='queued', lease_owner=NULL, lease_token_hash=NULL, "
            "lease_expires_at=NULL, run_after=now(), updated_at=now() "
            "WHERE payload->>'run_id' = :i AND status='running'"),
        {"i": run_id}).rowcount
    if changed:
        connection.execute(
            sql("UPDATE code_task_runs SET phase='queued', updated_at=now() WHERE id=:i"),
            {"i": run_id})
    return changed


def projects_with_running_work(engine) -> list:
    """Every project that currently has something in flight.

    The worker is not project-scoped, and neither is neglect: a shepherd that only watches
    the project someone remembered to name is not watching.
    """
    from ..db import begin
    with begin(engine) as c:
        rows = c.execute(
            sql("SELECT DISTINCT project_id FROM code_task_runs "
                "WHERE status IN ('running','queued')")).mappings().all()
    return [r["project_id"] for r in rows]


def projects_with_unsettled_runs(engine) -> list:
    """Every project with a run that claims to be working (_RUN_TABLES' working statuses).

    Wider than projects_with_running_work: a project whose only rows are `repairing` or
    `blocked` has nothing for `watch` to look at, and is exactly where abandoned rows pile up."""
    from ..db import begin
    found: list = []
    with begin(engine) as c:
        for table, _id_col, working in _RUN_TABLES:
            try:
                with c.begin_nested():
                    found += [r[0] for r in c.execute(
                        sql(f"SELECT DISTINCT project_id FROM {table} "
                            "WHERE status = ANY(:w)"), {"w": list(working)}).all()]
            except Exception:  # noqa: BLE001 — one missing table must not stop the rest
                continue
    return sorted({str(p) for p in found if p})


def watch_all(engine, settings: Settings, *, dry_run: bool = False,
              actor: str = "shepherd", class_modes: Optional[dict] = None,
              jobs=None) -> dict[str, Any]:
    """Watch in-flight work across every project that has any, and close abandoned runs in
    every project that has them.

    THE SWEEP IS NOT ONE PROJECT'S. sweep_abandoned_runs ran only inside `autopilot`, which the
    worker calls for its one default project; every other project's handed-off and orphaned
    runs claimed to be working forever. On the laptop 41 of boss-platform's builds sat
    `repairing` at phase 'done' for up to ten days, all listed as Running, while boss-dogfood
    (the default) had none. Closing a row nothing can advance is free and idempotent, so it runs
    for every project here, as `watch` already does.
    """
    results = [watch(engine, settings, p, dry_run=dry_run, actor=actor,
                     class_modes=class_modes, jobs=jobs)
               for p in projects_with_running_work(engine)]
    closed = 0
    if not dry_run:
        for p in projects_with_unsettled_runs(engine):
            try:
                closed += int(sweep_abandoned_runs(engine, settings, p, actor=actor)
                              .get("closed_total") or 0)
            except Exception:  # noqa: BLE001 — a shepherd that stops on one project misses the rest
                logger.debug("sweep_abandoned_runs failed for %s", p, exc_info=True)
    return {
        "abandoned_closed": closed,
        "projects": len(results),
        "in_flight": sum(r["in_flight"] for r in results),
        "acted": [a for r in results for a in r["acted"]],
        "escalated": [e for r in results for e in r["escalated"]],
        "ineffective": [i for r in results for i in r.get("ineffective", [])],
        "dry_run": dry_run,
    }


def _record_observation(engine, project_id: str, snap, verdict, mode: str, *,
                        acted: bool, dry_run: bool) -> None:
    """Write down what the shepherd concluded, whether or not it did anything.

    The ledger is what makes readiness measurable instead of remembered. Without it, shadow
    mode is a promise to review something that produces no output — the flag stays off, the
    evidence lives nowhere, and re-enabling months later reintroduces the bugs it was switched
    off for.

    Never fails the sweep: a shepherd that stops watching because it could not write a note
    has its priorities backwards.
    """
    if dry_run:
        return
    from ..db import begin
    try:
        with begin(engine) as c:
            c.execute(
                sql("INSERT INTO shepherd_watch_observations "
                    "(id, project_id, run_id, watch_class, class_name, action, mode, acted, "
                    " reason, evidence) "
                    "VALUES (:i, :p, :r, :k, :n, :a, :m, :ac, :why, CAST(:e AS JSONB))"),
                {"i": make_id("shobs"), "p": project_id, "r": snap.run_id,
                 "k": verdict.klass, "n": verdict.name, "a": verdict.action, "m": mode,
                 "ac": acted, "why": verdict.reason[:1000],
                 "e": json.dumps(verdict.evidence, default=str)})
    except Exception:  # noqa: BLE001
        pass


def readiness(engine, project_id: Optional[str] = None, *, days: int = 30) -> dict[str, Any]:
    """Per class: what it has judged, how often it was overruled, and whether to trust it.

    Written to be read by someone who has forgotten this component exists. If shadow mode is
    going to hold a capability back, something has to say — unprompted — "this class has
    judged forty runs and was never overruled, promote it or say why not". Otherwise the safe
    option quietly becomes the permanent one.
    """
    from ..db import begin
    from .shepherd_watch import WATCH_NAMES, mode_for, promotion_status

    where = "created_at > now() - make_interval(days => :d)"
    params: dict[str, Any] = {"d": days}
    if project_id:
        where += " AND project_id = :p"
        params["p"] = project_id
    with begin(engine) as c:
        rows = c.execute(
            sql(f"SELECT watch_class, class_name, mode, "
                f"       count(*) AS observed, "
                f"       count(*) FILTER (WHERE acted) AS acted, "
                f"       count(*) FILTER (WHERE verdict_correct IS FALSE) AS wrong, "
                f"       count(*) FILTER (WHERE verdict_correct IS TRUE) AS confirmed, "
                f"       max(created_at) AS last_seen "
                f"FROM shepherd_watch_observations WHERE {where} "
                f"GROUP BY 1, 2, 3 ORDER BY observed DESC"), params).mappings().all()

    classes = []
    for row in rows:
        mode = mode_for(row["watch_class"])
        eligible, sentence = promotion_status(
            row["watch_class"], int(row["observed"]), int(row["wrong"]), mode)
        classes.append({
            "class": row["watch_class"],
            "name": row["class_name"] or WATCH_NAMES.get(row["watch_class"], "unknown"),
            "mode": mode, "observed": int(row["observed"]), "acted": int(row["acted"]),
            "confirmed": int(row["confirmed"]), "overruled": int(row["wrong"]),
            "eligible_for_promotion": eligible, "assessment": sentence,
            "last_seen": row["last_seen"].isoformat() if row["last_seen"] else None,
        })
    promotable = [c["name"] for c in classes if c["eligible_for_promotion"]]
    return {
        "days": days, "classes": classes,
        "promotable": promotable,
        # One line for someone who has not thought about the shepherd in a fortnight.
        "headline": (f"{len(promotable)} class(es) have earned promotion: "
                     f"{', '.join(promotable)}" if promotable else
                     f"{len(classes)} class(es) observed; none has enough evidence to promote"),
    }


def watch(engine, settings: Settings, project_id: str, *, dry_run: bool = False,
          actor: str = "shepherd",
          class_modes: Optional[dict] = None,
          jobs=None) -> dict[str, Any]:
    """Look at everything currently running, and deal with what is obviously wrong.

    This is the half of the shepherd that was missing. `sweep()` reasons about runs that have
    already stopped; by then the money is spent. Seven identical benchmark runs sat queued and
    healthy on the production box precisely because nothing looks at healthy work.

    Autonomous only where the verdict is a fact rather than a judgement — a redundant
    duplicate, an orphaned lease. A stalled or slow run is escalated, because "wedged" and
    "genuinely hard" are indistinguishable from out here and cancelling the wrong one throws
    away work that would have landed.
    """
    from ..db import begin
    from .shepherd_watch import (
        LIVE, MAX_ACTIONS_PER_SWEEP, HEALTHY, act_now, assess, mode_for)

    acted, escalated, ineffective, seen = [], [], [], 0
    from . import run_liveness

    with begin(engine) as c:
        snaps = _inflight_snapshots(
            c, project_id, horizon_seconds=run_liveness.stall_horizon_seconds(settings))
    for snap in snaps:
        seen += 1
        verdict = assess(snap)
        if verdict.klass == HEALTHY:
            continue
        # Every verdict carries the facts it was decided from, not just its conclusion.
        # Diagnosing why ten runs came back "stalled" instead of "orphaned" took three
        # deploys of guesswork because the answer — which of has_job / was_leased /
        # has_live_worker was unexpectedly true — was never in the output. A judgement whose
        # inputs are invisible cannot be argued with, and the design says CHECK carries the
        # same weight as the conclusion.
        observed = {
            "has_job": snap.has_job,
            "was_leased": snap.was_leased,
            "has_live_worker": snap.has_live_worker,
            "minutes_since_heartbeat": (round(snap.minutes_since_heartbeat, 1)
                                        if snap.minutes_since_heartbeat is not None else None),
            "minutes_since_any_lease": (round(snap.minutes_since_any_lease, 1)
                                        if snap.minutes_since_any_lease is not None else None),
            "job_status": snap.job_status,
            "job_deferred_minutes": (round(snap.job_deferred_minutes, 1)
                                     if snap.job_deferred_minutes is not None else None),
            "job_last_error": snap.job_last_error,
            "duplicate_of": snap.duplicate_of,
            "has_fingerprint": bool(snap.work_fingerprint),
        }
        record = {"run_id": snap.run_id, "title": snap.title, "class": verdict.klass,
                  "name": verdict.name, "reason": verdict.reason, "action": verdict.action,
                  "evidence": {**verdict.evidence, "observed": observed}}
        # Shadow classes judge and stand back. Recorded either way: a capability held back
        # for safety must still produce evidence, or "review it later" becomes "never".
        klass_mode = mode_for(verdict.klass, class_modes)
        may_act, why = act_now(verdict, snap)
        if may_act and verdict.action == "retry" and not dry_run:
            no_access = repo_access_blocker(engine, settings, snap.run_id)
            if no_access:
                escalate_no_repo_access(engine, project_id, snap.run_id, no_access)
                _record_observation(engine, project_id, snap, verdict, klass_mode,
                                    acted=False, dry_run=dry_run)
                escalated.append({**record, "gate": f"no repository access: {no_access}",
                                  "no_repo_access": True})
                continue
        if may_act and klass_mode != LIVE:
            may_act, why = False, f"{verdict.name} is in shadow mode — recorded, not acted on"
        _record_observation(engine, project_id, snap, verdict, klass_mode,
                            acted=False, dry_run=dry_run)
        if dry_run:
            (acted if may_act else escalated).append(
                {**record, "dry_run": True, "gate": why})
            continue
        if may_act and len(acted) >= MAX_ACTIONS_PER_SWEEP:
            # Refuse the rest of the sweep rather than clear someone's board on one bad
            # judgement. The remaining runs are still here next time, and a capped mistake is
            # a small incident instead of a systematic one.
            escalated.append({**record, "gate": "per-sweep action cap reached"})
            continue
        if may_act:
            with begin(engine) as c:
                if verdict.action == "cancel":
                    changed = _cancel_run(c, snap.run_id, f"shepherd: {verdict.reason}")
                elif verdict.action == "fail":
                    changed = _fail_run(c, snap.run_id, f"shepherd: {verdict.reason}")
                elif verdict.action == "retry":
                    # Outside this transaction on purpose: retry_code_task opens its own, and
                    # nesting them deadlocks the sweep against itself.
                    changed = None
                else:
                    changed = _requeue_run(c, snap.run_id)
                if changed:
                    emit_event(c, project_id, f"shepherd.{verdict.action}", actor,
                               "code_task_run", snap.run_id,
                               {"class": verdict.name, "reason": verdict.reason,
                                **verdict.evidence})
            if verdict.action == "retry":
                changed = _retry_run(engine, settings, jobs, snap.run_id,
                                     verdict.reason)
                if changed:
                    with begin(engine) as c:
                        emit_event(c, project_id, "shepherd.retry", actor,
                                   "code_task_run", snap.run_id,
                                   {"class": verdict.name, "reason": verdict.reason,
                                    **verdict.evidence})
            # An action that changed nothing is not an action. Reporting it as one is a
            # shepherd announcing a fix every two minutes while the run sits exactly where it
            # was — the precise dishonesty that makes an operator stop believing the console.
            if changed:
                _record_observation(engine, project_id, snap, verdict, klass_mode,
                                    acted=True, dry_run=dry_run)
                acted.append(record)
            else:
                ineffective.append({**record, "note": "remedy did not apply — nothing changed"})
        else:
            record = {**record, "gate": why}
            # One open question per run. A shepherd that re-asks is noise, and an operator who
            # learns to ignore it is worse than no shepherd — the same rule sweep() follows.
            with begin(engine) as c:
                if open_question(c, project_id=project_id, task_ref=snap.run_id,
                                 question=f"{snap.title or snap.run_id}: {verdict.reason}. "
                                          f"Let it continue, or cancel it?",
                                 options=["continue", "cancel"], evidence=verdict.evidence):
                    escalated.append(record)
    return {"project_id": project_id, "in_flight": seen, "acted": acted,
            "escalated": escalated, "ineffective": ineffective, "dry_run": dry_run}


def _hand_to_person(engine, run_id: str, reason: str) -> None:
    """BOSS may not retry this build by itself (code_task_service.RetryNeedsPerson: no person's
    grant covers another attempt, or it failed before BOSS last started). Asked ONCE — an open
    question also takes the run out of the shepherd's candidates — and the build stays failed
    with Retry for a person."""
    from ..db import begin

    project_id = _project_of(engine, run_id)
    if not project_id:
        return
    try:
        with begin(engine) as c:
            if open_question(
                    c, project_id=project_id, task_ref=run_id,
                    question=f"{reason} Retry it, or leave it?",
                    options=["retry", "leave"], evidence={"reason": reason}):
                emit_event(c, project_id, "code_task.auto_retry_withheld", "shepherd",
                           "code_task_run", run_id, {"why": reason[:300]})
    except Exception:  # noqa: BLE001 — never let the escalation break the sweep
        logger.exception("shepherd: could not hand %s to a person", run_id)


def _escalate_exhausted_lineage(engine, project_id: Optional[str], run_id: str,
                                reason: str) -> None:
    """Record that automatic repair has given up, and why.

    A bound that just stops is indistinguishable from a bound that never fired. The escalation
    is also what makes the bound STICK: `sweep` skips runs with an open escalation, so the run
    leaves the candidate set instead of being reconsidered on every 180s tick.
    """
    from ..db import begin

    if not project_id:
        project_id = _project_of(engine, run_id)
    if not project_id:
        return
    try:
        with begin(engine) as c:
            open_question(
                c, project_id=project_id, task_ref=run_id,
                question=("Automatic repair has stopped: this work has been retried to its "
                          "limit and keeps failing the same way. Diagnose it, retry it "
                          "explicitly, or abandon it?"),
                options=["diagnose", "retry anyway", "abandon"],
                evidence={"reason": reason, "limit": SHEPHERD_MAX_LINEAGE_ATTEMPTS})
    except Exception:
        logger.debug("escalate_exhausted_lineage_failed run=%s", run_id, exc_info=True)


#: The question an operator is asked when a build cannot reach its repository.
NO_REPO_ACCESS = "no_repo_access"


def repo_access_blocker(engine, settings: Settings, run_id: str) -> Optional[str]:
    """Why a retry of `run_id` could not reach its repository, or None when it can (or when it
    cannot be told — an unreadable credential source never blocks a retry).

    The build resolves its credential (github_app_adapter.repo_token) only after it holds a build
    slot. A repository with no credential — no App installation, no BOSS_GITHUB_TOKEN, nothing
    connected in Setup — therefore failed the same way on every automatic retry, each one taking
    the slot from work that could run. Asked here, before the retry, with the same function.
    """
    from ..db import begin

    try:
        with begin(engine) as c:
            row = c.execute(sql("SELECT project_id, spec FROM code_task_runs WHERE id = :i"),
                            {"i": run_id}).mappings().first()
            if not row:
                return None
            spec = row["spec"]
            if isinstance(spec, str):
                spec = json.loads(spec or "{}")
            spec = spec or {}
            from .repo_host import resolve_repo_host_kind

            if resolve_repo_host_kind(settings, spec) != "github":
                return None
            owner = spec.get("owner") or settings.target_github_owner
            repo = spec.get("repo") or settings.target_github_repo
            if not owner or not repo:
                return None
            from .github_app_adapter import GitHubAppConfigurationError, repo_token

            try:
                repo_token(settings, owner, repo, connection=c, project_id=row["project_id"])
            except GitHubAppConfigurationError as error:
                message = str(error)
                # Only the answers that say "no access": nothing configured for this repo, or
                # the App refusing it outright. A GitHub outage is not a missing credential.
                if (message.startswith("No GitHub credentials")
                        or "(404)" in message or "(422)" in message):
                    return message
                return None
    except Exception:  # noqa: BLE001
        logger.debug("repo_access_blocker_failed run=%s", run_id, exc_info=True)
        return None
    return None


def escalate_no_repo_access(engine, project_id: Optional[str], run_id: str,
                            reason: str) -> None:
    """One open question per run: connect the repository, then retry. Also what keeps the run
    out of the next sweep (sweep/autopilot skip runs with an open escalation)."""
    from ..db import begin

    if not project_id:
        project_id = _project_of(engine, run_id)
    if not project_id:
        return
    try:
        with begin(engine) as c:
            # Through the one door (open_question): never about a build that waits on a person,
            # never a second open question about this build or in these words.
            inserted = open_question(
                c, project_id=project_id, task_ref=run_id,
                question=("No repository access: BOSS cannot reach this build's repository, so "
                          "retrying it would fail the same way. Connect the repository in Setup "
                          "(or install the GitHub App on it), then retry."),
                options=["retry", "abandon"],
                evidence={"reason": NO_REPO_ACCESS, "detail": reason[:400]})
            if inserted:
                emit_event(c, project_id, "shepherd.no_repo_access", SHEPHERD_ACTOR,
                           "code_task_run", run_id, {"detail": reason[:400]})
    except Exception:
        logger.debug("escalate_no_repo_access_failed run=%s", run_id, exc_info=True)
