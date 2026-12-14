"""Evidence suitable for the weekly customer-impact section."""
from datetime import datetime, timezone
import re

from .channels import HUMAN


def sample_timing(timestamp, anchor, anchor_name):
    sample = datetime.fromtimestamp(timestamp, timezone.utc)
    difference = (sample - datetime.fromisoformat(anchor.replace("Z", "+00:00"))).total_seconds()
    minutes = round(abs(difference) / 60)
    relation = "in the same minute as " + anchor_name
    if minutes:
        side = "before" if difference < 0 else "after"
        relation = f"about {minutes} minute{'s' if minutes != 1 else ''} {side} {anchor_name}"
    return f"at {sample:%Y-%m-%d %H:%M UTC}, {relation}"


def correlations(doc):
    rows = []
    for ticket in doc.get("incidents", []):
        symptom = (ticket.get("reported_impact") or "").strip()
        if ticket.get("channel") not in HUMAN or not symptom:
            continue
        if re.search(r"\b(no|without|unknown|unconfirmed|unverified|undetermined|potential|possible)\b"
                     r".{0,20}\bimpact\b|\bimpact\s+(?:is\s+)?(?:unknown|unconfirmed|unverified)\b", symptom, re.I
                     ) or symptom.casefold().strip(" .") in {"none", "n/a", "unknown", "no", "tbd"}:
            continue
        anchor = ticket.get("started_at") or ticket["created_at"]
        anchor_name = "reported onset" if ticket.get("started_at") else "ticket filing"
        evidence = []
        for match in ticket.get("entity_matches", []):
            if not match.get("nearby_entities") or not match.get("grafana_url"):
                continue
            count = match["nearby_entities"]
            behavior = f"{count} ticket-linked resource{'s' if count != 1 else ''} crossed the measured alarm threshold"
            if match.get("predicate_summary"):
                behavior += " (" + match["predicate_summary"] + ")"
            timing = f"within 30 minutes of {anchor_name}"
            if match.get("first_positive_ts") is not None:
                timing = sample_timing(match["first_positive_ts"], anchor, anchor_name)
            evidence.append({"metric": match["rule"], "region": match["region"], "behavior": behavior,
                             "timing": timing, "url": match["grafana_url"]})
        if evidence:
            rows.append({k: ticket.get(k) for k in ("key", "title", "url", "channel", "reported_impact")} |
                        {"anchor": anchor, "anchor_name": anchor_name, "measurements": evidence})
    return rows
