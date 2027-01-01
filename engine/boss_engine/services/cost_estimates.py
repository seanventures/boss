"""PRE-WORK COST ESTIMATES (G10): what a described piece of work is likely to cost, per stage,
BEFORE any model call — stored on the run at creation and judged over time against what it spent.

WHY THIS EXISTS
---------------
BOSS already prices work that RAN: `workflow_costs` ranges a workflow from its completed runs,
`run_cost_estimate` prices a run's history at today's routes, `build_budget` reserves and settles
a build's money. What nothing answered was the question a person asks at the start card: "what
will THIS task cost me, stage by stage, and do my budgets let it?" — so estimates were never
recorded, and nobody could judge them against what actually happened.

Three pieces, each reusing the ledgers and semantics that already exist:

* ``estimate_work`` — low / expected / high (20th / 50th / 80th percentile, exactly as
  `workflow_costs` ranges a workflow) per pipeline stage, from this project's past builds in the
  cost ledger (`llm_calls`, the per-call ledger `cost_receipts` settle from — a subscription call
  keeps its list price there, so subscription history still prices work). Thin history widens to
  the whole install; none at all falls back to a STATIC, provider-generic pricing table
  (`openai_adapter.PRICE_PER_MTOK` + typical per-stage token counts) — never a live fetch.
* ``budget_judgement`` — the estimate against the budgets that already govern spend, with THEIR
  semantics: a scoped hard-stop policy (`scoped_budgets`) that the expected cost would pass
  REFUSES the work in words; a cap under ``at_limit='stop'`` (`spend_limits`) refuses the same
  way; crossing a warn threshold (a scoped policy's ``warn_pct``, a cap's ``soft_cap_pct``) or a
  ``pause`` cap is a WARNING — pause means the work starts and waits at the cap, as it always
  has, so creation is not refused.
* ``variance`` — the stored estimate beside what the run actually spent once it settled: its
  list-price spend (`llm_calls`, the same units the estimate is in) and its settled money
  (`cost_receipts` under the build's receipt key), so estimates can be judged over time.

The estimate is stored in ``finalize_ctx.cost_estimate`` — additive, no migration, the same place
``workflow`` and ``app_id`` already live, so every run reader returns it with no plumbing.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: The pipeline's stages, as the estimate reports them. Each recorded `llm_calls.stage` folds
#: into one of these buckets (`stage_bucket`); the real stage names are the code pipeline's own
#: (code_agent.WRITING_STAGES / REASONING_STAGES, engine_startup.BUILD_STAGES / REVIEW_STAGES).
STAGES = ("plan", "build", "review", "acceptance", "deploy")

_STAGE_BUCKETS: dict[str, frozenset[str]] = {
    "plan": frozenset({"standards", "spec", "plan", "design", "review_plan", "meeting"}),
    "review": frozenset({"review_code", "security_check", "consistency_check", "check_tests",
                         "review_panel", "quality"}),
    "acceptance": frozenset({"acceptance_check", "acceptance"}),
    "deploy": frozenset({"deploy", "redeploy", "smoke", "pr", "delivery", "release"}),
}

#: How many past builds the history reads, and how far back.
HISTORY_RUNS = 12
HISTORY_DAYS = 120
#: Fewer samples than this is "thin history": the scope widens (project -> install), and with
#: still fewer the static pricing table answers instead of an anecdote.
MIN_HISTORY = 2

#: The STATIC fallback: typical (prompt, completion) tokens per stage for a medium code task,
#: priced at the per-model token table (openai_adapter.PRICE_PER_MTOK — provider-generic, extended
#: per install via BOSS_MODEL_PRICES_JSON). In-repo numbers, never a live fetch.
DEFAULT_STAGE_TOKENS: dict[str, tuple[int, int]] = {
    "plan": (80_000, 10_000),
    "build": (400_000, 60_000),
    "review": (150_000, 20_000),
    "acceptance": (80_000, 10_000),
    "deploy": (20_000, 3_000),
}
#: A table-priced guess is wide and says so: low/high around the expected figure.
FALLBACK_LOW_MULT = 0.4
FALLBACK_HIGH_MULT = 2.5

#: The project caps' warn threshold when the policy row carries none (budget.soft_cap_pct default).
DEFAULT_SOFT_CAP_PCT = 0.7


class EstimateRefused(ValueError):
    """A hard stop the expected cost would pass: the work is refused in words, before any row
    is written — never silently. `refusal` carries the structured judgement."""

    def __init__(self, message: str, refusal: Optional[dict] = None):
        super().__init__(message)
        self.refusal = refusal or {}


def stage_bucket(stage: Any) -> str:
    """Which reported stage a recorded `llm_calls.stage` belongs to. Anything unknown is the
    build's own work — the bucket that dominates every real run."""
    name = str(stage or "").strip().lower()
    for bucket, names in _STAGE_BUCKETS.items():
        if name in names:
            return bucket
    return "build"


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear interpolation between closest ranks (workflow_costs' definition)."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


# ── history: the cost ledger's past builds ───────────────────────────────────────────────────

def _history_samples(connection: Any, project_id: Optional[str], *,
                     runs: int = HISTORY_RUNS, days: int = HISTORY_DAYS) -> list[dict[str, Any]]:
    """One sample per past build that recorded model calls: its total list-price micros and the
    split per stage bucket. `project_id=None` reads the whole install (the widened scope)."""
    where = "r.project_id = :p AND " if project_id else ""
    rows = connection.execute(text(
        f"""
        WITH past AS (
            SELECT r.id FROM code_task_runs r
            WHERE {where}r.status IN ('completed', 'failed')
              AND r.created_at > now() - make_interval(days => :d)
              AND EXISTS (SELECT 1 FROM llm_calls l WHERE l.code_task_run_id = r.id)
            ORDER BY (r.status = 'completed') DESC, r.created_at DESC
            LIMIT :n
        )
        SELECT l.code_task_run_id AS run_id, COALESCE(l.stage, '') AS stage,
               SUM(COALESCE(l.cost_usd_micros, 0)) AS micros
        FROM llm_calls l JOIN past ON past.id = l.code_task_run_id
        GROUP BY 1, 2
        """), {"p": project_id, "d": days, "n": runs}).mappings().all()
    per_run: dict[str, dict[str, int]] = {}
    for r in rows:
        buckets = per_run.setdefault(str(r["run_id"]), {})
        bucket = stage_bucket(r["stage"])
        buckets[bucket] = buckets.get(bucket, 0) + int(r["micros"] or 0)
    samples = [{"run_id": run_id, "total": sum(buckets.values()), "stages": buckets}
               for run_id, buckets in per_run.items()]
    # A build that spent nothing is not evidence of what one costs (workflow_costs' rule).
    return [s for s in samples if s["total"] > 0]


def _from_history(samples: list[dict[str, Any]], scope: str) -> dict[str, Any]:
    totals = sorted(float(s["total"]) for s in samples)
    low = _percentile(totals, 0.2)
    expected = _percentile(totals, 0.5)
    high = _percentile(totals, 0.8)
    whole = sum(totals) or 1.0
    shares = {st: sum(s["stages"].get(st, 0) for s in samples) / whole for st in STAGES}
    return {
        "basis": "history", "scope": scope, "runs": len(samples),
        "low_usd_micros": int(round(low)),
        "expected_usd_micros": int(round(expected)),
        "high_usd_micros": int(round(high)),
        "stages": {st: {"low_usd_micros": int(round(low * shares[st])),
                        "expected_usd_micros": int(round(expected * shares[st])),
                        "high_usd_micros": int(round(high * shares[st]))}
                   for st in STAGES},
    }


# ── the static fallback ──────────────────────────────────────────────────────────────────────

def _routed_model(connection: Any, settings: Any, project_id: str) -> str:
    """The model the project's chat/default route would use today, for pricing the fallback —
    best effort: unknown prices at the table's DEFAULT_PRICE, which is still an answer."""
    if settings is None:
        return ""
    try:
        from . import engine_startup

        if hasattr(connection, "begin_nested"):
            with connection.begin_nested():
                return str(engine_startup.chat_route(connection, settings, project_id).model or "")
        return str(engine_startup.chat_route(connection, settings, project_id).model or "")
    except Exception:  # noqa: BLE001 — pricing falls back to the table's default rate
        return ""


def pricing_fallback(connection: Any = None, settings: Any = None,
                     project_id: str = "", *, model: Optional[str] = None) -> dict[str, Any]:
    """The estimate with NO usable history: typical per-stage tokens priced at the static
    per-model table. Pure given `model`; with a connection it prices at the routed model."""
    from .openai_adapter import estimate_cost_usd_micros

    name = model if model is not None else (
        _routed_model(connection, settings, project_id) if connection is not None else "")
    stages: dict[str, dict[str, int]] = {}
    expected = 0
    for st in STAGES:
        prompt, completion = DEFAULT_STAGE_TOKENS[st]
        micros = estimate_cost_usd_micros({"model": name, "prompt_tokens": prompt,
                                           "completion_tokens": completion})
        stages[st] = {"low_usd_micros": int(round(micros * FALLBACK_LOW_MULT)),
                      "expected_usd_micros": int(micros),
                      "high_usd_micros": int(round(micros * FALLBACK_HIGH_MULT))}
        expected += int(micros)
    return {
        "basis": "pricing_table", "scope": None, "runs": 0, "model": name or "default",
        "low_usd_micros": int(round(expected * FALLBACK_LOW_MULT)),
        "expected_usd_micros": expected,
        "high_usd_micros": int(round(expected * FALLBACK_HIGH_MULT)),
        "stages": stages,
    }


# ── the estimate ─────────────────────────────────────────────────────────────────────────────

def estimate_work(connection: Any, settings: Any, project_id: str, *,
                  title: str = "", instructions: str = "",
                  workflow_key: Optional[str] = None,
                  install_scope: bool = True) -> dict[str, Any]:
    """Low / expected / high cost per stage for a described piece of work: the project's own
    cost-ledger history first, the install's when the project's is thin (`install_scope`), the
    static pricing table when there is none. `workflow_key` is recorded for the variance read;
    history is "similar past work" = past builds of the same project (then install)."""
    samples = _history_samples(connection, project_id)
    scope = "project"
    if len(samples) < MIN_HISTORY and install_scope:
        widened = _history_samples(connection, None)
        if len(widened) >= MIN_HISTORY:
            samples, scope = widened, "install"
    if len(samples) >= MIN_HISTORY:
        found = _from_history(samples, scope)
    else:
        found = pricing_fallback(connection, settings, project_id)
    if workflow_key:
        found["workflow_key"] = str(workflow_key)
    return found


# ── the budget judgement (existing semantics, reused) ────────────────────────────────────────

def _money(micros: float) -> str:
    return f"${micros / 1_000_000:,.2f}"


def _scoped_judgement(connection: Any, project_id: str,
                      expected: int) -> tuple[Optional[dict], Optional[dict]]:
    """(warning, refusal) from the SCOPED budget policies: a hard-stop policy the expected cost
    would pass refuses ("refuses NEW work once the cap would be passed" — scoped_budgets); any
    policy whose warn threshold it crosses warns."""
    from . import scoped_budgets as sb

    if not sb._any_active(connection):  # noqa: SLF001 — the module's own cheap gate
        return None, None
    warning = refusal = None
    for policy in sb.matching(connection, project_id):
        cap = int(policy["cap_usd_micros"] or 0)
        if not cap:
            continue
        committed = sb.committed(connection, policy)
        if policy["hard_stop"] and committed + expected > cap:
            said = sb.refusal_for_limit((policy, cap - committed), expected) or {}
            refusal = refusal or {**said, "kind": "scoped_hard_stop",
                                  "expected_usd_micros": expected}
        elif committed + expected >= float(policy.get("warn_pct") or 0.8) * cap:
            warning = warning or {
                "kind": "scoped_warn_threshold", "policy_id": str(policy["id"]),
                "scope_type": policy["scope_type"], "scope_id": policy["scope_id"],
                "cap_usd_micros": cap, "spent_usd_micros": committed,
                "expected_usd_micros": expected,
                "message": (f"The expected cost (~{_money(expected)}) would take "
                            f"{sb._label(policy)} past its warning threshold "  # noqa: SLF001
                            f"({_money(committed)} committed of {_money(cap)}).")}
    return warning, refusal


def _capped_periods(connection: Any, project_id: str) -> list[dict[str, Any]]:
    """The project's capped periods (its budget policy's day/month caps and its monthly limit),
    each with its committed money — read directly (period_spend), never through a write path."""
    from .budget import period_spend
    from . import spend_limits

    row = connection.execute(text(
        "SELECT daily_cap_usd_micros, monthly_cap_usd_micros, soft_cap_pct FROM budget_policies "
        "WHERE scope_type = 'project' AND scope_id = :p ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id}).mappings().first()
    periods: list[dict[str, Any]] = []
    soft = float((row or {}).get("soft_cap_pct") or DEFAULT_SOFT_CAP_PCT)
    for period, column, name in (("day", "daily_cap_usd_micros", "daily cap"),
                                 ("month", "monthly_cap_usd_micros", "monthly cap")):
        cap = int((row or {}).get(column) or 0)
        if not cap:
            continue
        spend = period_spend(connection, project_id, period)
        periods.append({"period": period, "cap_name": name, "cap_usd_micros": cap,
                        "warn_pct": soft,
                        "committed_usd_micros": int(spend["actual_usd_micros"])
                        + int(spend["reserved_usd_micros"])})
    limit = spend_limits.project_limit(connection, project_id)
    if limit:
        spend = period_spend(connection, project_id, "month")
        periods.append({"period": "month", "cap_name": "project's monthly limit",
                        "cap_usd_micros": int(limit["limit_usd_micros"]), "warn_pct": soft,
                        "committed_usd_micros": int(spend["actual_usd_micros"])
                        + int(spend["reserved_usd_micros"])})
    return periods


def _cap_judgement(connection: Any, settings: Any, project_id: str,
                   expected: int) -> tuple[Optional[dict], Optional[dict]]:
    """(warning, refusal) from the project caps, with `at_limit`'s own semantics: `stop` refuses
    work the expected cost would take past a cap; `pause` warns (the work starts and waits at the
    cap, as it always has); `cheaper` says nothing. Crossing soft_cap_pct warns either way."""
    from . import spend_limits

    periods = _capped_periods(connection, project_id)
    if not periods:
        return None, None
    word = spend_limits.at_limit(connection, settings, project_id)
    warning = refusal = None
    for p in periods:
        cap, committed = p["cap_usd_micros"], p["committed_usd_micros"]
        would = committed + expected
        if would > cap and word != "cheaper":
            message = (f"the expected cost (~{_money(expected)}) would take the "
                       f"{p['cap_name']} past its cap ({_money(committed)} committed of "
                       f"{_money(cap)} this {p['period']}).")
            if word == "stop":
                refusal = refusal or {
                    "kind": "cap_stop", "period": p["period"], "cap_name": p["cap_name"],
                    "cap_usd_micros": cap, "spent_usd_micros": committed,
                    "expected_usd_micros": expected,
                    "message": ("Refused: " + message + " This project's at-limit choice is "
                                "'stop'. Raise the cap in Govern › Limits, or wait for the "
                                "period to reset.")}
            else:  # pause: the work would be created and then wait at the cap — say so.
                warning = warning or {
                    "kind": "cap_would_be_passed", "period": p["period"],
                    "cap_name": p["cap_name"], "cap_usd_micros": cap,
                    "spent_usd_micros": committed, "expected_usd_micros": expected,
                    "message": ("Warning: " + message + " New work will wait at the cap "
                                "(at-limit choice 'pause').")}
        elif would >= p["warn_pct"] * cap:
            warning = warning or {
                "kind": "cap_warn_threshold", "period": p["period"], "cap_name": p["cap_name"],
                "cap_usd_micros": cap, "spent_usd_micros": committed,
                "expected_usd_micros": expected,
                "message": (f"The expected cost (~{_money(expected)}) would take the "
                            f"{p['cap_name']} past its warning threshold "
                            f"({p['warn_pct']:.0%} of {_money(cap)}; "
                            f"{_money(committed)} committed this {p['period']}).")}
    return warning, refusal


def budget_judgement(connection: Any, settings: Any, project_id: str,
                     expected_usd_micros: int) -> dict[str, Any]:
    """{"warning": …|None, "refusal": …|None} for an expected cost, reusing the budget and
    spend-limit semantics that already govern spend. Never raises: an unreadable budget judges
    nothing (the reservation-time checks still stand)."""
    expected = max(0, int(expected_usd_micros or 0))
    warning = refusal = None
    try:
        s_warn, s_refuse = _scoped_judgement(connection, project_id, expected)
        c_warn, c_refuse = _cap_judgement(connection, settings, project_id, expected)
        refusal = s_refuse or c_refuse
        warning = s_warn or c_warn
    except Exception:  # noqa: BLE001 — a judgement that cannot be read never blocks an estimate
        logger.warning("budget judgement unreadable for %s", project_id, exc_info=True)
    return {"warning": warning, "refusal": refusal}


# ── the create hook ──────────────────────────────────────────────────────────────────────────

def on_code_task_create(connection: Any, settings: Any, project_id: str, *,
                        title: str = "", instructions: str = "",
                        workflow_key: Optional[str] = None,
                        fresh_start: bool = True) -> Optional[dict[str, Any]]:
    """The estimate a new code task stores (`finalize_ctx.cost_estimate`), judged against the
    budgets BEFORE the run row is written.

    A hard stop the expected cost would pass raises `EstimateRefused` — a clear error, never a
    silent hold — but only for FRESH work (`fresh_start`): a retry, repair round or continuation
    is running work finishing, which a hard stop stops at its own boundaries, never here.
    Anything else that goes wrong returns None (or the refusal-free estimate): an estimate is a
    help, never a failed start."""
    if not hasattr(connection, "execute") or hasattr(connection, "save_run"):
        return None  # an in-memory store: no ledger to read
    try:
        if hasattr(connection, "begin_nested"):
            with connection.begin_nested():
                found = estimate_work(connection, settings, project_id, title=title,
                                      instructions=instructions, workflow_key=workflow_key)
                judged = budget_judgement(connection, settings, project_id,
                                          found["expected_usd_micros"])
        else:
            found = estimate_work(connection, settings, project_id, title=title,
                                  instructions=instructions, workflow_key=workflow_key)
            judged = budget_judgement(connection, settings, project_id,
                                      found["expected_usd_micros"])
    except Exception:  # noqa: BLE001 — never fail a start over its estimate
        logger.warning("cost estimate not computed for %s", project_id, exc_info=True)
        return None
    if judged.get("refusal") and fresh_start:
        raise EstimateRefused(str(judged["refusal"].get("message") or
                                  "Refused: the expected cost would pass a hard budget stop."),
                              judged["refusal"])
    found["budget"] = judged
    if judged.get("warning"):
        try:
            from .core import emit_event

            emit_event(connection, project_id, "cost_estimate.budget_warning", "boss",
                       "project", project_id, dict(judged["warning"]))
        except Exception:  # noqa: BLE001 — never fail a start over its own audit trail
            pass
    return found


# ── estimate vs actual ───────────────────────────────────────────────────────────────────────

#: Statuses under which a run has stopped spending, so its variance is judgeable.
TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def variance(connection: Any, project_id: str, *, run_id: Optional[str] = None,
             limit: int = 50) -> dict[str, Any]:
    """Estimate vs actual for settled runs that stored an estimate: the run's list-price spend
    (`llm_calls` — the units the estimate is in) and its settled money (`cost_receipts` under the
    build's receipt key, `build_budget.receipt_key`), with the variance against `expected` and
    whether the actual landed inside the low–high range."""
    where = "AND r.id = :r" if run_id else ""
    rows = connection.execute(text(
        f"""
        SELECT r.id, r.title, r.status, r.finalize_ctx->'cost_estimate' AS est,
               COALESCE((SELECT SUM(COALESCE(l.cost_usd_micros, 0)) FROM llm_calls l
                         WHERE l.code_task_run_id = r.id), 0) AS actual_list,
               COALESCE((SELECT SUM(COALESCE(cr.actual_usd_micros, cr.estimated_usd_micros, 0))
                         FROM cost_receipts cr WHERE cr.project_id = r.project_id
                           AND cr.skill_or_model_id = 'code_task:' || r.id), 0) AS settled
        FROM code_task_runs r
        WHERE r.project_id = :p AND r.status IN ('completed', 'failed', 'cancelled')
          AND jsonb_exists(r.finalize_ctx, 'cost_estimate') {where}
        ORDER BY r.updated_at DESC NULLS LAST, r.created_at DESC
        LIMIT :n
        """), {"p": project_id, "r": run_id, "n": max(1, int(limit))}).mappings().all()
    runs = []
    within = 0
    for r in rows:
        est = r["est"] if isinstance(r["est"], dict) else {}
        expected = int(est.get("expected_usd_micros") or 0)
        low = int(est.get("low_usd_micros") or 0)
        high = int(est.get("high_usd_micros") or 0)
        actual = int(r["actual_list"] or 0)
        inside = bool(low <= actual <= high) if high else None
        if inside:
            within += 1
        runs.append({
            "run_id": str(r["id"]), "title": r["title"], "status": r["status"],
            "estimate": {"basis": est.get("basis"), "low_usd_micros": low,
                         "expected_usd_micros": expected, "high_usd_micros": high},
            "actual_usd_micros": actual,
            "settled_usd_micros": int(r["settled"] or 0),
            "variance_usd_micros": actual - expected,
            "variance_ratio": round(actual / expected, 4) if expected else None,
            "within_range": inside,
        })
    return {"project_id": project_id, "runs": runs,
            "summary": {"runs": len(runs), "within_range": within}}


__all__ = ["EstimateRefused", "STAGES", "budget_judgement", "estimate_work",
           "on_code_task_create", "pricing_fallback", "stage_bucket", "variance"]
