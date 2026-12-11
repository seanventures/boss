"""Weekly pattern shift: has the **shape** of the week changed?

How it works, in plain words:

1. Build this period's **hour-of-week profile**: the average value in each of the 168 hours of
   the week the report covers (a daily report covers 24 of them).
2. Build the usual profile: for each of those hours, the median across the baseline weeks.
3. Compare them two ways:
   - **Spearman correlation** of the two profiles (do the busy and quiet hours line up?), and
   - the **median relative difference** hour by hour (how far did a typical hour move?).
4. A shift is reported when the correlation is below ``corr`` (0.8) **and** the typical hour
   moved by at least ``shift`` (25%). A level change alone keeps the shape (high correlation)
   and is left to the anomaly detectors; a short incident moves a few hours, not the median.

The result is a ``pattern_shift`` finding: worth knowing (a batch job moved, a market opened
later), **never** an incident.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from typing import Optional

import numpy as np

from .baseline_how import WEEK_S
from .windows import Candidate

HOUR_S = 3600


@dataclass
class PatternResult:
    corr: float
    shift: float
    peak_hour_idx: int     # report index at the start of the most-changed hour
    candidate: Candidate


def _hour_means(x: np.ndarray, f: int) -> np.ndarray:
    m = x.shape[0] // f * f
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmean(x[:m].reshape(-1, f), axis=1)


def detect(x: np.ndarray, n_hist: int, step_s: int, t0: int, *, weeks: int, corr: float,
           shift: float) -> Optional[PatternResult]:
    """Compare the report's hour-of-week profile with the baseline weeks' median profile."""
    from scipy import stats

    if HOUR_S % step_s:
        return None
    f = HOUR_S // step_s
    week = WEEK_S // step_s
    hist_weeks = min(int(weeks), n_hist // week)
    if hist_weeks < 2:
        return None
    # the report must start on an hour boundary for slots to line up
    off = (-(t0 % HOUR_S) // step_s) % f
    rep = x[n_hist + off:]
    cur = _hour_means(rep, f)
    if cur.size < 24:
        return None
    base_cols = []
    for k in range(1, hist_weeks + 1):
        a = n_hist + off - k * week
        seg = x[a:a + cur.size * f]
        if a < 0 or seg.shape[0] < cur.size * f:
            continue
        base_cols.append(_hour_means(seg, f))
    if len(base_cols) < 2:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        base = np.nanmedian(np.stack(base_cols), axis=0)
    ok = ~np.isnan(cur) & ~np.isnan(base)
    if ok.sum() < max(24, int(0.8 * cur.size)):
        return None
    c, b = cur[ok], base[ok]
    if np.ptp(b) == 0 or np.ptp(c) == 0:
        return None
    rho = float(stats.spearmanr(c, b).statistic)
    scale = max(float(np.median(np.abs(b))) * 0.05, 1e-12)
    rel = np.abs(c - b) / np.maximum(np.abs(b), scale)
    med_shift = float(np.median(rel))
    if not (rho < corr and med_shift >= shift):
        return None
    hours = np.flatnonzero(ok)
    worst = int(hours[int(np.argmax(rel))])
    pk = off + worst * f
    n_rep = x.shape[0] - n_hist
    cand = Candidate(detector="pattern", s=0, e=n_rep - 1, direction="up" if c.sum() >= b.sum()
                     else "down", score=float(min(40.0, 4.0 * (1 - rho) / max(1 - corr, 1e-6))),
                     peak=min(pk, n_rep - 1), p_value=None,
                     note=f"weekly shape correlation {rho:.2f}, typical hour moved {med_shift:.0%}")
    return PatternResult(corr=rho, shift=med_shift, peak_hour_idx=pk, candidate=cand)
