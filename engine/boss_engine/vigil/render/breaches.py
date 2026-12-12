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


def value_text(x: Optional[float], unit: Optional[str] = None) -> str:
    if x is None:
        return "—"
    v = float(x)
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
