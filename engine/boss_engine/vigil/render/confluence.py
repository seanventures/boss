"""The report in Confluence storage format (XHTML with ``ac:`` macros) for a page body.

Status lozenges for grades and verdicts, an expand macro for the appendix, sparklines as inline
SVG is not allowed in storage format, so each problem names its window instead. Every value is
XML-escaped.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional
from xml.sax.saxutils import escape

_COLOUR = {"Healthy": "Green", "Watch": "Yellow", "At risk": "Red", "Unhealthy": "Red",
           "Unknown": "Grey", "confirmed": "Green", "inconclusive": "Yellow",
           "rejected": "Grey", "unvalidated": "Grey"}


def _e(x: Any) -> str:
    return escape("" if x is None else str(x), {'"': "&quot;"})


def _status(text: str) -> str:
    return ('<ac:structured-macro ac:name="status"><ac:parameter ac:name="colour">'
            f"{_COLOUR.get(text, 'Grey')}</ac:parameter><ac:parameter ac:name=\"title\">"
            f"{_e(text)}</ac:parameter></ac:structured-macro>")


def _pct(x: Optional[float]) -> str:
    return "—" if x is None else f"{x * 100:.3f}%"


def _n(x: Optional[float]) -> str:
    return "—" if x is None else f"{x:.0f}"


def render(doc: Mapping[str, Any]) -> str:
    f = doc["fleet"]
    out = []
    if doc.get("dry_run"):
        out.append('<ac:structured-macro ac:name="note"><ac:rich-text-body><p>Dry run on a '
                   "sample of regions: not published.</p></ac:rich-text-body></ac:structured-macro>")
    out.append(f"<p>{_e(doc['period']['start'])} → {_e(doc['period']['end'])} · available until "
               f"{_e(doc.get('available_until'))}</p>")
    if doc.get("summary"):
        out.append(f"<p>{_e(doc['summary'])}</p>")
    out.append("<h2>Fleet health</h2><table><tbody>"
               f"<tr><th>Grade</th><td>{_status(f['grade'])} score {_n(f['score'])}</td></tr>"
               f"<tr><th>Availability</th><td>{_pct(f['availability'])} (last week "
               f"{_pct(f['availability_last_week'])}, 4-week average "
               f"{_pct(f['availability_4w_avg'])})</td></tr>"
               f"<tr><th>Regions collected</th><td>{f['regions_collected']} of "
               f"{f['regions_total']}</td></tr></tbody></table>")
    from . import breaches as br
    from . import weekly

    got = br.rows(doc)
    out.append(f"<h2>{_e(br.HEADING)}</h2><p>{_e(br.summary(doc))}</p>")
    if got:
        out.append("<table><tbody><tr>" + "".join(f"<th>{_e(c)}</th>" for c in br.COLUMNS)
                   + "</tr>" + "".join("<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r)
                                       + "</tr>" for r in got) + "</tbody></table>")
    else:
        out.append(f"<p>{_e(br.EMPTY)}</p>")
    spikes = br.spike_rows(doc)
    if spikes:
        out.append(f"<h3>{_e(br.SPIKES_HEADING)}</h3><table><tbody><tr>" + "".join(
            f"<th>{_e(c)}</th>" for c in br.SPIKE_COLUMNS) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>" for r in spikes)
            + "</tbody></table>")
    sections = br.section_rows(doc)
    if sections:
        out.append(f"<h2>{_e(br.SECTIONS_HEADING)}</h2><table><tbody><tr>" + "".join(
            f"<th>{_e(c)}</th>" for c in br.SECTION_COLUMNS) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>" for r in sections)
            + "</tbody></table>")
    out.append("<h2>Region groups</h2><table><tbody><tr><th>Group</th><th>Grade</th>"
               "<th>Score</th><th>Worst region</th><th>Data plane</th><th>Control plane</th></tr>")
    for g in doc["groups"]:
        out.append(f"<tr><td>{_e(g['name'])}</td><td>{_status(g['grade'])}</td>"
                   f"<td>{_n(g['score'])}</td><td>{_e(g['worst_region'])}</td>"
                   f"<td>{_pct(g['availability_data'])}</td>"
                   f"<td>{_pct(g['availability_control'])}</td></tr>")
    out.append("</tbody></table>")
    days = doc["heatmap"].get("days") or []
    if days:
        out.append("<h2>Health by region and day</h2><table><tbody><tr><th>Region</th>"
                   + "".join(f"<th>{_e(d[5:])}</th>" for d in days) + "</tr>")
        for row in doc["heatmap"].get("rows") or []:
            out.append(f"<tr><td>{_e(row['region'])}</td>" + "".join(
                f"<td>{_status(c.get('grade', 'Unknown'))}</td>" for c in row["cells"]) + "</tr>")
        out.append("</tbody></table>")
    from .convert import to_storage

    out.append(to_storage(weekly.findings(doc, storage=True)))
    out.extend((to_storage(weekly.sev2(doc, graphical=False)), to_storage(weekly.upstream(doc))))
    out.append(to_storage(weekly.trends(doc)))
    out.append(to_storage(weekly.customer_section(weekly.correlations(doc))))
    if br.ticket_spike_lines(doc):
        out.append("<p><strong>Ticket spikes no problem explains</strong></p><ul>" + "".join(
            f"<li>{_e(x)}</li>" for x in br.ticket_spike_lines(doc)) + "</ul>")
    # Full detector cards and investigation records stay available below the weekly review.
    out.append('<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">Finding details'
               '</ac:parameter><ac:rich-text-body>')
    probs = doc["problems"]
    for key, heading in (("new", "New problems"), ("ongoing", "Ongoing problems"),
                         ("recurring", "Recurring problems")):
        out.append(f"<h2>{heading} ({len(probs[key])})</h2>")
        if not probs[key]:
            out.append("<p>None.</p>")
        for p in probs[key]:
            out.append(f"<h3>{_e(p['title'])}</h3><p>Severity {p['severity']} · "
                       f"{_status(p['verdict'])} · {_e(p['status'])} · "
                       f"{_e(', '.join(p['regions']))}</p><p>{_e(p['start'])} → {_e(p['end'])}</p>")
            out.append("<table><tbody><tr><th>Region</th><th>Service</th><th>Signal</th>"
                       "<th>What</th><th>Severity</th><th>Verdict</th></tr>" + "".join(
                           f"<tr><td>{_e(x['region'])}</td><td>{_e(x['service'])}</td>"
                           f"<td>{_e(x['signal'])}</td><td>{_e(x['kind'])} {_e(x['direction'])}"
                           f"</td><td>{x['severity']}</td><td>{_status(x['verdict'])}</td></tr>"
                           for x in p["findings"]) + "</tbody></table>")
            if p.get("tickets"):
                out.append("<p><strong>Tickets:</strong> " + _e(", ".join(
                    f"{t.get('key')} {t.get('title')}" for t in p["tickets"])) + "</p>")
            rc = p.get("root_cause")
            if isinstance(rc, Mapping) and rc.get("cause") and rc.get("status") not in (
                    "failed", "incomplete"):
                out.append(f"<p><strong>Root cause ({_e(rc.get('status'))}):</strong> "
                           f"{_e(rc.get('cause'))} → {_e(rc.get('first_failure'))} → "
                           f"{_e(rc.get('impact'))}</p>"
                           + (f"<p><em>{_e(rc.get('caveat'))}</em></p>" if rc.get("caveat")
                              else "")
                           + (f"<p><strong>Suggested fix:</strong> {_e(rc.get('suggested_fix'))}"
                              "</p>" if rc.get("suggested_fix") else ""))
    out.append("</ac:rich-text-body></ac:structured-macro>")
    out.append(f"<h2>Weekly pattern shifts ({len(doc['pattern_shifts'])})</h2>")
    out.append("<ul>" + "".join(f"<li>{_e(s['region'])} · {_e(s['service'])} · "
                                f"{_e(s['signal'])} from {_e(s['start'])}</li>"
                                for s in doc["pattern_shifts"]) + "</ul>"
               if doc["pattern_shifts"] else "<p>None.</p>")
    out.append("<h2>Actions</h2>" + ("<ul>" + "".join(
        f"<li>{_e(a['action'])}: {_e(a['why'])}</li>" for a in doc["actions"]) + "</ul>"
        if doc["actions"] else "<p>No actions.</p>"))
    ap = doc["appendix"]
    body = [f"<p>{_e(ap['method'].get('detectors'))}</p>",
            f"<p>Rejected: {len(ap['rejected'])} · inconclusive: {len(ap['inconclusive'])}</p>",
            "<table><tbody><tr><th>Region</th><th>Status</th><th>Series</th></tr>" + "".join(
                f"<tr><td>{_e(c.get('region'))}</td><td>{_e(c.get('status'))}</td>"
                f"<td>{_e(c.get('series'))}</td></tr>" for c in ap["coverage"])
            + "</tbody></table>"]
    costs = br.cost_rows(doc)
    if costs:
        body.append(f"<h3>{_e(br.COST_HEADING)}</h3><table><tbody><tr>" + "".join(
            f"<th>{_e(c)}</th>" for c in br.COST_COLUMNS) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in r) + "</tr>" for r in costs)
            + "</tbody></table>")
    body.append(f"<p><em>{_e(ap['retention'])}</em></p>")
    out.append('<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">Appendix'
               "</ac:parameter><ac:rich-text-body>" + "".join(body)
               + "</ac:rich-text-body></ac:structured-macro>")
    return "".join(out)
