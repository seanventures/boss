"""Inline SVG sparklines: the series, its normal band, and the anomaly window shaded.

Pure and deterministic (fixed precision, no randomness, no clock). Missing points break the line
instead of being drawn as zero: a gap in the data must never look like a drop.
"""
from __future__ import annotations

import math
from html import escape
from typing import Optional, Sequence

WIDTH, HEIGHT, PAD = 220, 44, 2


def _finite(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def _fmt(x: float) -> str:
    return f"{x:.1f}".rstrip("0").rstrip(".")


def svg(t: Sequence[int], v: Sequence[Optional[float]], *, band_lo: Optional[Sequence] = None,
        band_hi: Optional[Sequence] = None, window: Optional[tuple[int, int]] = None,
        title: str = "", width: int = WIDTH, height: int = HEIGHT) -> str:
    """One sparkline. ``t`` epoch seconds, ``v`` values (None/NaN = missing); ``band_lo`` and
    ``band_hi`` the normal range per point (optional); ``window`` (start, end) shaded."""
    n = len(t)
    vals = [x for x in v if _finite(x)]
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
    for seg in _segments(t, v):
        pts = " ".join(f"{_fmt(x(a))},{_fmt(y(b))}" for a, b in seg)
        parts.append(f'<polyline class="spark-line" points="{pts}"/>')
    parts.append("</svg>")
    return "".join(parts)


def _segments(t, *cols):
    """Runs of consecutive points where every column is finite."""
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
    return [s for s in out if len(s) >= 2 or len(out) == 1]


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
