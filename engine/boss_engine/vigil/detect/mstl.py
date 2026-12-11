"""Second vote: seasonal decomposition (MSTL) and a robust z on what is left over.

How it works, in plain words:

1. The series is averaged to **hourly** points (decomposition at 5-minute resolution with a
   weekly period costs a minute per series; hourly gives the same daily and weekly shape in a
   fraction of a second).
2. Points the primary detector already found far outside the normal range are replaced by the
   expected value first, so an anomaly cannot bend the fitted cycles around itself.
3. statsmodels **MSTL** (Bandara, Hyndman & Bergmeir 2021) splits the series into a trend, a
   daily cycle, a weekly cycle and a remainder, with ``robust=True`` so outliers are
   down-weighted in the fit (two re-weighting passes; see ``ROBUST_PASSES``).
4. The fitted trend and cycles are interpolated back to the original resolution; the
   **remainder** is observed minus fitted.
5. The remainder is scored with a robust z whose spread (1.4826 x MAD) comes from the
   **history part only**, so the anomaly week cannot inflate its own yardstick.

It runs only with at least ``min_history_days`` (14) of history, and only on series where
another detector already proposed a window: as a second opinion it never needs to look at
quiet series. Trend is absorbed by the decomposition, so disagreement with the
same-time-of-week baseline is itself informative.
"""
from __future__ import annotations

import warnings
from typing import Optional

import numpy as np

from .baseline_how import DAY_S, MAD_K, WEEK_S, directions, score_windows
from .windows import Candidate

MAX_HISTORY_WEEKS = 4
# Robustness re-weighting passes. statsmodels' default is 15; because flagged points are
# already replaced by their expected value, two passes give the same remainder 5x faster.
ROBUST_PASSES = 2


def remainder_z(x: np.ndarray, n_hist: int, step_s: int, *, expected: Optional[np.ndarray] = None,
                clean_z: Optional[np.ndarray] = None, clean_at: float = 3.0,
                spread_floor: float = 0.0) -> Optional[np.ndarray]:
    """Robust z of the MSTL remainder over the report period, or None when not applicable.

    ``expected``/``clean_z`` (report length) let the caller replace points the primary detector
    flagged (|z| >= ``clean_at``) with the expected value before fitting.
    """
    from statsmodels.tsa.seasonal import MSTL

    hour = 3600
    if hour % step_s or WEEK_S % hour:
        return None
    f = hour // step_s
    week = WEEK_S // step_s
    keep_hist = min(n_hist, MAX_HISTORY_WEEKS * week)
    lo = n_hist - keep_hist
    lo -= lo % f
    seg = x[lo:].astype(np.float64).copy()
    h_off = n_hist - lo
    if expected is not None and clean_z is not None:
        bad = np.abs(np.nan_to_num(clean_z, nan=0.0)) >= clean_at
        rep = seg[h_off:]
        rep[bad] = expected[bad]
    m = seg.shape[0] // f * f
    if m < 2 * week:
        return None
    blocks = seg[:m].reshape(-1, f)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        hourly = np.nanmean(blocks, axis=1)
    ok = ~np.isnan(hourly)
    if ok.mean() < 0.8:
        return None
    idx = np.arange(hourly.size)
    hourly = np.interp(idx, idx[ok], hourly[ok])
    periods = (DAY_S // hour, WEEK_S // hour)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = MSTL(hourly, periods=periods, iterate=1,
                   stl_kwargs={"robust": True, "outer_iter": ROBUST_PASSES}).fit()
    fitted_h = hourly - res.resid
    # back to the original grid: hourly values sit at the centre of each hour
    centres = idx * f + (f - 1) / 2.0
    fine = np.interp(np.arange(seg.shape[0]), centres, fitted_h)
    raw = x[lo:]
    resid = raw - fine
    hist_r = resid[:h_off]
    hist_r = hist_r[~np.isnan(hist_r)]
    if hist_r.size < week:
        return None
    med = float(np.median(hist_r))
    scale = MAD_K * float(np.median(np.abs(hist_r - med)))
    scale = max(scale, spread_floor, 1e-12)
    return (resid[h_off:] - med) / scale


def detect(z: Optional[np.ndarray], *, direction: str, z_open: float, z_hold: float,
           merge_gap: int, min_len: int) -> list[Candidate]:
    """Candidate windows from the remainder z (thresholds already sensitivity-scaled)."""
    if z is None:
        return []
    return score_windows(z, detector="mstl", dirs=directions(direction), z_open=z_open,
                         z_hold=z_hold, merge_gap=merge_gap, min_len=min_len)
