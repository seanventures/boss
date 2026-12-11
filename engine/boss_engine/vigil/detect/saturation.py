"""Saturation hard rules: utilisation near capacity, and throttling.

How it works, in plain words: some limits are absolute, whatever the history says. A series
that measures **utilisation** (a fraction of capacity, 0-1, or a percentage) is reported when it
stays at or above ``limit`` (90%) for ``min_dur_s`` (15 min). A **throttling** ratio (a signal
whose name mentions throttling, e.g. CPU CFS throttled periods / total periods) is reported when
it stays at or above ``throttle`` (25%).

These are hard rules: they are reported even when the statistical detectors stay quiet, because
"memory at 97% of the limit" is worth knowing even if it was also at 97% last week. Series in
absolute units (bytes, connections) have no known capacity here and are skipped; the leak
detector covers their trends.
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from ..series import SeriesKey
from .windows import Candidate, merge_runs, runs

FRACTION_UNITS = frozenset({"ratio", "fraction", "percentunit", "0-1"})
PERCENT_UNITS = frozenset({"%", "percent", "pct"})


def utilisation(v: np.ndarray, unit: Optional[str]) -> Optional[np.ndarray]:
    """Values as a fraction of capacity, or None when the unit has no known capacity."""
    u = (unit or "").strip().lower()
    if u in PERCENT_UNITS:
        return v / 100.0
    if u in FRACTION_UNITS:
        return v
    return None


def is_throttle(key: SeriesKey) -> bool:
    return "throttl" in key.signal.lower()


def detect(v: np.ndarray, *, key: SeriesKey, unit: Optional[str], limit: float, throttle: float,
           min_len: int, merge_gap: int) -> list[Candidate]:
    u = utilisation(v, unit)
    if u is None:
        return []
    thr, rule = (throttle, "throttling") if is_throttle(key) else (limit, "saturation_limit")
    over = np.nan_to_num(u, nan=-np.inf) >= thr
    out = []
    for s, e in merge_runs(runs(over), merge_gap):
        if e - s + 1 < min_len:
            continue
        seg = np.nan_to_num(u[s:e + 1], nan=-np.inf)
        pk = s + int(np.argmax(seg))
        out.append(Candidate(detector="saturation", s=s, e=e, direction="up",
                             score=float(4.0 + 20.0 * max(0.0, u[pk] - thr)), peak=pk,
                             hard=rule, note=f"{rule}: {u[pk]:.0%} against {thr:.0%}"))
    return out
