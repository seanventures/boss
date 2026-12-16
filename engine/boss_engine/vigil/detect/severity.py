"""Severity: one 0-100 number per finding (DESIGN 7, research 2.8).

    mag    = min(1, |peak robust z| / 10)                      how statistically strong
    rel    = min(1, |observed - expected| / max(|expected|, floor))   how big, capped at +100%
    dur    = min(1, log1p(minutes / 15) / log1p(1440 / 15))    15 min -> 0, a day -> 1
    agree  = detectors that voted / detectors that ran
    impact = min(1, max(error budget used / 5%, traffic share, 0.5 if user-facing))
    severity = 100 x (0.30 mag + 0.20 rel + 0.15 dur + 0.15 agree + 0.20 impact)

A traffic **drop** counts 1.5x in ``mag`` (drops are the costliest misses). Hard rules set a
floor: traffic stopped, page-level burn and a Grafana Sev2 line are at least 70 (critical);
saturation and a Sev3 line at least 45 (major).
Buckets: 70+ critical, 45-69 major, 25-44 minor, below 25 appendix only.
"""
from __future__ import annotations

import math
from typing import Optional

WEIGHTS = {"mag": 0.30, "rel": 0.20, "dur": 0.15, "agree": 0.15, "impact": 0.20}
#: 4xx (client errors): a statistical finding's severity is scaled by this.
CLIENT_ERROR_WEIGHT = 0.6
HARD_FLOORS = {"drop_to_zero": 70, "burn_rate_page": 70, "saturation_limit": 45,
               "throttling": 45, "threshold_sev2": 70, "threshold_sev3": 45}
USER_FACING_KINDS = frozenset({"traffic", "availability", "errors", "latency"})


def score(*, z: float, observed: float, expected: float, duration_s: int, voted: int,
          applicable: int, kind: str, direction: str, plane: Optional[str] = None,
          budget_consumed: float = 0.0, traffic_share: float = 0.0,
          hard: tuple[str, ...] = (), floor: float = 1e-9) -> int:
    zz = abs(z) if math.isfinite(z) else 0.0
    mag = zz / 10.0
    if kind == "traffic" and direction == "down":
        mag *= 1.5
    mag = min(1.0, mag)
    if math.isfinite(observed) and math.isfinite(expected):
        rel = min(1.0, abs(observed - expected) / max(abs(expected), floor))
    else:
        rel = 0.0
    dur = min(1.0, math.log1p(max(duration_s, 0) / 60.0 / 15.0) / math.log1p(24 * 60 / 15.0))
    agree = min(1.0, voted / applicable) if applicable > 0 else 0.0
    user_facing = plane == "data" or (plane is None and kind in USER_FACING_KINDS)
    impact = min(1.0, max(budget_consumed / 0.05, traffic_share, 0.5 if user_facing else 0.0))
    s = 100.0 * (WEIGHTS["mag"] * mag + WEIGHTS["rel"] * rel + WEIGHTS["dur"] * dur
                 + WEIGHTS["agree"] * agree + WEIGHTS["impact"] * impact)
    for h in hard:
        s = max(s, HARD_FLOORS.get(h, 0))
    return int(max(0, min(100, round(s))))


def bucket(severity: int) -> str:
    if severity >= 70:
        return "critical"
    if severity >= 45:
        return "major"
    if severity >= 25:
        return "minor"
    return "appendix"
