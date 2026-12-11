"""False-discovery control: calibrated p-values per series, then Benjamini-Hochberg.

Thousands of series times thousands of points means some points will look unusual by chance.
Two layers keep that in check:

1. **Calibrated p-value (per series, no normality assumed).** The same detector is replayed on
   the series' own baseline weeks, each week scored against the others (leave one week out),
   and the **same windowing** (hysteresis, merge gap, minimum duration) is run on that replay,
   so the windows compared are formed the same way (no selection bias). Each window is
   measured two ways: its **area** (the sum of how far each point is beyond normal, in
   spreads: big when long or high) and its **sustained intensity** (the highest mean z over
   the minimum duration: big when sharp). For each, the p-value is the chance that a clean
   stretch as long as the report contains a window at least that big:
   ``1 - exp(-expected count)``, where the expected count is the baseline's rate of such
   windows times the report length. The smaller of the two, doubled, is the window's p. In
   plain words: "how often does this series do something this unusual in its normal weeks?"

   When no baseline window was that big, the rate is extrapolated from the largest baseline
   windows (peaks over threshold: an exponential tail fitted to how far the top 20 areas
   exceed the smallest of them). A series with heavy-tailed noise has large baseline windows,
   so its tail is wide and the extrapolation stays cautious on its own.
   Without enough baseline windows (short history), a normal-tail p-value of the window's
   mean z is used, corrected for the number of windows a report can hold.

2. **Benjamini-Hochberg across all windows** (1995). Sort the p-values; keep the k smallest
   where ``p_(k) <= q x k / m``. This keeps the expected share of false discoveries among the
   reported windows at ``q`` (``fdr_q``, default 0.02, i.e. about 1 in 50).

p-values are never reported below ``P_MIN`` (1e-12): beyond that the number is not meaningful.
Hard rules (traffic stopped, saturation, page-level burn) are reported regardless.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np

STAT_CLIP = 50.0
P_MIN = 1e-12
MIN_NULL_WINDOWS = 5
TAIL_N = 20
AUTOCORR = 3.0      # points per independent observation, for the normal-tail fallback


@dataclass
class NullWindows:
    """Windows the same windowing finds in the leave-one-week-out replay of the baseline."""
    areas: np.ndarray       # sorted ascending
    peaks: np.ndarray       # sustained intensity of each, sorted ascending
    span: int               # present points examined
    k: int = 3              # points in the intensity's rolling mean

    @property
    def usable(self) -> bool:
        return self.areas.size >= MIN_NULL_WINDOWS and self.span > 0


def _directional(z: np.ndarray, direction: str) -> np.ndarray:
    return np.clip(z if direction == "up" else -z, -STAT_CLIP, STAT_CLIP)


def _intensity(sc: np.ndarray, k: int) -> float:
    """Highest mean over ``k`` consecutive points (the whole window when shorter)."""
    v = np.nan_to_num(sc, nan=0.0)
    if v.size <= k:
        return float(v.mean()) if v.size else 0.0
    c = np.concatenate([[0.0], np.cumsum(v)])
    return float(np.max((c[k:] - c[:-k]) / k))


def window_area(z: np.ndarray, s: int, e: int, direction: str) -> float:
    return float(np.nansum(np.maximum(_directional(z[s:e + 1], direction), 0.0)))


def window_intensity(z: np.ndarray, s: int, e: int, direction: str, k: int) -> float:
    return _intensity(_directional(z[s:e + 1], direction), k)


def null_windows(null_z: Optional[np.ndarray], direction: str, *, z_hold: float,
                 merge_gap: int, min_len: int) -> NullWindows:
    """Windows in the null replay, opened and held at ``z_hold`` (so there are enough of them
    to estimate how often windows of each size occur)."""
    from .windows import hysteresis

    k = max(1, int(min_len))
    if null_z is None or null_z.size == 0:
        return NullWindows(np.zeros(0), np.zeros(0), 0, k)
    sc = _directional(null_z, direction)
    ws = hysteresis(sc, z_hold, z_hold, merge_gap, min_len)
    areas = np.sort(np.array([float(np.nansum(np.maximum(sc[a:b + 1], 0.0))) for a, b in ws]))
    peaks = np.sort(np.array([_intensity(sc[a:b + 1], k) for a, b in ws]))
    return NullWindows(areas=areas, peaks=peaks, span=int(np.sum(~np.isnan(null_z))), k=k)


def _rate(x: float, vals: np.ndarray, span: int) -> float:
    """How often per point the null produced a window with a statistic of at least ``x``."""
    c = int(vals.size - np.searchsorted(vals, x, side="left"))
    if c > 0:
        return c / span
    top = vals[-min(TAIL_N, vals.size):]
    u = float(top[0])
    m = max(float(np.mean(top - u)), 1e-3)
    rate = (top.size / span) * math.exp(-(x - u) / m)
    return min(rate, 1.0 / span)          # never above "rarer than anything seen"


def window_p(area: float, null: NullWindows, report_pts: int, *, mean_z: float = 0.0,
             length: int = 1, intensity: Optional[float] = None) -> float:
    """Calibrated p of a report window (see module doc).

    Two statistics, each against the same statistic of the null windows: the **area** (big
    because long or high) and the **sustained intensity** (the highest mean over the minimum
    duration: big because sharp). The smaller p, doubled for having looked twice, is used.
    """
    from scipy import stats

    if not null.usable:
        n_tests = max(1.0, report_pts / max(length, 1))
        p = float(stats.norm.sf(mean_z * math.sqrt(max(length, 1) / AUTOCORR))) * n_tests
        return float(min(1.0, max(p, P_MIN)))
    ps = [-math.expm1(-_rate(area, null.areas, null.span) * report_pts)]
    if intensity is not None:
        ps.append(-math.expm1(-_rate(intensity, null.peaks, null.span) * report_pts))
    p = min(ps) * len(ps)
    return float(min(1.0, max(p, P_MIN)))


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
