"""Executive Factory Scorecard (BOSSAPP-1284).

Computes executive delivery & assurance metrics across BOSS's software factory and the 9 core
Golden Journeys (J1–J9):

  1. First-pass PR merge rate (PRs merged with 0 retries, 0 steers, and not reverted)
  2. Median time-to-PR (median wall-clock seconds/minutes for completed builds that opened a PR)
  3. Acceptance pass rate (Acceptance Agent verdicts that passed / met all criteria)
  4. Golden journey streak & pass rate across J1–J9 (only real-engine install runs judged green
     by BOSS's Acceptance Agent count)
  5. Real cost per merged PR, overall and broken down by model tier and engine/harness (excludes
     subscription-included $0 usage, reading real paid spend from `run_scorecards.cost_usd`).

All calculation helpers are pure functions (`compute_executive_scorecard`) so they can be verified
deterministically without a database, while `executive_scorecard(connection, ...)` reads live data
from Postgres.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Iterable, Mapping, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..scorecards import HARNESS_NAMES
from . import definitions as d
from . import results as gj_results
from .runner import GREEN

DEFAULT_WINDOW_DAYS = 30
VALID_WINDOWS = (7, 14, 30, 90)


def _round_opt(value: Optional[float], digits: int = 4) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return round(float(value), digits)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
        return default if (math.isnan(v) or math.isinf(v)) else v
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _engine_label(engine_key: str) -> str:
    if not engine_key or engine_key == "unknown":
        return "Unclassified"
    return HARNESS_NAMES.get(engine_key, engine_key.replace("_", " ").title())


def _is_first_pass_merged(row: Mapping[str, Any]) -> bool:
    """A PR merged on the first pass: merged, not reverted, 0 retries, 0 human steers."""
    if not row.get("pr_opened") or not row.get("pr_merged"):
        return False
    if row.get("pr_reverted"):
        return False
    return _safe_int(row.get("retries"), 0) == 0 and _safe_int(row.get("steers"), 0) == 0


def _acceptance_outcome(row: Mapping[str, Any]) -> Optional[bool]:
    """Derive a boolean acceptance verdict from a build or acceptance record, or None if N/A."""
    if "acceptance_passed" in row and row["acceptance_passed"] is not None:
        return bool(row["acceptance_passed"])
    verdict = str(row.get("acceptance_verdict") or row.get("verdict") or "").strip().lower()
    if verdict in ("met", "passed", "accepted", "survived"):
        return True
    if verdict in ("not_met", "failed", "rejected", "refuted", "unjudged"):
        return False
    # Fallback to scorecard gate signals when an explicit Acceptance Agent verdict isn't attached.
    gp = row.get("gates_passed")
    gf = row.get("gates_failed")
    failed_gates = row.get("failed_gates") or []
    if isinstance(failed_gates, (list, tuple)) and "acceptance_met" in failed_gates:
        return False
    if gf is not None and (int(gf) > 0 or (gp is not None and int(gp) > 0)):
        return int(gf) == 0
    if row.get("review_approved") is not None:
        return bool(row["review_approved"])
    return None


def compute_journey_window_stats(
    journey_rows: Iterable[Mapping[str, Any]],
    *,
    core_ids: Sequence[str] = d.CORE_JOURNEY_IDS,
    hosts: Optional[Sequence[str]] = None,
    now: Optional[date] = None,
) -> dict[str, Any]:
    """Compute J1–J9 golden journey streak and pass rate from real install run rows."""
    expected = list(core_ids)
    real_rows = [
        r for r in journey_rows
        if str(r.get("mode") or "real") == "real" and str(r.get("source") or "run") == "run"
    ]
    core_set = set(expected)
    core_rows = [r for r in real_rows if str(r.get("journey_id") or "") in core_set]
    day0 = now or gj_results.today()
    host_list = list(hosts) if hosts else gj_results.counted_hosts(
        str(r.get("host") or "") for r in core_rows if r.get("host")
    )
    states = gj_results.day_states(core_rows, expected, host_list)
    streak = gj_results.green_streak(states, day0)

    total_runs = len(core_rows)
    green_runs = sum(1 for r in core_rows if r.get("status") == GREEN)
    pass_rate = _round_opt(green_runs / total_runs, 4) if total_runs > 0 else None

    per_journey: list[dict[str, Any]] = []
    today_green_count = 0
    for jid in expected:
        jrows = [r for r in core_rows if str(r.get("journey_id")) == jid]
        j_total = len(jrows)
        j_green = sum(1 for r in jrows if r.get("status") == GREEN)
        today_rows = [
            r for r in jrows
            if (r["day"] if isinstance(r.get("day"), date) else date.fromisoformat(str(r["day"]))) == day0
        ]
        if today_rows and len(today_rows) >= len(host_list) and all(r.get("status") == GREEN for r in today_rows):
            today_status = GREEN
            today_green_count += 1
        elif any(r.get("status") == "red" for r in today_rows):
            today_status = "red"
        elif any(r.get("status") == "pending" for r in today_rows):
            today_status = "pending"
        elif today_rows:
            today_status = str(today_rows[-1].get("status") or "not_run")
        else:
            today_status = "not_run"
        per_journey.append({
            "id": jid,
            "runs": j_total,
            "green": j_green,
            "pass_rate": _round_opt(j_green / j_total, 4) if j_total > 0 else None,
            "today_status": today_status,
        })

    return {
        "core_total": len(expected),
        "streak_days": streak,
        "needed_days": gj_results.FREEZE_DAYS,
        "freeze_lifted": streak >= gj_results.FREEZE_DAYS,
        "runs_total": total_runs,
        "runs_green": green_runs,
        "pass_rate_j1_j9": pass_rate,
        "today_green_count": today_green_count,
        "hosts": host_list,
        "per_journey": per_journey,
    }


def compute_executive_scorecard(
    build_rows: Sequence[Mapping[str, Any]],
    journey_rows: Sequence[Mapping[str, Any]],
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    acceptance_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    hosts: Optional[Sequence[str]] = None,
    now: Optional[date] = None,
    project_id: Optional[str] = None,
) -> dict[str, Any]:
    """Compute the Executive Factory Scorecard from build scorecards & golden journey rows.

    Returns:
      - first_pass_pr_merge_rate (and raw pr_merge_rate + counts)
      - median_time_to_pr_s / median_time_to_pr_min
      - acceptance_pass_rate (+ passed / total counts)
      - golden_journeys (streak, pass_rate_j1_j9, per_journey J1–J9)
      - real_cost_per_merged_pr (overall, by_tier, by_engine)
    """
    builds = list(build_rows)

    # 1. First-pass PR merge rate & raw PR merge rate
    opened = [b for b in builds if b.get("pr_opened")]
    merged = [b for b in opened if b.get("pr_merged")]
    first_pass = [b for b in opened if _is_first_pass_merged(b)]

    prs_opened = len(opened)
    prs_merged = len(merged)
    first_pass_merged = len(first_pass)
    first_pass_pr_merge_rate = _round_opt(first_pass_merged / prs_opened, 4) if prs_opened > 0 else None
    pr_merge_rate = _round_opt(prs_merged / prs_opened, 4) if prs_opened > 0 else None

    # 2. Median time-to-PR (completed builds with a PR and valid non-negative wall_time_s)
    pr_times = [
        _safe_float(b.get("wall_time_s"), -1.0)
        for b in opened
        if str(b.get("terminal_state") or "completed") == "completed"
        and b.get("wall_time_s") is not None
        and _safe_float(b.get("wall_time_s"), -1.0) >= 0.0
    ]
    median_time_to_pr_s = _round_opt(float(median(pr_times)), 1) if pr_times else None
    median_time_to_pr_min = _round_opt(median_time_to_pr_s / 60.0, 2) if median_time_to_pr_s is not None else None

    # 3. Acceptance pass rate
    acc_source = list(acceptance_rows) if acceptance_rows is not None else builds
    acc_outcomes = [o for o in (_acceptance_outcome(r) for r in acc_source) if o is not None]
    acceptance_total = len(acc_outcomes)
    acceptance_passed = sum(1 for ok in acc_outcomes if ok)
    acceptance_pass_rate = _round_opt(acceptance_passed / acceptance_total, 4) if acceptance_total > 0 else None

    # 4. Golden journeys J1–J9 streak & pass rate
    gj = compute_journey_window_stats(journey_rows, hosts=hosts, now=now)

    # 5. Real cost per merged PR (overall, by model tier, and by engine/harness)
    # Only real paid USD (`cost_usd`); subscription-included runs contribute $0.
    total_real_cost = round(sum(max(0.0, _safe_float(b.get("cost_usd"), 0.0)) for b in builds), 4)
    overall_cost_per_merged = _round_opt(total_real_cost / prs_merged, 4) if prs_merged > 0 else None

    tier_buckets: dict[str, dict[str, Any]] = {}
    engine_buckets: dict[str, dict[str, Any]] = {}
    for b in builds:
        cost = max(0.0, _safe_float(b.get("cost_usd"), 0.0))
        is_merged = bool(b.get("pr_opened") and b.get("pr_merged"))
        tier = str(b.get("route_tier") or b.get("model_tier") or "unclassified").strip() or "unclassified"
        engine = str(b.get("harness") or b.get("engine") or "unknown").strip() or "unknown"

        tb = tier_buckets.setdefault(tier, {"tier": tier, "total_builds": 0, "merged_prs": 0, "real_cost_usd": 0.0})
        tb["total_builds"] += 1
        tb["real_cost_usd"] += cost
        if is_merged:
            tb["merged_prs"] += 1

        eb = engine_buckets.setdefault(
            engine,
            {"engine": engine, "label": _engine_label(engine), "total_builds": 0, "merged_prs": 0, "real_cost_usd": 0.0},
        )
        eb["total_builds"] += 1
        eb["real_cost_usd"] += cost
        if is_merged:
            eb["merged_prs"] += 1

    by_tier = []
    for tb in sorted(tier_buckets.values(), key=lambda x: (-x["merged_prs"], -x["total_builds"], x["tier"])):
        c_total = round(tb["real_cost_usd"], 4)
        by_tier.append({
            "tier": tb["tier"],
            "total_builds": tb["total_builds"],
            "merged_prs": tb["merged_prs"],
            "real_cost_usd": c_total,
            "cost_per_merged_pr_usd": _round_opt(c_total / tb["merged_prs"], 4) if tb["merged_prs"] > 0 else None,
        })

    by_engine = []
    for eb in sorted(engine_buckets.values(), key=lambda x: (-x["merged_prs"], -x["total_builds"], x["engine"])):
        c_total = round(eb["real_cost_usd"], 4)
        by_engine.append({
            "engine": eb["engine"],
            "label": eb["label"],
            "total_builds": eb["total_builds"],
            "merged_prs": eb["merged_prs"],
            "real_cost_usd": c_total,
            "cost_per_merged_pr_usd": _round_opt(c_total / eb["merged_prs"], 4) if eb["merged_prs"] > 0 else None,
        })

    return {
        "window_days": int(window_days),
        "project_id": project_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "builds_total": len(builds),
        "prs_opened": prs_opened,
        "prs_merged": prs_merged,
        "first_pass_merged": first_pass_merged,
        "first_pass_pr_merge_rate": first_pass_pr_merge_rate,
        "pr_merge_rate": pr_merge_rate,
        "median_time_to_pr_s": median_time_to_pr_s,
        "median_time_to_pr_min": median_time_to_pr_min,
        "acceptance_passed": acceptance_passed,
        "acceptance_total": acceptance_total,
        "acceptance_pass_rate": acceptance_pass_rate,
        "golden_journeys": gj,
        "real_cost_per_merged_pr": {
            "real_cost_usd": total_real_cost,
            "merged_prs": prs_merged,
            "cost_per_merged_pr_usd": overall_cost_per_merged,
            "by_tier": by_tier,
            "by_engine": by_engine,
        },
    }


def executive_scorecard(
    connection: Connection,
    *,
    project_id: Optional[str] = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Read live Postgres data and compute the Executive Factory Scorecard."""
    days = int(window_days) if int(window_days) in VALID_WINDOWS else DEFAULT_WINDOW_DAYS
    day0 = gj_results.today(now)
    since_day = day0 - timedelta(days=days)

    build_rows: list[dict[str, Any]] = []
    try:
        with connection.begin_nested():
            where_project = "AND project_id = :p" if project_id else ""
            params: dict[str, Any] = {"d": days}
            if project_id:
                params["p"] = project_id
            rows = connection.execute(text(f"""
                SELECT unit_id, project_id, harness, model, route_tier, terminal_state,
                       pr_opened, pr_merged, pr_reverted, retries, steers,
                       gates_passed, gates_failed, failed_gates, review_approved,
                       cost_usd, wall_time_s, ended_at
                FROM run_scorecards
                WHERE unit_kind IN ('build', 'quick_change')
                  AND ended_at >= now() - make_interval(days => :d)
                  {where_project}
                ORDER BY ended_at DESC
            """), params).mappings().all()
            build_rows = [dict(r) for r in rows]
    except Exception:  # noqa: BLE001 — handle partial schema in lightweight test DBs
        build_rows = []

    journey_rows: list[dict[str, Any]] = []
    try:
        with connection.begin_nested():
            journey_rows = gj_results._rows(connection, since_day)
    except Exception:  # noqa: BLE001
        journey_rows = []

    return compute_executive_scorecard(
        build_rows,
        journey_rows,
        window_days=days,
        now=day0,
        project_id=project_id,
    )
