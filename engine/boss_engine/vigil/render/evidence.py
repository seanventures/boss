"""Shared report tables for the console exports and Confluence storage format."""
from html import escape
from urllib.parse import urlsplit
import re


def sections(doc):
    incidents = []
    for t in doc.get("incidents", []):
        reasons = "; ".join(f"{m['id']} ({', '.join(m['reasons'])})" for m in t["metric_matches"])
        samples = "; ".join(
            f"{w['signal']} · {w['samples']} samples · peak {w['peak']:.4g} · {w['positive_series']} positive series"
            if w["peak"] is not None else f"{w['signal']} · no samples in window"
            for w in t.get("window_evidence", []))
        checks = "; ".join(
            f"{a['rule']} · {a['positive_entities']} distinct {a['entity_label']} values crossed"
            if a["status"] == "observed" else f"{a['rule']} · {a['status']}"
            for a in t.get("alarm_checks", []))
        links = "; ".join(f"{m['rule']} · {m['weekly_entities']} referenced entities crossed in the week, "
                          f"{m['nearby_entities']} within 30 min of incident start or filing · "
                          + ", ".join(m["alarm_tickets"]) for m in t.get("entity_matches", []))
        incidents.append([f"Sev{t['severity']} · {t['key']}", t["title"], ", ".join(t["regions"]) or "Unlocated",
                          reasons or "No matching metric problem", samples or "No named operand matched", checks, links, t.get("reported_cause") or "Unknown",
                          t.get("reported_impact") or "Unverified", t.get("mitigation") or "Unverified",
                          ", ".join(t["linked_tickets"]), t.get("url", "")])
    comparison = []
    for row in doc.get("weekly_trends", []):
        pct = row["change_pct"]
        comparison.append([row["region"], row["signal"], row.get("service") or "", row.get("unit") or "",
                           f"{row['previous']:.5g}", f"{row['current']:.5g}",
                           f"{pct:+.1f}%" if pct is not None else "From zero",
                           f"{row['coverage']:.0%}", str(row["series"]), row.get("grafana_url", "")])
    return [
        ("Filed incidents", ["Ticket", "Title", "Region", "Metric association", "Samples within 30 min of start or filing", "Regional alarm predicates during the week", "Matched ticket entities", "Cause reported in ticket",
                             "Customer impact reported in ticket", "Mitigation", "Related tickets", "Source"], incidents),
        ("Weekly trends", ["Region", "Signal", "Service", "Unit", "Previous mean", "Current mean",
                           "Change", "Paired coverage", "Matched series", "Dashboard"], comparison)]


def safe_url(text):
    try:
        url = urlsplit(text)
        return url.scheme in ("https", "http") and url.hostname and not url.username and not url.password
    except ValueError:
        return False


def html(doc, *, collapsible=False, only=None):
    result = []
    for title, headers, rows in sections(doc):
        if not rows or (only and title != only):
            continue
        if collapsible and title == "Filed incidents":
            result.append(f"<h2>{title} ({len(rows)})</h2>")
            for row in rows:
                result.append("<details class='card'><summary><b>" + escape(row[0])
                              + "</b> · " + escape(row[1]) + "</summary><dl>")
                for header, item in zip(headers[2:], row[2:]):
                    if item and header != "Source":
                        result.append(f"<dt><strong>{escape(header)}</strong></dt><dd>{escape(str(item))}</dd>")
                url = row[-1]
                if safe_url(url):
                    result.append(f'<dt><a href="{escape(url)}">Open ticket</a></dt>')
                result.append("</dl></details>")
            continue
        result.append(f"<h2>{title} ({len(rows)})</h2><table><thead><tr>" +
                      "".join(f"<th>{h}</th>" for h in headers) + "</tr></thead><tbody>")
        for row in rows:
            cells = []
            for header, item in zip(headers, row):
                value = escape(str(item))
                if header in ("Source", "Dashboard"):
                    label = "Open ticket" if header == "Source" else "Open report week"
                    value = f'<a href="{value}" target="_blank" rel="noopener noreferrer">{label}</a>' if safe_url(item) else ""
                cells.append(f"<td>{value}</td>")
            result.append("<tr>" + "".join(cells) + "</tr>")
        result.append("</tbody></table>")
    for note in (doc.get("ticket_coverage") or {}).get("notes", []):
        result.append(f"<p>Ticket coverage · {escape(note)}</p>")
    return "".join(result)


def markdown(doc, *, only=None):
    def cell(value):
        return re.sub(r"([\\|*_\[\]\x60])", r"\\\1", escape(str(value))).replace("\n", " ")
    out = []
    for title, headers, rows in sections(doc):
        if rows and (only is None or title == only):
            out += ["", f"## {title} ({len(rows)})", "", "| " + " | ".join(headers) + " |",
                    "|" + "---|" * len(headers)]
            out += ["| " + " | ".join(cell(item) for item in row) + " |" for row in rows]
    out += ["", *("Ticket coverage · " + cell(n) for n in (doc.get("ticket_coverage") or {}).get("notes", []))]
    return out
