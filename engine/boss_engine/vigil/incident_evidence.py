"""Read a service's incident ledger through its delegated Jira search tool."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .impact import Ticket, _ts

FIELDS = {"severity", "cause", "customer_impact", "mitigation", "started", "ended", "region", "channel", "support_case", "causing_service", "impacted_services", "affected_regions", "region_domain", "support_reference"}
PROJECT = re.compile(r"[A-Z][A-Z0-9_]*")
FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def validate(config):
    if not isinstance(config, dict) or not isinstance(config.get("server_id"), str) or not config["server_id"]:
        raise ValueError("jira_mcp needs a registered Operations server ID")
    if not isinstance(config.get("tool", "jira_search"), str) or not config.get("tool", "jira_search").strip():
        raise ValueError("jira_mcp tool must name a registered read tool")
    projects = config.get("projects")
    if not isinstance(projects, list) or not projects or not all(
            isinstance(p, str) and PROJECT.fullmatch(p) for p in projects):
        raise ValueError("jira_mcp needs a list of Jira project keys")
    if "upstream_projects" in config and (not isinstance(config["upstream_projects"], list) or not all(
            isinstance(p, str) and PROJECT.fullmatch(p) for p in config["upstream_projects"])):
        raise ValueError("upstream_projects must be a list of Jira project keys")
    from . import channels
    channels.validate(config.get("channels"))
    aliases = config.get("support_case_sources", [])
    if not isinstance(aliases, list) or any(not isinstance(v, str) or not v.strip() for v in aliases):
        raise ValueError("support_case_sources must list provider filing source names")
    identifiers = config.get("resource_region_segments", {})
    if (not isinstance(identifiers, dict) or any(
            not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{2,64}\.", prefix)
            or type(index) is not int or not prefix.count(".") <= index <= 10
            for prefix, index in identifiers.items())):
        raise ValueError("resource_region_segments must map dotted resource prefixes to region positions")
    names = config.get("service_names", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
        raise ValueError("service_names must list exact Jira service names")
    fields = config.get("fields", {})
    if not isinstance(fields, dict) or set(fields) - FIELDS or not all(
            isinstance(v, str) and FIELD.fullmatch(v) for v in fields.values()):
        raise ValueError("jira_mcp fields must map supported evidence names to Jira field IDs")
    base = urlsplit(str(config.get("site", "")))
    if base.scheme != "https" or not base.hostname or base.username or base.password or base.query or base.fragment:
        raise ValueError("jira_mcp site must be the HTTPS Jira site URL")


def value(raw):
    if isinstance(raw, dict):
        raw = raw.get("value", raw.get("name"))
    return str(raw).strip() if isinstance(raw, (str, int)) else ""


def option_values(raw):
    """Jira REST arrays and MCP wrappers can both carry multi-select fields."""
    if isinstance(raw, dict) and "value" in raw:
        raw = raw["value"]
    return [value(item) for item in (raw if isinstance(raw, list) else [raw]) if value(item)]


def severity(raw):
    match = re.fullmatch(r"(?:sev(?:erity)?[ -]?)?([1-5])", value(raw), re.I)
    return int(match[1]) if match else None


def from_jira(row, config):
    key = str(row.get("key", ""))
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", key) or key.split("-")[0] not in config["projects"]:
        return None
    data = row.get("fields", row)
    created = _ts(data.get("created"))
    if created is None:
        return None
    custom = {name: value(data.get(field)) for name, field in config.get("fields", {}).items()}
    links = []
    for link in data.get("issuelinks") or []:
        for direction in ("inwardIssue", "outwardIssue"):
            other = (link.get(direction) or {}).get("key")
            if other and re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", other):
                links.append(other)
    impact = custom.get("customer_impact") or ""
    if not impact:
        # Only an explicitly labeled statement. Other body text stays outside the report.
        section = re.search(r"(?im)^\s*(?:h[1-6]\. |#+ )?customer impact[ \t]*:[ \t]*([^\r\n]+)",
                            str(data.get("description") or ""))
        impact = section[1].strip() if section else ""
    if not impact:
        # Quote a direct incident statement only. Keep the rest of the description private.
        statement = re.compile(r"^(?:we are experiencing (?:users?|customer[s]?)\b|"
                               r"(?:the )?(?:customer|critical) impact (?:started|affected)\b)", re.I)
        for line in (str(data.get("description") or "") + "\n" + custom.get("cause", "")).splitlines():
            line = line.strip()
            if statement.match(line) and len(line) <= 500 and "://" not in line:
                impact = line
                break
    # Provider identifiers in URIs can be dotted or contain a long opaque terminal ID.
    # Retain only identifier candidates in memory; persist only the count of exact matches.
    refs = set()
    for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:-]{15,}", str(data.get("description") or "")):
        token = token.rstrip(".,:")
        refs.update(v for v in (token, token.rsplit(".", 1)[-1]) if len(v) >= 16 and any(c.isdigit() for c in v))
    from .weekly_incidents import filing_channel
    names = {n.casefold() for n in config.get("service_names", [])}
    roles = []
    for field, role in (("causing_service", "Service caused"), ("impacted_services", "Service impacted")):
        raw = data.get(config.get("fields", {}).get(field))
        if names.intersection(v.casefold() for v in option_values(raw)):
            roles.append(role)
    description = str(data.get("description") or "")
    source = custom.get("channel", "").strip()
    support_case = custom.get("support_case") or custom.get("support_reference", "")
    # A provider can advertise its own support integration. Require a support case number, by
    # the org's own pattern (channels.support_case_pattern; none by default), in that
    # integration's record before counting it as a support case.
    chan_cfg = config.get("channels") or {}
    if source and source.casefold() in {v.casefold() for v in config.get("support_case_sources", [])}:
        from . import channels
        case_number = channels.support_case_number(description, chan_cfg)
        if case_number and not support_case:
            support_case = case_number
    channel = filing_channel(description, source, support_case, chan_cfg)
    regions = []
    for name in ("region", "affected_regions", "region_domain"):
        raw = data.get(config.get("fields", {}).get(name))
        for label in option_values(raw):
            if label and label not in regions:
                regions.append(label)
    region = " ".join(regions)
    if not region:
        label = re.search(r"(?im)^[ *]*(?:affected |impacted )?region[ *]*:[ *]*([\w -]{2,60})$", description)
        region = label[1].strip() if label else ""
    if not region:
        # A resource's location is a scoping clue. It cannot establish impact or timing.
        locations = set()
        for ref in refs:
            for prefix, index in config.get("resource_region_segments", {}).items():
                parts = ref.split(".")
                if ref.startswith(prefix) and len(parts) > index + 1 and re.fullmatch(r"[a-z0-9-]{2,64}", parts[index]):
                    locations.add(parts[index])
        region = " ".join(sorted(locations))
    return Ticket(key, str(data.get("summary") or key), created, provider=config["site"].rstrip("/"),
                  service_roles=tuple(roles), channel=channel,
                  url=f"{config['site'].rstrip('/')}/browse/{key}",
                  requester=str((data.get("reporter") or {}).get("displayName") or "")
                  if isinstance(data.get("reporter"), dict) else "",
                  region=region, severity=severity(custom.get("severity")),
                  started_at=_ts(custom.get("started")), ended_at=_ts(custom.get("ended")),
                  closed_at=_ts(data.get("resolutiondate")),
                  cause=custom.get("cause", ""), mitigation=custom.get("mitigation", ""),
                  impact_text=impact, related=sorted(set(links)), reference_ids=frozenset(refs))


def read(context, config, start, end):
    from ..services.mcp_registry import get_mcp_server
    from .sources.governed_mcp import GovernedSource

    validate(config)
    scope = context["scope"]
    project = scope["project_id"]
    server = get_mcp_server(context["connection"], project, config["server_id"])
    if not server or not scope.get("workflow_run_id"):
        raise ValueError("Vigil needs the project's registered Jira server and a delegated workflow run")
    tool = config.get("tool", "jira_search")
    source = GovernedSource(context["connection"], context["app_settings"], project, server,
                            {"query_tool": tool, "dashboard_tool": tool}, scope["workflow_run_id"])
    return pages(source._read, tool, config, start, end, context)


def pages(call, tool, config, start, end, context):
    from .settings import VigilSettings

    # Query inclusive UTC calendar days with a timezone margin. Exact membership is
    # checked against the timestamp fields below, independent of Jira's session zone.
    def day(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")

    names = config.get("fields", {})
    fields = sorted({"summary", "description", "created", "resolutiondate", "reporter", "issuelinks", *names.values()})
    # A case filed later is evidence for the week only with a recorded incident start.
    recent = (f'created >= "{day(start - 86400)}" OR resolutiondate >= "{day(start - 86400)}"')
    clauses = [f'(created < "{day(end + 2 * 86400)}" AND ({recent}))']
    if names.get("started"):
        # Include opened-earlier and filed-later incidents with a recorded interval.
        field = re.sub(r"^customfield_(\d+)$", r"cf[\1]", names["started"])
        clauses.append(f'({field} < "{day(end + 2 * 86400)}" AND '
                       f'(resolutiondate >= "{day(start - 86400)}" OR resolutiondate is EMPTY))')
    jql = f"project in ({', '.join(config['projects'])}) AND (" + " OR ".join(clauses) + ")"
    cap = VigilSettings.from_dict(context["scope"].get("settings") or {}).impact.max_tickets
    offset, seen, out = 0, set(), []
    expected_total = None
    missing_severity = False
    while offset < cap:
        batch = min(50, cap - offset)
        try:
            data = call(tool, {"jql": jql, "fields": ",".join(fields), "limit": batch, "start_at": offset})
        except Exception:
            if not offset:
                raise
            context.setdefault("source_notes", []).append(f"Jira search failed after {offset} issues; coverage is partial")
            break
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            import json
            data = json.loads(data["result"])
        rows = data.get("issues") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError("Jira search did not return an issues page")
        keys = {row["key"] for row in rows}
        total = data.get("total")
        if isinstance(total, int):
            if expected_total is None:
                expected_total = total
            elif expected_total != total:
                context.setdefault("source_notes", []).append("Jira issue count changed during pagination; coverage is partial")
        if (rows and not keys - seen) or (not rows and isinstance(total, int) and offset < total):
            context.setdefault("source_notes", []).append("Jira pagination stopped before all issues were read")
            break
        for row in rows:
            if row["key"] in seen:
                continue
            seen.add(row["key"])
            if names.get("severity") and names["severity"] not in row.get("fields", row):
                missing_severity = True
            ticket = from_jira(row, config)
            if ticket and (start <= ticket.created_at < end or ticket.overlaps(start, end)):
                out.append(ticket)
        offset += len(rows)
        if isinstance(total, int) and offset >= total:
            if len(seen) != total:
                context.setdefault("source_notes", []).append("Jira pagination returned fewer distinct issues than advertised")
            break
        if total is None and len(rows) < batch:
            break
        if not rows:
            break
    else:
        context.setdefault("source_notes", []).append(f"Jira search reached its configured limit of {cap}")
    if missing_severity:
        context.setdefault("source_notes", []).append("Jira omitted the requested severity field on some records")
    elif names.get("severity") and not context.get("source_notes"):
        context.get("completed_severity_searches", []).append(tuple(config["projects"]))
    return out


def compare_windows(folder, scope, ledger):
    """Inspect the collected operand named by a ticket, even if no detector fired.

    Keep the distinction between a metric present at filing time and a causal
    link. Match an exact metric identifier or two significant pieces of its
    namespace; a region, generic alarm word or time overlap alone is insufficient.
    """
    from collections import defaultdict
    import numpy as np
    from .pipeline import fs_name
    from .series import from_parquet_bytes
    from .store import NotFound, join

    ignored = {"total", "count", "metric", "errors", "error", "rate", "system", "sum", "mean",
               "percent", "seconds", "bucket", "groupby", "region", "average", "value", "min", "max"}
    work = defaultdict(list)
    for sig in scope.get("signals", []):
        # Use metric identifiers in the expression, never prose from the report.
        operands = re.findall(r"\b([A-Za-z_:][A-Za-z0-9_.:-]+)\s*(?=[\[{])", sig.get("query") or "")
        native_metric = (sig.get("target") or {}).get("metric")
        if isinstance(native_metric, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]+", native_metric):
            operands = list(dict.fromkeys([*operands, native_metric]))
        for row in ledger:
            title = set(re.findall(r"[a-z0-9]+", row["title"].lower()))
            for operand in operands:
                parts = {w for w in re.split(r"[^a-z0-9]+", operand.lower()) if len(w) >= 4} - ignored
                if not parts or not (len(parts & title) >= 2 or
                        (len(operand) >= 10 and re.search(r"(?<![\w])" + re.escape(operand) +
                                                         r"(?![\w])", row["title"], re.I))):
                    continue
                for region in row["regions"]:
                    work[(region, sig["id"])].append((row, operand, len(set(operands)) > 1))
                break
    for (region, signal), rows in sorted(work.items()):
        try:
            series = from_parquet_bytes(folder.store.read(join(folder.prefix, f"collect/{fs_name(region)}/{fs_name(signal)}.parquet")))
        except NotFound:
            series = []
        for row, operand, composite in rows:
            center = _ts(row["started_at"] or row["created_at"])
            lo, hi = max(scope["period"]["start"], center - 1800), min(scope["period"]["end"], center + 1800)
            if hi <= lo:
                continue
            peak, samples, positive_series = None, 0, 0
            first_positive = None
            for s in series:
                valid = (s.t >= lo) & (s.t < hi) & np.isfinite(s.v)
                stamps = s.t[valid & (s.v > 0)]
                if len(stamps):
                    earliest = int(stamps.min())
                    first_positive = earliest if first_positive is None else min(first_positive, earliest)
                vals = s.v[valid]
                if len(vals):
                    local_max = float(vals.max())
                    peak = max(peak, local_max) if peak is not None else local_max
                    samples += len(vals)
                    positive_series += int(local_max > 0)
            row.setdefault("window_evidence", []).append({
                "signal": signal, "region": region, "operand": operand, "composite": composite, "from": lo, "to": hi, "samples": samples,
                "positive_series": positive_series, "peak": peak, "first_positive_ts": first_positive,
                "anchor": "incident start" if row["started_at"] else "ticket creation",
            })
