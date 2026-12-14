"""Evaluate service-owned alarm predicates for filed incidents through the task's metric source."""
import math
import re
from datetime import datetime
from urllib.parse import urlsplit

from .channels import HUMAN
from .sources.base import SignalQuery, SourceBadQuery


def validate(rules):
    if not isinstance(rules, list) or len(rules) > 8:
        raise ValueError("alarm_checks must list at most eight named alarm queries per skill")
    for rule in rules:
        if not isinstance(rule, dict) or not all(isinstance(rule.get(k), str) and rule[k].strip()
                for k in ("name", "ticket_term", "query", "entity_label")):
            raise ValueError("each alarm check needs a name, ticket_term, query and entity_label")
        if "predicate_summary" in rule and (not isinstance(rule["predicate_summary"], str)
                or not 1 <= len(rule["predicate_summary"].strip()) <= 300):
            raise ValueError("An alarm predicate summary must be 1 to 300 characters")
        if "signal_id" in rule and (not isinstance(rule["signal_id"], str) or not rule["signal_id"].strip()):
            raise ValueError("An alarm check signal_id must name a dashboard signal")
        if not isinstance(rule.get("target", {}), dict):
            raise ValueError("alarm check target must be a metric profile target")


def count(source, rule, scope, region, references, sample_windows=None):
    """Count distinct entities with a positive predicate in the report interval, across shards."""
    start, end = scope["period"]["start"], scope["period"]["end"]
    label = scope.get("region_label") or "region"
    query = SignalQuery(id=rule["name"], query=rule["query"], region_label=label, target=rule.get("target"))
    observed, positive = set(), set()
    matched = {}
    calls = 0
    for args in source.profile.requests(query, start, end, scope["step_s"], {label: region}):
        calls += 1
        if calls > 16:
            raise SourceBadQuery("Alarm check exceeded its query fan-out limit")
        response = source._read(source.query_tool, args)
        for row in source.profile.series(response, args)["series"]:
            entity = row.get("labels", {}).get(rule["entity_label"])
            for stamp, value in row["points"]:
                if not start <= stamp < end or value is None or not math.isfinite(value):
                    continue
                if not isinstance(entity, str) or not entity:
                    raise SourceBadQuery("Alarm predicate omitted its entity label")
                observed.add(entity)
                if value > 0:
                    positive.add(entity)
                    for case, when in references.get(entity, []):
                        all_week, nearby = matched.setdefault(case, (set(), set()))
                        all_week.add(entity)
                        if abs(stamp - when) <= 1800:
                            nearby.add(entity)
                            if sample_windows is not None:
                                first, last = sample_windows.get(case, (stamp, stamp))
                                sample_windows[case] = (min(first, stamp), max(last, stamp))
    if not calls:
        raise SourceBadQuery("Alarm check produced no requests")
    return ({"observed_entities": len(observed), "positive_entities": len(positive), "queries": calls},
            matched)


def attach_link(evidence, row, rule, region, profile, scope):
    anchor = row.get("started_at") or row.get("created_at")
    if anchor:
        when = int(datetime.fromisoformat(anchor.replace("Z", "+00:00")).timestamp())
        evidence.update(start_ts=when - 1800, end_ts=when + 1800)
        if rule.get("signal_id"):
            evidence["signal"] = rule["signal_id"]
        builder = getattr(profile, "alarm_explore_url", None)
        if builder:
            try:
                url = builder(rule, region, when - 1800, when + 1800)
                target = urlsplit(url)
                dashboard = urlsplit((scope.get("dashboard") or {}).get("url", ""))
                if (target.scheme in ("https", "http") and target.netloc == dashboard.netloc
                        and target.scheme == dashboard.scheme and not target.username and not target.password):
                    evidence["grafana_url"] = url
            except (TypeError, ValueError, SourceBadQuery):
                pass  # Keep the measured evidence if the profile cannot construct a link.


def attach(context, scope, incidents):
    from . import tasks
    from .sources.governed_mcp import GovernedSource

    tickets = {(t.provider, t.key): t for t in context.get("tickets", [])}
    pending = []
    for skill in (scope.get("health_model") or {}).get("skills", []):
        rules = (skill.get("investigate") or {}).get("tickets", {}).get("alarm_checks", [])
        for rule in rules:
            term = re.compile(r"(?<!\w)" + re.escape(rule["ticket_term"]) + r"(?!\w)", re.I)
            grouped = {}
            for incident in incidents:
                if term.search(incident["title"]):
                    for region in incident["regions"]:
                        grouped.setdefault(region, []).append(incident)
                elif incident.get("channel") in HUMAN and incident.get("reported_impact"):
                    ticket = tickets.get((incident["provider"], incident["key"]))
                    if ticket and ticket.reference_ids:
                        for region in incident["regions"]:
                            grouped.setdefault(region, [])
            pending.extend((rule, region, rows) for region, rows in sorted(grouped.items()))
    if not pending:
        return
    from collections import defaultdict
    cases = {(r["provider"], r["key"]): r for r in incidents}
    regional = defaultdict(lambda: defaultdict(list))
    for case, row in cases.items():
        ticket = tickets.get(case)
        if ticket:
            for reg in row["regions"]:
                for entity in ticket.reference_ids:
                    regional[reg][entity].append((case, ticket.started_at or ticket.created_at))
    source = None
    for index, (rule, region, rows) in enumerate(pending):
        result = {"rule": rule["name"], "region": region, "entity_label": rule["entity_label"]}
        try:
            if index >= 24:
                result["status"] = "Per-run alarm check limit reached"
            else:
                if source is None:
                    source = tasks.source_for_scope(context["connection"], context["app_settings"], scope)
                if not isinstance(source, GovernedSource):
                    raise SourceBadQuery("Alarm checks require a governed MCP metric source")
                sample_windows = {}
                counts, matches = count(source, rule, scope, region, regional[region], sample_windows)
                for case, (week, nearby) in matches.items():
                    # Regional co-occurrence alone does not establish a ticket-to-ticket link.
                    linked = []
                    for other in rows:
                        key = (other["provider"], other["key"])
                        if key != case and key in matches and week & matches[key][0]:
                            linked.append(other["key"])
                    match = {
                        "rule": rule["name"], "region": region, "weekly_entities": len(week),
                        "nearby_entities": len(nearby), "alarm_tickets": sorted(set(linked)),
                    }
                    if rule.get("predicate_summary"):
                        match["predicate_summary"] = rule["predicate_summary"]
                    if case in sample_windows:
                        match["first_positive_ts"], match["last_positive_ts"] = sample_windows[case]
                    if nearby:
                        attach_link(match, cases[case], rule, region, source.profile, scope)
                    cases[case].setdefault("entity_matches", []).append(match)
                result.update(counts, status="observed" if counts["observed_entities"] else "no samples")
        except Exception as error:
            # Never present a half-read shard set as a regional count, or publish raw provider errors.
            result["status"] = "incomplete: " + str(getattr(error, "reason", "source unavailable"))
        for row in rows:
            evidence = {**result}
            # Alarm totals cover the week. Open the same predicate around the individual filing.
            if result.get("status") == "observed":
                attach_link(evidence, row, rule, region, source.profile, scope)
            row.setdefault("alarm_checks", []).append(evidence)
