"""The report as one self-contained HTML page (light and dark), with inline SVG sparklines.

No script, no external font, stylesheet or image: the page is served by the API's sandboxed
file route (``Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline';
img-src data:``) and must look right there, in an email and opened from disk. Every value from
the report is escaped.
"""
from __future__ import annotations

from html import escape
from typing import Any, Mapping, Optional

from . import sparkline, weekly

GRADE_CLASS = {"Healthy": "g-ok", "Watch": "g-watch", "At risk": "g-risk",
               "Unhealthy": "g-bad", "Unknown": "g-unknown"}
VERDICT_CLASS = {"confirmed": "v-ok", "inconclusive": "v-maybe", "rejected": "v-no",
                 "unvalidated": "v-maybe"}

CSS = """
:root{color-scheme:light dark;--bg:#f7f8fa;--panel:#fff;--text:#1b1f24;--muted:#5b6470;--line:#e3e6ea;--accent:#2f5bea;
--ok:#1f8a4c;--watch:#b7791f;--risk:#c2410c;--bad:#b42318;--unknown:#6b7280;--band:#2f5bea22;
--window:#c2410c26;--spark:#2f5bea}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--panel:#171b21;--text:#e6e9ee;
--muted:#9aa4b2;--line:#2a313b;--accent:#7c9bff;--ok:#4ade80;--watch:#fbbf24;--risk:#fb923c;
--bad:#f87171;--unknown:#9ca3af;--band:#7c9bff2e;--window:#fb923c33;--spark:#7c9bff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 10px;
border-bottom:1px solid var(--line);padding-bottom:6px}h3{font-size:15px;margin:0 0 6px}
.muted{color:var(--muted)}.row{display:flex;flex-wrap:wrap;gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi{min-width:150px;flex:1}.kpi .v{font-size:24px;font-weight:650}
.grade{display:inline-block;padding:1px 8px;border-radius:999px;font-weight:600;font-size:12px;
border:1px solid currentColor}.g-ok{color:var(--ok)}.g-watch{color:var(--watch)}
.g-risk{color:var(--risk)}.g-bad{color:var(--bad)}.g-unknown{color:var(--unknown)}
.v-ok{color:var(--ok)}.v-maybe{color:var(--watch)}.v-no{color:var(--bad)}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600;
font-size:12px}.scroll{overflow-x:auto}
.heat td{text-align:center;font-size:12px;padding:4px}.heat td.r{text-align:left}
.cell{display:inline-block;width:100%;min-width:34px;border-radius:4px;padding:2px 0}
.c-ok{background:color-mix(in srgb,var(--ok) 22%,transparent)}
.c-watch{background:color-mix(in srgb,var(--watch) 26%,transparent)}
.c-risk{background:color-mix(in srgb,var(--risk) 26%,transparent)}
.c-bad{background:color-mix(in srgb,var(--bad) 30%,transparent)}
.c-unknown{background:color-mix(in srgb,var(--unknown) 18%,transparent)}
.problem{margin:0 0 12px}.problem .top{display:flex;justify-content:space-between;gap:12px;
flex-wrap:wrap}.sev{font-weight:700}.tags span{display:inline-block;margin:2px 4px 2px 0;
padding:0 6px;border-radius:4px;background:var(--bg);border:1px solid var(--line);font-size:12px}
.spark{display:block;max-width:100%}.spark-line{fill:none;stroke:var(--spark);stroke-width:1.4}
.spark-band{fill:var(--band);stroke:none}.spark-window{fill:var(--window)}.spark-dot{fill:var(--spark);stroke:none}
.spark-sev2{stroke:#d64545;stroke-width:1;stroke-dasharray:3 2}.spark-sev3{stroke:#d9822b;stroke-width:1;stroke-dasharray:3 2}
.spark-empty{fill:var(--muted);font-size:11px}
.banner{background:color-mix(in srgb,var(--watch) 18%,transparent);border:1px solid var(--watch);
border-radius:8px;padding:8px 12px;margin:12px 0}
footer{margin-top:28px;font-size:12px;color:var(--muted)}
.rc-chain{display:flex;gap:8px;flex-wrap:wrap}.rc-step{flex:1 1 180px;border:1px solid var(--line);
border-radius:6px;padding:6px 8px}
"""



def zone_text(notice: Any) -> str:
    """A timezone notice's suggested zone in words: "Asia/Singapore (UTC+8)", "UTC+5.5", or ""
    when it names neither."""
    zone, off = notice.get("suggested_timezone"), notice.get("suggested_offset_h")
    offset = f"UTC{float(off):+g}" if isinstance(off, (int, float)) and not isinstance(
        off, bool) else ""
    if zone and offset:
        return f"{zone} ({offset})"
    return str(zone or offset)

def _e(x: Any) -> str:
    return escape("" if x is None else str(x), quote=True)


def _pct(x: Optional[float], digits: int = 3) -> str:
    return "—" if x is None else f"{x * 100:.{digits}f}%"


def _num(x: Optional[float], digits: int = 0) -> str:
    return "—" if x is None else f"{x:.{digits}f}"


def _grade(g: str) -> str:
    return f'<span class="grade {GRADE_CLASS.get(g, "g-unknown")}">{_e(g)}</span>'


def _verdict(v: str) -> str:
    return f'<span class="{VERDICT_CLASS.get(v, "v-maybe")}">{_e(v)}</span>'


def _spark(sp: Optional[Mapping[str, Any]], title: str) -> str:
    if not sp:
        return ""
    return sparkline.svg(sp.get("t") or [], sp.get("v") or [], band_lo=sp.get("band_lo"),
                         band_hi=sp.get("band_hi"),
                         window=tuple(sp["window"]) if sp.get("window") else None, title=title,
                         lines=sp.get("threshold_lines"))


def root_cause_html(rc: Any) -> str:
    """The root-cause card (S5): cause -> first failure -> impact, then evidence, confidence,
    the suggested fix and what ran it; a failed or incomplete card says so."""
    if not rc:
        return '<p class="muted">Root cause: not investigated yet.</p>'
    if not isinstance(rc, Mapping):
        return f"<p><b>Root cause:</b> {_e(rc)}</p>"
    if rc.get("status") in ("failed", "incomplete") or not rc.get("cause"):
        return f'<p class="muted">Root cause: {_e(rc.get("summary") or "not found")}</p>'
    conf = rc.get("confidence")
    chain = "".join(
        f'<div class="rc-step"><span class="muted">{label}</span><br>{_e(rc.get(k))}</div>'
        for label, k in (("Cause", "cause"), ("First failure", "first_failure"),
                         ("Impact", "impact")))
    ev = "".join(
        f"<li>{_e(e.get('kind'))}: "
        + (f'<a href="{_e(e.get("ref"))}">{_e(e.get("title") or e.get("ref"))}</a>'
           if str(e.get("ref") or "").startswith(("http://", "https://", "#"))
           else f"{_e(e.get('title'))} {_e(e.get('ref'))}") + "</li>"
        for e in rc.get("evidence") or [])
    cost = rc.get("cost") or {}
    return (f'<div class="rc"><p><b>Root cause</b> · {_e(rc.get("status"))}'
            + (f" · confidence {float(conf):.0%}" if isinstance(conf, (int, float)) else "")
            + f'</p><div class="rc-chain">{chain}</div>'
            + (f'<p class="muted">{_e(rc.get("caveat"))}</p>' if rc.get("caveat") else "")
            + (f"<p><b>Suggested fix:</b> {_e(rc.get('suggested_fix'))}</p>"
               if rc.get("suggested_fix") else "")
            + (f"<p><b>Evidence</b></p><ul>{ev}</ul>" if ev else "")
            + f'<p class="muted">{_e(rc.get("engine"))}'
            + (f" · {_e(rc.get('model'))}" if rc.get("model") else "")
            + (f" · {_e(cost.get('tokens'))} tokens, ${float(cost.get('usd') or 0):.2f}"
               if cost else "") + "</p></div>")


def _problem(p: Mapping[str, Any]) -> str:
    tickets = "".join(
        f"<li>{_e(t.get('key'))} {_e(t.get('title'))}"
        + (f' <span class="muted">({_e("; ".join(t.get("reasons") or []))})</span>'
           if t.get("reasons") else "") + "</li>"
        for t in p.get("tickets") or [])
    rc_html = root_cause_html(p.get("root_cause"))
    if p.get("during_maintenance"):
        rc_html = (f'<p class="muted">During planned maintenance: '
                   f'{_e("; ".join(p["during_maintenance"]))}</p>') + rc_html
    rows = "".join(
        f"<tr><td>{_e(f['region'])}</td><td>{_e(f['service'])}</td><td>{_e(f['signal'])}</td>"
        f"<td>{_e(f['kind'])} {_e(f['direction'])}</td><td>{weekly.window(f)}</td>"
        f"<td>{_e(f['severity'])}</td><td>{_verdict(f['verdict'])}</td></tr>"
        for f in p.get("findings") or [])
    return (
        f'<div class="card problem" id="p-{_e(p["id"])}"><div class="top"><h3>{_e(p["title"])}</h3>'
        f'<div><span class="sev">severity {_e(p["severity"])}</span> · {_verdict(p["verdict"])}'
        f' · {_e(p["status"])}</div></div>'
        f'<div class="tags">{"".join(f"<span>{_e(r)}</span>" for r in p["regions"])}</div>'
        f'<p class="muted">{_e(p["start"])} → {_e(p["end"])}'
        f'{" · origin: " + _e(p["origin"]["reason"]) if p["origin"].get("reason") else ""}</p>'
        f'{_spark(p.get("sparkline"), p["title"])}'
        f'<div class="scroll"><table><tr><th>Region</th><th>Service</th><th>Signal</th>'
        f'<th>What</th><th>Start</th><th>Severity</th><th>Verdict</th></tr>{rows}</table></div>'
        f'{("<p><b>Tickets</b></p><ul>" + tickets + "</ul>") if tickets else ""}{rc_html}</div>')


def render(doc: Mapping[str, Any]) -> str:
    """The whole report page."""
    f = doc["fleet"]
    title = f"{doc['task'].get('name') or 'Health & anomaly report'} · v{doc['version']}"
    out = ["<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
           '<meta name="viewport" content="width=device-width,initial-scale=1">',
           f"<title>{_e(title)}</title><style>{CSS}{weekly.CSS}</style></head><body><main>",
           f"<h1>{_e(title)}</h1>",
           f'<p class="muted">{_e(doc["period"]["start"])} → {_e(doc["period"]["end"])} · '
           f'generated {_e(doc.get("generated_at"))} · available until '
           f'{_e(doc.get("available_until"))}</p>']
    if doc["period"].get("note"):
        out.append(f'<p class="muted">{_e(doc["period"]["note"])}</p>')
    if doc.get("dry_run"):
        out.append('<div class="banner">Dry run on a sample of regions: not published.</div>')
    if doc.get("summary"):
        out.append(f"<p>{_e(doc['summary'])}</p>")
    if doc.get("maintenance_headline"):
        out.append(f"<p><b>Planned maintenance:</b> {_e(doc['maintenance_headline'])}.</p>")

    # 1. Fleet health
    out.append("<h2>Fleet health</h2><div class=\"row\">")
    out.append(f'<div class="card kpi"><div class="muted">Grade</div><div class="v">'
               f'{_grade(f["grade"])}</div><div class="muted"><a href="#scores">Score {_num(f["score"])} · why?</a></div></div>')
    out.append(f'<div class="card kpi"><div class="muted">Availability</div><div class="v">'
               f'{_pct(f["availability"])}</div><div class="muted">last week '
               f'{_pct(f["availability_last_week"])} · 4-week avg '
               f'{_pct(f["availability_4w_avg"])}</div></div>')
    out.append(f'<div class="card kpi"><div class="muted">Regions</div><div class="v">'
               f'{f["regions_collected"]}/{f["regions_total"]}</div><div class="muted">collected'
               f'</div></div></div>')
    cases = weekly.correlations(doc)
    targets = weekly.region_targets(doc)
    out.append(weekly.navigation(bool(cases)))
    out.append(weekly.section("scores"))
    for region in doc.get("appendix", {}).get("coverage", []):
        failed = len(region.get("signals_failed") or [])
        if region.get("skipped"):
            out.append(f"<p><b>Detection coverage</b> · {_e(region['region'])} · "
                       f"{len(region['skipped'])} of {_e(region.get('series', 'unknown'))} collected "
                       "series were skipped by statistical detection. See the coverage evidence for reasons.</p>")
        if failed:
            out.append(f"<p><b>Incomplete signal coverage</b> · {_e(region['region'])} · "
                       f"{failed} of {_e(region.get('signals', doc['appendix']['method'].get('signals', failed)))} signals failed collection.</p>")
    if f["not_collected"]:
        out.append("<p><b>Not collected:</b> " + ", ".join(
            f"{_e(n['region'])} ({_e(n['reason'])})" for n in f["not_collected"]) + "</p>")
    if f["score"] is None and f.get("availability") is None and f.get("regions_collected"):
        out.append("<p><b>Health index unavailable.</b> The collected metrics did not supply a usable "
                   "availability measure for the fleet. Check the service’s availability indicator, "
                   "its denominator and regional coverage before interpreting a score.</p>")
    if f.get("why"):
        out.append('<p class="muted">' + _e("; ".join(f["why"])) + "</p>")

    # 1b. Threshold breaches (Sev2/Sev3 lines crossed), right after the KPIs (P1)
    from . import breaches as br

    out.append(f'<h2 id="threshold-breaches">{_e(br.HEADING)}</h2>'
               f'<p class="muted">{_e(br.summary(doc))}</p>')
    got = br.rows(doc)
    if got:
        out.append('<div class="scroll"><table><tr>' + "".join(
            f"<th>{_e(c)}</th>" for c in br.COLUMNS) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>" for r in got)
            + "</table></div>")
    else:
        out.append(f'<p class="muted">{_e(br.EMPTY)}</p>')
    spikes = br.spike_rows(doc)
    if spikes:
        out.append(f"<h3>{_e(br.SPIKES_HEADING)}</h3>" + '<div class="scroll"><table><tr>' + "".join(
            f"<th>{_e(c)}</th>" for c in br.SPIKE_COLUMNS) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>" for r in spikes)
            + "</table></div>")

    # 1c. A task over several dashboards: the report by dashboard
    sections = br.section_rows(doc)
    if sections:
        out.append(f'<h2 id="by-dashboard">{_e(br.SECTIONS_HEADING)}</h2>'
                   '<div class="scroll"><table><tr>' + "".join(
                       f"<th>{_e(c)}</th>" for c in br.SECTION_COLUMNS) + "</tr>" + "".join(
                       "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>"
                       for r in sections) + "</table></div>")

    # 2. Region groups
    out.append("<h2>Region groups</h2><div class=\"scroll\"><table><tr><th>Group</th>"
               "<th>Grade</th><th>Score</th><th>Worst region</th><th>Availability (data)</th>"
               "<th>Availability (control)</th><th>Why</th></tr>")
    known_regions = {r["region"] for r in doc.get("regions", [])}
    for g in doc["groups"]:
        group_score = _num(g["score"])
        if g.get("worst_region") in known_regions:
            region = g["worst_region"]
            target = next((ident for _, ident in targets.get(region, {})), "region-" + region)
            group_score = f'<a href="#{_e(target)}">{group_score}</a>'
        out.append(f"<tr><td>{_e(g['name'])}</td><td>{_grade(g['grade'])}</td>"
                   f"<td>{group_score}</td><td>{_e(g['worst_region'])}</td>"
                   f"<td>{_pct(g['availability_data'])}</td>"
                   f"<td>{_pct(g['availability_control'])}</td>"
                   f"<td>{_e('; '.join(g.get('why') or []))}</td></tr>")
    out.append("</table></div>")
    out.append("<h2>Regions</h2>")
    ordered = sorted(doc.get("regions") or [], key=lambda row: (row["score"] is not None, row["score"] or 0, row["region"]))
    if len(ordered) > 20:
        jumps = [f'<a href="#region-{_e(row["region"])}">{i+1}–{min(i+10, len(ordered))}</a>'
                 for i, row in enumerate(ordered) if i % 10 == 0]
        out.append('<p>Regional score ranks · ' + " · ".join(jumps) + "</p>")
    out.append('<div class="scroll"><table><tr><th>Region</th><th>Tier</th><th>Grade</th>'
               '<th>Score</th><th>Availability</th><th>Why and regional evidence</th></tr>')
    for r in ordered:
        refs = targets.get(r["region"], {})
        score = _num(r["score"])
        detail = ""
        if refs:
            first = next(iter(refs))[1]
            score = f'<a href="#{first}">{score}</a>'
            links = [f'<a href="#{ident}">{_e(kind)} · {_e(title)}</a>' for (kind, ident), title in refs.items()]
            detail = links[0]
            if len(links) > 1:
                detail += f'<details><summary>{len(links)-1} more</summary>' + '<br/>'.join(links[1:]) + '</details>'
        out.append(f'<tr id="region-{_e(r["region"])}"><td>{_e(r["region"])}</td><td>{_e(r["tier"])}</td>'
                   f"<td>{_grade(r['grade'])}</td><td>{score}</td>"
                   f"<td>{_pct(r['availability'])}</td><td>{_e('; '.join(r.get('why') or []))}"
                   f"<br/>{detail}</td></tr>")
    out.append("</table></div>")
    if doc.get("notices"):
        out.append("<h2>Notices</h2><ul>" + "".join(
            f"<li>{_e(n.get('region'))}: the data looks like local time in "
            f"{_e(zone_text(n))}; set the region's timezone to it (Regions, then the "
            "region)</li>"
            if n.get("kind") == "timezone_suspect" and zone_text(n) else
            f"<li>{_e(n.get('region'))}: the data looks like local time somewhere other than "
            "UTC; set the region's timezone (Regions, then the region)</li>"
            if n.get("kind") == "timezone_suspect" else
            f"<li>{_e(n.get('region'))}: {_e(n.get('kind'))}</li>" for n in doc["notices"])
                   + "</ul>")

    # 3. Heatmap
    hm = doc["heatmap"]
    days = hm.get("days") or []
    if days:
        if len(ordered) > 20:
            out.append('<details><summary>Daily scores for all regions</summary>')
        out.append("<h2>Health by region and day</h2><div class=\"scroll\"><table class=\"heat\">"
                   "<tr><th>Region</th>" + "".join(f"<th>{_e(d[5:])}</th>" for d in days)
                   + "</tr>")
        for row in hm.get("rows") or []:
            cells = "".join(
                f'<td><span class="cell c-{GRADE_CLASS.get(c.get("grade"), "g-unknown")[2:]}" '
                f'title="{_e(c.get("grade"))} {_num(c.get("score"))}">{_num(c.get("score"))}'
                "</span></td>" for c in row.get("cells") or [])
            out.append(f'<tr><td class="r">{_e(row["region"])} <span class="muted">t'
                       f'{_e(row.get("tier"))}</span></td>{cells}</tr>')
        out.append("</table></div>")

        if len(ordered) > 20:
            out.append("</details>")

    # Keep method, coverage and actions with the scores they explain.
    out.append('<details id="coverage"><summary>Review notes and collection coverage</summary>')
    maint = doc.get("planned_maintenance") or []
    if maint:
        out.append(f"<h3>Planned maintenance ({len(maint)})</h3><ul>" + "".join(
            f"<li>{_e(m['start'])} to {_e(m['end'])} · {_e(', '.join(m['scope']))}: "
            f"{_e(m['title'])}"
            + (f' <span class="muted">· {m["folded"]} finding(s) kept as context '
               f'({_e(", ".join(m["folded_signals"][:5]))})</span>' if m["folded"] else "")
            + (f' <span class="muted">· {m["kept"]} kept as problems (Sev2 or a hard rule)'
               "</span>" if m["kept"] else "")
            + (f' <span class="muted">· {_e(m["why"])}</span>' if m.get("why") else "")
            + "</li>" for m in maint) + "</ul>")
    if (doc.get("appendix") or {}).get("annotations"):
        out.append(f'<p class="muted">{_e(doc["appendix"]["annotations"])}</p>')
    for key, heading in (("changes", "Changes in the period"), ("alert_hygiene", "Alert hygiene")):
        if doc.get(key):
            out.append(f"<h3>{heading}</h3><ul>" + "".join(
                "<li>" + _e(i.get("title") or i if isinstance(i, Mapping) else i) + "</li>" for i in doc[key]) + "</ul>")
    if doc.get("actions"):
        out.append("<h3>Actions</h3><ul>" + "".join(
            f"<li>{_e(a['action'])} · {_e(a['why'])}</li>" for a in doc["actions"]) + "</ul>")
    # 11. Appendix
    ap = doc["appendix"]
    out.append("<h2>Appendix</h2>")
    m = ap["method"]
    out.append(f"<p><b>Method.</b> {_e(m.get('detectors'))}. Baseline {_e(m.get('baseline_weeks'))}"
               f" weeks re-pulled from the source; {_e(m.get('signals'))} signals.</p>")
    out.append("<p><b>Health model:</b> " + ", ".join(
        f"{_e(x.get('name'))} v{_e(x.get('version'))}" for x in ap["health_models"]) + "</p>")
    for key, heading in (("inconclusive", "Inconclusive anomalies"),
                         ("rejected", "Rejected anomalies"),
                         ("context", "Context, not incidents (settled without the agent)")):
        rows = ap.get(key) or []
        out.append(f"<h3>{heading} ({len(rows)})</h3>")
        if rows:
            out.append('<div class="scroll"><table><tr><th>Region</th><th>Service</th>'
                       "<th>Signal</th><th>Start</th><th>Why</th></tr>" + "".join(
                           f"<tr><td>{_e(r['region'])}</td><td>{_e(r['service'])}</td>"
                           f"<td>{_e(r['signal'])}</td><td>{weekly.window(r)}</td><td>"
                           + (f"<b>{_e(r['label'])}</b> · " if r.get("label") else "")
                           + _e("; ".join(c.get("detail", "") for c in r.get("checks") or []
                                          if c.get("result") == "disagree")
                                or r.get("verdict_note") or "")
                           + "</td></tr>" for r in rows) + "</table></div>")
    out.append('<h3>Coverage</h3><div class="scroll"><table><tr><th>Region</th><th>Status</th>'
               "<th>Series</th><th>Gaps</th><th>Push-down</th></tr>")
    for c in ap["coverage"]:
        out.append(f"<tr><td>{_e(c.get('region'))}</td><td>{_e(c.get('status'))}"
                   f"{(' — ' + _e(c.get('reason'))) if c.get('reason') else ''}</td>"
                   f"<td>{_e(c.get('series'))}</td><td>{_e(c.get('gap_buckets'))}</td>"
                   f"<td>{'yes' if c.get('pushed_down') else 'no'}</td></tr>")
    out.append("</table></div>")
    failed_queries = [(c.get("region"), q) for c in ap["coverage"]
                      for q in c.get("signals_failed") or []]
    if failed_queries:
        # EVERY FAILED QUERY, WITH ITS RECEIPT (v1.5.3): the signal, the region, the error.
        out.append(f"<h4>Queries that failed ({len(failed_queries)})</h4>"
                   '<div class="scroll"><table><tr><th>Region</th><th>Signal</th><th>Error</th>'
                   "<th>Receipt</th></tr>" + "".join(
                       f"<tr><td>{_e(q.get('region') or r)}</td><td>{_e(q.get('signal'))}</td>"
                       f"<td>{_e(q.get('reason'))}</td>"
                       f"<td>{_e(q.get('receipt') or '—')}</td></tr>"
                       for r, q in failed_queries) + "</table></div>")
    cost = ap.get("cost") or {}
    out.append(f"<p><b>Cost:</b> {_e(cost.get('tokens', 0))} tokens, "
               f"${float(cost.get('usd') or 0):.2f}.</p>")
    costs = br.cost_rows(doc)
    if costs:
        out.append(f"<h3>{_e(br.COST_HEADING)}</h3>" + '<div class="scroll"><table><tr>' + "".join(
            f"<th>{_e(c)}</th>" for c in br.COST_COLUMNS) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>" for r in costs)
            + "</table></div>")
    out.append(f"<footer>{_e(ap['retention'])} Report schema {_e(doc['schema'])}.</footer>")
    out.append("</details>")
    out.append("</section>")
    out += [weekly.section("anomalies"), weekly.findings(doc, snapshot=_problem)]
    resolved = doc["problems"]["resolved"]
    if resolved:
        out.append("<p>Resolved since the last report: " + _e(", ".join(str(r.get("id")) for r in resolved)) + "</p>")
    out += ["</section>", weekly.section("sev2"), weekly.sev2(doc), weekly.ticket_validation(doc), "</section>",
            weekly.section("upstream"), weekly.upstream(doc), "</section>"]
    # 6. Pattern shifts
    out += [weekly.section("trends"), weekly.trends(doc, graphical=True)]
    out.append(f"<h2>Weekly pattern shifts ({len(doc['pattern_shifts'])})</h2>")
    if doc["pattern_shifts"]:
        out.append("<ul>" + "".join(
            f"<li>{_e(s['region'])} · {_e(s['service'])} · {_e(s['signal'])}: the weekly shape "
            f"moved from {weekly.window(s)}</li>" for s in doc["pattern_shifts"]) + "</ul>")
    else:
        out.append('<p class="muted">None.</p>')

    out.append("</section>")
    ticket_spikes = br.ticket_spike_lines(doc)
    if cases or ticket_spikes:
        out.extend([weekly.section("impact"), weekly.customer_section(cases) if cases else
                    "<h2>Customer impact</h2>"])
        if ticket_spikes:
            out.append("<p><b>Ticket spikes no problem explains</b></p><ul>" + "".join(
                f"<li>{_e(x)}</li>" for x in ticket_spikes) + "</ul>")
        out.append("</section>")
    out.append("</main></body></html>")
    return "".join(out)
