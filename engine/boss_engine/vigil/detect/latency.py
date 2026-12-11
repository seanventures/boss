"""Latency detector: the same-time-of-week baseline on a log scale, upward only, with floors.

How it works, in plain words:

1. Latency is skewed (a slow request can be 10x a normal one, never -10x), so it is compared
   on a **log scale**: a z of 4 means "unusually many times slower", not "unusually many
   milliseconds slower".
2. Only **slower** counts. Faster is never an anomaly here.
3. Two floors kill trivial findings such as "p99 went from 2 ms to 4 ms": the latency must be
   at least ``min_rel`` (20%) above normal **and** at least ``abs_floor_ms`` (25 ms; 50 ms for
   p99 and above) above normal.
4. Buckets with too few requests are ignored, because a percentile of a handful of requests is
   noise: at least ``min_volume_p95`` (50) for p95 and ``min_volume_p99`` (200) for p99, or the
   signal's own ``min_volume``. This needs the request count per bucket (``volume``).
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from .baseline_how import Baseline, score_windows
from .windows import Candidate

_TO_MS = {"s": 1000.0, "sec": 1000.0, "seconds": 1000.0, "ms": 1.0, "milliseconds": 1.0,
          "us": 0.001, "µs": 0.001, "microseconds": 0.001, "ns": 1e-6}
TINY = 1e-9


def ms_factor(unit: Optional[str]) -> float:
    """Multiply values by this to get milliseconds (unknown units are taken as ms)."""
    return _TO_MS.get((unit or "ms").strip().lower(), 1.0)


def min_volume(quantile: Optional[float], own: Optional[float], p95: float, p99: float) -> float:
    if own is not None:
        return float(own)
    if quantile is not None and quantile >= 0.99:
        return p99
    if quantile is not None and quantile >= 0.9:
        return p95
    return 0.0


def transform(v: np.ndarray, volume: Optional[np.ndarray], min_vol: float) -> np.ndarray:
    """log(latency), NaN where latency is missing/non-positive or volume is below ``min_vol``."""
    x = np.where(v > 0, v, np.nan)
    if volume is not None and min_vol > 0:
        x = np.where(np.nan_to_num(volume, nan=0.0) >= min_vol, x, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.log(np.maximum(x, TINY))


def floor_ok(observed: np.ndarray, expected: np.ndarray, *, unit: Optional[str],
             quantile: Optional[float], min_rel: float, abs_floor_ms: float) -> np.ndarray:
    """Pointwise: is the rise both relatively and absolutely large enough to matter?"""
    floor_abs = abs_floor_ms * (2.0 if quantile is not None and quantile >= 0.99 else 1.0)
    f = ms_factor(unit)
    with np.errstate(invalid="ignore", divide="ignore"):
        rel = observed / expected - 1.0
        absd = (observed - expected) * f
    return (rel >= min_rel) & (absd >= floor_abs)


def detect(bl: Baseline, observed: np.ndarray, *, unit: Optional[str], quantile: Optional[float],
           min_rel: float, abs_floor_ms: float, z_open: float, z_hold: float, merge_gap: int,
           min_len: int) -> list[Candidate]:
    """Upward windows on the log-scale z, counting only points that pass both floors.

    ``observed`` is the report period in original units; ``bl`` was computed on the log values.
    """
    if bl.mode == "none":
        return []
    expected = np.exp(bl.b)
    ok = floor_ok(observed, expected, unit=unit, quantile=quantile, min_rel=min_rel,
                  abs_floor_ms=abs_floor_ms)
    z = np.where(ok, bl.z, np.minimum(bl.z, 0.0))
    return score_windows(z, detector="latency", dirs=["up"], z_open=z_open * bl.strict,
                         z_hold=z_hold * bl.strict, merge_gap=merge_gap, min_len=min_len)
