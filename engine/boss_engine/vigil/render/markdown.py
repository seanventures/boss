"""The report as Markdown: what the Confluence publish flow proposes, and a plain-text copy."""
from __future__ import annotations

from typing import Any, Mapping, Optional


def _pct(x: Optional[float]) -> str:
    return "—" if x is None else f"{x * 100:.3f}%"


def _n(x: Optional[float]) -> str:
    return "—" if x is None else f"{x:.0f}"


def _cell(x: Any) -> str:
    return str("" if x is None else x).replace("|", "\\|").replace("\n", " ")


def render(doc: Mapping[str, Any]) -> str:
    f = doc["fleet"]
    name = doc["task"].get("name") or "Health & anomaly report"
    lines = [f"# {name} · v{doc['version']}", "",
             f"{doc['period']['start']} → {doc['period']['end']} · available until "
             f"{doc.get('available_until')}", ""]
    if doc["period"].get("note"):
        lines += [f"> {doc['period']['note']}", ""]
    if doc.get("dry_run"):
        lines += ["> Dry run on a sample of regions: not published.", ""]
    if doc.get("summary"):
        lines += [doc["summary"], ""]
    if doc.get("maintenance_headline"):
        lines += [f"Planned maintenance: {_cell(doc['maintenance_headline'])}.", ""]
    lines += ["## Fleet health", "",
              f"- **Grade:** {f['grade']} (score {_n(f['score'])})",
              f"- **Availability:** {_pct(f['availability'])} (last week "
              f"{_pct(f['availability_last_week'])}, 4-week average {_pct(f['availability_4w_avg'])})",
              f"- **Regions collected:** {f['regions_collected']} of {f['regions_total']}"]
    for region in doc.get("appendix", {}).get("coverage", []):
        failed = len(region.get("signals_failed") or [])
        if failed:
            lines.append(f"- **Incomplete signal coverage** · {_cell(region['region'])} · "
                         f"{failed} of {region.get('signals', doc['appendix']['method'].get('signals', failed))} signals failed collection.")
    if f["not_collected"]:
        lines.append("- **Not collected:** " + ", ".join(
            f"{n['region']} ({n['reason']})" for n in f["not_collected"]))
    from . import breaches as br
    from . import weekly

    got = br.rows(doc)
    lines += ["", f"## {br.HEADING}", "", br.summary(doc), ""]
    if got:
        lines += ["| " + " | ".join(br.COLUMNS) + " |", "|" + "---|" * len(br.COLUMNS)]
        lines += ["| " + " | ".join(_cell(v) for v in r) + " |" for r in got]
    else:
        lines.append(br.EMPTY)
    spikes = br.spike_rows(doc)
    if spikes:
        lines += ["", f"### {br.SPIKES_HEADING}", "",
                  "| " + " | ".join(br.SPIKE_COLUMNS) + " |", "|" + "---|" * len(br.SPIKE_COLUMNS)]
        lines += ["| " + " | ".join(_cell(v) for v in r) + " |" for r in spikes]
    from .convert import to_markdown

    sections = br.section_rows(doc)
    if sections:
        lines += ["", f"## {br.SECTIONS_HEADING}", "",
                  "| " + " | ".join(br.SECTION_COLUMNS) + " |", "|" + "---|" * len(br.SECTION_COLUMNS)]
        lines += ["| " + " | ".join(_cell(v) for v in r) + " |" for r in sections]
    lines += ["", to_markdown(weekly.findings(doc)), ""]
    lines += ["", to_markdown(weekly.sev2(doc, graphical=False)), "",
              to_markdown(weekly.upstream(doc))]
    lines += ["", "## Region groups", "",
              "| Group | Grade | Score | Worst region | Availability (data) | Availability (control) |",
              "|---|---|---|---|---|---|"]
    for g in doc["groups"]:
        lines.append(f"| {_cell(g['name'])} | {g['grade']} | {_n(g['score'])} | "
                     f"{_cell(g['worst_region'])} | {_pct(g['availability_data'])} | "
                     f"{_pct(g['availability_control'])} |")
    days = doc["heatmap"].get("days") or []
    if days:
        lines += ["", "## Health by region and day", "",
                  "| Region | " + " | ".join(d[5:] for d in days) + " |",
                  "|---|" + "---|" * len(days)]
        for row in doc["heatmap"].get("rows") or []:
            lines.append(f"| {_cell(row['region'])} | " + " | ".join(
                f"{c.get('grade', 'Unknown')} {_n(c.get('score'))}" for c in row["cells"]) + " |")
    probs = doc["problems"]
    for key, heading in (("new", "New problems"), ("ongoing", "Ongoing problems"),
                         ("recurring", "Recurring problems")):
        lines += ["", f"## {heading} ({len(probs[key])})", ""]
        if not probs[key]:
            lines.append("None.")
        for p in probs[key]:
            lines += [f"### {p['title']}", "",
                      f"Severity {p['severity']} · {p['verdict']} · {p['status']} · regions: "
                      f"{', '.join(p['regions'])}", "",
                      f"{p['start']} → {p['end']}", "",
                      "| Region | Service | Signal | What | Start | Severity | Verdict |",
                      "|---|---|---|---|---|---|---|"]
            for x in p["findings"]:
                lines.append(f"| {_cell(x['region'])} | {_cell(x['service'])} | "
                             f"{_cell(x['signal'])} | {x['kind']} {x['direction']} | {x['start']} "
                             f"| {x['severity']} | {x['verdict']} |")
            if p.get("tickets"):
                lines += ["", "Tickets: " + ", ".join(
                    f"{t.get('key')} {t.get('title')}"
                    + (f" ({'; '.join(t.get('reasons') or [])})" if t.get("reasons") else "")
                    for t in p["tickets"])]
            if p.get("during_maintenance"):
                lines += ["", "During planned maintenance: "
                          + _cell("; ".join(p["during_maintenance"]))]
            rc = p.get("root_cause")
            if isinstance(rc, dict) and rc.get("cause") and rc.get("status") not in (
                    "failed", "incomplete"):
                conf = rc.get("confidence")
                lines += ["", f"**Root cause** ({rc.get('status')}"
                          + (f", confidence {float(conf):.0%}" if isinstance(conf, (int, float))
                             else "") + ")", "",
                          f"- Cause: {rc.get('cause')}",
                          f"- First failure: {rc.get('first_failure')}",
                          f"- Impact: {rc.get('impact')}"]
                if rc.get("caveat"):
                    lines.append(f"- Note: {rc.get('caveat')}")
                if rc.get("suggested_fix"):
                    lines.append(f"- Suggested fix: {rc.get('suggested_fix')}")
                for e in rc.get("evidence") or []:
                    lines.append(f"- Evidence ({e.get('kind')}): {e.get('title')} {e.get('ref')}")
                lines.append("")
            else:
                lines += ["", f"Root cause: {rc.get('summary') if isinstance(rc, dict) else rc}"
                          if rc else "Root cause: not investigated yet.", ""]
    lines += ["", f"## Resolved since the last report ({len(probs['resolved'])})", ""]
    lines += [f"- {r.get('id')}" for r in probs["resolved"]] or ["None."]
    lines += ["", to_markdown(weekly.trends(doc)), ""]
    lines += [to_markdown(weekly.customer_section(weekly.correlations(doc)))]
    if br.ticket_spike_lines(doc):
        lines += ["", "Ticket spikes no problem explains:"] + [
            f"- {x}" for x in br.ticket_spike_lines(doc)]
    lines += ["", f"## Weekly pattern shifts ({len(doc['pattern_shifts'])})", ""]
    lines += [f"- {s['region']} · {s['service']} · {s['signal']}: the weekly shape moved from "
              f"{s['start']}" for s in doc["pattern_shifts"]] or ["None."]
    maint = doc.get("planned_maintenance") or []
    if maint:
        lines += ["", f"## Planned maintenance ({len(maint)})", ""]
        lines += [f"- {m['start']} to {m['end']} · {_cell(', '.join(m['scope']))}: "
                  f"{_cell(m['title'])}"
                  + (f" — {m['folded']} finding(s) kept as context"
                     f" ({_cell(', '.join(m['folded_signals'][:5]))})" if m["folded"] else "")
                  + (f" — {m['kept']} kept as problems (Sev2 or a hard rule)" if m["kept"]
                     else "")
                  + (f" — {_cell(m['why'])}" if m.get("why") else "")
                  for m in maint]
    for key, heading in (("changes", "Changes in the period"), ("alert_hygiene", "Alert hygiene")):
        lines += ["", f"## {heading}", ""]
        lines += [f"- {(i.get('key') + ' ') if isinstance(i, dict) and i.get('key') else ''}"
                  f"{i.get('title') if isinstance(i, dict) else i}"
                  + (f" ({'; '.join(i.get('reasons') or [])})"
                     if isinstance(i, dict) and i.get("reasons") else "")
                  for i in doc[key]] or ["Nothing recorded."]
    lines += ["", "## Actions", ""]
    lines += [f"- {a['action']}: {a['why']}" for a in doc["actions"]] or ["No actions."]
    ap = doc["appendix"]
    lines += ["", "## Appendix", "", f"**Method.** {ap['method'].get('detectors')}.", ""]
    if ap.get("annotations"):
        lines += [f"**Annotations.** {ap['annotations']}", ""]
    lines += [
              "**Health model:** " + ", ".join(f"{m.get('name')} v{m.get('version')}"
                                               for m in ap["health_models"]), ""]
    for key, heading in (("inconclusive", "Inconclusive anomalies"),
                         ("rejected", "Rejected anomalies"),
                         ("context", "Context, not incidents (settled without the agent)")):
        rows = ap.get(key) or []
        lines += [f"**{heading} ({len(rows)})**", ""]
        lines += [f"- {r['region']} · {r['service']} · {r['signal']} at {r['start']}"
                  + (f" · {r['label']}" if r.get("label") else "")
                  for r in rows] or ["None."]
        lines.append("")
    lines += ["**Coverage**", "", "| Region | Status | Series | Gaps |", "|---|---|---|---|"]
    for c in ap["coverage"]:
        lines.append(f"| {_cell(c.get('region'))} | {_cell(c.get('status'))} "
                     f"{_cell(c.get('reason') or '')} | {_cell(c.get('series'))} | "
                     f"{_cell(c.get('gap_buckets'))} |")
    failed_queries = [(c.get("region"), q) for c in ap["coverage"]
                      for q in c.get("signals_failed") or []]
    if failed_queries:
        lines += ["", f"**Queries that failed ({len(failed_queries)})**", "",
                  "| Region | Signal | Error | Receipt |", "|---|---|---|---|"]
        lines += [f"| {_cell(q.get('region') or r)} | {_cell(q.get('signal'))} | "
                  f"{_cell(q.get('reason'))} | "
                  f"{_cell(q.get('receipt') or '—')} |" for r, q in failed_queries]
    cost = ap.get("cost") or {}
    lines += ["", f"**Cost:** {cost.get('tokens', 0)} tokens, ${float(cost.get('usd') or 0):.2f}."]
    costs = br.cost_rows(doc)
    if costs:
        lines += ["", f"### {br.COST_HEADING}", "", "| " + " | ".join(br.COST_COLUMNS) + " |",
                  "|" + "---|" * len(br.COST_COLUMNS)]
        lines += ["| " + " | ".join(_cell(v) for v in r) + " |" for r in costs]
    lines += ["", f"*{ap['retention']}*", ""]
    return "\n".join(lines)
