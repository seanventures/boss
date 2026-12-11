"""Second vote: seasonal decomposition (MSTL) and a robust z on what is left over.

How it works, in plain words:

1. The series is averaged to **hourly** points on the region's local clock (decomposition at
   5-minute resolution with a weekly period costs a minute per series; hourly gives the same
   daily and weekly shape in a fraction of a second), so daylight saving does not misalign
   the daily and weekly periods.
2. Points the primary detector already found far outside the normal range are replaced by the
   expected value first, so an anomaly cannot bend the fitted cycles around itself.
3. statsmodels **MSTL** (Bandara, Hyndman & Bergmeir 2021) splits the series into a trend, a
   daily cycle, a weekly cycle and a remainder, with ``robust=True`` so outliers are
   down-weighted in the fit (two re-weighting passes; see ``ROBUST_PASSES``).
4. The **remainder** is each hour's observed mean minus the fitted trend and cycles, and every
   point in the hour shares its hour's remainder (interpolating the fit back to 5-minute points
   would leave the curvature of steep daily peaks in the remainder).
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
                spread_floor: float = 0.0, t: Optional[np.ndarray] = None,
                offsets: Optional[np.ndarray] = None) -> Optional[np.ndarray]:
    """Robust z of the MSTL remainder over the report period, or None when not applicable.

    ``expected``/``clean_z`` (report length) let the caller replace points the primary detector
    flagged (|z| >= ``clean_at``) with the expected value before fitting. With ``t`` and
    ``offsets`` (UTC offset per point) the hourly series is built on the region's **local**
    clock, so the daily and weekly periods stay aligned across a daylight-saving change (the
    skipped spring hour is interpolated, the repeated autumn hour averaged).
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
    if seg.shape[0] < 2 * week:
        return None
    if t is None:
        loc = np.arange(seg.shape[0], dtype=np.int64) * step_s
    else:
        loc = np.asarray(t[lo:], dtype=np.int64)
        if offsets is not None:
            loc = loc + offsets[lo:]
    l0 = loc[0] // hour * hour
    bins = ((loc - l0) // hour).astype(np.int64)
    nb = int(bins[-1]) + 1
    okp = ~np.isnan(seg)
    cnt = np.bincount(bins[okp], minlength=nb).astype(np.float64)
    tot = np.bincount(bins[okp], weights=seg[okp], minlength=nb)
    with np.errstate(invalid="ignore", divide="ignore"):
        hourly = np.where(cnt > 0, tot / cnt, np.nan)
    ok = ~np.isnan(hourly)
    if ok.mean() < 0.8:
        return None
    idx = np.arange(nb)
    hourly = np.interp(idx, idx[ok], hourly[ok])
    periods = (DAY_S // hour, WEEK_S // hour)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = MSTL(hourly, periods=periods, iterate=1,
                   stl_kwargs={"robust": True, "outer_iter": ROBUST_PASSES}).fit()
    fitted_h = hourly - res.resid
    # the remainder is taken per hour (raw hourly mean, not the cleaned one, minus the fit),
    # then given back to every point in that hour: interpolating the fit to 5-minute points
    # would leave the curvature of steep daily peaks in the remainder
    raw = x[lo:]
    okr = ~np.isnan(raw)
    rc = np.bincount(bins[okr], minlength=nb).astype(np.float64)
    rt = np.bincount(bins[okr], weights=raw[okr], minlength=nb)
    with np.errstate(invalid="ignore", divide="ignore"):
        raw_h = np.where(rc > 0, rt / rc, np.nan)
    resid_h = raw_h - fitted_h
    h_bins = bins[h_off] if h_off < bins.size else nb
    hist_r = resid_h[:h_bins]
    hist_r = hist_r[~np.isnan(hist_r)]
    if hist_r.size < week // f:
        return None
    med = float(np.median(hist_r))
    scale = MAD_K * float(np.median(np.abs(hist_r - med)))
    scale = max(scale, spread_floor, 1e-12)
    z_h = (resid_h - med) / scale
    z = z_h[bins[h_off:]]
    z[np.isnan(raw[h_off:])] = np.nan
    return z


def detect(z: Optional[np.ndarray], *, direction: str, z_open: float, z_hold: float,
           merge_gap: int, min_len: int) -> list[Candidate]:
    """Candidate windows from the remainder z (thresholds already sensitivity-scaled)."""
    if z is None:
        return []
    return score_windows(z, detector="mstl", dirs=directions(direction), z_open=z_open,
                         z_hold=z_hold, merge_gap=merge_gap, min_len=min_len)
