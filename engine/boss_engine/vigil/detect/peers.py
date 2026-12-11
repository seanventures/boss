"""Peer comparison: each region against the other regions in its group at the same moment.

How it works, in plain words: a bad regional deploy can make eu-west-3 three times worse than
the other EU regions while eu-west-3's own history looks normal (because it is compared with
itself). So for every region group and every timestamp:

1. Collect the same signal (same service and labels) from every region in the group.
2. Put them on a comparable scale. Ratios and latencies are already comparable. Volumes
   (traffic, business counts, queues) are divided by each region's own typical level, so a big
   region and a small one compare by shape, not size. Latency is compared on a log scale.
3. Take the **median across regions** and the spread across regions (1.4826 x MAD, floored at
   5% of the median, at a quarter of the typical spread, and at a minimum per scale: 5% of
   the level for volumes and latency, 0.125 percentage points for error and success ratios).
4. A region's **peer z** is its distance from the median in spreads. A window opens at ``z``
   (4, scaled by sensitivity), stays open at half that, and must last the minimum duration.

Groups need at least ``min_peers`` regions with data. A region in several groups is judged in
each; the strongest result is kept. Findings are ``peer_outlier``.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

import numpy as np

from ..series import SeriesKey, SignalMeta
from .baseline_how import MAD_K, directions, nanmedian_rows, score_windows
from .windows import Candidate

RELATIVE_KINDS = frozenset({"traffic", "business", "queue", "other"})
# Smallest spread across peers, per comparable scale: 5% of the level for volumes and on the log
# scale; an eighth of a percentage point for ratios (errors, availability), so near-zero
# ratios that differ by one request do not look like outliers.
SCALE_FLOORS = {"relative": 0.05, "log": 0.0488, "ratio": 0.00125}
RATIO_KINDS = frozenset({"errors", "availability"})


@dataclass
class PeerInput:
    """One region's series for peer comparison, on the joined grid (history then report)."""
    key: SeriesKey
    meta: SignalMeta
    step_s: int
    t: np.ndarray        # joined grid timestamps
    x: np.ndarray        # joined values (original units)
    n_hist: int


@dataclass
class PeerResult:
    item: PeerInput
    group: str
    candidate: Candidate
    z_report: np.ndarray       # peer z over the report (on the item's report grid)
    z_hist: Optional[np.ndarray]
    peer_median: np.ndarray    # median across peers (comparable scale) over the report
    n_peers: int
    scale: str = "raw"         # "raw" | "log" | "relative": how peer_median maps back
    level: float = 1.0         # the item's own typical level for "relative"

    def expected_at(self, i: int) -> float:
        """The peers' median at report index ``i`` in this item's original units."""
        m = float(self.peer_median[i])
        if self.scale == "log":
            return float(np.exp(m))
        if self.scale == "relative":
            return m * self.level
        return m


def _family(key: SeriesKey) -> tuple:
    return (key.signal, key.service or "", key.labels)


def _comparable(item: PeerInput) -> tuple[np.ndarray, str, float]:
    """Values on the comparable scale, the scale's name and the item's own level."""
    x = item.x
    if item.meta.kind == "latency":
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.log(np.where(x > 0, x, np.nan)), "log", 1.0
    if item.meta.kind in RELATIVE_KINDS:
        ref = x[:item.n_hist] if item.n_hist else x
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            lvl = float(np.nanmedian(np.abs(ref))) if ref.size else float("nan")
        if not np.isfinite(lvl) or lvl == 0:
            return np.full_like(x, np.nan), "relative", 1.0
        return x / lvl, "relative", lvl
    if item.meta.kind in RATIO_KINDS:
        u = (item.meta.unit or "").strip().lower()
        return (x / 100.0 if u in ("%", "percent", "pct") else x.copy()), "ratio", 1.0
    return x.copy(), "raw", 1.0


def detect(items: Sequence[PeerInput], groups: Mapping[str, Sequence[str]], *, z_open: float,
           min_peers: int, merge_gap: int, min_len: int) -> list[PeerResult]:
    """Peer outliers across regions. ``z_open`` is already sensitivity-scaled."""
    fams: dict[tuple, list[PeerInput]] = {}
    for it in items:
        if it.key.region is None:
            continue
        fams.setdefault(_family(it.key), []).append(it)
    best: dict[tuple, PeerResult] = {}
    for fam in sorted(fams, key=lambda f: (f[0], f[1], f[2])):
        members = fams[fam]
        step = members[0].step_s
        members = [m for m in members if m.step_s == step]
        for gname in sorted(groups):
            regions = set(groups[gname])
            mem = sorted([m for m in members if m.key.region in regions],
                         key=lambda m: m.key.region or "")
            if len(mem) < min_peers:
                continue
            t0 = min(int(m.t[0]) for m in mem)
            t1 = max(int(m.t[-1]) for m in mem) + step
            n = (t1 - t0) // step
            mat = np.full((len(mem), n), np.nan)
            rep_start = max(int(m.t[m.n_hist]) if m.n_hist < len(m.t) else t1 for m in mem)
            scales = []
            for i, m in enumerate(mem):
                idx = (m.t - t0) // step
                vals, sc, lvl = _comparable(m)
                mat[i, idx] = vals
                scales.append((sc, lvl))
            present = np.sum(~np.isnan(mat), axis=0)
            med = nanmedian_rows(mat.T)
            spread = MAD_K * nanmedian_rows(np.abs(mat - med[None, :]).T)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                typical = float(np.nanmedian(spread))
            sc0 = scales[0][0]
            rel = 0.0 if sc0 == "log" else 0.05      # on a log scale the level means nothing
            floor = np.fmax(rel * np.abs(med), 0.25 * typical if np.isfinite(typical) else 0.0)
            floor = np.fmax(floor, SCALE_FLOORS.get(sc0, 0.0))
            spread = np.fmax(spread, floor)
            spread[spread <= 0] = np.nan
            z = (mat - med[None, :]) / spread[None, :]
            z[:, present < min_peers] = np.nan
            r0 = (rep_start - t0) // step
            for i, m in enumerate(mem):
                # map back to this item's report grid
                m_r0 = int(m.t[m.n_hist]) if m.n_hist < len(m.t) else t1
                a = (m_r0 - t0) // step
                n_rep = len(m.t) - m.n_hist
                zr = z[i, a:a + n_rep]
                zh = z[i, :r0] if r0 > 0 else None
                cands = score_windows(zr, detector="peers", dirs=directions(m.meta.direction),
                                      z_open=z_open, z_hold=z_open / 2.0, merge_gap=merge_gap,
                                      min_len=min_len)
                for c in cands:
                    k = (m.key.sort_tuple(), c.s, c.direction)
                    res = PeerResult(item=m, group=gname, candidate=c, z_report=zr, z_hist=zh,
                                     peer_median=med[a:a + n_rep], n_peers=len(mem),
                                     scale=scales[i][0], level=scales[i][1])
                    if k not in best or c.score > best[k].candidate.score:
                        best[k] = res
    return [best[k] for k in sorted(best, key=lambda k: (k[0], k[1], k[2]))]
