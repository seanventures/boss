"""Reconcile every eligible ticket returned by the configured incident sources."""
from .channels import HUMAN
from collections import Counter


def event_matches(ticket, events):
    """Require a recorded positive bucket in the ticket check window, never interval overlap alone."""
    hits = []
    for window in ticket.get("window_evidence", []):
        if not window.get("positive_series") or "from" not in window or "to" not in window:
            continue
        for event in events:
            if (window["region"], window["signal"]) != (event["region"], event["signal"]):
                continue
            stamps = sorted({event[k] for k in ("first_ts", "last_ts", "peak_ts")
                             if event.get(k) is not None and window["from"] <= event[k] < window["to"]})
            # The per-ticket read can find an interior event that the weekly summary compresses away.
            sample = window.get("first_positive_ts")
            if sample is not None and window["from"] <= sample < window["to"] and event["first_ts"] <= sample <= event["last_ts"]:
                stamps = sorted(set(stamps) | {sample})
            if stamps:
                hits.append({"signal": window["signal"], "region": window["region"], "observed_at": stamps,
                             "url": window.get("grafana_url"), "composite": window.get("composite")})
    return hits


def reconcile(doc, unresolved_scope=()):
    rows = []
    for ticket in doc.get("incidents", []):
        if ticket.get("severity") not in (1, 2) and ticket.get("channel") not in HUMAN:
            continue
        matched = [m for m in ticket.get("entity_matches", []) if m.get("nearby_entities", 0) > 0]
        candidates = [m["id"] for m in ticket.get("metric_matches", [])]
        events = event_matches(ticket, doc.get("observed_events", []))
        disposition = "No comparable measurement"
        if matched:
            disposition = "Resource threshold corroborated"
        elif events:
            disposition = "Native event observed on related signal"
        elif candidates:
            disposition = "Detector candidate needs corroboration"
        elif any(w.get("samples", 0) for w in ticket.get("window_evidence", [])):
            disposition = "Related metric sampled"
        elif any(m.get("status") == "observed" for m in ticket.get("alarm_checks", [])):
            disposition = "Regional alarm sampled"
        rows.append({k: ticket.get(k) for k in ("key", "url", "provider", "severity", "channel", "created_at", "regions")}
                    | {"disposition": disposition, "detector_candidates": candidates,
                       "measurements": matched, "observed_events": events})
    for ticket in unresolved_scope:
        rows.append({**ticket, "regions": [], "disposition": "Selected region unverified",
                     "detector_candidates": [], "measurements": [], "observed_events": []})
    keys = [(row.get("provider"), row["key"]) for row in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate ticket in the reverse-validation denominator")
    return {"rows": rows, "eligible_tickets": len(rows), "counts": dict(Counter(r["disposition"] for r in rows)),
            "source_notes": list(doc.get("ticket_coverage", {}).get("notes", []))}
