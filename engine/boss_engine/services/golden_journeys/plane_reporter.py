"""Daily Plane reporting summary hook for Golden Journeys & Executive Factory Scorecard (BOSSAPP-1284).

Uses BOSS's policy-guarded `PlaneClient` adapter boundary — never direct unguarded HTTP calls.
Every daily report carries a deterministic `dedupe_key` (`gj-plane-report:<host>:<day>`) and
emits a best-effort audit event when a database connection is provided.
"""
from __future__ import annotations

import html
import logging
import os
from typing import Any, Mapping, Optional

from sqlalchemy.engine import Connection

from . import definitions as d
from . import results as gj_results

log = logging.getLogger(__name__)


def _pct_str(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{round(float(value) * 100, 1)}%"


def _usd_str(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"${float(value):.2f}"


def _min_str(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{float(value):.1f} min"


def dedupe_key_for(day: str, host: Optional[str] = None) -> str:
    """Deterministic receipt/dedupe key for one daily Plane summary per host and day."""
    h = (host or gj_results.this_host()).strip()[:64] or "local"
    return f"gj-plane-report:{h}:{day}"


def format_daily_summary(
    summary_data: Mapping[str, Any],
    *,
    scorecard: Optional[Mapping[str, Any]] = None,
) -> dict[str, str]:
    """Render today's Golden Journeys (J1–J9) and Executive Factory Scorecard as Markdown & HTML."""
    day = str(summary_data.get("today") or gj_results.today().isoformat())
    green_days = int(summary_data.get("green_days") or 0)
    needed = int(summary_data.get("needed") or gj_results.FREEZE_DAYS)
    lifted = bool(summary_data.get("freeze_lifted"))
    hosts = list(summary_data.get("hosts") or [gj_results.this_host()])
    journeys = list(summary_data.get("journeys") or [])
    core_set = set(d.CORE_JOURNEY_IDS)
    core_rows = [j for j in journeys if str(j.get("id")) in core_set] or journeys

    md_lines = [
        f"## BOSS Daily Golden Journeys Report — {day}",
        "",
        f"- **Streak:** {green_days}/{needed} consecutive green days"
        + (" (**Freeze lifted**)" if lifted else ""),
        f"- **Hosts:** {', '.join(hosts)}",
        "",
        "| Journey | Title | Status | Verdict |",
        "|---|---|---|---|",
    ]
    html_rows: list[str] = []
    for j in core_rows:
        jid = str(j.get("id") or "")
        title = str(j.get("title") or "")
        today_map = j.get("today") if isinstance(j.get("today"), Mapping) else {}
        if j.get("pending"):
            status_text = f"pending ({j['pending'].get('waits_for', '')})"
            verdict_text = "—"
        else:
            status_parts = [f"{h}: {v.get('status', 'not_run')}" for h, v in today_map.items()]
            verdict_parts = [str(v.get("verdict") or "—") for v in today_map.values()]
            status_text = ", ".join(status_parts) or "not_run"
            verdict_text = ", ".join(verdict_parts) or "—"
        md_lines.append(f"| {jid} | {title} | {status_text} | {verdict_text} |")
        html_rows.append(
            f"<tr><td><strong>{html.escape(jid)}</strong></td>"
            f"<td>{html.escape(title)}</td>"
            f"<td>{html.escape(status_text)}</td>"
            f"<td>{html.escape(verdict_text)}</td></tr>"
        )

    sc_html = ""
    if scorecard:
        rc = scorecard.get("real_cost_per_merged_pr") or {}
        gj = scorecard.get("golden_journeys") or {}
        md_lines.extend([
            "",
            f"### Executive Factory Scorecard ({scorecard.get('window_days', 30)}d)",
            "",
            f"- **First-pass PR merge rate:** {_pct_str(scorecard.get('first_pass_pr_merge_rate'))} "
            f"({scorecard.get('first_pass_merged', 0)}/{scorecard.get('prs_opened', 0)})",
            f"- **Median time-to-PR:** {_min_str(scorecard.get('median_time_to_pr_min'))}",
            f"- **Acceptance pass rate:** {_pct_str(scorecard.get('acceptance_pass_rate'))} "
            f"({scorecard.get('acceptance_passed', 0)}/{scorecard.get('acceptance_total', 0)})",
            f"- **Golden journeys J1–J9 pass rate:** {_pct_str(gj.get('pass_rate_j1_j9'))} "
            f"(streak {gj.get('streak_days', green_days)}/{gj.get('needed_days', needed)})",
            f"- **Real cost per merged PR:** {_usd_str(rc.get('cost_per_merged_pr_usd'))} "
            f"({_usd_str(rc.get('real_cost_usd'))} across {rc.get('merged_prs', 0)} merged PRs)",
        ])
        sc_html = (
            f"<h3>Executive Factory Scorecard ({int(scorecard.get('window_days', 30))}d)</h3>"
            "<ul>"
            f"<li><strong>First-pass PR merge rate:</strong> {html.escape(_pct_str(scorecard.get('first_pass_pr_merge_rate')))}</li>"
            f"<li><strong>Median time-to-PR:</strong> {html.escape(_min_str(scorecard.get('median_time_to_pr_min')))}</li>"
            f"<li><strong>Acceptance pass rate:</strong> {html.escape(_pct_str(scorecard.get('acceptance_pass_rate')))}</li>"
            f"<li><strong>Golden journeys J1–J9 pass rate:</strong> {html.escape(_pct_str(gj.get('pass_rate_j1_j9')))}</li>"
            f"<li><strong>Real cost per merged PR:</strong> {html.escape(_usd_str(rc.get('cost_per_merged_pr_usd')))}</li>"
            "</ul>"
        )

    summary_html = (
        f"<h2>BOSS Daily Golden Journeys Report — {html.escape(day)}</h2>"
        f"<p><strong>Streak:</strong> {green_days}/{needed} consecutive green days"
        f"{' (Freeze lifted)' if lifted else ''} · <strong>Hosts:</strong> {html.escape(', '.join(hosts))}</p>"
        "<table><thead><tr><th>Journey</th><th>Title</th><th>Status</th><th>Verdict</th></tr></thead>"
        f"<tbody>{''.join(html_rows)}</tbody></table>"
        f"{sc_html}"
    )
    return {"markdown": "\n".join(md_lines), "html": summary_html}


def report_daily_summary(
    settings: Any,
    *,
    summary_data: Mapping[str, Any],
    scorecard: Optional[Mapping[str, Any]] = None,
    plane_project_id: Optional[str] = None,
    plane_issue_id: Optional[str] = None,
    host: Optional[str] = None,
    connection: Optional[Connection] = None,
    project_id: Optional[str] = None,
    actor: str = "golden_journeys",
    client: Optional[Any] = None,
) -> dict[str, Any]:
    """Post today's golden journey & scorecard summary to Plane through `PlaneClient`.

    Fail-safe & idempotent by dedupe_key: returns structured result without raising.
    """
    day = str(summary_data.get("today") or gj_results.today().isoformat())
    dkey = dedupe_key_for(day, host=host)
    formatted = format_daily_summary(summary_data, scorecard=scorecard)

    p_proj = (plane_project_id or os.environ.get("BOSS_JOURNEY_PLANE_PROJECT_ID") or "").strip()
    p_issue = (plane_issue_id or os.environ.get("BOSS_JOURNEY_PLANE_ISSUE_ID") or "").strip()
    if not (p_proj and p_issue):
        return {
            "ok": True,
            "posted": False,
            "dedupe_key": dkey,
            "skipped_reason": "plane_target_not_configured",
            "markdown": formatted["markdown"],
            "html": formatted["html"],
        }

    if client is None:
        from ..plane_client import PlaneClient

        client = PlaneClient(settings)
        if connection is not None:
            client._connection = connection

    if hasattr(client, "enabled") and not client.enabled():
        return {
            "ok": True,
            "posted": False,
            "dedupe_key": dkey,
            "skipped_reason": "plane_client_disabled",
            "markdown": formatted["markdown"],
            "html": formatted["html"],
        }

    comment_body = f"<!-- dedupe_key:{html.escape(dkey)} -->\n{formatted['html']}"
    posted = bool(client.add_comment(p_proj, p_issue, comment_body))

    if connection is not None and project_id:
        try:
            from ..core import emit_event

            with connection.begin_nested():
                emit_event(
                    connection,
                    project_id,
                    "golden_journeys.plane_report_posted" if posted else "golden_journeys.plane_report_failed",
                    actor,
                    "golden_journeys",
                    dkey,
                    {
                        "day": day,
                        "dedupe_key": dkey,
                        "plane_project_id": p_proj,
                        "plane_issue_id": p_issue,
                        "posted": posted,
                        "green_days": int(summary_data.get("green_days") or 0),
                    },
                )
        except Exception:  # noqa: BLE001 — audit event is best-effort
            log.warning("golden journeys plane report event could not be recorded", exc_info=True)

    return {
        "ok": posted,
        "posted": posted,
        "dedupe_key": dkey,
        "plane_project_id": p_proj,
        "plane_issue_id": p_issue,
        "skipped_reason": None if posted else "plane_post_failed",
        "markdown": formatted["markdown"],
        "html": formatted["html"],
    }
