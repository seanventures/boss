"""Profiling: a cheap look at each series that decides which detectors run on it.

For every series, before detection:

- **Counter or gauge.** A signal declared as a counter, or one that only ever goes up (with
  the occasional drop to near zero when a process restarts), is turned into a per-second
  rate, counting resets the way Prometheus' ``rate()`` does. Utilisation, latency and queue
  kinds are never auto-converted.
- **Seasonality.** Autocorrelation at a lag of one day and one week (ACF > 0.3 means the series
  repeats daily or weekly). Seasonal series use the same-time-of-week baseline and get the
  weekly pattern check; flat ones still get the baseline (it then simply tracks the level).
- **Sparsity and low counts.** Mostly-zero or low-count series are tested with count tests,
  not z-scores.
- **Resolution and gaps.** The step, how much of the report period has data, and the missing
  stretches. A series with under half its report period present is not scored at all (that is
  a data-quality finding for the validator, never an anomaly).

The output, :class:`SeriesProfile`, carries the detector plan: the enabled detectors for the
signal kind (from settings), minus the ones the data cannot support.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .detect.baseline_how import DAY_S, WEEK_S
from .detect.counts import count_factor
from .series import Series, counter_to_rate, join_history
from .settings import ResolvedSettings

SEASONAL_ACF = 0.3
MIN_COVERAGE = 0.5
AUTO_COUNTER_KINDS = frozenset({"traffic", "errors", "business", "other"})


@dataclass
class SeriesProfile:
    counter: bool = False
    resets: int = 0
    reset_ts: list[int] = field(default_factory=list)
    acf_day: Optional[float] = None
    acf_week: Optional[float] = None
    seasonal_daily: bool = False
    seasonal_weekly: bool = False
    sparse: bool = False
    zero_frac: float = 0.0
    median_count: Optional[float] = None
    step_s: int = 0
    coverage: float = 0.0
    history_days: float = 0.0
    history_weeks: int = 0
    gaps: list[tuple[int, int]] = field(default_factory=list)   # (start, end exclusive) epoch s
    plan: tuple[str, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)       # detector -> why not
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["plan"] = list(self.plan)
        d["gaps"] = [list(g) for g in self.gaps]
        return d


def acf_at(x: np.ndarray, lag: int) -> Optional[float]:
    """Autocorrelation at ``lag`` over pairs where both points are present."""
    if lag <= 0 or x.shape[0] <= lag + 10:
        return None
    a, b = x[:-lag], x[lag:]
    ok = ~np.isnan(a) & ~np.isnan(b)
    if ok.sum() < max(30, lag // 4):
        return None
    a, b = a[ok], b[ok]
    sa, sb = a.std(), b.std()
    if sa == 0 or sb == 0:
        return None
    return float(np.mean((a - a.mean()) * (b - b.mean())) / (sa * sb))


def looks_like_counter(v: np.ndarray) -> bool:
    """Monotonic up, apart from rare resets, and large relative to its steps."""
    p = v[~np.isnan(v)]
    if p.size < 20:
        return False
    d = np.diff(p)
    if np.mean(d >= 0) < 0.98 or np.mean(d > 0) < 0.9:
        return False
    pos = d[d > 0]
    return bool(pos.size and np.median(p) > 50 * np.median(pos))


def _gap_list(t: np.ndarray, v: np.ndarray, step: int, min_len: int = 2) -> list[tuple[int, int]]:
    miss = np.isnan(v)
    if not miss.any():
        return []
    d = np.diff(np.concatenate([[0], miss.view(np.int8), [0]]))
    st, en = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
    return [(int(t[a]), int(t[b - 1]) + step) for a, b in zip(st, en) if b - a >= min_len]


@dataclass
class Prepared:
    """A series ready for detection: joined history + report, counters converted."""
    series: Series            # the report-period series as given
    x: np.ndarray             # joined values (history then report), after counter->rate
    volume: Optional[np.ndarray]
    t: np.ndarray
    n_hist: int
    profile: SeriesProfile

    @property
    def report(self) -> np.ndarray:
        return self.x[self.n_hist:]


def prepare(series: Series, baseline: Optional[Series], rs: ResolvedSettings) -> Prepared:
    """Join, convert counters, profile and plan one series."""
    joined, n_hist = join_history(baseline, series)
    meta = series.meta
    step = series.step_s
    prof = SeriesProfile(step_s=step)
    x = joined.v.copy()
    auto = (not meta.counter and meta.kind in AUTO_COUNTER_KINDS and looks_like_counter(x))
    if meta.counter or auto:
        cr = counter_to_rate(joined.t, x)
        x = cr.rate
        prof.counter = True
        rep_start = int(series.t[0]) if len(series) else 0
        prof.reset_ts = [r for r in cr.reset_ts if r >= rep_start]
        prof.resets = len(prof.reset_ts)
        if auto:
            prof.notes.append("treated as a counter (only ever increases); converted to a rate")
        if prof.resets:
            prof.notes.append(f"{prof.resets} counter reset(s) in the period, handled")
    rep = x[n_hist:]
    prof.coverage = float(np.mean(~np.isnan(rep))) if rep.size else 0.0
    prof.history_days = n_hist * step / DAY_S
    prof.history_weeks = int(np.sum([
        np.mean(~np.isnan(x[max(0, n_hist - (k + 1) * (WEEK_S // step)):
                            n_hist - k * (WEEK_S // step)])) >= 0.5
        for k in range(n_hist // (WEEK_S // step))])) if n_hist else 0
    prof.gaps = _gap_list(series.t, rep, step)
    prof.acf_day = acf_at(x, DAY_S // step)
    prof.acf_week = acf_at(x, WEEK_S // step)
    prof.seasonal_daily = (prof.acf_day or 0.0) > SEASONAL_ACF
    prof.seasonal_weekly = (prof.acf_week or 0.0) > SEASONAL_ACF
    present = x[~np.isnan(x)]
    if present.size:
        prof.zero_frac = float(np.mean(present == 0))
    if meta.kind in ("traffic", "business", "errors") or prof.counter:
        cf = count_factor(meta.unit, prof.counter, step)
        src = joined.volume if (meta.kind == "traffic" and joined.volume is not None) else x * cf
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            mc = float(np.nanmedian(src)) if np.any(~np.isnan(src)) else None
        prof.median_count = mc
        prof.sparse = prof.zero_frac > 0.5 or (mc is not None and mc < 5)
    elif prof.zero_frac > 0.5:
        prof.sparse = True

    plan = []
    skipped: dict[str, str] = {}
    for d in rs.detectors:
        why = None
        if prof.coverage < MIN_COVERAGE:
            why = f"only {prof.coverage:.0%} of the period has data"
        elif d == "mstl" and prof.history_days < rs.p("mstl", "min_history_days"):
            why = f"needs {rs.p('mstl', 'min_history_days'):.0f} days of history"
        elif d == "pattern" and (prof.history_weeks < 2 or not (prof.seasonal_daily
                                                               or prof.seasonal_weekly)):
            why = "needs two baseline weeks of a seasonal series"
        elif d in ("baseline_how", "mstl", "cusum") and prof.sparse and \
                meta.kind in ("traffic", "business"):
            why = "low counts: tested with the count test instead of z-scores"
        elif d == "leak" and len(series) * step < 2 * DAY_S:
            why = "needs at least two days"
        if why:
            skipped[d] = why
        else:
            plan.append(d)
    if prof.coverage < MIN_COVERAGE:
        prof.notes.append("not scored: too little data in the period")
    if n_hist * step < 3 * DAY_S:
        prof.notes.append("learning baseline: under 3 days of history, so only hard rules "
                          "(saturation, burn rate) are checked")

    prof.plan = tuple(plan)
    prof.skipped = skipped
    return Prepared(series=series, x=x, volume=joined.volume, t=joined.t, n_hist=n_hist,
                    profile=prof)


def profile_series(series: Series, baseline: Optional[Series] = None,
                   resolved: Optional[ResolvedSettings] = None) -> SeriesProfile:
    """Profile one series with default (or given) settings."""
    from .settings import VigilSettings

    rs = resolved or VigilSettings().resolve(series.key, series.meta.kind)
    return prepare(series, baseline, rs).profile
