"""Primary detector: the same time of week in previous weeks (hour-of-week robust baseline).

How it works, in plain words:

1. For every 5-minute point in the report, look up the **same time of week** in each of the
   previous ``weeks`` weeks (default 4), plus the slot just before and after it.
2. The **expected value** is the median of those weeks' values at that time. A median across
   weeks shrugs off one bad or holiday week.
3. The **normal spread** is 1.4826 x the median absolute deviation (MAD) of those values; 1.4826
   makes it comparable to a standard deviation. The spread is floored at
   ``spread_floor_rel`` of the expected value, at ``abs_floor``, and at a quarter of the
   series' typical spread, so a very flat series does not alarm on noise.
4. The baseline weeks are smoothed with a rolling median (``smooth_s``, 15 minutes) first.
5. A steady week-over-week growth seen in the baseline weeks themselves is projected forward,
   so a growing service is not reported as "elevated all week".
6. Each point gets a **robust z** = (observed - expected) / spread. A window **opens** at
   ``z_open`` (4) and **stays open** at ``z_hold`` (2); windows closer than ``merge_gap_s``
   merge and windows shorter than ``min_dur_s`` are dropped (see ``windows.hysteresis``).

With fewer than two baseline weeks the detector falls back to the same time of **day** over
the previous days, with thresholds 25% stricter.

For calibration (``fdr.py``) the same computation is replayed on the baseline weeks, each week
scored against the others (leave one week out), giving the series' own null distribution.
"""
from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from typing import Optional

import numpy as np

from .windows import Candidate, hysteresis

WEEK_S = 7 * 86400
DAY_S = 86400
MAD_K = 1.4826


def nanmedian_rows(a: np.ndarray) -> np.ndarray:
    """Row-wise median ignoring NaN, vectorised (NaN where a row has no value)."""
    if a.ndim != 2 or a.shape[1] == 0:
        return np.full(a.shape[0], np.nan)
    srt = np.sort(a, axis=1)  # NaN sorts last
    cnt = np.sum(~np.isnan(a), axis=1)
    lo = np.clip((cnt - 1) // 2, 0, a.shape[1] - 1)
    hi = np.clip(cnt // 2, 0, a.shape[1] - 1)
    r = np.arange(a.shape[0])
    med = 0.5 * (srt[r, lo] + srt[r, hi])
    med[cnt == 0] = np.nan
    return med


def rolling_median(x: np.ndarray, w: int) -> np.ndarray:
    """Centered rolling median over ``w`` points (odd), ignoring NaN; edges use what exists."""
    if w <= 1:
        return x.copy()
    if w % 2 == 0:
        w += 1
    h = w // 2
    pad = np.concatenate([np.full(h, np.nan), x, np.full(h, np.nan)])
    win = np.lib.stride_tricks.sliding_window_view(pad, w)
    out = nanmedian_rows(win)
    out[np.isnan(x)] = np.nan
    return out


def _quiet_nanmedian(a) -> float:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return float(np.nanmedian(a)) if np.size(a) else float("nan")


@dataclass
class Baseline:
    """The expected value, normal spread and robust z for the report period."""
    b: np.ndarray              # expected, report length (in the transformed space)
    spread: np.ndarray         # floored spread, report length
    z: np.ndarray              # robust z, report length (NaN where unknown)
    null_z: Optional[np.ndarray]  # leave-one-week-out z over the history (calibration)
    null_b: Optional[np.ndarray]  # leave-one-week-out expected over the history
    mode: str                  # "weekly" | "daily" | "none"
    weeks_used: int
    growth: float
    strict: float              # threshold multiplier (1.25 when falling back to daily)


def _ref_matrix(src: np.ndarray, gi: np.ndarray, period: int, ks, offsets,
                lo: int, hi: int) -> np.ndarray:
    """Values of ``src`` at ``gi + k*period + o`` (NaN outside ``[lo, hi)``)."""
    cols = []
    for k in ks:
        for o in offsets:
            ref = gi + k * period + o
            ok = (ref >= lo) & (ref < hi)
            col = np.full(gi.shape, np.nan)
            col[ok] = src[ref[ok]]
            cols.append(col)
    return np.stack(cols, axis=1) if cols else np.zeros((gi.size, 0))


def _growth(xs: np.ndarray, n_hist: int, period: int, weeks: int) -> float:
    """Week-over-week growth seen in the baseline weeks, projected to the report period.

    Returns 1.0 unless every baseline week is present and each week moved the same way by about
    the same amount (within half the average step), adding up to more than 5%; capped to
    [0.5, 2].
    """
    if n_hist < period * weeks or weeks < 3:
        return 1.0
    meds = []
    for j in range(weeks, 0, -1):  # oldest first
        seg = xs[n_hist - j * period:n_hist - (j - 1) * period]
        if np.mean(~np.isnan(seg)) < 0.8:
            return 1.0
        meds.append(_quiet_nanmedian(seg))
    meds = np.asarray(meds)
    if np.any(meds <= 0):
        return 1.0
    steps = np.diff(np.log(meds))
    per_week = float(np.log(meds[-1] / meds[0]) / (weeks - 1))
    # steady: every week moved the same way by roughly the same amount (a single holiday or
    # incident week breaks this and leaves the baseline alone)
    if abs(per_week) < 0.01 or np.any(np.abs(steps - per_week) > 0.5 * abs(per_week)):
        return 1.0
    g = math.exp(per_week * (weeks + 1) / 2.0)
    if abs(math.log(g)) <= 0.05:
        return 1.0
    return float(min(max(g, 0.5), 2.0))


def seasonal_baseline(x: np.ndarray, n_hist: int, step_s: int, *, weeks: int = 4,
                      smooth_s: float = 900, spread_floor_rel: float = 0.05,
                      abs_floor: float = 0.0, log_space: bool = False, use_growth: bool = True,
                      with_null: bool = True, neighbours: int = 1) -> Baseline:
    """Compute the expected value, spread and robust z for ``x[n_hist:]`` (see module doc).

    ``x`` is the joined series (history then report). In ``log_space`` the relative spread
    floor becomes ``log(1 + spread_floor_rel)`` and growth is not applied.
    """
    x = np.asarray(x, dtype=np.float64)
    n = x.shape[0]
    r_len = n - n_hist
    w = max(1, int(round(smooth_s / step_s)))
    xs = rolling_median(x, w) if w > 1 else x
    week = WEEK_S // step_s
    day = DAY_S // step_s
    hist_weeks = n_hist // week
    if hist_weeks >= 2:
        mode, period, kmax, strict = "weekly", week, int(weeks), 1.0
    elif n >= 3 * day:
        mode, period, kmax, strict = "daily", day, 7, 1.25
    else:
        nan = np.full(r_len, np.nan)
        return Baseline(nan, nan.copy(), nan.copy(), None, None, "none", 0, 1.0, 1.25)
    offs = range(-neighbours, neighbours + 1)
    gi = n_hist + np.arange(r_len)
    centre = _ref_matrix(xs, gi, period, [-k for k in range(1, kmax + 1)], [0], 0, n)
    full = _ref_matrix(xs, gi, period, [-k for k in range(1, kmax + 1)], offs, 0, n)
    enough = np.sum(~np.isnan(centre), axis=1) >= 2
    b = nanmedian_rows(centre)
    spread = MAD_K * nanmedian_rows(np.abs(full - b[:, None]))
    b[~enough] = np.nan
    g = 1.0
    if use_growth and not log_space and mode == "weekly" and np.nanmin(x[:n_hist], initial=0) >= 0:
        g = _growth(xs, n_hist, period, min(int(weeks), hist_weeks))
        b = b * g
        spread = spread * g

    null_z = null_b = None
    null_spread = None
    if with_null and mode == "weekly" and n_hist >= 2 * week:
        hi = np.arange(n_hist)
        ks = [k for k in range(-hist_weeks, hist_weeks + 1) if k != 0]
        nc = _ref_matrix(xs, hi, period, ks, [0], 0, n_hist)
        nf = _ref_matrix(xs, hi, period, ks, offs, 0, n_hist)
        nb = nanmedian_rows(nc)
        nb[np.sum(~np.isnan(nc), axis=1) < 2] = np.nan
        null_spread = MAD_K * nanmedian_rows(np.abs(nf - nb[:, None]))
        null_b = nb

    typical = _quiet_nanmedian(spread if null_spread is None
                               else np.concatenate([spread, null_spread]))
    rel_floor = math.log1p(spread_floor_rel) if log_space else None

    def floor(bb, ss):
        rf = rel_floor if rel_floor is not None else spread_floor_rel * np.abs(bb)
        f = np.fmax(ss, rf)
        f = np.fmax(f, abs_floor)
        if math.isfinite(typical):
            f = np.fmax(f, 0.25 * typical)
        return np.where(f > 0, f, np.nan)

    spread_f = floor(b, spread)
    z = (x[n_hist:] - b) / spread_f
    if null_b is not None:
        null_z = (x[:n_hist] - null_b) / floor(null_b, null_spread)
    used = int(min(kmax, hist_weeks)) if mode == "weekly" else int(min(kmax, n_hist // period))
    return Baseline(b=b, spread=spread_f, z=z, null_z=null_z, null_b=null_b, mode=mode,
                    weeks_used=used, growth=g, strict=strict)


def directions(direction: str) -> list[str]:
    """Which ways to look: up_bad -> up, down_bad -> down, both -> both."""
    return {"up_bad": ["up"], "down_bad": ["down"]}.get(direction, ["up", "down"])


def score_windows(z: np.ndarray, *, detector: str, dirs, z_open: float, z_hold: float,
                  merge_gap: int, min_len: int) -> list[Candidate]:
    """Windows from a z series in the given directions, as candidates."""
    out: list[Candidate] = []
    for d in dirs:
        sc = z if d == "up" else -z
        for s, e in hysteresis(sc, z_open, z_hold, merge_gap, min_len):
            seg = np.nan_to_num(sc[s:e + 1], nan=-np.inf)
            pk = s + int(np.argmax(seg))
            out.append(Candidate(detector=detector, s=s, e=e, direction=d,
                                 score=float(sc[pk]), peak=pk))
    return out


def detect(bl: Baseline, *, direction: str, z_open: float, z_hold: float, merge_gap: int,
           min_len: int, detector: str = "baseline_how") -> list[Candidate]:
    """Candidate windows from a computed baseline (thresholds already sensitivity-scaled)."""
    if bl.mode == "none":
        return []
    return score_windows(bl.z, detector=detector, dirs=directions(direction),
                         z_open=z_open * bl.strict, z_hold=z_hold * bl.strict,
                         merge_gap=merge_gap, min_len=min_len)
