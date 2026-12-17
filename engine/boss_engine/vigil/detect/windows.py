"""The ``Finding`` contract, the internal candidate window, and window arithmetic.

A **finding** is one anomaly window on one series: when it started and ended, what was
observed against what was expected, how strong and how unusual it was, which detectors voted,
and a 0-100 severity. Findings are the unit the rest of Vigil (grouping, health, validation,
the report) works with, and they are written to ``findings.jsonl`` as :meth:`Finding.to_dict`.

``Finding.id`` is a stable hash of the series key, the start time and the set of detectors that
voted, so the same input always produces the same ids.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

import numpy as np

from ..series import SeriesKey

FindingKind = Literal["anomaly", "pattern_shift", "leak", "saturation", "peer_outlier",
                      "chronic_burn", "threshold", "spike"]
FINDING_KINDS: tuple[str, ...] = ("anomaly", "pattern_shift", "leak", "saturation", "peer_outlier",
                                  "chronic_burn", "threshold", "spike")
# Kinds that describe a standing condition, not an incident: never grouped into problems and
# never counted as lost availability or anomaly load (they belong under SLO risk and alert
# hygiene in the report).
NOT_INCIDENTS = frozenset({"pattern_shift", "chronic_burn", "spike"})


@dataclass
class Finding:
    id: str                 # stable hash of key+start+detector set
    key: SeriesKey
    kind: Literal["anomaly", "pattern_shift", "leak", "saturation", "peer_outlier",
                  "chronic_burn", "threshold", "spike"]
    direction: Literal["up", "down"]
    start: int; end: int; peak_ts: int     # epoch s  # noqa: E702
    observed: float; expected: float; band_lo: float; band_hi: float  # noqa: E702
    z: float; p_value: float; magnitude_rel: float; duration_s: int  # noqa: E702
    detectors: dict[str, float]            # detector -> score; which voted
    severity: int                          # 0..100
    notes: list[str] = field(default_factory=list)
    # True when the series had fewer baseline weeks than configured (or under 3 days): the
    # finding came from stricter, short-history rules and the report should say so.
    learning_baseline: bool = False
    # True when the window only traces a weekly pattern shift (a reshaped week at a normal
    # level): reported, but not lost traffic or availability and not an incident.
    explained: bool = False
    # Grafana thresholds (``kind`` threshold or spike): which line ("sev2" | "sev3") and its
    # value. ``below_threshold`` marks a statistical finding on a signal with lines that never
    # reached its Sev3 (or Sev2) line: a drift worth knowing, not a breach.
    sev: Optional[str] = None
    line: Optional[float] = None
    below_threshold: bool = False
    # A hard rule fired that is not a Grafana line: a burn-rate page, traffic to zero, a
    # saturation limit or throttling (detect/severity.HARD_FLOORS). Structured, so it survives
    # an episode merge (notes are trimmed there); a planned-maintenance window never folds it.
    hard: bool = False

    def sort_key(self) -> tuple:
        """Most severe first, then earliest, then by series and kind; ids break any tie."""
        return (-self.severity, self.start, self.key.sort_tuple(), self.kind, self.id)

    def to_dict(self) -> dict:
        return {"id": self.id, "key": self.key.to_dict(), "kind": self.kind,
                "direction": self.direction, "start": self.start, "end": self.end,
                "peak_ts": self.peak_ts, "observed": _f(self.observed),
                "expected": _f(self.expected), "band_lo": _f(self.band_lo),
                "band_hi": _f(self.band_hi), "z": _f(self.z), "p_value": _f(self.p_value),
                "magnitude_rel": _f(self.magnitude_rel), "duration_s": self.duration_s,
                "detectors": {k: _f(v) for k, v in sorted(self.detectors.items())},
                "severity": self.severity, "notes": list(self.notes),
                "learning_baseline": self.learning_baseline, "explained": self.explained,
                "sev": self.sev, "line": _f(self.line) if self.line is not None else None,
                "below_threshold": self.below_threshold, "hard": self.hard}

    @classmethod
    def from_dict(cls, d: dict) -> "Finding":
        def g(k):
            v = d.get(k)
            return float("nan") if v is None else float(v)
        return cls(id=d["id"], key=SeriesKey.from_dict(d["key"]), kind=d["kind"],
                   direction=d["direction"], start=int(d["start"]), end=int(d["end"]),
                   peak_ts=int(d["peak_ts"]), observed=g("observed"), expected=g("expected"),
                   band_lo=g("band_lo"), band_hi=g("band_hi"), z=g("z"), p_value=g("p_value"),
                   magnitude_rel=g("magnitude_rel"), duration_s=int(d["duration_s"]),
                   detectors={k: float(v) for k, v in d.get("detectors", {}).items()},
                   severity=int(d["severity"]), notes=list(d.get("notes", [])),
                   learning_baseline=bool(d.get("learning_baseline", False)),
                   explained=bool(d.get("explained", False)), sev=d.get("sev"),
                   line=None if d.get("line") is None else float(d["line"]),
                   below_threshold=bool(d.get("below_threshold", False)),
                   hard=bool(d["hard"]) if "hard" in d else hard_from_notes(d.get("notes")))


def is_hard(rules: Any) -> bool:
    """Do these hard rules include one that is not a Grafana line (``threshold_sev2/3``)?"""
    return any(not str(r).strip().startswith("threshold_") for r in rules or () if str(r).strip())


def hard_from_notes(notes: Any) -> bool:
    """For findings stored before ``hard`` was a field: read their "hard rule: ..." note."""
    for n in notes or ():
        n = str(n)
        if n.startswith("hard rule:") and is_hard(n.split(":", 1)[1].split(",")):
            return True
    return False


def _f(x: float) -> Optional[float]:
    """JSON-safe float: NaN/inf become None; values rounded to 6 significant digits."""
    if x is None or not math.isfinite(x):
        return None
    return float(f"{x:.6g}")


def finding_id(key: SeriesKey, start: int, detectors, kind: str = "anomaly") -> str:
    """Stable 16-hex id from the series key, start time, kind and the detector set."""
    payload = json.dumps({"k": key.to_dict(), "s": int(start), "kind": kind,
                          "d": sorted(detectors)}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def sort_findings(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=Finding.sort_key)


@dataclass
class Candidate:
    """A window one detector proposed, in report-index space (``s``..``e`` inclusive)."""
    detector: str
    s: int
    e: int
    direction: str          # "up" | "down"
    score: float            # z-like strength at the peak (always >= 0)
    peak: int
    p_value: Optional[float] = None   # the detector's own parametric p, when it has one
    hard: Optional[str] = None        # name of the hard rule that fired, if any
    note: Optional[str] = None

    def overlaps(self, other: "Candidate", gap: int = 0) -> bool:
        return self.s <= other.e + gap and other.s <= self.e + gap


# ---------------------------------------------------------------------------------------------
# Window arithmetic shared by detectors
# ---------------------------------------------------------------------------------------------

def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Inclusive (start, end) index pairs of the True runs in a boolean mask."""
    m = np.asarray(mask, dtype=bool)
    if not m.any():
        return []
    d = np.diff(np.concatenate([[0], m.view(np.int8), [0]]))
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1) - 1
    return list(zip(starts.tolist(), ends.tolist()))


def merge_runs(rs: list[tuple[int, int]], gap: int) -> list[tuple[int, int]]:
    """Merge runs separated by at most ``gap`` points (rs sorted by start)."""
    out: list[list[int]] = []
    for s, e in rs:
        if out and s - out[-1][1] - 1 <= gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(a, b) for a, b in out]


def hysteresis(score: np.ndarray, z_open: float, z_hold: float, merge_gap: int,
               min_len: int) -> list[tuple[int, int]]:
    """Turn a directional score into windows with hysteresis.

    In plain words: a window **opens** where the score reaches ``z_open`` and **stays open**
    while it is at least ``z_hold``, extending both ways from the opening point. Windows
    separated by ``merge_gap`` points or fewer are merged, and windows shorter than ``min_len``
    points are dropped. Missing points (NaN) never hold a window open, but a short gap can be
    bridged by the merge.
    """
    sc = np.nan_to_num(np.asarray(score, dtype=np.float64), nan=-np.inf)
    held = runs(sc >= z_hold)
    if not held:
        return []
    opened = [(s, e) for s, e in held if sc[s:e + 1].max() >= z_open]
    merged = merge_runs(opened, merge_gap)
    return [(s, e) for s, e in merged if e - s + 1 >= max(1, min_len)]
