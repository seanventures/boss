"""Count tests: is this many requests (or log lines) plausible at the expected rate?

Counts are tested **as counts**, never with a z-score on the rate. That is what makes quiet
series behave: "50% errors at 3 a.m." with 2 requests is not significant, and a drop from 3 to
0 requests per bucket is not an outage.

How it works, in plain words:

1. The **expected count** per bucket is the same-time-of-week baseline (``baseline_how``),
   converted to events per bucket.
2. Real traffic varies more than a pure Poisson process, so the variance is taken as
   ``phi x expected`` with ``phi`` (overdispersion) estimated from the baseline weeks' own
   spread. With ``phi > 1`` the test uses the **negative binomial** distribution, otherwise
   Poisson.
3. Neighbouring buckets are combined until at least ``min_expected`` (20) events are expected,
   up to one hour, so a quiet series is tested over a fair stretch of time.
4. A combined bucket is flagged when the observed count is below ``ratio`` x expected (0.5) or
   above expected / ``ratio`` (2x), **and** the one-sided tail probability is below ``p_max``
   (1e-4, scaled by sensitivity).
5. **Hard rule, traffic stopped**: the count is exactly zero for ``zero_min_dur_s`` (15 min)
   while the same time yesterday or last week had traffic, and zero is implausible at the
   expected rate. Missing data (NaN) is never zero.
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

from .baseline_how import directions
from .windows import Candidate, merge_runs, runs

RATE_UNITS = frozenset({"1/s", "/s", "rps", "req/s", "reqps", "requests/s", "ops/s", "per_second",
                        "hz", "cps", "events/s", "lines/s", "msg/s", "count/s"})
MAX_COARSEN = 12   # at most one hour of 5-minute buckets
Z_CAP = 40.0


def count_factor(unit: Optional[str], counter: bool, step_s: int) -> float:
    """Multiply values by this to get events per bucket: rates (per second) x step, else 1."""
    if counter or (unit or "").strip().lower() in RATE_UNITS:
        return float(step_s)
    return 1.0


def overdispersion(spread_counts: np.ndarray, lam: np.ndarray) -> float:
    """phi = typical (spread^2 / expected), at least 1 (Poisson)."""
    ok = (lam > 0) & np.isfinite(spread_counts)
    if not ok.any():
        return 1.0
    return float(max(1.0, np.median(spread_counts[ok] ** 2 / lam[ok])))


def tail_p(c: np.ndarray, lam: np.ndarray, phi: float, side: str) -> np.ndarray:
    """One-sided tail probability of count ``c`` at mean ``lam`` (NB with var = phi*lam).

    ``side='down'``: P(X <= c). ``side='up'``: P(X >= c).
    """
    from scipy import stats

    c = np.floor(np.asarray(c, dtype=np.float64) + 1e-9) if side == "down" \
        else np.ceil(np.asarray(c, dtype=np.float64) - 1e-9)
    lam = np.maximum(np.asarray(lam, dtype=np.float64), 1e-9)
    if phi <= 1.0 + 1e-6:
        return stats.poisson.cdf(c, lam) if side == "down" else stats.poisson.sf(c - 1, lam)
    p = 1.0 / phi
    n = lam / (phi - 1.0)
    return stats.nbinom.cdf(c, n, p) if side == "down" else stats.nbinom.sf(c - 1, n, p)


def p_to_z(p) -> np.ndarray:
    from scipy import stats

    return np.minimum(stats.norm.isf(np.clip(p, 1e-300, 1.0)), Z_CAP)


def _blocks(arr: np.ndarray, k: int) -> np.ndarray:
    n = arr.shape[0]
    m = -(-n // k) * k
    pad = np.concatenate([arr, np.full(m - n, np.nan)])
    return pad.reshape(-1, k)


def detect(c: np.ndarray, lam: np.ndarray, *, phi: float, direction: str, ratio: float,
           p_eff: float, min_expected: float, merge_gap: int, min_len: int) -> list[Candidate]:
    """Count-test windows over the report (``c`` observed, ``lam`` expected, per bucket)."""
    n = c.shape[0]
    present = ~np.isnan(c) & ~np.isnan(lam)
    if present.sum() == 0:
        return []
    med_lam = float(np.median(lam[present]))
    if med_lam <= 0:
        return []
    k = int(min(MAX_COARSEN, max(1, math.ceil(min_expected / med_lam))))
    cb = _blocks(np.where(present, c, np.nan), k)
    lb = _blocks(np.where(present, lam, np.nan), k)
    have = np.sum(~np.isnan(cb), axis=1)
    csum = np.nansum(cb, axis=1)
    lsum = np.nansum(lb, axis=1)
    valid = (have >= max(1, k // 2)) & (lsum > 0)
    out: list[Candidate] = []
    for d in directions(direction):
        p = np.ones_like(csum)
        p[valid] = tail_p(csum[valid], lsum[valid], phi, d)
        rel = np.where(valid, csum / np.where(lsum > 0, lsum, 1), 1.0)
        flag = valid & (p < p_eff) & ((rel < ratio) if d == "down" else (rel > 1.0 / ratio))
        if not flag.any():
            continue
        fine = np.repeat(flag, k)[:n] & present
        pfine = np.repeat(p, k)[:n]
        for s, e in merge_runs(runs(fine), merge_gap):
            if e - s + 1 < min_len:
                continue
            seg = pfine[s:e + 1]
            pk = s + int(np.argmin(seg))
            cs, ls = np.nansum(c[s:e + 1]), np.nansum(lam[s:e + 1][present[s:e + 1]])
            pw = float(tail_p(np.array([cs]), np.array([ls]), phi, d)[0]) if ls > 0 else 1.0
            out.append(Candidate(detector="counts", s=s, e=e, direction=d,
                                 score=float(p_to_z(seg.min())), peak=pk, p_value=pw))
    return out


def drop_to_zero(c: np.ndarray, lam: np.ndarray, prior: np.ndarray, *, phi: float,
                 p_eff: float, min_len: int) -> list[Candidate]:
    """Hard rule: traffic stopped (exact zeros while the prior day/week had traffic).

    ``prior`` is, per report bucket, the larger of the count at the same time yesterday and last
    week (NaN when unknown).
    """
    zero = (c == 0) & ~np.isnan(c)
    out: list[Candidate] = []
    for s, e in runs(zero):
        if e - s + 1 < min_len:
            continue
        lam_run = float(np.nansum(lam[s:e + 1]))
        pr = prior[s:e + 1]
        if lam_run <= 0 or np.mean(np.nan_to_num(pr, nan=0.0) > 0) < 0.5:
            continue
        if phi <= 1.0 + 1e-6:
            logp = -lam_run
        else:
            logp = -lam_run * math.log(phi) / (phi - 1.0)
        p0 = math.exp(max(logp, -700.0))
        if p0 >= p_eff:
            continue
        out.append(Candidate(detector="counts", s=s, e=e, direction="down",
                             score=float(p_to_z(np.array([p0]))[0]), peak=s, p_value=p0,
                             hard="drop_to_zero"))
    return out
