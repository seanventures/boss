"""False-discovery control: calibrated p-values per series, then Benjamini-Hochberg.

Thousands of series times thousands of points means some points will look unusual by chance.
Two layers keep that in check:

1. **Calibrated p-value (per series, no normality assumed).** The same detector is replayed on
   the series' own baseline weeks, each week scored against the others (leave one week out).
   Those weeks are cut into blocks as long as the candidate window, and each block gets the
   same statistic: the mean z in the window's direction. The p-value of the window is the share
   of baseline blocks at least as extreme: ``(1 + count) / (1 + blocks)``. In plain words: "how
   often did this series do something this unusual, for this long, in its normal weeks?"

   When nothing in the baseline was as extreme, the count can only say "rarer than 1 in N".
   The tail of the baseline blocks is then extrapolated with an exponential fit over its top
   10% (a peaks-over-threshold estimate), so a huge anomaly gets a correspondingly small p.
   Without enough baseline weeks, a normal-tail p-value of the statistic is used.

2. **Benjamini-Hochberg across all windows** (1995). Sort the p-values; keep the k smallest
   where ``p_(k) <= q x k / m``. This keeps the expected share of false discoveries among the
   reported windows at ``q`` (``fdr_q``, default 0.02, i.e. about 1 in 50).

Hard rules (traffic stopped, saturation, page-level burn) are reported regardless.
"""
from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

STAT_CLIP = 50.0
MIN_BLOCKS = 10


def window_stat(z: np.ndarray, s: int, e: int, direction: str) -> float:
    """Mean z over the window, in the window's direction (NaN ignored)."""
    seg = z[s:e + 1]
    seg = seg[~np.isnan(seg)]
    if seg.size == 0:
        return 0.0
    v = float(np.mean(np.clip(seg if direction == "up" else -seg, -STAT_CLIP, STAT_CLIP)))
    return v


def block_stats(null_z: np.ndarray, length: int, direction: str) -> np.ndarray:
    """Directional mean z of non-overlapping blocks of ``length`` over the null series."""
    L = max(1, int(length))
    m = null_z.shape[0] // L * L
    if m == 0:
        return np.zeros(0)
    b = null_z[:m].reshape(-1, L)
    b = np.clip(b if direction == "up" else -b, -STAT_CLIP, STAT_CLIP)
    have = np.sum(~np.isnan(b), axis=1)
    keep = have >= max(1, L // 2)
    if not keep.any():
        return np.zeros(0)
    with np.errstate(invalid="ignore"):
        return np.nansum(b[keep], axis=1) / have[keep]


def empirical_p(stat: float, null: np.ndarray, fallback_p: Optional[float] = None) -> float:
    """Calibrated p of ``stat`` against null block statistics (see module doc)."""
    from scipy import stats

    n = null.shape[0]
    if n < MIN_BLOCKS:
        p = float(stats.norm.sf(stat))
        return min(p, fallback_p) if fallback_p is not None else p
    c = int(np.sum(null >= stat))
    p_emp = (1.0 + c) / (1.0 + n)
    if c > 0:
        return float(p_emp)
    srt = np.sort(null)
    u = float(srt[int(math.floor(0.9 * (n - 1)))])
    exc = srt[srt > u] - u
    mean_exc = float(exc.mean()) if exc.size else 0.0
    mean_exc = max(mean_exc, 1e-3)
    p_tail = (max(exc.size, 1) / n) * math.exp(-(stat - u) / mean_exc)
    p = min(p_emp, max(p_tail, 1e-300))
    return float(p)


def calibrate(z_report: np.ndarray, null_z: Optional[np.ndarray], s: int, e: int,
              direction: str, fallback_p: Optional[float] = None) -> float:
    """Calibrated p-value of the window ``[s, e]`` of ``z_report``."""
    stat = window_stat(z_report, s, e, direction)
    if null_z is None or null_z.size == 0:
        from scipy import stats
        p = float(stats.norm.sf(stat))
        return min(p, fallback_p) if fallback_p is not None else p
    return empirical_p(stat, block_stats(null_z, e - s + 1, direction), fallback_p)


def benjamini_hochberg(pvals: Sequence[float], q: float) -> np.ndarray:
    """Boolean mask of the discoveries at false-discovery rate ``q``."""
    p = np.asarray(pvals, dtype=np.float64)
    m = p.shape[0]
    if m == 0:
        return np.zeros(0, dtype=bool)
    order = np.argsort(p, kind="stable")
    thresh = q * np.arange(1, m + 1) / m
    below = p[order] <= thresh
    keep = np.zeros(m, dtype=bool)
    if below.any():
        k = int(np.max(np.flatnonzero(below)))
        keep[order[:k + 1]] = True
    return keep


def bh_adjusted(pvals: Sequence[float]) -> np.ndarray:
    """BH-adjusted p-values (q-values): the smallest q at which each would be a discovery."""
    p = np.asarray(pvals, dtype=np.float64)
    m = p.shape[0]
    if m == 0:
        return p
    order = np.argsort(p, kind="stable")
    adj = p[order] * m / np.arange(1, m + 1)
    adj = np.minimum.accumulate(adj[::-1])[::-1]
    out = np.empty(m)
    out[order] = np.minimum(adj, 1.0)
    return out
