"""Deterministic validation checks for each finding (DESIGN §7 step 7). No model, no network
except the requery and alternate-source checks, which read the same metric sources a run
collects from.

Each check answers ``agree`` (the finding holds), ``disagree`` (it does not), or ``skipped``
(the check could not run, with the reason):

- **requery**: the window re-queried at a finer step (1 minute where the source serves it) still
  deviates from the expected value in the finding's direction;
- **coverage**: the data was there: under ``GAP_SHARE`` of the window is missing, and no counter
  reset or lost scrape explains it. A drop that is really missing data is a ``disagree`` that
  REJECTS the finding outright (missing is never zero);
- **alternate_source**: a second source for the same signal (when the task names one) agrees;
- **baseline**: the finding survives detection against 3 baseline weeks, 5 when they were pulled,
  and with the most recent baseline week dropped;
- **peers**: how the region's group moved at the same time (informational: a fleet-wide move is
  still a problem; it never refutes a finding on its own);
- **changes**: changes in the window (none are collected yet: skipped).

Verdict: ``rejected`` when coverage disagrees; ``confirmed`` when every check that ran agrees;
``inconclusive`` when checks disagree. Disagreements are what the validator agent adjudicates
(S5, ``adjudicate``): until then, and whenever the org turns adjudication off, they stay
inconclusive.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

import numpy as np

from .detect.windows import Finding
from .series import Series, SeriesKey

GAP_SHARE = 0.3
REQUERY_KEEP = 0.5          # the requery must keep at least half the finding's deviation
CHECKS = ("requery", "coverage", "alternate_source", "baseline", "peers", "changes")


@dataclass
class Check:
    check: str
    result: str                 # agree | disagree | skipped
    detail: str = ""

    def as_dict(self) -> dict:
        return {"check": self.check, "result": self.result, "detail": self.detail}


@dataclass
class Verdict:
    finding_id: str
    verdict: str                # confirmed | inconclusive | rejected
    checks: list[Check] = field(default_factory=list)
    adjudicated_by: Optional[str] = None
    note: str = ""

    def as_dict(self) -> dict:
        return {"finding_id": self.finding_id, "verdict": self.verdict,
                "checks": [c.as_dict() for c in self.checks],
                "adjudicated_by": self.adjudicated_by, "note": self.note}


@dataclass
class Context:
    """What the checks may read. Every field is optional; a missing one skips its check."""
    series: Mapping[SeriesKey, Series] = field(default_factory=dict)
    baseline: Mapping[SeriesKey, Series] = field(default_factory=dict)
    settings: Any = None
    tiers: Mapping[str, int] = field(default_factory=dict)
    groups: Mapping[str, Sequence[str]] = field(default_factory=dict)   # group -> regions
    #: (key, start, end, step_s) -> Series at a finer step, or None when it cannot.
    requery: Optional[Callable[[SeriesKey, int, int], Optional[Series]]] = None
    #: (key, start, end) -> Series from another source, or None.
    alternate: Optional[Callable[[SeriesKey, int, int], Optional[Series]]] = None
    baseline_weeks_pulled: int = 0


def _window(s: Series, start: int, end: int) -> np.ndarray:
    m = (s.t >= start) & (s.t < end)
    return s.v[m]


def _deviation(f: Finding, values: np.ndarray) -> Optional[float]:
    vals = values[~np.isnan(values)]
    if not vals.size or not math.isfinite(f.expected):
        return None
    obs = float(np.median(vals)) if f.kind != "leak" else float(vals[-1])
    return obs - f.expected


def check_coverage(f: Finding, ctx: Context) -> Check:
    s = ctx.series.get(f.key)
    if s is None:
        return Check("coverage", "skipped", "the series was not kept for validation")
    w = _window(s, f.start, f.end)
    if not w.size:
        return Check("coverage", "disagree", "no data at all in the window")
    missing = float(np.mean(np.isnan(w)))
    # A window that ends at a gap, or starts right after one, is the classic fake drop: the
    # rate before and after a scrape gap is computed over fewer samples.
    edge = max(1, int(1800 // max(s.step_s, 1)))
    m_before = (s.t >= f.start - edge * s.step_s) & (s.t < f.start)
    m_after = (s.t >= f.end) & (s.t < f.end + edge * s.step_s)
    near = np.concatenate([s.v[m_before], s.v[m_after]])
    near_missing = float(np.mean(np.isnan(near))) if near.size else 0.0
    if missing >= GAP_SHARE:
        return Check("coverage", "disagree",
                     f"{missing:.0%} of the window has no data: missing data, not a change")
    if f.direction == "down" and near_missing >= GAP_SHARE:
        return Check("coverage", "disagree",
                     f"the drop sits next to a data gap ({near_missing:.0%} missing around it): "
                     "a scrape gap, not lost traffic")
    return Check("coverage", "agree", f"{1 - missing:.0%} of the window has data")


def check_requery(f: Finding, ctx: Context) -> Check:
    if ctx.requery is None:
        return Check("requery", "skipped", "no source to re-query")
    if not math.isfinite(f.expected):
        return Check("requery", "skipped", "the finding has no expected value to compare")
    try:
        fine = ctx.requery(f.key, f.start, f.end)
    except Exception as error:  # noqa: BLE001 — a source that fails here skips the check
        return Check("requery", "skipped", f"re-query failed: {str(error)[:160]}")
    if fine is None or not len(fine.t):
        return Check("requery", "skipped", "the source returned nothing at a finer step")
    dev = _deviation(f, fine.v)
    if dev is None:
        return Check("requery", "disagree", "the finer re-query has no data in the window")
    want = f.observed - f.expected if math.isfinite(f.observed) else None
    if want is None or want == 0:
        return Check("requery", "skipped", "no deviation to compare")
    same_way = (dev > 0) == (want > 0)
    kept = abs(dev) / abs(want) if want else 0.0
    if same_way and kept >= REQUERY_KEEP:
        return Check("requery", "agree", f"at {fine.step_s}s the window still deviates "
                                          f"({kept:.0%} of the reported deviation)")
    return Check("requery", "disagree", f"at {fine.step_s}s the deviation is "
                                        f"{'reversed' if not same_way else f'{kept:.0%}'} of "
                                        "what was reported")


def check_alternate(f: Finding, ctx: Context) -> Check:
    if ctx.alternate is None:
        return Check("alternate_source", "skipped", "no alternate source is configured")
    try:
        other = ctx.alternate(f.key, f.start, f.end)
    except Exception as error:  # noqa: BLE001
        return Check("alternate_source", "skipped", f"alternate source failed: {str(error)[:160]}")
    if other is None:
        return Check("alternate_source", "skipped", "the alternate source has no such series")
    dev = _deviation(f, other.v)
    want = f.observed - f.expected
    if dev is None or not math.isfinite(want):
        return Check("alternate_source", "skipped", "nothing to compare")
    if (dev > 0) == (want > 0) and abs(dev) >= REQUERY_KEEP * abs(want):
        return Check("alternate_source", "agree", "the alternate source shows the same change")
    return Check("alternate_source", "disagree", "the alternate source does not show it")


def _trim_weeks(b: Series, keep_oldest_out: int = 0, drop_recent: int = 0) -> Optional[Series]:
    from .detect.baseline_how import WEEK_S

    n_week = WEEK_S // b.step_s
    lo = keep_oldest_out * n_week
    hi = len(b.t) - drop_recent * n_week
    if hi - lo < n_week:
        return None
    return Series(b.key, b.meta, b.step_s, b.t[lo:hi].copy(), b.v[lo:hi].copy(),
                  None if b.volume is None else b.volume[lo:hi].copy())


def _survives(f: Finding, s: Series, base: Optional[Series], ctx: Context) -> bool:
    from .detect.suite import detect
    from .settings import VigilSettings

    got = detect([s], ctx.settings or VigilSettings(),
                 baseline=[base] if base is not None else None,
                 tiers=dict(ctx.tiers))
    return any(g.key == f.key and g.start < f.end and f.start < g.end for g in got)


PEER_HISTORY_SHARE = 0.005


def _peer_history(f: Finding, ctx: Context) -> Check:
    """For a peer outlier: was this region often as far from its peers in the baseline weeks?
    A region that routinely sits that far out is not newly out of line."""
    region = f.key.region
    peers = sorted({r for rs in ctx.groups.values() if region in rs for r in rs})
    base = {r: ctx.baseline.get(SeriesKey(f.key.signal, r, f.key.service, f.key.labels))
            for r in peers}
    base = {r: b for r, b in base.items() if b is not None and len(b.t)}
    if region not in base or len(base) < 3:
        return Check("baseline", "skipped", "not enough peer baseline to compare")
    t0 = min(int(b.t[0]) for b in base.values())
    step = base[region].step_s
    n = max(int((int(b.t[-1]) - t0) // step) + 1 for b in base.values())
    mat = np.full((len(base), n), np.nan)
    order = sorted(base)
    for i, r in enumerate(order):
        b = base[r]
        mat[i, ((b.t - t0) // step).astype(int)] = b.v
    import warnings

    from .detect.peers import RATIO_KINDS

    kind = base[region].meta.kind
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        if kind == "latency":                # compare as the peer detector does
            mat = np.log(np.where(mat > 0, mat, np.nan))
        elif kind not in RATIO_KINDS:        # volumes compare by shape, not size
            mat = mat / np.nanmedian(np.abs(mat), axis=1, keepdims=True)
        med = np.nanmedian(mat, axis=0)
        spread = 1.4826 * np.nanmedian(np.abs(mat - med), axis=0)
    spread = np.where(spread > 0, spread, np.nan)
    z = (mat[order.index(region)] - med) / spread
    z = z[np.isfinite(z)]
    if z.size < 100 or not math.isfinite(f.z):
        return Check("baseline", "skipped", "not enough peer baseline to compare")
    edge = 0.8 * abs(f.z)
    share = float(np.mean(z >= edge if f.direction == "up" else z <= -edge))
    if share > PEER_HISTORY_SHARE:
        return Check("baseline", "disagree", f"this region was this far from its peers "
                                             f"{share:.1%} of the baseline weeks")
    return Check("baseline", "agree", f"this far from its peers only {share:.2%} of the "
                                      "baseline weeks")


def check_baseline(f: Finding, ctx: Context) -> Check:
    """Does the finding survive a different baseline: 3 weeks, and the last week dropped?"""
    s, b = ctx.series.get(f.key), ctx.baseline.get(f.key)
    if s is None or b is None:
        return Check("baseline", "skipped", "no baseline weeks to vary")
    if f.kind == "peer_outlier":
        return _peer_history(f, ctx)
    from .detect.baseline_how import WEEK_S

    weeks = len(b.t) * b.step_s // WEEK_S
    variants = []
    if weeks >= 4:
        variants.append(("3 weeks", _trim_weeks(b, keep_oldest_out=weeks - 3)))
    if weeks >= 2:
        variants.append(("last week dropped", _trim_weeks(b, drop_recent=1)))
    variants = [(n, v) for n, v in variants if v is not None]
    if not variants:
        return Check("baseline", "skipped", f"only {weeks} baseline week(s) were pulled")
    held = [n for n, v in variants if _survives(f, s, v, ctx)]
    note = "" if ctx.baseline_weeks_pulled >= 5 else "; 5 weeks not pulled"
    if len(held) == len(variants):
        return Check("baseline", "agree", f"holds with {', '.join(held)}{note}")
    lost = [n for n, _v in variants if n not in held]
    return Check("baseline", "disagree", f"gone with {', '.join(lost)}{note}")


def check_peers(f: Finding, ctx: Context) -> Check:
    region = f.key.region
    peers = sorted({r for g, rs in ctx.groups.items() if region in rs for r in rs} - {region})
    if not region or not peers:
        return Check("peers", "skipped", "no peer regions")
    moved, seen = 0, 0
    for r in peers:
        k = SeriesKey(f.key.signal, r, f.key.service, f.key.labels)
        s, b = ctx.series.get(k), ctx.baseline.get(k)
        if s is None:
            continue
        w = _window(s, f.start, f.end)
        w = w[~np.isnan(w)]
        if b is None or not w.size:
            continue
        ref = b.v[~np.isnan(b.v)]
        if not ref.size:
            continue
        seen += 1
        med, spread = float(np.median(ref)), float(np.median(np.abs(ref - np.median(ref)))) or 1e-9
        dev = (float(np.median(w)) - med) / (1.4826 * spread)
        if (dev > 3) if f.direction == "up" else (dev < -3):
            moved += 1
    if not seen:
        return Check("peers", "skipped", "no peer data for this signal")
    return Check("peers", "agree",
                 f"{moved} of {seen} peer regions moved the same way at the same time"
                 + (" (fleet-wide)" if moved > seen / 2 else " (local to this region)"))


def check_changes(f: Finding, ctx: Context) -> Check:
    return Check("changes", "skipped", "no change feed is collected yet")


def verify(findings: Sequence[Finding], ctx: Context) -> list[Verdict]:
    """Run every check on every finding; deterministic for the same input."""
    out = []
    for f in findings:
        checks = [check_requery(f, ctx), check_coverage(f, ctx), check_alternate(f, ctx),
                  check_baseline(f, ctx), check_peers(f, ctx), check_changes(f, ctx)]
        out.append(Verdict(f.id, decide(checks), checks))
    return out


def decide(checks: Sequence[Check]) -> str:
    by = {c.check: c for c in checks}
    if by.get("coverage") and by["coverage"].result == "disagree":
        return "rejected"
    ran = [c for c in checks if c.result != "skipped" and c.check != "peers"]
    if any(c.result == "disagree" for c in ran):
        return "inconclusive"
    return "confirmed" if ran else "inconclusive"


def disagreements(verdicts: Sequence[Verdict]) -> list[Verdict]:
    """What the validator agent would adjudicate (S5): inconclusive verdicts."""
    return [v for v in verdicts if v.verdict == "inconclusive"]
