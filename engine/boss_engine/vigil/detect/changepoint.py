"""Window boundaries: PELT change points (Killick, Fearnhead & Eckley 2012) via ``ruptures``.

How it works, in plain words: hysteresis gives a first estimate of when a window started and
ended. Around each boundary (``pad_s`` either side, searched separately) we look for the
points where the level of the standardized residual changes most clearly. PELT finds the best
set of change points under a penalty of ``penalty_mult x log(n)`` per change point (higher
means fewer, surer points), using the ``l2`` cost (a change in mean). The start and end then snap to the nearest change point, but
never by more than ``max_shift_s``.

It is run on the deseasonalized z, never on the raw series, or the daily cycle itself would
produce change points. The validator re-runs it on 1-minute data for finer boundaries.
"""
from __future__ import annotations

import math

import numpy as np


def change_points(y: np.ndarray, penalty_mult: float = 3.0, min_size: int = 2) -> list[int]:
    """Change-point indices (each is the first index of a new segment), excluding 0 and n."""
    import ruptures as rpt

    y = np.nan_to_num(np.asarray(y, dtype=np.float64), nan=0.0)
    n = y.shape[0]
    if n < 2 * min_size + 1:
        return []
    pen = penalty_mult * math.log(n)
    bk = rpt.Pelt(model="l2", min_size=min_size, jump=1).fit(y.reshape(-1, 1)).predict(pen=pen)
    return [int(b) for b in bk if 0 < b < n]


def refine(z: np.ndarray, s: int, e: int, *, pad: int, max_shift: int,
           penalty_mult: float = 3.0) -> tuple[int, int]:
    """Refined inclusive (start, end) of a window ``[s, e]`` on the z series.

    Each boundary is searched on its own stretch of ``pad`` points either side, so a long
    window costs no more than a short one.
    """
    n = z.shape[0]

    def near(b: int) -> int:
        lo, hi = max(0, b - pad), min(n, b + pad + 1)
        cps = [lo + c for c in change_points(z[lo:hi], penalty_mult)]
        cps = [c for c in cps if abs(c - b) <= max_shift]
        return min(cps, key=lambda c: (abs(c - b), c)) if cps else b

    s2 = near(s)
    e2 = near(e + 1) - 1
    if e2 < s2:
        return s, e
    return s2, e2
