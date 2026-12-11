"""Peer comparison: each region against the other regions in its group at the same moment.

How it works, in plain words: a bad regional deploy can make eu-west-3 three times worse than
the other EU regions while eu-west-3's own history looks normal (because it is compared with
itself). So for every region group and every timestamp:

1. Take each region's **deviation from its own expectation** (its same-time-of-week baseline,
   in its own local time): a ratio for volumes and gauges (observed / expected - 1), a log
   ratio for latency, and a difference for error and success ratios. Regions of different
   size, in different timezones, or with different daily shapes all become comparable: a
   healthy region sits near 0 whatever its size or local hour.
2. Take the **median deviation across regions** and the spread across regions (1.4826 x MAD),
   floored at a quarter of its typical value, at a minimum per scale (5% for volumes and
   latency, 0.125 percentage points for ratios), and at the region's own usual wobble around
   its expectation over the period (a region whose days routinely run 10% off its baseline is
   not an outlier for doing so again).
3. A region's **peer z** is its distance from the median in spreads. A window opens at ``z``
   (4, scaled by sensitivity), stays open at half that, and must last the minimum duration.
   With only 3 regions present the threshold is 1.5x higher, with 4 it is 1.25x higher: the
   spread of so few is itself uncertain.
4. Days when **every** region moves together (a holiday, a global event) move the median, not
   the peer z, so they are not peer outliers.

Groups need ``min_peers`` (3) regions with data. A region in several groups is judged in each;
the strongest result is kept. Findings are ``peer_outlier``.

The fan-in works from slim per-region summaries (:class:`PeerSummary`: the report-period
timestamps, observed and expected values), which each region shard writes. It never needs the
raw baseline weeks, so memory is about 48 KB per series-week at 5-minute steps.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from ..series import SeriesKey, SignalMeta
from .baseline_how import MAD_K, directions, nanmedian_rows, score_windows
from .windows import Candidate

RATIO_KINDS = frozenset({"errors", "availability"})
SCALE_FLOORS = {"relative": 0.05, "log": 0.0488, "ratio": 0.00125}
SMALL_GROUP = {3: 1.5, 4: 1.25}


@dataclass
class PeerSummary:
    """What a region shard hands to the fan-in for one series (report period only)."""
    key: SeriesKey
    meta: SignalMeta
    step_s: int
    t: np.ndarray            # int64 report timestamps
    observed: np.ndarray     # report values (error kinds as ratios)
    expected: np.ndarray     # the series' own seasonal expectation, same units

    @property
    def scale(self) -> str:
        if self.meta.kind == "latency":
            return "log"
        if self.meta.kind in RATIO_KINDS:
            return "ratio"
        return "relative"

    def deviation(self) -> np.ndarray:
        o, e = self.observed, self.expected
        with np.errstate(invalid="ignore", divide="ignore"):
            if self.scale == "log":
                return np.log(np.where(o > 0, o, np.nan)) - np.log(np.where(e > 0, e, np.nan))
            if self.scale == "ratio":
                return o - e
            return np.where(np.abs(e) > 0, o / e - 1.0, np.nan)

    def to_dict(self) -> dict:
        return {"key": self.key.to_dict(), "meta": self.meta.to_dict(), "step_s": self.step_s,
                "t": self.t.tolist(), "observed": _nan_list(self.observed),
                "expected": _nan_list(self.expected)}

    @classmethod
    def from_dict(cls, d: dict) -> "PeerSummary":
        def arr(k):
            return np.array([np.nan if v is None else v for v in d[k]], dtype=float)
        return cls(key=SeriesKey.from_dict(d["key"]), meta=SignalMeta.from_dict(d["meta"]),
                   step_s=int(d["step_s"]), t=np.asarray(d["t"], dtype=np.int64),
                   observed=arr("observed"), expected=arr("expected"))


def _nan_list(a: np.ndarray) -> list:
    return [None if not np.isfinite(v) else float(v) for v in a.tolist()]


@dataclass
class PeerResult:
    item: PeerSummary
    group: str
    candidate: Candidate
    z_report: np.ndarray       # peer z over the report (on the item's grid)
    null_z: np.ndarray         # the other members' peer z in this group (calibration)
    peer_dev: np.ndarray       # median deviation across peers over the item's report
    n_peers: int

    def expected_at(self, i: int) -> float:
        """What the item would be at report index ``i`` if it behaved like its peers."""
        e, m = float(self.item.expected[i]), float(self.peer_dev[i])
        sc = self.item.scale
        if sc == "log":
            return float(e * np.exp(m))
        if sc == "ratio":
            return e + m
        return e * (1.0 + m)


def _family(key: SeriesKey) -> tuple:
    return (key.signal, key.service or "", key.labels)


def detect(items: Sequence[PeerSummary], groups: Mapping[str, Sequence[str]], *, z_open: float,
           min_peers: int, merge_gap: int, min_len: int) -> list[PeerResult]:
    """Peer outliers across regions. ``z_open`` is already sensitivity-scaled."""
    fams: dict[tuple, list[PeerSummary]] = {}
    for it in items:
        if it.key.region is not None:
            fams.setdefault(_family(it.key), []).append(it)
    best: dict[tuple, PeerResult] = {}
    need = max(3, int(min_peers))
    for fam in sorted(fams):
        members = fams[fam]
        step = members[0].step_s
        members = [m for m in members if m.step_s == step and len(m.t)]
        for gname in sorted(groups):
            regions = set(groups[gname])
            mem = sorted([m for m in members if m.key.region in regions],
                         key=lambda m: m.key.region or "")
            if len(mem) < need:
                continue
            t0 = min(int(m.t[0]) for m in mem)
            t1 = max(int(m.t[-1]) for m in mem) + step
            n = (t1 - t0) // step
            mat = np.full((len(mem), n), np.nan)
            for i, m in enumerate(mem):
                mat[i, (m.t - t0) // step] = m.deviation()
            present = np.sum(~np.isnan(mat), axis=0)
            med = nanmedian_rows(mat.T)
            spread = MAD_K * nanmedian_rows(np.abs(mat - med[None, :]).T)
            with np.errstate(all="ignore"):
                typical = float(np.nanmedian(spread)) if np.any(~np.isnan(spread)) else 0.0
            floor = max(SCALE_FLOORS[mem[0].scale], 0.25 * typical)
            spread = np.fmax(spread, floor)
            # each region's own normal wobble around its expectation (a region whose days
            # routinely run 10% off its baseline is not an outlier for doing so again)
            own = np.array([MAD_K * float(np.nanmedian(np.abs(r - np.nanmedian(r))))
                            if np.any(~np.isnan(r)) else 0.0 for r in mat])
            denom = np.fmax(spread[None, :], np.nan_to_num(own, nan=0.0)[:, None])
            z = (mat - med[None, :]) / denom
            mult = np.ones(n)
            for k, f in SMALL_GROUP.items():
                mult[present == k] = f
            z = z / mult[None, :]
            z[:, present < need] = np.nan
            for i, m in enumerate(mem):
                others = np.delete(z, i, axis=0).ravel()   # calibration: the other regions
                a = (int(m.t[0]) - t0) // step
                zr = z[i, a:a + len(m.t)]
                dirs = ["up"] if m.meta.kind in ("latency", "errors") else \
                    directions(m.meta.direction)
                cands = score_windows(zr, detector="peers", dirs=dirs,
                                      z_open=z_open, z_hold=z_open / 2.0, merge_gap=merge_gap,
                                      min_len=min_len)
                for c in cands:
                    k = (m.key.sort_tuple(), c.s, c.direction)
                    res = PeerResult(item=m, group=gname, candidate=c, z_report=zr,
                                     null_z=others, peer_dev=med[a:a + len(m.t)],
                                     n_peers=int(present[a + c.peak]))
                    if k not in best or c.score > best[k].candidate.score:
                        best[k] = res
    return [best[k] for k in sorted(best)]
