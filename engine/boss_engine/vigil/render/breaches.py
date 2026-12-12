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
