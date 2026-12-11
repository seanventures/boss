"""Shift and drift detector: two-sided tabular CUSUM (Page 1954) on the standardized residual.

How it works, in plain words: take the robust z of each point (from the primary baseline).
Keep two running sums. The upper sum adds each point's z minus an allowance ``k`` and never
goes below zero; the lower sum does the same for negative z:

    S+[t] = max(0, S+[t-1] + z[t] - k)        S-[t] = max(0, S-[t-1] - z[t] - k)

Small random wiggles (below ``k``) drain away; a sustained shift, even a small one that never
crosses the primary threshold, keeps adding up until it passes the decision level ``h``. With
``k = 0.5`` and ``h = 5`` a run of independent normal noise alarms about once per 900 points,
which is why CUSUM is a **vote**, not a detector on its own: it confirms the primary detector
when its sum stays past ``h`` for at least the minimum duration (a short spike does not count),
and on its own it only reports a **drift** that stays above ``h`` for ``drift_min_dur_s``
(two hours).

The window starts where the sum last left zero (a free estimate of the change point) and ends
where the sum peaks (after that the series was heading back to normal). z is clipped to +/-6
so a single huge spike cannot look like a sustained shift.
"""
from __future__ import annotations

import numpy as np

from .baseline_how import directions
from .windows import Candidate

Z_CLIP = 6.0
# The vote's score is z-like: 4 when the sum just reaches h, at most 10 (2.5 x h). The raw sum
# grows with duration without bound and is not a strength a customer can read.
SCORE_AT_H = 4.0
SCORE_CAP = 2.5


def cusum_path(y: np.ndarray) -> np.ndarray:
    """``S[t] = max(0, S[t-1] + y[t])`` with ``S[-1] = 0``, vectorised (Lindley's recursion).

    Closed form: ``S[t] = C[t] - min(0, min_{s<=t} C[s])`` where ``C`` is the running sum.
    """
    c = np.cumsum(y)
    return c - np.minimum(np.minimum.accumulate(c), 0.0)


def detect(z: np.ndarray, *, direction: str, k: float, h: float, min_len: int,
           drift_min_len: int) -> list[Candidate]:
    """CUSUM alarm windows. ``h`` is already sensitivity-scaled.

    A window whose sum stays at or above ``h`` for ``drift_min_len`` points is marked
    ``note='drift'``; shorter alarms are plain votes.
    """
    zc = np.clip(np.nan_to_num(np.asarray(z, dtype=np.float64), nan=0.0), -Z_CLIP, Z_CLIP)
    out: list[Candidate] = []
    for d in directions(direction):
        y = (zc if d == "up" else -zc) - k
        s = cusum_path(y)
        pos = s > 0
        if not pos.any():
            continue
        dd = np.diff(np.concatenate([[0], pos.view(np.int8), [0]]))
        starts = np.flatnonzero(dd == 1)
        ends = np.flatnonzero(dd == -1) - 1
        for a, b in zip(starts.tolist(), ends.tolist()):
            seg = s[a:b + 1]
            mx = float(seg.max())
            if mx < h:
                continue
            pk = a + int(np.argmax(seg))
            above = int(np.sum(seg >= h))
            if above < min_len:   # the sum must stay past h for the minimum duration
                continue
            out.append(Candidate(detector="cusum", s=a, e=pk, direction=d,
                                 score=SCORE_AT_H * min(mx / max(h, 1e-9), SCORE_CAP), peak=pk,
                                 note="drift" if above >= drift_min_len else None))
    return out
