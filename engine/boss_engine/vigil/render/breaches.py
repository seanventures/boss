"""The ``threshold_breaches`` section in words, shared by every renderer: one row per Sev2 or
Sev3 breach (service, region, start, duration, peak, the line crossed), Sev2 first."""
from __future__ import annotations

from typing import Any, Mapping, Optional

HEADING = "Threshold breaches (Sev2 and Sev3)"
COLUMNS = ("Severity", "Service", "Region", "Signal", "Start", "Duration", "Peak", "Line crossed")
EMPTY = "No signal crossed a Sev2 or Sev3 threshold line in this period."


def duration_text(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    s = int(seconds)
    if s < 3600:
        return f"{max(1, round(s / 60))} min"
    h, m = divmod(round(s / 60), 60)
    return f"{h} h {m} min" if m else f"{h} h"


def percent_text(pct: float) -> str:
    """A percentage in words: one decimal (8.2%), two near 0 or 100 (0.05%, 99.95%)."""
    from decimal import ROUND_HALF_UP, Decimal

    places = 2 if abs(pct) < 1 or abs(100 - pct) < 1 else 1
    # Half up, as the console rounds (JS toFixed), so 1.25% reads 1.3% in both.
    q = Decimal(repr(float(pct))).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    text = f"{q:f}".rstrip("0").rstrip(".")
    return f"{text or '0'}%"


def value_text(x: Optional[float], unit: Optional[str] = None) -> str:
    """A value in its unit: Grafana's ``percentunit`` (a 0-1 share) and ``percent`` (0-100) as
    a percentage, so a 5xx ratio of 0.0821 reads "8.2%", not "0.0821"."""
    if x is None:
        return "—"
    v = float(x)
    if unit == "percentunit":
        return percent_text(v * 100)
    if unit == "percent":
        return percent_text(v)
    text = f"{v:.4g}" if abs(v) < 1e6 else f"{v:,.0f}"
    return f"{text} {unit}".strip() if unit else text


def line_text(b: Mapping[str, Any]) -> str:
    if b.get("line") is None:
        return "—"
    way = {"up": "above", "down": "below"}.get(str(b.get("direction") or ""), "past")
    return f"{way} {value_text(b.get('line'), b.get('unit'))}"


def rows(doc: Mapping[str, Any]) -> list[tuple[str, ...]]:
    out = []
    for b in (doc.get("threshold_breaches") or {}).get("breaches") or []:
        out.append((f"Sev{b['sev']}" if b.get("sev") else "—", str(b.get("service") or "—"),
                    str(b.get("region") or "—"), str(b.get("signal") or "—"),
                    str(b.get("start") or "—"), duration_text(b.get("duration_s")),
                    value_text(b.get("peak"), b.get("unit")), line_text(b)))
    return out


def summary(doc: Mapping[str, Any]) -> str:
    c = (doc.get("threshold_breaches") or {}).get("counts") or {}
    return f"{int(c.get('sev2') or 0)} Sev2 · {int(c.get('sev3') or 0)} Sev3"


SPIKES_HEADING = "One-bucket spikes (shown, never incidents)"
SPIKE_COLUMNS = ("Line", "Service", "Region", "Signal", "At", "Peak", "Line crossed")


def spike_rows(doc: Mapping[str, Any]) -> list[tuple[str, ...]]:
    """The excursions too short for the persistence rule: listed apart, never a breach."""
    out = []
    for b in (doc.get("threshold_breaches") or {}).get("spikes") or []:
        out.append((f"Sev{b['sev']}" if b.get("sev") else "—", str(b.get("service") or "—"),
                    str(b.get("region") or "—"), str(b.get("signal") or "—"),
                    str(b.get("start") or "—"), value_text(b.get("peak"), b.get("unit")),
                    line_text(b)))
    return out


def ticket_spike_lines(doc: Mapping[str, Any]) -> list[str]:
    """Hours with an unusual number of tickets that no problem explains (S5)."""
    return [f"{sp.get('start')}: {sp.get('count')} tickets (usually {sp.get('usual_per_hour')}/h)"
            + (f" {', '.join(sp.get('common_words') or [])}" if sp.get("common_words") else "")
            for sp in doc.get("customer_impact_spikes") or []]


COST_HEADING = "Cost by step"
COST_COLUMNS = ("Step", "Agent calls", "Tokens in", "Tokens out", "Cost")


def cost_rows(doc: Mapping[str, Any]) -> list[tuple[str, ...]]:
    """The appendix's cost-by-step table (pipeline.cost_rows): a step that called no model reads
    "0 · statistics only"."""
    out = []
    for r in (doc.get("appendix") or {}).get("step_costs") or []:
        step = str(r.get("step") or "").replace("_", " ")
        if not r.get("calls"):
            out.append((step, f"0 · {r.get('note') or 'statistics only'}", "0", "0", "$0.00"))
            continue
        out.append((step, str(int(r["calls"])), f"{int(r.get('tokens_in') or 0):,}",
                    f"{int(r.get('tokens_out') or 0):,}", f"${float(r.get('usd') or 0):.2f}"))
    return out



SECTIONS_HEADING = "By dashboard"
SECTION_COLUMNS = ("Dashboard", "Signals", "Findings", "Regions", "Problems", "Sev2", "Sev3")


def section_rows(doc: Mapping[str, Any]) -> list[tuple[str, ...]]:
    """A task over several dashboards: one row per dashboard (report.signal_set_sections)."""
    out = []
    for s in doc.get("signal_set_sections") or []:
        probs = s.get("problems") or []
        top = "; ".join(str(p.get("title") or p.get("id")) for p in probs[:3])
        out.append((str(s.get("name") or s.get("id")), str(len(s.get("signals") or [])),
                    str(s.get("findings") or 0), ", ".join(s.get("regions") or []) or "—",
                    f"{len(probs)}" + (f": {top}" if top else ""),
                    str((s.get("breaches") or {}).get("sev2", 0)),
                    str((s.get("breaches") or {}).get("sev3", 0))))
    return out
