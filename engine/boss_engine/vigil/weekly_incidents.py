"""Weekly ticket origin and service attribution, independent of anomaly detection."""
import re

from . import incident_evidence
from .impact import _region_reason, mapping_of


def filing_channel(description, channel, support_case=""):
    channel = channel.strip().casefold()
    if channel in {"alarm", "monitoring", "autocut", "automated"}:
        return "Autocut"
    if channel in {"mos", "support case", "customer support"} or re.fullmatch(r"(?:SR[ #:-]*)?\d[\d-]{5,}", support_case.strip(), re.I):
        return "MOS"
    if channel in {"manual", "human", "customer"}:
        return "Manual"
    if (
        re.search(r"(?im)^\*?alarm url\*?\s*:", description)
        and re.search(r"(?im)^\*?alarm status\*?\s*:", description)
    ):
        return "Autocut"
    if channel in {"customer", "customer support", "support case"} or re.search(
        r"(?im)^\s*(?:the customer (?:reported|reports)|we are experiencing (?:users?|customers?)|customer reported)\b",
        description,
    ):
        return "Customer-reported"
    return "Unclassified"


def traffic_driver(cause):
    for sentence in re.split(r"[.!?\n]", cause.lower()):
        if re.search(r"\b(?:no|not|unrelated|possible|suspected|may|might|unlikely)\b", sentence):
            continue
        rate = (r"(?:(?:high|increased|excessive|surge in|spike in) "
                r"(?:(?:incoming|inbound|client) (?:request |connection )?rate|"
                r"(?:incoming |inbound |client )?(?:traffic|request (?:rate|volume)|requests))"
                r"|(?:traffic|request) (?:surge|spike))")
        if re.search(r"(?:caused by|due to|triggered by|attributed to) (?:a |the )?" + rate, sentence
                     ) or re.search(rate + r"[^.]{0,45}\b(?:caused|overwhelmed|saturated|triggered)\b", sentence):
            return True
    return False


def attributed_nocs(context, scope, tickets, hashes):
    """Only a structured attribution or service RCA explicitly naming the upstream incident qualifies."""
    configs = [s.get("investigate", {}).get("tickets", {}) for s in scope.get("health_model", {}).get("skills", [])]
    notes, matches = [], {}
    configured = False
    for config in configs:
        jira = config.get("jira_mcp") or {}
        projects = jira.get("noc_projects")
        if not projects:
            continue
        configured = True
        period = scope["period"]
        ctx = {**context, "source_notes": notes, "scope": scope}
        try:
            issues = incident_evidence.read(ctx, {**jira, "projects": projects}, period["start"], period["end"])
        except Exception:
            notes.append("The NOC project search failed. NOC coverage is incomplete.")
            continue
        region_map = mapping_of([{"investigate": {"tickets": config}}])
        def selected_regions(ticket):
            return {r["key"] for r in scope["regions"] if _region_reason(ticket, [r["key"]], region_map)}

        references = {}
        for ticket in tickets:
            if (ticket.provider != jira["site"].rstrip("/") or ticket.key.split("-")[0] not in jira["projects"]
                    or not (period["start"] <= ticket.created_at < period["end"]
                            or ticket.overlaps(period["start"], period["end"]))):
                continue
            regions = selected_regions(ticket)
            if config.get("require_region") and not regions:
                continue
            incident = {"key": ticket.key, "regions": regions}
            for line in ticket.cause.splitlines():
                if not re.match(r"\s*(?:caused (?:by|due to)|due to|triggered by)\b", line, re.I):
                    continue
                if re.search(r"\b(?:not|possibly|suspected|unrelated|may|might)\b", line, re.I):
                    continue
                for ref in re.findall(r"\b[A-Z][A-Z0-9_]*-\d+\b", line):
                    references.setdefault(ref, []).append(incident)
        for issue in issues:
            # Operations systems often prefix the Jira summary with their own incident ID.
            alias = re.match(r"^\[([A-Z][A-Z0-9_]*-\d+)\]", issue.title)
            related = [r for key in {issue.key, alias[1] if alias else ""} for r in references.get(key, [])]
            relations = set(issue.service_roles)
            if related:
                relations.add("Service impacted")
            regions = {r for i in related for r in i["regions"]}
            regions.update(selected_regions(issue))
            if not relations or (config.get("require_region") and not regions):
                continue
            key = (issue.provider, issue.key)
            row = matches.setdefault(key, {**issue.stored(hashes), "roles": [], "regions": [], "support": []})
            row["roles"] = sorted(set(row["roles"]) | relations)
            row["regions"] = sorted(set(row["regions"]) | regions)
            row["support"] = sorted(set(row["support"]) | {i["key"] for i in related})
    return {"configured": configured, "rows": [matches[k] for k in sorted(matches)], "notes": notes}
