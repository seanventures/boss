"""Leak detector: a steady upward trend (Theil-Sen slope + Mann-Kendall) and time to limit.

How it works, in plain words:

1. The report period is reduced to **hourly medians** (robust to spikes). When baseline weeks
   exist, the usual same-time-of-week shape is subtracted first, so the daily cycle is not
   mistaken for growth.
2. The **Theil-Sen slope** (the median of all pairwise slopes, Sen 1968) estimates how fast the
   series grows, and is not thrown off by a few outliers.
3. The **Mann-Kendall test** (Kendall's tau of value against time) checks that the rise is real:
   its p-value must be below ``p_max`` (1e-4).
4. The rise must be **steady**: each quarter of the period higher than the last. A one-off step
   up is a level shift (the anomaly detectors report it), not a leak.
5. It is reported when it would reach the limit within ``ttl_days`` (7) for a utilisation
   series (limit 100%), or when it grows by at least ``min_growth_per_day`` (10%) of its level
   per day. Time to limit = (limit - current) / slope.
"""
from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from typing import Optional

import numpy as np

from .saturation import utilisation
from .windows import Candidate


@dataclass
class LeakResult:
    slope_per_day: float     # in signal units per day
    growth_per_day: float    # slope / level
    p_value: float
    ttl_days: Optional[float]
    start_idx: int
    candidate: Candidate


def detect(x_report: np.ndarray, step_s: int, *, expected: Optional[np.ndarray],
           unit: Optional[str], ttl_days: float, min_growth_per_day: float,
           p_max: float) -> Optional[LeakResult]:
    from scipy import stats

    hour = max(1, 3600 // step_s)
    n = x_report.shape[0]
    m = n // hour * hour
    if m < 48 * hour:   # under two days: a trend is not meaningful
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        level_h = np.nanmedian(x_report[:m].reshape(-1, hour), axis=1)
        if expected is not None and np.mean(~np.isnan(expected)) > 0.8:
            exp_h = np.nanmedian(expected[:m].reshape(-1, hour), axis=1)
            y = level_h - exp_h + np.nanmedian(exp_h)
        else:
            y = level_h
    t = np.arange(y.size, dtype=np.float64) / 24.0   # days
    ok = ~np.isnan(y)
    if ok.sum() < 36:
        return None
    t, y = t[ok], y[ok]
    slope, intercept, _, _ = stats.theilslopes(y, t)
    if not slope > 0:
        return None
    tau = stats.kendalltau(t, y)
    p = float(tau.pvalue) if tau.pvalue == tau.pvalue else 1.0
    if not (tau.statistic > 0 and p < p_max):
        return None
    q = np.array_split(y, 4)
    qm = np.array([np.median(a) for a in q])
    step_q = slope * (t[-1] - t[0]) / 4.0
    if not np.all(np.diff(qm) > 0.25 * step_q):
        return None
    level = float(np.median(np.abs(y))) or 1e-12
    growth = float(slope / level)
    current = float(intercept + slope * t[-1])
    ttl = None
    u_now = utilisation(np.array([current]), unit)
    if u_now is not None:
        limit = 100.0 if (unit or "").strip().lower() in ("%", "percent", "pct") else 1.0
        ttl = max(0.0, (limit - current) / slope)
    if not (growth >= min_growth_per_day or (ttl is not None and ttl <= ttl_days)):
        return None
    # Window: from where the trend line first left the starting level by a noticeable margin.
    resid = y - (intercept + slope * t)
    noise = 1.4826 * float(np.median(np.abs(resid - np.median(resid)))) or 1e-12
    rise = intercept + slope * t - (intercept + slope * t[0])
    first = int(np.argmax(rise > 2 * noise)) if np.any(rise > 2 * noise) else 0
    s_idx = int(np.flatnonzero(ok)[first] * hour)
    e_idx = n - 1
    z = float(stats.norm.isf(max(p, 1e-300) / 2.0))
    note = (f"rising {growth:.1%}/day" + (f", ~{ttl:.1f} days to limit" if ttl is not None else ""))
    cand = Candidate(detector="leak", s=s_idx, e=e_idx, direction="up",
                     score=min(z, 40.0), peak=e_idx, p_value=p, hard=None, note=note)
    return LeakResult(slope_per_day=float(slope), growth_per_day=growth, p_value=p,
                      ttl_days=None if ttl is None or math.isinf(ttl) else float(ttl),
                      start_idx=s_idx, candidate=cand)
