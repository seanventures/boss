"""Browser links to the imported Grafana panel and exact collected interval."""
from collections import Counter
import re
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit


#: A link carries at most this many dashboard variables and is at most this long; a longer one
#: is left out (browsers and proxies cut long URLs, and a profile could carry any number).
MAX_VARIABLES = 20
MAX_URL = 4000


def valid_base(value):
    try:
        p = urlsplit(value)
        return (p.scheme in ("https", "http") and bool(p.hostname) and not p.username
                and not p.password and not p.query and not p.fragment and "\\" not in value
                and not any(ord(c) < 33 for c in value))
    except (AttributeError, TypeError, ValueError):
        return False


def dashboard_context(source, signal_set, region_keys=None):
    """The Grafana dashboard a report links to. ``region_keys``: the run's own regions; only
    their aliases are kept (a profile's full alias map names regions outside the run, restricted
    ones included, and scope.json is read by anyone with run_content:read)."""
    source = source or {}
    cfg = source.get("config", {})
    base = cfg.get("base_url") if source.get("kind") == "grafana" else None
    aliases, slugs, variables = {}, {}, {}
    org = cfg.get("org_id")
    if source.get("kind") == "mcp":
        from .sources.governed_mcp import profile_for
        profile = profile_for(cfg.get("profile", "standard"), cfg.get("profile_options") or None)
        base = cfg.get("grafana_url") or getattr(profile, "grafana_url", "")
        org = org or getattr(profile, "grafana_org_id", None)
        variables = getattr(profile, "grafana_variables", {})
        slugs = getattr(profile, "grafana_dashboard_slugs", {})
        aliases = getattr(profile, "grafana_region_values", {})
    uid = signal_set.get("dashboard_uid")
    if not base or not valid_base(base) or not re.fullmatch(r"[\w-]+", uid or ""):
        return {}
    return {"url": base.rstrip("/") + "/d/" + quote(uid, safe="") + "/" + quote(slugs.get(uid, "_"), safe=""),
            "org": org, "variables": dict(variables),
            "regions": {k: v for k, v in dict(aliases).items()
                        if region_keys is not None and str(k) in {str(x) for x in region_keys}}}


def attach(doc, scope):
    dashboard = scope.get("dashboard") or {}
    signals = {s["id"]: s for s in scope.get("signals", []) if s.get("id")}
    names = Counter(s.get("panel_title") for s in signals.values())
    titles = {}
    for ident, s in signals.items():
        title = s.get("panel_title") or ident
        if names[title] > 1:
            # Told apart by the panel's own target letter (or panel id), never by query text:
            # a query can name hosts or tenants, and the title is published with the report.
            target = (f"target {s['ref_id']}" if s.get("ref_id")
                      else f"panel {s['panel_id']}" if s.get("panel_id") is not None else ident)
            title = f"{title} · {target}"
        titles[ident] = title
    collisions = Counter(titles.values())
    for ident, title in list(titles.items()):
        if collisions[title] > 1:
            s = signals[ident]
            titles[ident] = f"{title} (panel {s.get('panel_id')}, target {s.get('ref_id') or ident})"
    problems = doc["problems"]
    cards = [p for group in ("new", "ongoing", "recurring") for p in problems[group]]
    cards.extend(doc["appendix"].get("rejected_problems", []))
    rows = [f for p in cards for f in p["findings"]]
    rows.extend(doc["pattern_shifts"])
    rows.extend(doc.get("observed_events", []))
    for key in ("inconclusive", "rejected"):
        rows.extend(doc["appendix"][key])
    for key in ("breaches", "spikes"):
        rows.extend(doc["threshold_breaches"][key])
    def chart(region, start, end, panel=None):
        params = {"from": start * 1000, "to": end * 1000}
        if panel is not None:
            params["viewPanel"] = panel
        if dashboard.get("org"):
            params["orgId"] = dashboard["org"]
        for name, value in sorted((dashboard.get("variables") or {}).items())[:MAX_VARIABLES]:
            params["var-" + str(name)] = value
        if region and scope.get("region_variable"):
            params["var-" + scope["region_variable"]] = dashboard.get("regions", {}).get(region, region)
        url = dashboard["url"] + "?" + urlencode(params)
        return url if len(url) <= MAX_URL else None

    for ticket in doc.get("incidents", []):
        stamp = ticket.get("started_at") or ticket.get("created_at")
        if dashboard.get("url") and stamp:
            center = int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp())
            ticket["regional_dashboards"] = [
                {"region": region, "url": url} for region in ticket.get("regions") or []
                if (url := chart(region, center - 1800, center + 1800))]
        rows.extend(a for a in ticket.get("alarm_checks", []) if a.get("signal") and not a.get("grafana_url"))
        for w in ticket.get("window_evidence", []):
            if w.get("signal") and w.get("from") is not None and w.get("to") is not None:
                w.update(start_ts=w["from"], end_ts=w["to"])
                rows.append(w)
    for t in doc.get("weekly_trends", []):
        t["start_ts"], t["end_ts"] = doc["period"]["start_ts"], doc["period"]["end_ts"]
        rows.append(t)
    for f in rows:
        signal = signals.get(f["signal"], {})
        f["signal_title"] = titles.get(f["signal"], f["signal"])
        panel, start = signal.get("panel_id"), f.get("start_ts")
        if not dashboard.get("url") or not isinstance(panel, int) or start is None:
            continue
        end = f.get("end_ts")
        if end is None:
            end = start + (f.get("duration_s") or 0)
        region = f.get("region")
        f["grafana_url"] = chart(region, start, end if end > start else start + (scope.get("step_s") or 1), panel)
        first, last = f.get("excursion_first"), f.get("excursion_last")
        if first is not None and last is not None and (
                last - first <= 6 * 3600 or f.get("excursion_days") == 1):
            f["excursion_url"] = chart(region, max(start, first - 1800), min(end, last + 1800), panel)
        for bound in ("peak", "trough"):
            ts = f.get(bound + "_ts")
            if ts is not None:
                f[bound + "_url"] = chart(region, max(start, ts - 1800), min(end, ts + 1800), panel)
