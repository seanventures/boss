"""Weekly pattern shift: has the **shape** of the week changed?

How it works, in plain words:

1. Build this period's **hour-of-week profile** in the region's local time: the average value
   in each of the 168 hours of the week the report covers (a daily report covers 24 of them).
2. Build the usual profile: for each of those hours, the median across the baseline weeks.
3. Compare them two ways:
   - **Spearman correlation** of the two profiles (do the busy and quiet hours line up?), and
   - the **median relative difference** hour by hour (how far did a typical hour move?).
4. A shift is reported when the correlation is below ``corr`` (0.8) **and** the typical hour
   moved by at least ``shift`` (25%). A level change alone keeps the shape (high correlation)
   and is left to the anomaly detectors; a short incident moves a few hours, not the median.

The result is a ``pattern_shift`` finding: worth knowing (a batch job moved, a market opened
later), **never** an incident. ``level_ratio`` (this period's mean over the usual mean) lets the
suite tell a reshaped week (level about normal) from an outage that only looks like a new
shape (level well below normal).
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
    level_ratio: float     # this period's mean over the usual mean, on the covered hours
    peak_hour_idx: int     # report index at the start of the most-changed hour
    candidate: Candidate


def _slot_means(x: np.ndarray, slots: np.ndarray, n_slots: int = 168) -> np.ndarray:
    ok = ~np.isnan(x)
    cnt = np.bincount(slots[ok], minlength=n_slots).astype(np.float64)
    tot = np.bincount(slots[ok], weights=x[ok], minlength=n_slots)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt > 0, tot / cnt, np.nan)


def detect(x: np.ndarray, t: np.ndarray, n_hist: int, step_s: int, *, weeks: int, corr: float,
           shift: float, offsets: Optional[np.ndarray] = None) -> Optional[PatternResult]:
    """Compare the report's local hour-of-week profile with the baseline weeks' median one.

    ``x``/``t`` are the joined series (history then report); ``offsets`` the UTC offset per
    point in the region's timezone (None = UTC).
    """
    from scipy import stats

    from ..tz import local_seconds

    if HOUR_S % step_s:
        return None
    week = WEEK_S // step_s
    hist_weeks = min(int(weeks), n_hist // week)
    if hist_weeks < 2:
        return None
    slots = ((local_seconds(t, offsets) // HOUR_S) % 168).astype(np.int64)
    cur = _slot_means(x[n_hist:], slots[n_hist:])
    covered = ~np.isnan(cur)
    if covered.sum() < 24:
        return None
    base_cols = []
    for k in range(1, hist_weeks + 1):
        a, b = n_hist - k * week, n_hist - (k - 1) * week
        base_cols.append(_slot_means(x[a:b], slots[a:b]))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        base = np.nanmedian(np.stack(base_cols), axis=0)
    ok = covered & ~np.isnan(base)
    if ok.sum() < max(24, int(0.8 * covered.sum())):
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
    mean_b = float(np.mean(b))
    level = float(np.mean(c) / mean_b) if mean_b != 0 else float("nan")
    worst_slot = int(np.flatnonzero(ok)[int(np.argmax(rel))])
    rep_slots = slots[n_hist:]
    where = np.flatnonzero(rep_slots == worst_slot)
    n_rep = x.shape[0] - n_hist
    pk = int(where[0]) if where.size else 0
    cand = Candidate(detector="pattern", s=0, e=n_rep - 1, direction="up" if c.sum() >= b.sum()
                     else "down", score=float(min(40.0, 4.0 * (1 - rho) / max(1 - corr, 1e-6))),
                     peak=pk, p_value=None,
                     note=f"weekly shape correlation {rho:.2f}, typical hour moved {med_shift:.0%}")
    return PatternResult(corr=rho, shift=med_shift, level_ratio=level, peak_hour_idx=pk,
                         candidate=cand)
