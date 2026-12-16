"""Error detector: binomial test against the normal error rate, plus SLO burn rate.

How it works, in plain words:

1. The signal is the **error ratio** per bucket (errors / requests; a ``%`` unit is divided by
   100). When the request count per bucket (``volume``) is known, the number of errors is
   ``ratio x requests``.
2. The **normal error rate** ``p0`` is the same-time-of-week baseline of the ratio, but never
   below the baseline weeks' overall error rate (many buckets have zero errors, which would
   make any error look infinitely unusual).
3. With volume, each bucket gets a **binomial** z: how many standard deviations the error count
   is above ``requests x p0``, with the variance widened by the overdispersion seen in the
   baseline weeks. Without volume the robust z on the ratio is used instead.
4. Two floors: the rate must rise by at least ``min_pp`` percentage points (0.5) **and** to at
   least ``min_ratio`` x normal (2x). Only increases count.
5. **Burn rate** (Google SRE workbook, multiwindow multi-burn-rate): with an objective ``slo``
   (99.9%), burn = error ratio / (1 - slo). A burn of 14.4 over both the last hour and the last
   5 minutes, or 6 over both 6 hours and 30 minutes, is a **page-level** burn and a hard rule;
   the share of the 30-day error budget a window used feeds its severity.
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from .baseline_how import Baseline, score_windows
from .windows import Candidate, runs

BUDGET_WINDOW_S = 30 * 86400
# (long window s, short window s, burn rate) — page-level rows of the SRE workbook table
PAGE_RULES = ((3600, 300, 14.4), (6 * 3600, 1800, 6.0))


RATIO_UNITS = frozenset({"ratio", "fraction", "percentunit", "0-1", "%", "percent", "pct"})


def is_ratio(unit: Optional[str], values: Optional[np.ndarray] = None,
             volume: Optional[np.ndarray] = None) -> bool:
    """Is this error signal a share of requests (errors / total), so an error budget applies?

    Yes for a ratio or percent unit. Any other unit (reqps, ops, /s, short) is a count: no,
    even when request volume is attached to it. With no unit, request volume or values that
    never leave 0-1 mean a ratio."""
    u = (unit or "").strip().lower()
    if u in RATIO_UNITS:
        return True
    if u:                       # reqps, ops, /s, short...: a count, whatever volume rides along
        return False
    if volume is not None or values is None:
        return True
    v = values[np.isfinite(values)]
    return bool(v.size) and float(v.min()) >= 0.0 and float(v.max()) <= 1.0


def to_ratio(v: np.ndarray, unit: Optional[str]) -> np.ndarray:
    u = (unit or "").strip().lower()
    return v / 100.0 if u in ("%", "percent", "pct") else v


def overall_rate(ratio_hist: np.ndarray, vol_hist: Optional[np.ndarray]) -> float:
    ok = ~np.isnan(ratio_hist)
    if vol_hist is not None:
        ok &= ~np.isnan(vol_hist)
        n = float(np.sum(vol_hist[ok]))
        return float(np.sum(ratio_hist[ok] * vol_hist[ok]) / n) if n > 0 else float("nan")
    return float(np.mean(ratio_hist[ok])) if ok.any() else float("nan")


def binomial_z(ratio: np.ndarray, vol: np.ndarray, p0: np.ndarray, phi: float) -> np.ndarray:
    """z of the error count against ``vol x p0`` with variance ``phi x n p0 (1 - p0)``."""
    e = ratio * vol
    mu = vol * p0
    var = phi * vol * p0 * (1 - p0)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(var > 0, (e - mu) / np.sqrt(var), np.nan)


def estimate_phi(z_hist: np.ndarray) -> float:
    """Overdispersion from history: median(z^2) / 0.455 (the chi-square(1) median), >= 1."""
    z = z_hist[np.isfinite(z_hist)]
    if z.size < 50:
        return 1.0
    return float(max(1.0, np.median(z * z) / 0.455))


def floor_ok(ratio: np.ndarray, p0: np.ndarray, *, min_pp: float, min_ratio: float) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        return (ratio - p0 >= min_pp / 100.0) & (ratio >= min_ratio * p0)


def detect(z: np.ndarray, ratio: np.ndarray, p0: np.ndarray, *, min_pp: float,
           min_ratio: float, z_open: float, z_hold: float, merge_gap: int,
           min_len: int) -> list[Candidate]:
    """Upward error windows from a z (binomial or robust), counting only floored points."""
    ok = floor_ok(ratio, p0, min_pp=min_pp, min_ratio=min_ratio)
    zz = np.where(ok, z, np.minimum(z, 0.0))
    return score_windows(zz, detector="errors", dirs=["up"], z_open=z_open, z_hold=z_hold,
                         merge_gap=merge_gap, min_len=min_len)


def expected_ratio(bl: Baseline, base_rate: float) -> np.ndarray:
    b = np.nan_to_num(bl.b, nan=base_rate if np.isfinite(base_rate) else 0.0)
    return np.maximum(b, base_rate if np.isfinite(base_rate) else 0.0)


def _rolling_mean(x: np.ndarray, w: int) -> np.ndarray:
    """Trailing mean over ``w`` points ignoring NaN (NaN when the window is empty)."""
    v = np.nan_to_num(x, nan=0.0)
    m = (~np.isnan(x)).astype(np.float64)
    cs = np.concatenate([[0.0], np.cumsum(v)])
    cm = np.concatenate([[0.0], np.cumsum(m)])
    idx = np.arange(1, x.shape[0] + 1)
    lo = np.maximum(idx - w, 0)
    s, c = cs[idx] - cs[lo], cm[idx] - cm[lo]
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(c > 0, s / c, np.nan)


def page_mask(ratio_full: np.ndarray, step_s: int, slo: float) -> np.ndarray:
    """Boolean per bucket over the whole series: a page-level multiwindow burn is on."""
    budget = 1.0 - slo
    burn = ratio_full / budget
    out = np.zeros(ratio_full.shape[0], dtype=bool)
    for long_s, short_s, rate in PAGE_RULES:
        lw, sw = max(1, long_s // step_s), max(1, short_s // step_s)
        cond = (_rolling_mean(burn, lw) >= rate) & (_rolling_mean(burn, sw) >= rate)
        out |= np.nan_to_num(cond, nan=False).astype(bool)
    return out


def burn_rate_page(ratio_full: np.ndarray, n_hist: int, step_s: int, slo: float) -> np.ndarray:
    """Boolean per report bucket: a page-level multiwindow burn is in progress."""
    return page_mask(ratio_full, step_s, slo)[n_hist:]


CHRONIC_RISE = 2.0          # report share of time burning, against the median baseline week
CHRONIC_INTENSITY = 1.25    # report burn rate while burning, against the median baseline week
CHRONIC_STEP = 1.1          # no week may burn harder than 1.1x the week before


def chronic_burn(ratio_full: np.ndarray, n_hist: int, step_s: int,
                 slo: float) -> tuple[Optional[str], str]:
    """Classify a page-level burn in the report: ``("chronic", why)``, ``("worsening", why)``
    or ``(None, "")`` (new: the baseline weeks did not burn).

    Chronic means all of:

    (a) every full baseline week burned at page level too, and the report burns hard (its mean
        burn rate while burning) no more than ``CHRONIC_INTENSITY`` (1.25x) the median week;
    (b) there is no rising trend: no week, the report included, burned harder than
        ``CHRONIC_STEP`` (1.1x) the week before;
    (c) the report burns for no more than ``CHRONIC_RISE`` (2x) the median week's share of time.

    A standing burn belongs under SLO risk and alert hygiene, not among new incidents; a burn
    that was there before but is getting worse is an incident ("worsening").
    """
    week = 7 * 86400 // step_s
    n_weeks = n_hist // week
    if n_weeks < 1:
        return None, ""
    mask = page_mask(ratio_full, step_s, slo)
    burn = ratio_full / (1.0 - slo)
    shares, rates = [], []
    for k in range(n_weeks, 0, -1):            # oldest first
        sl = slice(n_hist - k * week, n_hist - (k - 1) * week)
        m = mask[sl]
        shares.append(float(np.mean(m)))
        rates.append(float(np.nanmean(burn[sl][m])) if m.any() else 0.0)
    rm = mask[n_hist:]
    if not rm.any():
        return None, ""
    rep_share = float(np.mean(rm))
    rep_rate = float(np.nanmean(burn[n_hist:][rm]))
    if min(shares) <= 0:
        return None, ""
    med_share, med_rate = float(np.median(shares)), float(np.median(rates))
    seq = rates + [rep_rate]
    steps = [b / a for a, b in zip(seq, seq[1:]) if a > 0]
    worse = []
    if rep_rate > CHRONIC_INTENSITY * med_rate:
        worse.append(f"burning {rep_rate:.0f}x while burning, {rep_rate / med_rate:.2f}x the "
                     "usual week")
    if any(r > CHRONIC_STEP for r in steps):
        worse.append("burn worsening week over week (" +
                     " -> ".join(f"{r:.0f}x" for r in seq) + ")")
    if rep_share > CHRONIC_RISE * med_share:
        worse.append(f"burning {rep_share:.0%} of the time, {rep_share / med_share:.1f}x the "
                     "usual week")
    if worse:
        return "worsening", "; ".join(worse)
    return "chronic", (f"chronic burn: page-level burn {rep_share:.0%} of the period at "
                       f"{rep_rate:.0f}x, and {min(shares):.0%}-{max(shares):.0%} of each of the "
                       f"{n_weeks} baseline weeks at about {med_rate:.0f}x")


def burn_windows(page: np.ndarray, ratio: np.ndarray, merge_gap: int) -> list[Candidate]:
    """Hard-rule candidates for page-level burn."""
    from .windows import merge_runs

    out = []
    for s, e in merge_runs(runs(page), merge_gap):
        seg = np.nan_to_num(ratio[s:e + 1], nan=-1.0)
        pk = s + int(np.argmax(seg))
        out.append(Candidate(detector="errors", s=s, e=e, direction="up", score=6.0, peak=pk,
                             hard="burn_rate_page"))
    return out


def budget_consumed(ratio: np.ndarray, vol: Optional[np.ndarray], s: int, e: int, step_s: int,
                    slo: float) -> float:
    """Share of the 30-day error budget the window [s, e] used."""
    budget = 1.0 - slo
    if vol is None:
        bad = float(np.nansum(ratio[s:e + 1]))
        total = BUDGET_WINDOW_S / step_s
    else:
        bad = float(np.nansum(ratio[s:e + 1] * vol[s:e + 1]))
        mean_n = float(np.nanmean(vol)) if np.any(~np.isnan(vol)) else 0.0
        total = mean_n * BUDGET_WINDOW_S / step_s
    if total <= 0:
        return 0.0
    return bad / (budget * total)
