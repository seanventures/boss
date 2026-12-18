"""Inline SVG sparklines: the series, its normal band, and the anomaly window shaded.

Pure and deterministic (fixed precision, no randomness, no clock). Missing points break the line
instead of being drawn as zero: a gap in the data must never look like a drop.
"""
from __future__ import annotations

import math
from html import escape
from typing import Any, Mapping, Optional, Sequence

WIDTH, HEIGHT, PAD = 220, 44, 2


def _finite(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def _fmt(x: float) -> str:
    return f"{x:.1f}".rstrip("0").rstrip(".")


#: Default severity of a Grafana threshold step by its colour (DESIGN-team-packs §6): red is
#: Sev2, orange or yellow Sev3; a step that names its own ``sev`` keeps it.
SEV_BY_COLOUR = {"red": 2, "dark-red": 2, "semi-dark-red": 2, "light-red": 2, "#f2495c": 2,
                 "#e02f44": 2, "#c4162a": 2, "orange": 3, "dark-orange": 3, "light-orange": 3,
                 "semi-dark-orange": 3, "yellow": 3, "dark-yellow": 3, "light-yellow": 3,
                 "#ff9830": 3, "#fade2a": 3, "#fa6400": 3}


def signal_lines(signal: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A signal's Sev2/Sev3 lines: its watched ``threshold`` (S2's sev2/sev3, the same lines the
    threshold detector uses; one drawn the wrong way round, ``conflict``, is not used), else its
    raw Grafana steps by colour."""
    th = signal.get("threshold") if isinstance(signal.get("threshold"), Mapping) else None
    if th is not None and not th.get("conflict"):
        got = [{"sev": s, "value": float(th[f"sev{s}"])} for s in (2, 3)
               if _finite(th.get(f"sev{s}"))]
        if got:
            return got
    return threshold_lines(signal.get("thresholds"))


def threshold_lines(thresholds: Optional[Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """A signal's Sev2 and Sev3 lines from its thresholds: ``{"sev": 2|3, "value": x}``, one per
    severity (the first step of a severity wins), Sev2 first."""
    best: dict[int, float] = {}
    for th in thresholds or []:
        if not isinstance(th, Mapping) or not _finite(th.get("value")):
            continue
        sev = th.get("sev")
        if isinstance(sev, str):
            sev = sev.strip().lower().lstrip("sev")
            sev = int(sev) if sev in ("2", "3") else None
        if sev not in (2, 3):
            sev = SEV_BY_COLOUR.get(str(th.get("color") or "").strip().lower())
        if sev in (2, 3) and sev not in best:
            best[int(sev)] = float(th["value"])
    return [{"sev": s, "value": best[s]} for s in sorted(best)]


def svg(t: Sequence[int], v: Sequence[Optional[float]], *, band_lo: Optional[Sequence] = None,
        band_hi: Optional[Sequence] = None, window: Optional[tuple[int, int]] = None,
        title: str = "", width: int = WIDTH, height: int = HEIGHT,
        lines: Optional[Sequence[Mapping[str, Any]]] = None) -> str:
    """One sparkline. ``t`` epoch seconds, ``v`` values (None/NaN = missing); ``band_lo`` and
    ``band_hi`` the normal range per point (optional); ``window`` (start, end) shaded;
    ``lines`` the signal's Sev2/Sev3 threshold lines (threshold_lines), drawn across."""
    n = len(t)
    vals = [x for x in v if _finite(x)]
    lines = [ln for ln in (lines or []) if _finite(ln.get("value")) and ln.get("sev") in (2, 3)]
    vals += [float(ln["value"]) for ln in lines] if vals else []
    for b in (band_lo or []), (band_hi or []):
        vals += [x for x in b if _finite(x)]
    label = escape(title or "sparkline", quote=True)
    if n < 2 or not vals:
        return (f'<svg class="spark" role="img" aria-label="{label}: no data" width="{width}" '
                f'height="{height}" viewBox="0 0 {width} {height}"><text x="4" y="{height // 2 + 4}" '
                'class="spark-empty">no data</text></svg>')
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-12:
        lo, hi = lo - 1, hi + 1
    t0, t1 = int(t[0]), int(t[-1])
    span = max(t1 - t0, 1)

    def x(ts: float) -> float:
        return PAD + (ts - t0) / span * (width - 2 * PAD)

    def y(val: float) -> float:
        return height - PAD - (val - lo) / (hi - lo) * (height - 2 * PAD)

    parts = [f'<svg class="spark" role="img" aria-label="{label}" width="{width}" '
             f'height="{height}" viewBox="0 0 {width} {height}">',
             f"<title>{label}</title>"]
    if window:
        ws, we = max(int(window[0]), t0), min(int(window[1]), t1)
        if we > ws:
            parts.append(f'<rect class="spark-window" x="{_fmt(x(ws))}" y="0" '
                         f'width="{_fmt(max(x(we) - x(ws), 1.0))}" height="{height}"/>')
    if band_lo is not None and band_hi is not None:
        for seg in _segments(t, band_lo, band_hi):
            upper = " ".join(f"{_fmt(x(a))},{_fmt(y(b))}" for a, b, _c in seg)
            lower = " ".join(f"{_fmt(x(a))},{_fmt(y(c))}" for a, _b, c in reversed(seg))
            parts.append(f'<polygon class="spark-band" points="{upper} {lower}"/>')
    for ln in lines:
        yy = _fmt(y(float(ln["value"])))
        parts.append(f'<line class="spark-sev{ln["sev"]}" x1="{PAD}" x2="{width - PAD}" '
                     f'y1="{yy}" y2="{yy}"><title>Sev{ln["sev"]} line: {_fmt(float(ln["value"]))}'
                     '</title></line>')
    for seg in _segments(t, v, keep_single=True):
        if len(seg) == 1:
            # A lone value between gaps (a day with data between two without): a dot, so a
            # sparse series is still drawn rather than coming out blank.
            (a, b), = seg
            parts.append(f'<circle class="spark-dot" cx="{_fmt(x(a))}" cy="{_fmt(y(b))}" r="1.6"/>')
            continue
        pts = " ".join(f"{_fmt(x(a))},{_fmt(y(b))}" for a, b in seg)
        parts.append(f'<polyline class="spark-line" points="{pts}"/>')
    parts.append("</svg>")
    return "".join(parts)


def _segments(t, *cols, keep_single=False):
    """Runs of consecutive points where every column is finite (a missing value breaks the
    run: a gap, never a drop to zero). ``keep_single`` keeps one-point runs (drawn as dots)."""
    seg: list = []
    out = []
    for i in range(len(t)):
        row = [c[i] for c in cols]
        if all(_finite(r) for r in row):
            seg.append((int(t[i]), *[float(r) for r in row]))
        elif seg:
            out.append(seg)
            seg = []
    if seg:
        out.append(seg)
    return [s for s in out if keep_single or len(s) >= 2 or len(out) == 1]


def downsample(t: Sequence[int], v: Sequence[Optional[float]], max_points: int = 240
               ) -> tuple[list[int], list[Optional[float]]]:
    """At most ``max_points`` points, by bucket mean (a bucket with no data stays missing)."""
    n = len(t)
    if n <= max_points:
        return [int(a) for a in t], [float(b) if _finite(b) else None for b in v]
    size = math.ceil(n / max_points)
    tt, vv = [], []
    for i in range(0, n, size):
        chunk = [b for b in v[i:i + size] if _finite(b)]
        tt.append(int(t[i]))
        vv.append(sum(chunk) / len(chunk) if chunk else None)
    return tt, vv
