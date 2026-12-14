"""Grafana thresholds: the team's own Sev2/Sev3 lines as a hard rule (DESIGN-team-packs §6, §7).

How it works, in plain words:

1. A signal imported from a dashboard can carry the lines its panel draws (or its alert rule
   fires on): a **Sev2** line, a **Sev3** line, and which way is bad (``up``: higher is bad).
2. A point is **past the line** when it is beyond the Sev3 line (or the Sev2 line when there is
   no Sev3). Missing points are never past it.
3. **Persistence** (§7): a breach counts only where at least **N of M consecutive points** are
   past the line, N and M from the noise profile (balanced: 3 of 4 five-minute points, about
   15 minutes). An alert rule's ``for:`` replaces it: the line must hold for that long.
4. A breach is a **hard rule**: it does not need the statistical detectors to agree. Its
   severity starts at critical when it reached the Sev2 line, major for Sev3.
5. **Spike filter**: a short excursion that does not meet persistence is recorded if its peak passes the
   Sev2 line by the Sev3-to-Sev2 gap again (twice the line, or half of it when lower is bad,
   when there is no Sev3); then it is reported as a ``spike``, shown but never an incident.

The statistical detectors keep running beside it, so a slow drift that never reaches the line
is still found; it is marked "below threshold".
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

import numpy as np

from .windows import Candidate, merge_runs, runs


def persistent(past: np.ndarray, n: int, m: int) -> np.ndarray:
    """Points that are past the line and lie in some run of ``m`` consecutive points of which
    at least ``n`` are past it (NaN/False never count)."""
    p = np.asarray(past, dtype=bool)
    L = p.shape[0]
    n, m = max(1, int(n)), max(1, int(m))
    if L == 0:
        return p
    if m > L:
        m = L
    c = np.concatenate([[0], np.cumsum(p.astype(np.int64))])
    starts = np.flatnonzero(c[m:] - c[:L - m + 1] >= n)          # window [s, s+m) qualifies
    cover = np.zeros(L + 1, dtype=np.int64)
    np.add.at(cover, starts, 1)
    np.add.at(cover, starts + m, -1)
    return (np.cumsum(cover)[:L] > 0) & p


def has_persistence(past: np.ndarray, n: int, m: int) -> bool:
    return bool(persistent(past, n, m).any())


@dataclass
class Lines:
    sev2: Optional[float]
    sev3: Optional[float]
    direction: str              # "up" | "down"

    def past(self, x: np.ndarray, line: Optional[float]) -> np.ndarray:
        if line is None:
            return np.zeros(x.shape, dtype=bool)
        xx = np.nan_to_num(x, nan=-np.inf if self.direction == "up" else np.inf)
        return xx >= line if self.direction == "up" else xx <= line

    @property
    def first(self) -> Optional[float]:
        return self.sev3 if self.sev3 is not None else self.sev2

    def extreme(self) -> Optional[float]:
        """The spike filter's bar: past the Sev2 line by the Sev3-to-Sev2 gap again,
        ``sev2 + (sev2 - sev3)``, which works the same way up and down (99.9% / 99% availability
        gives 98%; 0.5 s / 1 s latency gives 1.5 s). Without a Sev3 line: twice the line (half
        of it when lower is bad)."""
        if self.sev2 is not None and self.sev3 is not None and self.sev2 != self.sev3:
            return self.sev2 + (self.sev2 - self.sev3)
        ref = self.sev2 if self.sev2 is not None else self.sev3
        if ref is None:
            return None
        return ref * 2.0 if self.direction == "up" else ref / 2.0


def detect(x: np.ndarray, lines: Lines, *, n: int, m: int, merge_gap: int,
           persistence_pts: Optional[int] = None) -> tuple[list[Candidate], list[Candidate]]:
    """Threshold breaches and extreme spikes over the report values ``x`` (signal units).

    Returns ``(breaches, spikes)``. A breach candidate has ``hard`` = ``threshold_sev2`` or
    ``threshold_sev3`` and its note names the line; a spike has ``note`` = "spike".
    """
    first = lines.first
    if first is None:
        return [], []
    if persistence_pts is not None:          # an alert's for: the line must hold this long
        n = m = max(1, int(persistence_pts))
    past = lines.past(x, first)
    keep = persistent(past, n, m)
    up = lines.direction == "up"
    breaches: list[Candidate] = []
    for s, e in merge_runs(runs(keep), max(merge_gap, m - n)):
        seg = x[s:e + 1]
        okv = np.where(np.isfinite(seg), seg, -np.inf if up else np.inf)
        pk = s + int(np.argmax(okv) if up else np.argmin(okv))
        past2 = lines.past(seg, lines.sev2)
        sev2 = lines.sev2 is not None and has_persistence(past2, n, m)
        sev, line = ("sev2", lines.sev2) if sev2 else ("sev3", lines.sev3)
        if line is None:
            sev, line = "sev2", lines.sev2
        breaches.append(Candidate(detector="threshold", s=s, e=e, direction=lines.direction,
                                  score=_score(x[pk], line), peak=pk, hard=f"threshold_{sev}",
                                  note=f"{sev}:{line!r}"))
    spikes: list[Candidate] = []
    bar = lines.extreme()
    for s, e in runs(past & ~keep):
        if bar is None:
            continue
        segment = x[s:e + 1]
        peak = s + int(np.argmax(segment) if up else np.argmin(segment))
        v = float(x[peak])
        if (up and v >= bar) or (not up and v <= bar):
            spikes.append(Candidate(detector="threshold", s=s, e=e, direction=lines.direction,
                                    score=_score(v, lines.sev2 if lines.sev2 is not None else first), peak=peak,
                                    note="spike"))
    return breaches, spikes


def _score(v: float, line: Optional[float]) -> float:
    """A bounded strength for the vote table: 4 at the line, more the further past it."""
    if line is None or not math.isfinite(v) or line == 0:
        return 4.0
    return float(min(10.0, 4.0 + 6.0 * min(1.0, abs(v - line) / abs(line))))


def parse_note(note: Optional[str]) -> tuple[Optional[str], Optional[float]]:
    if not note or ":" not in note:
        return None, None
    sev, val = note.split(":", 1)
    try:
        return sev, float(val)
    except ValueError:
        return sev, None
