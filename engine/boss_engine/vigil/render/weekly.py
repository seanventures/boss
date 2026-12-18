"""Readable weekly review. All drill-downs work in the sandboxed, script-free report."""
from collections import Counter
from hashlib import sha256

from ..customer_evidence import correlations
from html import escape

from .breaches import duration_text, line_text, value_text
from .evidence import safe_url
from ..weekly_incidents import traffic_driver


CSS = """
nav.review-nav{display:flex;flex-wrap:wrap;gap:.4rem;padding:1rem 0;margin:.5rem 0}
a{color:var(--accent)}.review-nav a,.score-link{padding:.4rem .7rem;border:1px solid var(--line);
border-radius:.45rem;text-decoration:none;font-weight:600}.review-nav a:hover,a:focus-visible{outline:2px solid var(--accent)}
section.review{scroll-margin:1rem}.review h2{margin-top:1.2rem}.review td{max-width:42rem;overflow-wrap:anywhere}
.review article.card{margin:.75rem 0}.review article h3 .grade{margin-right:.35rem;vertical-align:middle}
.review details>summary{cursor:pointer;padding:.4rem 0;font-weight:600}.review details[open]>summary{margin-bottom:.6rem}
.review table tbody tr:nth-child(even){background:var(--panel)}.bars{display:grid;gap:.45rem;margin:1rem 0}
.bar{display:grid;grid-template-columns:minmax(8rem,13rem) minmax(5rem,16rem) auto;align-items:center;gap:.7rem}
.bar meter{width:100%;height:1.1rem}.review small{display:block;color:var(--muted)}
@supports selector(section:has(:target)){
@media screen{main:has(.review) .review{display:none}
main:not(:has(.review:target,.review :target)) #scores,main .review:target,main .review:has(:target){display:block}}
}
@media print{.review-nav{display:none}.review{display:block!important}.scroll{overflow:visible}}
"""
TABS = (("scores", "Health scores"), ("anomalies", "Anomalies"), ("sev2", "Weekly Sev2s"),
        ("upstream", "Upstream operations incidents"), ("trends", "Weekly trends"),
        ("impact", "Customer impact"))


def anchor(prefix, *keys):
    return prefix + "-" + sha256(repr(keys).encode()).hexdigest()[:20]


def e(value):
    return escape(str(value if value is not None else ""), quote=True)


def navigation(show_impact=True):
    return '<nav class="review-nav" aria-label="Report sections">' + "".join(
        f'<a href="#{key}">{label}</a>' for key, label in TABS if key != "impact" or show_impact) + '</nav>'


CSS += "".join(
    f'main:has(#{key}:target, #{key} :target) .review-nav a[href="#{key}"]'
    + "{background:var(--accent);color:var(--panel)}" for key, _ in TABS)
CSS += 'main:not(:has(.review:target,.review :target)) .review-nav a[href="#scores"]{background:var(--accent);color:var(--panel)}'


def section(key):
    return f'<section class="review" id="{key}" aria-label="{dict(TABS)[key]}">'


def link(url, label, fallback=None):
    return f'<a href="{e(url)}" target="_blank" rel="noopener noreferrer">{e(label)}</a>' if url and safe_url(url) else e(fallback or label)


def window(row):
    label = str(row.get("start") or "").replace("T", " ").replace("Z", " UTC")
    return link(row.get("grafana_url"), label, (label + " · panel unavailable").strip())


def table(headers, rows, empty):
    return ('<div class="scroll"><table><thead><tr>' + ''.join(f'<th scope="col">{e(h)}</th>' for h in headers)
            + '</tr></thead><tbody>' + (''.join('<tr>' + ''.join('<td>' + cell + '</td>' for cell in row)
            + '</tr>' for row in rows) or f'<tr><td colspan="{len(headers)}">{e(empty)}</td></tr>')
            + '</tbody></table></div>')


def story_html(item):
    out = []
    sources = " · ".join(link(ref.get("url"), ref.get("label") or ref["ref"].split("/", 1)[-1])
                         for ref in item["sources"])
    out.append('<article class="card problem"><h3>' + e(item["title"]) + '</h3>')
    for label, key in (("What happened", "observed"), ("Customer impact", "impact"),
                       ("Root cause", "cause"), ("Recovery", "recovery"),
                       ("Next operator check", "next_check")):
        out.append("<p><b>" + label + "</b><br/>" + e(item[key]) + "</p>")
    out.append("<p><b>Evidence</b> · " + e(item["confidence"]) + " · " + sources + "</p></article>")
    return "".join(out)


def analysis_html(review):
    if not review:
        return ""
    if review.get("status") not in ("completed", "partial"):
        return "<p><b>Weekly model review unavailable.</b> " + e(review.get("reason")) + "</p>"
    out = ["<h2>What happened this week</h2><p>" + e(review["summary"]) + "</p>"]
    if review.get("retried"):
        # The first try failed and a smaller one was made: said.
        out.append('<p class="muted"><b>Reviewed on a smaller packet.</b> ' + e(review["retried"]) + "</p>")
    left = (review.get("packet") or {}).get("omitted") or {}
    if left:
        out.append('<p class="muted">The review read the most severe problems and the largest '
                   "changes; not given to it: " + e(", ".join(f"{n} {k}" for k, n in left.items()))
                   + ". They are all in the sections below.</p>")
    if review.get("status") == "partial":
        # SAID, NEVER SILENT: which stories the review left out and why.
        out.append('<p class="muted"><b>Partial review.</b> ' + e(review.get("reason")) + "</p>")
    out.extend(story_html(item) for item in review["stories"])
    out.append('<p class="muted">Vigil RCA model · ' + e(review.get("model") or review.get("engine"))
               + ' · Agent run ' + e(review.get("agent_run_id")) + '</p>')
    return ''.join(out)


def trend_reading(t):
    up = t["current"] > t["previous"]
    unit = t.get("unit")
    before, after = (value_text(t[key], unit) for key in ("previous", "current"))
    change = "rose" if up else "fell"
    text = f"The average {change} from {before} to {after} across matched samples."
    days, count = t.get("excursion_days"), t.get("excursion_slots")
    if days:
        text += (f" On {days} of 7 days, samples went outside their own series’ previous-week range."
                 if days > 1 else f" All {count} out-of-range samples fell on one day.")
        if count == 1:
            text = f"The average {change} from {before} to {after}. Only one matched sample was outside the prior range."
        elif days >= 4:
            text += " The change warrants checking the pattern across the week."
        bound = "peak" if up else "trough"
        extreme = t.get("highest_series_sample" if up else "lowest_series_sample")
        if extreme is not None:
            text += f" The {'high' if up else 'low'} sample was {value_text(extreme, unit)}."
        if t.get("excursion_url"):
            return text, link(t["excursion_url"], "View excursion")
        week = link(t.get("grafana_url"), "View weekly pattern", "Panel unavailable")
        if t.get(bound + "_url"):
            week += " · " + link(t[bound + "_url"], "View high sample" if up else "View low sample")
        return text, week
    if "excursion_slots" in t:
        return (text + " Samples stayed within the prior range. The average shifted within familiar levels.",
                link(t.get("grafana_url"), "Compare the week", "Panel unavailable"))
    bound = "peak" if up else "trough"
    return (text + " The duration of the change is unknown.",
            link(t.get(bound + "_url") or t.get("grafana_url"),
                 ("View high sample" if up else "View low sample") if t.get(bound + "_url")
                 else "Compare the week", "Panel unavailable"))


def trends(doc, *, graphical=False):
    rows = []
    for t in doc.get("weekly_trends", []):
        assessment, chart = trend_reading(t)
        label = e(t.get("signal_title") or t["signal"])
        ident = anchor("trend", t["signal"], t["region"], t.get("service"))
        if graphical and t.get("daily_means"):
            from .sparkline import svg
            chart = svg(list(range(7)), t["daily_means"], width=170, height=42,
                        title="Report week, daily means of matched samples") + chart
        rows.append([f'<span id="{ident}">{label}</span>', e(t["region"]),
                     e(assessment), e(f"{t['coverage']:.0%} paired coverage"), chart])
    return "<h2>Weekly trends</h2>" + table(("Metric", "Region", "What changed", "Coverage", "Grafana"),
        rows, "No comparable weekly measurements.")


def filings(doc):
    period = doc["period"]
    return [t for t in doc.get("incidents", []) if t.get("severity") == 2
            and period["start"] <= t["created_at"] < period["end"]]


def findings(doc, snapshot=None, *, storage=False):
    groups = {}
    ref_metric = {}

    def group(key, title):
        return groups.setdefault(key, {"title": title, "regions": set(), "rank": 2,
                                       "observations": [], "measured": {}, "snapshots": [], "alerts": [], "stories": []})

    seen = set()
    for kind in ("new", "ongoing", "recurring"):
        for p in doc["problems"][kind]:
            eligible = [f for f in p["findings"] if f["verdict"] != "rejected"]
            if not eligible:
                continue
            primary = (p.get("sparkline") or {}).get("signal") or eligible[0]["signal"]
            owner = next((f for f in eligible if f["signal"] == primary), eligible[0])
            group(owner["signal"], owner.get("signal_title") or owner["signal"])["snapshots"].append(p)
            for f in eligible:
                if f["id"] in seen:
                    continue
                seen.add(f["id"])
                ref_metric["finding/" + f["id"]] = f["signal"]
                g = group(f["signal"], f.get("signal_title") or f["signal"])
                g["regions"].add(f["region"])
                if f["verdict"] == "confirmed" and f.get("observed") is not None:
                    previous = g["measured"].get(f["region"])
                    if previous is None or (f.get("severity") or 0) > (previous.get("severity") or 0):
                        g["measured"][f["region"]] = f
                critical = f["verdict"] == "confirmed" and (f.get("severity") or 0) >= 80
                g["rank"] = min(g["rank"], 0 if critical else 1)
    for breach in (doc.get("threshold_breaches") or {}).get("breaches", []):
        ref_metric["finding/" + breach["id"]] = breach["signal"]
        g = group(breach["signal"], breach.get("signal_title") or breach["signal"])
        g["regions"].add(breach["region"])
        critical = breach.get("sev") == 2 and breach.get("verdict") == "confirmed"
        g["rank"] = min(g["rank"], 0 if critical else 1)
        g["alerts"].append(breach)
    for f in doc.get("pattern_shifts", []):
        if f["id"] not in seen and f["verdict"] != "rejected":
            ref_metric["finding/" + f["id"]] = f["signal"]
            g = group(f["signal"], f.get("signal_title") or f["signal"])
            g["rank"] = min(1, g["rank"])
            g["regions"].add(f["region"])
            g["observations"].append(e(f["region"]) + " · The weekly pattern changed. " + window(f))
    for i, t in enumerate(doc.get("weekly_trends", []), 1):
        ref_metric[f"trend/{i}"] = t["signal"]
    alarms = set()
    filed = sorted(filings(doc), key=lambda t: (not t.get("reported_impact"), not t.get("reported_cause"), t["created_at"]))
    for t in filed:
        for a in t.get("alarm_checks", []):
            if a.get("status") != "observed" or not a.get("positive_entities"):
                continue
            key = (a["region"], a["rule"])
            metric = a.get("signal") or ("alarm", a["rule"])
            ref_metric.setdefault("ticket/" + t["key"], metric)
            g = group(metric, a["rule"])
            g["regions"].add(a["region"])
            g["rank"] = 0
            if key not in alarms:
                alarms.add(key)
                g["observations"].append(e(a["region"]) + " · " + e(a["positive_entities"]) +
                    " distinct entities crossed the filed Sev2 alarm predicate during the week. " +
                    link(t.get("url"), t["key"]) + " · " +
                    link(a.get("grafana_url"), "Inspect alarm", "Alarm chart unavailable"))
                if t.get("reported_impact"):
                    g["observations"].append("<b>Reported impact</b> · " + e(t["reported_impact"]))
                if t.get("reported_cause"):
                    g["observations"].append("<b>Incident RCA</b> · " + e(t["reported_cause"]))
                if t.get("mitigation"):
                    g["observations"].append("<b>Recorded mitigation</b> · " + e(t["mitigation"]))
    review = doc.get("weekly_analysis")
    if review and review.get("status") in ("completed", "partial"):
        unassigned = []
        for story in review["stories"]:
            refs = (ref["ref"].split("/") for ref in story["sources"])
            metric = next((ref_metric[key] for parts in refs if (key := "/".join(parts[:2])) in ref_metric), None)
            if metric not in groups:
                unassigned.append(story)
            else:
                groups[metric]["stories"].append(story)
        review = {**review, "stories": unassigned}
    out = [analysis_html(review), "<h2>Anomalies by metric</h2>",
           "<p>Critical marks confirmed high-severity findings or measured alarms with Sev2 filings. "
           "Investigate marks findings that warrant review. Week-over-week comparisons appear under Weekly trends.</p>"]
    for row in doc.get("observed_events", []):
        metric = row["signal"]
        g = group(metric, row.get("signal_title") or metric)
        g["rank"] = min(g["rank"], 1)
        g["regions"].add(row["region"])
        g["observations"].append(e(f"{row['region']} · {row['positive_buckets']} timestamps "
                                   f"with positive event samples. Largest observed value {row['peak']:g}. ")
                                 + link(row.get("grafana_url"), "Grafana · peak window")
                                 + " Missing samples do not establish recovery or outage duration.")
    metric_rows = []
    for key, g in sorted(groups.items(), key=lambda pair: (pair[1]["rank"], pair[1]["title"])):
        priority, css = (("Critical", "g-bad"), ("Investigate", "g-watch"), ("Monitor", "g-unknown"))[g["rank"]]
        start = len(out)
        out.append(f'<article class="card problem" id="{anchor("metric", key)}"><h3><span class="grade {css}">{priority}</span> '
                   + e(g["title"]) + "</h3><p>" + e(", ".join(sorted(filter(None, g["regions"])))) + "</p>")
        out.extend(story_html(story) for story in g["stories"])
        for region, f in sorted(g["measured"].items()):
            expected = f.get("expected")
            comparison = " against an expected " + value_text(expected, f.get("unit")) if expected is not None else ""
            measure = next((note for note in f.get("notes", []) if f.get("kind") == "threshold"
                            and note.startswith("past the ")), None)
            detail = measure or (value_text(f["observed"], f.get("unit")) + comparison)
            out.append("<p><b>" + e(region) + "</b> · " + e(detail) + ". "
                       + window(f) + " through " + e(f.get("end")) + ".</p>")
        out.extend("<p>" + obs + "</p>" for obs in g["observations"])
        if g["alerts"]:
            alerts = g["alerts"]
            strongest = min(alerts, key=lambda a: (a.get("sev") or 9, -(a.get("duration_s") or 0)))
            out.append("<p><b>Alert annotations</b> · " + e(len(alerts)) + " windows. "
                       + e(f"Longest at the highest alert level: Sev{strongest.get('sev')} in {strongest['region']}, "
                           f"{line_text(strongest)} for {duration_text(strongest.get('duration_s'))}. "
                           f"Peak {value_text(strongest.get('peak'), strongest.get('unit'))}. ")
                       + window(strongest) + "</p>")
        if not (g["measured"] or g["observations"] or g["alerts"]) and g["snapshots"]:
            p = max(g["snapshots"], key=lambda p: p.get("severity") or 0)
            f = next((f for f in p["findings"] if (f.get("signal_title") or f["signal"]) == g["title"]), None)
            if f:
                measure = ""
                if f.get("observed") is not None:
                    measure = " Observed " + value_text(f["observed"], f.get("unit")) + "."
                if f.get("expected") is not None:
                    measure += " Expected " + value_text(f["expected"], f.get("unit")) + "."
                out.append("<p>" + e(f.get("region")) + " · " + e((f.get("kind") or "Signal change").replace("_", " "))
                           + e(measure) + " " + window(f) + "</p>")
        if g["snapshots"] and snapshot:
            out.append("<details><summary>Finding snapshots (" + str(len(g["snapshots"])) + ")</summary>")
            out.extend(snapshot(p) for p in g["snapshots"])
            out.append("</details>")
        if storage:
            detail = "".join(out[start+1:])
            del out[start:]
            color = ("Red", "Yellow", "Grey")[g["rank"]]
            status = (f'<ac:structured-macro ac:name="status"><ac:parameter ac:name="colour">{color}</ac:parameter>'
                      f'<ac:parameter ac:name="title">{priority}</ac:parameter></ac:structured-macro>')
            metric_rows.append([status, e(g["title"]), e(", ".join(sorted(filter(None, g["regions"])))),
                                detail or "See the linked findings."])
        else:
            out.append("</article>")
    if metric_rows:
        out.append(table(("Priority", "Metric", "Regions", "Behavior and evidence"), metric_rows, ""))
    if not groups:
        out.append("<p>No metric findings or comparable weekly measurements were available.</p>")
    return "".join(out)


def bars(counts, graphical=True):
    if not graphical:
        return "<p>" + " · ".join(f"{e(k)} ({v})" for k, v in counts.most_common()) + "</p>"
    maximum = max([1, *counts.values()])
    return '<div class="bars">' + ''.join(
        f'<div class="bar"><span>{e(name)}</span><meter aria-label="{e(name)}" min="0" max="{maximum}" value="{count}"></meter>'
        f'<strong>{count}</strong></div>' for name, count in counts.most_common()) + '</div>'


def incident_metrics(t, problems):
    parts = []
    for a in t.get("alarm_checks", []):
        if a["status"] == "observed":
            measurement = f"{a['positive_entities']} distinct {a['entity_label']} values crossed during the week"
        else:
            measurement = a["status"]
        parts.append(e(a["rule"]) + " · " + e(measurement) + " · " +
                     link(a.get("grafana_url"), "Alarm around " + ("incident start" if t.get("started_at")
                          else "filing"), "Alarm chart unavailable"))
    for w in t.get("window_evidence", []):
        desc = (f"peak {value_text(w.get('peak'))} across {w['samples']} samples"
                if w.get("samples") else "no samples")
        parts.append(e(w.get("signal_title") or w["signal"]) + " · " + e(desc) + " · " +
                     link(w.get("grafana_url"), "View " + w["anchor"] + " window", "Panel unavailable"))
    for match in t.get("entity_matches", []):
        if match.get("nearby_entities") and match.get("grafana_url") and not any(
                a["rule"] == match["rule"] for a in t.get("alarm_checks", [])):
            parts.append(e(match["nearby_entities"]) + " ticket-linked entities crossed " +
                         e(match["rule"]) + " near the incident or filing. " +
                         link(match["grafana_url"], "Inspect alarm window"))
    for match in t.get("metric_matches", []):
        for f in problems.get(match["id"], {}).get("findings", []):
            if f.get("grafana_url") and f.get("region") in (t.get("regions") or []):
                parts.append(link(f["grafana_url"], (f.get("signal_title") or f["signal"]) + " · finding window"))
    if any("<a " in part for part in parts):
        return "<br/>".join(dict.fromkeys(parts))
    regional = [link(r["url"], r["region"] + " dashboard at " +
                     ("incident start" if t.get("started_at") else "filing"))
                for r in t.get("regional_dashboards", [])]
    if not parts:
        parts.append("No matching metric evidence was collected for this ticket.")
    return "<br/>".join([*dict.fromkeys(parts), *regional])


def sev2(doc, *, graphical=True):
    rows = filings(doc)
    coverage = doc.get("ticket_coverage") or {}
    notes = coverage.get("notes") or []
    verified = coverage.get("severity_search_complete") is True
    if not any(t.get("severity") == 2 for t in doc.get("incidents", [])) and not verified:
        return ("<h2>Weekly Sev2 triage</h2><p>Sev2 count unavailable. This run has no verified, "
                "complete search of the service’s severity field for the report period.</p>"
                + "".join("<p>" + e(n) + "</p>" for n in notes))
    families = {}
    regions = Counter({r["region"]: 0 for r in doc.get("regions", [])})
    from ..channels import CHANNELS, UNCLASSIFIED

    channels = Counter({c: 0 for c in CHANNELS})
    traffic = []
    probs = doc.get("problems", {})
    problems = {p["id"]: p for kind in ("new", "ongoing", "recurring") for p in probs.get(kind, [])}
    for t in rows:
        names = t.get("regions") or []
        regions[names[0] if len(names) == 1 else "Multiple regions" if names else "Unassigned"] += 1
        channel = t.get("channel") or UNCLASSIFIED
        channels[channel] += 1
        if traffic_driver(t.get("reported_cause") or ""):
            traffic.append(link(t.get("url"), t["key"]))
        rules = sorted({a["rule"] for a in t.get("alarm_checks", [])})
        title = " / ".join(rules) or t["title"].strip()
        key = (tuple(rules), title.casefold(), channel, t.get("provider"))
        families.setdefault(key, (title, []))[1].append(t)
    overlap = sum(t.get("severity") == 2 for t in doc.get("incidents", [])) - len(rows)
    out = ['<h2>Weekly Sev2 triage</h2>' + f'<p>{len(rows)} scoped Sev2 filings were found in the reviewed records. '
           f'{overlap} additional Sev2 tickets overlap the period. Each filing counts once.</p>'
           + '<h3>Filings by region</h3>' + bars(regions, graphical) + '<h3>How the tickets were filed</h3>' + bars(channels, graphical)
           + '<p><b>High incoming traffic as a reported cause</b> · '
           + (', '.join(traffic) if traffic else 'No reviewed RCA explicitly attributes an incident to high incoming traffic.')
           + '</p>']
    for title, tickets in sorted(families.values(), key=lambda g: (-len(g[1]), g[0])):
        out.extend(f'<span id="{anchor("filing", t.get("provider"), t["key"])}"></span>' for t in tickets)
        out.append("<h3>" + e(title) + f" ({len(tickets)})</h3>")
        if len(tickets) > 1:
            names = sorted({r for t in tickets for r in t.get("regions", [])})
            out.append("<p>" + e(", ".join(names)) + " · " + e(min(t["created_at"] for t in tickets))
                       + " to " + e(max(t["created_at"] for t in tickets)) + "</p>")
            example = next((t for t in tickets if t.get("reported_impact")), tickets[0])
            out.append("<p>" + link(example.get("url"), example["key"]) + " · " + incident_metrics(example, problems) + "</p>")
            if graphical:
                out.append("<details><summary>Individual filings and their metric windows (" + str(len(tickets)) + ")</summary>")
        body = []
        for t in tickets:
            body.append([link(t.get("url"), t["key"]) + "<small>" + e(t["created_at"]) + "</small>",
                         e(t["title"]) + "<small>" + e(", ".join(t.get("regions") or []) or "Unassigned") + "</small>",
                         incident_metrics(t, problems), e(t.get("reported_cause") or "Cause unverified"),
                         e(t.get("reported_impact") or "Impact unverified")])
        out.append(table(("Filing / UTC", "Original alarm or ticket", "Metric evidence / Grafana",
                          "Reported cause", "Customer impact"), body, ""))
        if graphical and len(tickets) > 1:
            out.append("</details>")
    return "".join(out) + ''.join('<p class="muted">' + e(n) + '</p>' for n in doc.get("ticket_coverage", {}).get("notes", []))


def upstream(doc):
    data = doc.get("upstream_review") or {}
    rows = [[link(t["url"], t["key"]), e(t["title"]), e(", ".join(t["regions"])), e(", ".join(t["roles"])),
             e(", ".join(t["support"]) or "Structured service field")] for t in data.get("rows", [])]
    return ("<h2>Upstream operations incidents</h2><p>Inclusion requires a named causing or "
            "impacted service, or a scoped service incident whose RCA attributes its failure to "
            "the upstream incident.</p>"
            + table(("Upstream incident", "What happened", "Region", "Service relationship",
                     "Evidence"), rows,
                    "No qualifying relationship found in the available records." if data.get("configured")
                    else "No upstream operations project was configured for this report.")
            + ''.join('<p class="muted">' + e(n) + '</p>' for n in data.get("notes", [])))


def region_targets(doc):
    """Regional evidence in priority order. Only link destinations rendered by this report."""
    targets = {}
    def add(region, kind, ident, title):
        targets.setdefault(region, {}).setdefault((kind, ident), title)

    for kind in ("new", "ongoing", "recurring"):
        for problem in doc.get("problems", {}).get(kind, []):
            for f in problem.get("findings", []):
                if f.get("verdict") != "rejected":
                    add(f["region"], "Anomaly", anchor("metric", f["signal"]), f.get("signal_title") or f["signal"])
    for f in (doc.get("threshold_breaches") or {}).get("breaches", []):
        add(f["region"], "Alert", anchor("metric", f["signal"]), f.get("signal_title") or f["signal"])
    for t in filings(doc):
        for reg in t.get("regions", []):
            add(reg, "Sev2", anchor("filing", t.get("provider"), t["key"]), t["key"])
    for t in doc.get("weekly_trends", []):
        if t.get("excursion_slots"):
            add(t["region"], "Trend", anchor("trend", t["signal"], t["region"], t.get("service")), t.get("signal_title") or t["signal"])
    return targets


def customer_section(cases):
    if not cases:
        return ""
    rows = []
    for case in cases:
        details = []
        for m in case["measurements"]:
            details.append(link(m["url"], m["metric"]) + " · " + e(m["region"]) + "<br/>"
                           + e(m["behavior"] + " " + m["timing"]) + ".")
        rows.append([link(case.get("url"), case["key"]) + " · " + e(case["channel"]),
                     e(case["reported_impact"]), e(case["anchor_name"]) + "<br/>" + e(case["anchor"]),
                     "<br/>".join(details)])
    return ("<h2>Customer impact linked to anomalies</h2><p>Each filing reports a symptom. "
            "The linked dashboard shows how the measured behavior lines up with it. "
            "Timing alone cannot establish the cause.</p>"
            + table(("Filing", "Reported symptom", "Time (UTC)", "Measured behavior"), rows, ""))


def ticket_validation(doc):
    audit = doc.get("ticket_validation") or {}
    rows = audit.get("rows") or []
    if not rows:
        return ""
    out = ['<details><summary>Reverse ticket validation · ' + str(len(rows)) + ' filings</summary>',
           '<p>Resource matches use the ticket’s resource and a measured threshold near onset or filing. '
           'Detector candidates require separate review. A missing measurement leaves impact unverified.</p>',
           '<table><thead><tr><th>Ticket</th><th>Channel</th><th>Evidence</th><th>Detector candidates</th></tr></thead><tbody>']
    for row in rows:
        measured = [link(v.get("url"), v["signal"] + (" (composite)" if v.get("composite") else ""))
                    for v in row.get("observed_events", [])]
        out.append('<tr><td>' + link(row.get('url'), row['key']) + '</td><td>' + e(row.get('channel'))
                   + '</td><td>' + e(row['disposition']) + '</td><td>'
                   + (', '.join(measured + [e(v) for v in row['detector_candidates']]) or 'None linked') + '</td></tr>')
    return ''.join(out) + '</tbody></table></details>'
