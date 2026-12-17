"""The one entry point: ``detect(series_list, settings, baseline=..., peers=...)``.

For every series, in a fixed order:

1. **Resolve settings** (org defaults <- task <- region tier <- per-series overrides) and the
   region's **timezone** (``timezones`` map, else the task's, else UTC).
2. **Prepare and profile** (``profile.prepare``): join the baseline weeks, convert counters to
   rates, measure seasonality, sparsity and gaps, and plan which detectors can run.
3. **Run the planned detectors** for the signal kind and its bad direction:
   latency (log, upward), errors (binomial + burn rate, upward), counts and the
   same-time-of-week baseline as co-primaries for traffic (plus the traffic-stopped rule),
   CUSUM, saturation rules, and MSTL as a second opinion where another detector proposed a
   window. With under three baseline weeks thresholds are stricter; with under three days only
   hard rules run ("learning baseline").
4. **Ensemble**: overlapping candidates become one window; the ensemble rule decides.
5. **Boundaries**: PELT snaps each window's start and end to the nearest change point.
6. **Calibrate**: a p-value per window from windows formed the same way on the series' own
   baseline weeks.

Across all series:

7. **Peers** (when region groups are given): each region's deviation from its own expectation
   against its group's.
8. **Benjamini-Hochberg** at ``fdr_q`` over every statistical window of the series (and,
   as a separate family, over the peer windows); hard rules bypass it.
9. **Severity** 0-100, stable ids, and a deterministic sort (most severe first).

Leaks and weekly pattern shifts are reported as their own finding kinds; pattern shifts are
never incidents. One bad series never aborts the batch: it is skipped with a reason (pass a
list as ``skipped`` to receive them). The function is pure: same input, same output.

Memory: one series at a time is expanded (about 10k points x a dozen float arrays, ~1-2 MB);
what is kept across series is the pending findings and, when peers are on, a
:class:`~.peers.PeerSummary` per series (~48 KB per series-week at 5-minute steps). For large
fleets, run ``detect`` per region shard with ``summaries=[]`` and call :func:`peers_fan_in`
once on the collected summaries.
"""
from __future__ import annotations

import logging
import math
import warnings
from dataclasses import dataclass, field, replace
from typing import Mapping, Optional, Sequence, Union

import numpy as np

from ..profile import Prepared, prepare
from ..series import Series, SeriesKey, SignalMeta, resample, resolve_units
from ..settings import ResolvedSettings, VigilSettings
from ..tz import UTC_NAMES, suggest_timezone, utc_offsets
from . import baseline_how as bh
from . import changepoint, counts, cusum, ensemble, errors, fdr, latency, leak, mstl, pattern
from . import peers as peers_mod
from . import saturation, severity
from . import threshold as thr
from .windows import Candidate, Finding, finding_id, is_hard, sort_findings

log = logging.getLogger(__name__)

HARD_P = fdr.P_MIN
BaselineArg = Union[None, Mapping[SeriesKey, Series], Sequence[Series]]
PATTERN_LEVEL_BAND = (0.8, 1.25)


@dataclass
class _Pending:
    key: SeriesKey
    meta: SignalMeta
    kind: str
    direction: str
    start: int
    end: int
    peak_ts: int
    observed: float
    expected: float
    band_lo: float
    band_hi: float
    z: float
    p: float
    votes: dict[str, float]
    applicable: int
    hard: tuple[str, ...] = ()
    fdr: bool = True
    budget: float = 0.0
    traffic_share: float = 0.0
    step_s: int = 300
    notes: list[str] = field(default_factory=list)
    explained: bool = False      # explained: by a weekly pattern shift, or a standing breach
    learning: bool = False       # short history: fewer baseline weeks than configured
    sev: Optional[str] = None    # threshold / spike: which Grafana line
    line: Optional[float] = None
    below_threshold: bool = False
    minor: bool = False          # kept out of the headline (severity at most 44)


def _ceil_pts(seconds: float, step: int) -> int:
    return int(math.ceil(seconds / step)) if seconds > 0 else 0


def _norm_isf(p: float) -> float:
    from scipy import stats
    return float(stats.norm.isf(p))


def _norm_sf(z: float) -> float:
    from scipy import stats
    return float(stats.norm.sf(z))


def _baseline_map(baseline: BaselineArg) -> dict[SeriesKey, Series]:
    if baseline is None:
        return {}
    if isinstance(baseline, Mapping):
        return dict(baseline)
    return {s.key: s for s in baseline if s is not None}


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return float("nan")


class SeriesRejected(ValueError):
    """A series that cannot be scored; the batch carries on without it."""


def _check_inputs(s: Series, b: Optional[Series]) -> Optional[Series]:
    """Validate a series and its baseline; returns the baseline on the report's step."""
    try:
        s.validate()
    except ValueError as e:
        raise SeriesRejected(str(e)) from None
    if np.isinf(s.v).any() or (s.volume is not None and np.isinf(s.volume).any()):
        raise SeriesRejected("contains infinite values")
    if len(s) == 0:
        raise SeriesRejected("empty report period")
    if b is None or len(b) == 0:
        return None
    try:
        b.validate()
    except ValueError as e:
        raise SeriesRejected(f"baseline: {e}") from None
    if np.isinf(b.v).any():
        raise SeriesRejected("baseline contains infinite values")
    if b.step_s != s.step_s:
        if s.step_s % b.step_s == 0:
            return resample(b, s.step_s)
        raise SeriesRejected(f"baseline step {b.step_s}s is coarser than (or does not divide) "
                             f"the report step {s.step_s}s; re-pull it at {s.step_s}s")
    return b


# ---------------------------------------------------------------------------------------------

class _SeriesRun:
    """Detection for one prepared series."""

    def __init__(self, prep: Prepared, rs: ResolvedSettings, tz_name: Optional[str],
                 traffic_share: float = 0.0, peer_hist: Sequence[np.ndarray] = ()):
        self.prep, self.rs = prep, rs
        #: The baseline weeks of this series' replica siblings (the same signal on the other
        #: hosts of its region and service): their breaches set what is routine for it too.
        self.peer_hist = [np.asarray(h, dtype=float) for h in peer_hist or ()]
        s = prep.series
        self.key, self.meta, self.step = s.key, s.meta, s.step_s
        self.t_rep = s.t
        self.kind = s.meta.kind
        self.primaries = rs.primaries
        self.error_rate = False
        if self.kind == "errors" and not errors.is_ratio(s.meta.unit, prep.x, prep.volume) \
                and "slo" not in rs.explicit.get("errors", ()):
            # Errors per second (5xx/s, failures/s) are not a share of anything: no error
            # budget, no binomial test. They get the normal detectors and the panel's lines.
            self.kind = "other"
            self.error_rate = True
            self.primaries = ("baseline_how",)
        self.plan = set(prep.profile.plan)
        st = self.step
        self.merge_gap = _ceil_pts(rs.p("baseline_how", "merge_gap_s"), st)
        self.min_len = max(1, _ceil_pts(rs.min_dur_s, st))
        self.scale = rs.z_scale
        self.z_open = rs.p("baseline_how", "z_open") * self.scale
        self.z_hold = rs.p("baseline_how", "z_hold") * self.scale
        # bad direction: latency and errors only count upward
        self.direction = "up_bad" if (self.kind in ("latency", "errors") or self.error_rate) \
            else s.meta.direction
        self.notes: list[str] = list(prep.profile.notes)
        if self.error_rate:
            self.notes.append("an error rate, not a ratio: scored like any series, without an "
                              "error budget")
        self.offsets = utc_offsets(tz_name, prep.t)
        self.tz_name = tz_name
        self.traffic_share = traffic_share
        self.rejected = 0
        self.budget_ratio = None
        self.summary: Optional[peers_mod.PeerSummary] = None
        self._nulls: dict[str, fdr.NullWindows] = {}

    # -- the transformed signal and its baseline -----------------------------------------------
    def _baseline(self) -> None:
        p, rs = self.prep, self.rs
        bhp = lambda k: rs.p("baseline_how", k)  # noqa: E731
        common = dict(weeks=int(bhp("weeks")), smooth_s=bhp("smooth_s"),
                      spread_floor_rel=bhp("spread_floor_rel"), t=p.t, offsets=self.offsets)
        if self.kind == "latency":
            mv = latency.min_volume(self.meta.quantile, self.meta.min_volume,
                                    rs.p("latency", "min_volume_p95"),
                                    rs.p("latency", "min_volume_p99"))
            self.xt = latency.transform(p.x, p.volume, mv)
            self.bl = bh.seasonal_baseline(self.xt, p.n_hist, self.step, abs_floor=0.0,
                                           log_space=True, **common)
        elif self.kind == "errors":
            self.xt = errors.to_ratio(p.x, self.meta.unit)
            floor = max(bhp("abs_floor"), rs.p("errors", "min_pp") / 100.0 / 4.0)
            self.bl = bh.seasonal_baseline(self.xt, p.n_hist, self.step, abs_floor=floor,
                                           **common)
        else:
            self.xt = p.x
            self.bl = bh.seasonal_baseline(self.xt, p.n_hist, self.step,
                                           abs_floor=bhp("abs_floor"), **common)
        self.cal_z = self.bl.z
        self.cal_null = self.bl.null_z
        self.min_len_eff = self.min_len * self.bl.len_mult

    def _expected(self) -> np.ndarray:
        if self.kind == "latency":
            return np.exp(self.bl.b)
        if self.kind == "errors" and hasattr(self, "base_rate"):
            return errors.expected_ratio(self.bl, self.base_rate)
        return self.bl.b

    def _band(self, i: int) -> tuple[float, float]:
        b, sp = self.bl.b[i], self.bl.spread[i]
        k = self.z_hold * self.bl.strict
        if self.kind == "latency":
            return float(np.exp(b - k * sp)), float(np.exp(b + k * sp))
        return float(b - k * sp), float(b + k * sp)

    # -- detectors -----------------------------------------------------------------------------
    def run(self) -> list[_Pending]:
        prof = self.prep.profile
        out: list[_Pending] = []
        if prof.coverage < 0.5 or not self.plan:
            return out
        self._baseline()
        rs, p = self.rs, self.prep
        cands: list[Candidate] = []
        applicable = 0
        x_rep = p.report
        nh = p.n_hist
        learning = self.bl.mode == "none"
        L = self.min_len_eff

        if not learning and "baseline_how" in self.plan:
            applicable += 1
            if self.kind == "errors":
                cands += [replace(c, detector="baseline_how") for c in
                          errors.detect(self.bl.z, self.xt[nh:], self._p0(),
                                        min_pp=rs.p("errors", "min_pp"),
                                        min_ratio=rs.p("errors", "min_ratio"),
                                        z_open=self.z_open * self.bl.strict,
                                        z_hold=self.z_hold * self.bl.strict,
                                        merge_gap=self.merge_gap, min_len=L)]
            elif self.kind == "latency":
                cands += [replace(c, detector="baseline_how") for c in self._latency_cands()]
            else:
                cands += bh.detect(self.bl, direction=self.direction, z_open=self.z_open,
                                   z_hold=self.z_hold, merge_gap=self.merge_gap,
                                   min_len=self.min_len)
        if not learning and "latency" in self.plan and self.kind == "latency":
            applicable += 1
            cands += self._latency_cands()
        if "errors" in self.plan and self.kind == "errors":
            applicable += 1
            cands += self._error_cands(learning)
        if not learning and "counts" in self.plan and self.kind in ("traffic", "business"):
            applicable += 1
            cands += self._count_cands()
        if "saturation" in self.plan:
            cands += saturation.detect(x_rep, key=self.key, unit=self.meta.unit,
                                       limit=rs.p("saturation", "limit"),
                                       throttle=rs.p("saturation", "throttle"),
                                       min_len=max(1, _ceil_pts(rs.p("saturation", "min_dur_s"),
                                                                self.step)),
                                       merge_gap=self.merge_gap)
        if not learning and "cusum" in self.plan:
            applicable += 1
            cands += cusum.detect(self.cal_z, direction=self.direction, k=rs.p("cusum", "k"),
                                  h=rs.p("cusum", "h") * self.scale * self.bl.strict,
                                  min_len=L,
                                  drift_min_len=_ceil_pts(rs.p("cusum", "drift_min_dur_s"),
                                                          self.step))
        if not learning and "mstl" in self.plan:
            applicable += 1
            if any(c.detector != "cusum" for c in cands):
                cands += self._mstl_cands()

        out += self._windows(cands, applicable)
        out += self._thresholds()
        if not learning and "leak" in self.plan:
            lr = leak.detect(x_rep, self.step, expected=self._expected() if self.bl.mode
                             == "weekly" else None, unit=self.meta.unit,
                             ttl_days=rs.p("leak", "ttl_days"),
                             min_growth_per_day=rs.p("leak", "min_growth_per_day"),
                             p_max=rs.p("leak", "p_max"))
            if lr is not None:
                out.append(self._single(lr.candidate, "leak", fdr_on=False,
                                        notes=[lr.candidate.note or ""]))
        if not learning and "pattern" in self.plan:
            pr = pattern.detect(p.x, p.t, nh, self.step, offsets=self.offsets,
                                weeks=int(rs.p("baseline_how", "weeks")),
                                corr=rs.p("pattern", "corr"), shift=rs.p("pattern", "shift"))
            if pr is not None:
                out.append(self._single(pr.candidate, "pattern_shift", fdr_on=False,
                                        notes=[pr.candidate.note or ""], z=pr.candidate.score,
                                        p=float("nan")))
                self._explain(out, pr)
        self._mark_below(out)
        self._trim(out)
        if not learning and rs.on("peers"):
            self.summary = peers_mod.PeerSummary(
                key=self.key, meta=self.meta, step_s=self.step, t=self.t_rep.copy(),
                observed=np.asarray(self.xt[nh:] if self.kind == "errors" else x_rep,
                                    dtype=float).copy(),
                expected=np.asarray(self._expected(), dtype=float).copy())
        return out

    def _lines(self) -> Optional[thr.Lines]:
        m = self.meta
        if m.sev2 is None and m.sev3 is None:
            return None
        d = m.threshold_direction or ("down" if m.direction == "down_bad" else "up")
        return thr.Lines(sev2=m.sev2, sev3=m.sev3, direction=d)

    def _thresholds(self) -> list[_Pending]:
        """The signal's Grafana lines as a hard rule with persistence, plus extreme spikes;
        statistical windows that never reached a line are marked below threshold."""
        lines = self._lines()
        if lines is None:
            return []
        x = self.prep.report
        n, m = self.rs.persistence
        pers = self.meta.threshold_persistence_s
        breaches, spikes = thr.detect(
            x, lines, n=n, m=m, merge_gap=self.merge_gap,
            persistence_pts=None if pers is None else _ceil_pts(pers, self.step))
        out = []
        word = "higher" if lines.direction == "up" else "lower"
        hist = self.prep.x[:self.prep.n_hist]
        standing: list[_Pending] = []
        stats = self._baseline_breaches(lines, hist, n, m, pers)
        up = lines.direction == "up"
        for c in breaches:
            sev, line = thr.parse_note(c.note)
            mins = (c.e - c.s + 1) * self.step // 60
            note = (f"past the {sev.upper()} line {line:g} ({word} is bad) for {mins} min, "
                    f"peak {float(x[c.peak]):g}")
            out.append(replace(self._pending(c.direction, c.s, c.e, c.peak,
                                             {"threshold": c.score}, 1, HARD_P, "threshold",
                                             hard=(c.hard,), fdr_on=False, notes=[note],
                                             z=c.score if c.direction == "up" else -c.score),
                               sev=sev, line=line))
            # A breach clearly deeper or longer than the baseline's usual (p90) breaches is
            # reported, however often the series is past its line.
            if not self._within(c, x, stats, lines.first, up):
                continue
            if self._standing(lines, line, hist, x):
                standing.append(out.pop())
            elif stats["per_week"] >= ROUTINE_PER_WEEK and sev == "sev3":
                q = out[-1]
                q.explained = True
                q.notes.append(
                    f"routine breach: the baseline weeks have {stats['per_week']:.1f} breaches "
                    f"of this line a week, and this one is no deeper or longer than those usually are "
                    f"(p90 peak {stats['peak']:g}); context, not an incident")
        if standing:
            out.append(self._standing_finding(standing, lines, hist, x))
        for c in spikes:
            ref = lines.sev2 if lines.sev2 is not None else lines.sev3
            out.append(replace(self._pending(c.direction, c.s, c.e, c.peak,
                                             {"threshold": c.score}, 1, HARD_P, "spike",
                                             fdr_on=False,
                                             notes=[f"{c.e - c.s + 1} samples before persistence; "
                                                    f"extreme value {float(x[c.peak]):g} "
                                                    f"at the {ref:g} threshold"],
                                             z=c.score if c.direction == "up" else -c.score),
                               sev="sev2" if lines.sev2 is not None else "sev3", line=ref))
        return out

    def _baseline_breaches(self, lines: thr.Lines, hist: np.ndarray, n: int, m: int,
                           pers: Optional[int]) -> Optional[dict]:
        """How this signal breaches its own line in the baseline weeks: breaches a week and
        the p90 of their peaks and of their lengths (conservative: the value at or under the
        90th percentile, so one outlier week never sets the bar). A replica (a host, instance or
        pod with siblings) pools its siblings' baseline weeks with its own: what the fleet does
        every week is routine for each of its hosts, even one that happened to be quiet. None
        without a full baseline week or a breach in it."""
        weeks = len(hist) * self.step / (7 * 86400)
        if weeks < 1:
            return None
        histories = [np.asarray(hist, dtype=float)] + [h for h in self.peer_hist
                                                       if len(h) >= len(hist) // 2]
        per = int(round(7 * 86400 / self.step))
        line = lines.first
        up = lines.direction == "up"
        peaks: list[float] = []
        lens: list[int] = []
        week_depth: list[float] = []
        week_len: list[float] = []
        total_weeks = 0.0
        for h in histories:
            got, _sp = thr.detect(h, lines, n=n, m=m, merge_gap=self.merge_gap,
                                  persistence_pts=None if pers is None
                                  else _ceil_pts(pers, self.step))
            total_weeks += len(h) * self.step / (7 * 86400)
            n_weeks = max(1, int(math.ceil(len(h) / per)))
            wk = [c.s // per for c in got]
            for w in range(n_weeks):
                mine = [c for c, k in zip(got, wk) if k == w]
                # Each (series, week)'s own deepest and longest breach: their p90 (the value
                # at or under it, so one outlier week never sets it) is what a normal week
                # reaches at its worst. A fleet mixing quiet and busy replicas keeps the busy
                # ones' bar (a median would sink to the quiet ones' zero).
                week_depth.append(max((abs(float(h[c.peak]) - line) for c in mine), default=0.0))
                week_len.append(max((c.e - c.s + 1 for c in mine), default=0))
            peaks += [float(h[c.peak]) for c in got]
            lens += [c.e - c.s + 1 for c in got]
        if not peaks:
            return None
        pk = np.array(peaks)
        depth = np.abs(pk - line)
        return {"per_week": len(peaks) / max(total_weeks, 1e-9), "n": len(peaks),
                "pooled": len(histories),
                "peak": float(np.percentile(pk, 90 if up else 10,
                                            method="lower" if up else "higher")),
                "depth_p90": float(np.percentile(depth, 90, method="lower")),
                "length": int(np.percentile(np.array(lens), 90, method="lower")),
                "week_depth": float(np.percentile(week_depth, 90, method="lower")),
                "week_length": float(np.percentile(week_len, 90, method="lower"))}

    def _within(self, c, x: np.ndarray, stats: Optional[dict], line: float, up: bool) -> bool:
        """Is this breach like the baseline's own breaches? Its depth past the line and its
        length each within WITHIN_MARGIN x the larger of the baseline's p90 and what a normal
        baseline week reaches at its worst (the p90 over weeks, and siblings, of each week's deepest and
        longest breach; plus one persistence window for length). Anything deeper or longer is
        reported: a breach ten times deeper, or a day long, on a series usually past its line."""
        if stats is None:
            return False
        depth = abs(float(x[c.peak]) - line)
        # A breach no further past the line than half the way to the next one is not deeper
        # than usual (a line breached only ever at the line has a usual depth of zero).
        lines = self._lines()
        half_gap = (abs(lines.sev2 - lines.sev3) / 2.0 if lines is not None and
                    lines.sev2 is not None and lines.sev3 is not None else 0.0)
        deep_bar = max(WITHIN_MARGIN * max(stats["depth_p90"], stats["week_depth"]), half_gap)
        long_bar = WITHIN_MARGIN * max(stats["length"], stats["week_length"]) \
            + self.rs.persistence[1]
        return depth <= deep_bar and (c.e - c.s + 1) <= long_bar

    @staticmethod
    def _share(lines: thr.Lines, line: float, v: np.ndarray) -> Optional[float]:
        v = np.asarray(v, dtype=float)
        ok = np.isfinite(v)
        if ok.sum() < 12:
            return None
        return float(lines.past(v[ok], line).mean())

    def _standing(self, lines: thr.Lines, line: float, hist: np.ndarray, x: np.ndarray) -> bool:
        """Is the series past this line as a matter of course? Past it for at least
        STANDING_SHARE of its baseline weeks, and not clearly more often this week (at most
        1.5x the baseline share and 20 points over it)."""
        base = self._share(lines, line, hist)
        now = self._share(lines, line, x)
        if base is None or now is None or base < STANDING_SHARE:
            return False
        return now <= max(1.5 * base, base + 0.2)

    def _standing_finding(self, qs: list[_Pending], lines: thr.Lines, hist: np.ndarray,
                          x: np.ndarray) -> _Pending:
        """Breaches of a line the series is usually past, each no deeper and no longer than the
        baseline's usual (p90) breaches: one standing finding over their span, explained (out
        of problems, health and the headline). The line is set where the series normally runs;
        that is alert hygiene, not an incident."""
        worst = min(qs, key=lambda q: (q.sev or "sev9", -abs(q.z)))
        line = worst.line
        base = self._share(lines, line, hist) or 0.0
        now = self._share(lines, line, x) or 0.0
        q = replace(worst, start=min(q.start for q in qs), end=max(q.end for q in qs),
                    explained=True, notes=[
                        f"standing breach: past the {(worst.sev or '').upper()} line {line:g} "
                        f"{now:.0%} of this week and {base:.0%} of its baseline weeks: the line "
                        f"sits where this series normally runs ({len(qs)} breaches folded)"]
                    + list(self.notes))
        return q

    def _mark_below(self, out: list[_Pending]) -> None:
        lines = self._lines()
        if lines is None:
            return
        x, t0, st = self.prep.report, int(self.t_rep[0]), self.step
        for q in out:
            if q.kind != "anomaly" or q.hard:
                continue
            a, b = (q.start - t0) // st, (q.end - t0) // st
            if not lines.past(x[a:b], lines.first).any():
                q.below_threshold = True
                which = "Sev3" if lines.sev3 is not None else "Sev2"
                q.notes.append(f"below threshold: never reached the {which} line "
                               f"{lines.first:g}")
                # The team's line is its own definition of bad: a statistical window that
                # never reaches it is context, never an incident on its own.
                q.minor = True
                q.notes.append("below the team's line: context only")

    def _trim(self, out: list[_Pending]) -> None:
        """A window covers only the span where the series is past its line (a threshold
        breach) or anomalous (|z| at or past the hold level, in the window's direction): not
        the look-back, persistence or merge padding around it."""
        x, t0, st = self.prep.report, int(self.t_rep[0]), self.step
        lines = self._lines()
        for q in out:
            a, b = (q.start - t0) // st, (q.end - t0) // st
            if b - a < 2:
                continue
            if q.kind == "threshold" and lines is not None:
                bad = lines.past(x[a:b], lines.first)
            elif q.kind == "anomaly" and self.bl.mode != "none":
                # a hard rule's window too (a burn-rate page carries its long window's
                # look-back): it spans where the series is anomalous
                z = np.asarray(self.cal_z[a:b], dtype=float)
                if not np.isfinite(z).any():         # errors score on the baseline z
                    z = np.asarray(self.bl.z[a:b], dtype=float)
                sign = 1.0 if q.direction == "up" else -1.0
                with np.errstate(invalid="ignore"):
                    bad = (sign * z) >= self.z_hold
            else:
                continue
            idx = np.flatnonzero(np.asarray(bad, dtype=bool))
            if not idx.size:
                continue
            ns, ne = t0 + (a + int(idx[0])) * st, t0 + (a + int(idx[-1]) + 1) * st
            if (ns, ne) != (q.start, q.end):
                q.start, q.end = ns, ne
                q.peak_ts = min(max(q.peak_ts, ns), ne - st)

    def _explain(self, out: list[_Pending], pr) -> None:
        """Daily windows that merely trace a reshaped week are explained by the pattern shift:
        kept as findings, but out of the headline, out of problems and out of health.

        Only when the week's level stayed in its normal range (0.8-1.25x). Traffic and
        availability windows going down are explained only when the reshape is **balanced**:
        the traffic missing from some hours turned up in others, so the week's net is within
        ``pattern.balance_tol`` (5%) of the expected total. An unbalanced reshape (day x0.5,
        night x1.6) loses users, so its downward windows stay incidents. Error and latency
        windows are never explained: those hurt users whatever the shape of the week."""
        lo, hi = PATTERN_LEVEL_BAND
        if not (math.isfinite(pr.level_ratio) and lo <= pr.level_ratio <= hi):
            return
        if self.kind in ("errors", "latency"):
            return
        net = self._net_change()
        tol = self.rs.p("pattern", "balance_tol")
        balanced = net is not None and abs(net) <= tol
        loss_dir = "down" if (self.kind in ("traffic", "availability")
                              or self.meta.direction == "down_bad") else None
        ratio = self.rs.p("counts", "ratio")

        def is_loss(q: _Pending) -> bool:
            if loss_dir is None or q.direction != loss_dir or balanced:
                return False
            if self.kind != "traffic":
                return True
            return not (math.isfinite(q.observed) and math.isfinite(q.expected)
                        and q.expected > 0 and q.observed / q.expected >= ratio)

        daily = [q for q in out if q.kind == "anomaly" and not q.hard and not is_loss(q)]
        if len(daily) >= 3:
            for q in daily:
                if balanced:
                    q.notes.append("part of the weekly pattern shift: traffic moved between "
                                   "hours, the week's total is normal")
                else:
                    q.notes.append("part of the weekly pattern shift")
                q.explained = True
        if not balanced and net is not None and loss_dir:
            for q in out:
                if q.kind == "anomaly" and q.direction == loss_dir and not q.explained:
                    q.notes.append(f"the reshaped week is {abs(net):.0%} "
                                   f"{'short of' if net < 0 else 'above'} its expected total")

    def _net_change(self) -> Optional[float]:
        """How far the report period's total is from a normal week's, as a share.

        Compares the report's total with the median total of the full baseline weeks over the
        same stretch of the week (exact for a week-long report), so the median-of-weeks
        expected value's own bias at sharp peaks does not count as a loss. Falls back to the
        expected values when there are no full baseline weeks."""
        p = self.prep
        x = p.report
        n_rep = x.shape[0]
        week = bh.WEEK_S // self.step
        nh = p.n_hist
        totals = []
        for k in range(1, nh // week + 1):
            seg = p.x[nh - k * week:nh - k * week + n_rep]
            if seg.shape[0] == n_rep and np.mean(np.isfinite(seg)) >= 0.9:
                ok = np.isfinite(seg) & np.isfinite(x)
                totals.append((float(np.sum(x[ok])), float(np.sum(seg[ok]))))
        if totals:
            ratios = [a / b for a, b in totals if b > 0]
            if ratios:
                return float(np.median(ratios)) - 1.0
        b = self._expected()
        ok = np.isfinite(x) & np.isfinite(b)
        tot = float(np.sum(b[ok]))
        if not ok.any() or tot <= 0:
            return None
        return float(np.sum(x[ok] - b[ok])) / tot

    def _latency_cands(self) -> list[Candidate]:
        rs = self.rs
        return latency.detect(self.bl, self.prep.report, unit=self.meta.unit,
                              quantile=self.meta.quantile, min_rel=rs.p("latency", "min_rel"),
                              abs_floor_ms=rs.p("latency", "abs_floor_ms"), z_open=self.z_open,
                              z_hold=self.z_hold, merge_gap=self.merge_gap,
                              min_len=self.min_len_eff)

    def _p0(self) -> np.ndarray:
        nh = self.prep.n_hist
        vol = self.prep.volume
        base = errors.overall_rate(self.xt[:nh], None if vol is None else vol[:nh]) if nh \
            else errors.overall_rate(self.xt[nh:], None if vol is None else vol[nh:])
        self.base_rate = base
        return errors.expected_ratio(self.bl, base)

    def _error_cands(self, learning: bool) -> list[Candidate]:
        rs, p = self.rs, self.prep
        nh = p.n_hist
        ratio = self.xt[nh:]
        cands: list[Candidate] = []
        if not learning:
            p0 = self._p0()
            vol = p.volume
            z_open = _norm_isf(rs.p("errors", "p_max")) * self.scale * self.bl.strict
            z_hold = self.z_hold * self.bl.strict
            if vol is not None and np.any(~np.isnan(vol[nh:])):
                phi = 1.0
                zh = None
                if nh and self.bl.null_b is not None:
                    p0h = np.maximum(np.nan_to_num(self.bl.null_b, nan=self.base_rate),
                                     self.base_rate)
                    zh = errors.binomial_z(self.xt[:nh], vol[:nh], p0h, 1.0)
                    phi = errors.estimate_phi(zh)
                    zh = zh / math.sqrt(phi)
                z = errors.binomial_z(ratio, vol[nh:], p0, phi)
                self.cal_z, self.cal_null = z, zh
            else:
                z = self.bl.z
            cands += errors.detect(z, ratio, p0, min_pp=rs.p("errors", "min_pp"),
                                   min_ratio=rs.p("errors", "min_ratio"), z_open=z_open,
                                   z_hold=z_hold, merge_gap=self.merge_gap,
                                   min_len=self.min_len_eff)
        slo = rs.p("errors", "slo")
        if rs.hard_rules:
            page = errors.burn_rate_page(self.xt, nh, self.step, slo)
            cands += errors.burn_windows(page, ratio, self.merge_gap)
        vol = p.volume
        self.budget_ratio = (ratio, None if vol is None else vol[nh:], slo)
        return cands

    def _count_cands(self) -> list[Candidate]:
        rs, p = self.rs, self.prep
        nh = p.n_hist
        cf = counts.count_factor(self.meta.unit, p.profile.counter, self.step)
        c = p.report * cf
        lam = self.bl.b * cf
        phi = counts.overdispersion(self.bl.spread * cf, lam)
        p_eff = _norm_sf(_norm_isf(rs.p("counts", "p_max")) * self.scale * self.bl.strict)
        out = counts.detect(c, lam, phi=phi, direction=self.direction,
                            ratio=rs.p("counts", "ratio"), p_eff=p_eff,
                            min_expected=rs.p("counts", "min_expected"),
                            merge_gap=self.merge_gap, min_len=self.min_len_eff)
        if self.direction in ("down_bad", "both"):
            n = c.shape[0]
            gi = nh + np.arange(n)
            prior = np.full(n, np.nan)
            for lag in (bh.DAY_S // self.step, bh.WEEK_S // self.step):
                ref = gi - lag
                ok = ref >= 0
                vals = np.full(n, np.nan)
                vals[ok] = p.x[ref[ok]] * cf
                prior = np.fmax(prior, vals)
            out += counts.drop_to_zero(c, lam, prior, phi=phi, p_eff=p_eff, min_len=max(
                1, _ceil_pts(rs.p("counts", "zero_min_dur_s"), self.step)))
        return out

    def _mstl_cands(self) -> list[Candidate]:
        nh = self.prep.n_hist
        if self.kind == "latency":
            floor = math.log1p(self.rs.p("baseline_how", "spread_floor_rel"))
        else:
            with np.errstate(all="ignore"):
                lvl = float(np.nanmedian(np.abs(self.bl.b))) if np.any(~np.isnan(self.bl.b)) \
                    else 0.0
            floor = self.rs.p("baseline_how", "spread_floor_rel") * lvl
        z = mstl.remainder_z(self.xt, nh, self.step, expected=self.bl.b, clean_z=self.bl.z,
                             clean_at=self.z_hold, spread_floor=floor, t=self.prep.t,
                             offsets=self.offsets)
        if z is None:
            return []
        zo = self.rs.p("mstl", "z") * self.scale * self.bl.strict
        return mstl.detect(z, direction=self.direction, z_open=zo,
                           z_hold=self.z_hold * self.bl.strict, merge_gap=self.merge_gap,
                           min_len=self.min_len_eff)

    # -- windows -------------------------------------------------------------------------------
    def _null(self, direction: str) -> fdr.NullWindows:
        if direction not in self._nulls:
            self._nulls[direction] = fdr.null_windows(
                self.cal_null, direction, z_hold=self.z_hold * self.bl.strict,
                merge_gap=self.merge_gap, min_len=self.min_len_eff)
        return self._nulls[direction]

    def _windows(self, cands: list[Candidate], applicable: int) -> list[_Pending]:
        rs = self.rs
        out = []
        strong = 1.5 * self.z_open * self.bl.strict
        n_rep = len(self.t_rep)
        for cl in ensemble.cluster(cands, self.merge_gap):
            ensemble.decide(cl, rule=rs.ensemble, primary=self.primaries,
                            applicable=max(1, applicable), hard_rules=rs.hard_rules,
                            strong_z=strong, strong_len=2 * self.min_len_eff)
            if not cl.accepted:
                self.rejected += 1   # still a test: counts towards the FDR's m
                continue
            s, e = cl.s, cl.e
            if "pelt" in self.plan and not cl.hard:
                st = self.step
                s, e = changepoint.refine(
                    np.nan_to_num(self.cal_z, nan=0.0), s, e,
                    pad=_ceil_pts(rs.p("pelt", "pad_s"), st),
                    max_shift=_ceil_pts(rs.p("pelt", "max_shift_s"), st),
                    penalty_mult=rs.p("pelt", "penalty_mult"))
            sign = 1.0 if cl.direction == "up" else -1.0
            if not cl.hard:
                # persistence (noise profile): N of M consecutive points past the line the
                # window is held at; a gap never counts as a pass
                n, m = rs.persistence
                past = np.nan_to_num(sign * self.cal_z[s:e + 1], nan=-np.inf) >= \
                    self.z_hold * self.bl.strict
                if not thr.has_persistence(past, n, m):
                    self.rejected += 1
                    continue
            seg = np.nan_to_num(sign * self.cal_z[s:e + 1], nan=-np.inf)
            pk = s + int(np.argmax(seg)) if np.isfinite(seg).any() else \
                max(cl.members, key=lambda c: c.score).peak
            hard = tuple(cl.hard) if rs.hard_rules else ()
            kind = "anomaly"
            chronic = None
            if hard == ("burn_rate_page",) and self.budget_ratio is not None and not any(
                    c.hard is None and c.detector != "cusum" for c in cl.members):
                if not hasattr(self, "_chronic"):
                    self._chronic = errors.chronic_burn(self.xt, self.prep.n_hist, self.step,
                                                        self.budget_ratio[2])
                status, why_burn = self._chronic
                chronic = why_burn if status == "chronic" else None
                worsening = why_burn if status == "worsening" else None
            else:
                worsening = None
            if chronic:
                # the same burn every baseline week: SLO risk and alert hygiene, not an incident
                kind, hard = "chronic_burn", ()
                pval = HARD_P
            elif hard:
                pval = HARD_P
            else:
                seg_z = self.cal_z[s:e + 1]
                seg_z = seg_z[~np.isnan(seg_z)]
                mean_z = float(np.mean(sign * seg_z)) if seg_z.size else 0.0
                nw = self._null(cl.direction)
                pval = fdr.window_p(fdr.window_area(self.cal_z, s, e, cl.direction), nw, n_rep,
                                    mean_z=mean_z, length=e - s + 1,
                                    intensity=fdr.window_intensity(self.cal_z, s, e,
                                                                   cl.direction, nw.k))
            notes = [cl.reason] + [c.note for c in cl.members if c.note and c.note != "drift"]
            if any(c.note == "drift" for c in cl.members):
                notes.append("sustained drift (CUSUM)")
            notes += self._window_notes(s, e)
            budget = 0.0
            if self.budget_ratio is not None:
                r, v, slo = self.budget_ratio
                budget = errors.budget_consumed(r, v, s, e, self.step, slo)
                if budget > 0:
                    notes.append(f"used {budget:.1%} of the 30-day error budget")
            if chronic:
                notes.append(chronic)
            if worsening:
                notes.append(worsening)
            out.append(self._pending(cl.direction, s, e, pk, cl.votes, applicable, pval,
                                     kind, hard=hard, fdr_on=not hard and not chronic,
                                     notes=notes, budget=budget))
        return out

    def _window_notes(self, s: int, e: int) -> list[str]:
        notes = []
        t0, t1 = int(self.t_rep[s]), int(self.t_rep[e]) + self.step
        for a, b in self.prep.profile.gaps:
            if a <= t1 + 1800 and b >= t0 - 1800:
                notes.append(f"data gap nearby ({(b - a) // 60} min)")
                break
        for r in self.prep.profile.reset_ts:
            if t0 - 1800 <= r <= t1:
                notes.append("counter reset nearby")
                break
        if self.bl.growth != 1.0:
            notes.append(f"baseline scaled by weekly growth x{self.bl.growth:.2f}")
        if self.bl.mode == "daily":
            notes.append("short history: compared with previous days of the same kind "
                         "(weekday/weekend), stricter thresholds")
        elif self.bl.strict > 1:
            notes.append("short history: two baseline weeks, stricter thresholds")
        return notes

    def _pending(self, direction, s, e, pk, votes, applicable, pval, kind, *, hard=(),
                 fdr_on=True, notes=(), budget=0.0, z=None) -> _Pending:
        x = self.prep.report
        if self.bl.mode == "none":
            exp = np.full(len(x), np.nan)
            lo = hi = float("nan")
        else:
            exp = self._expected()
            lo, hi = self._band(pk)
        observed = _f(self.xt[self.prep.n_hist + pk]) if self.kind == "errors" else _f(x[pk])
        expected = _f(exp[pk])
        zz = _f(self.cal_z[pk]) if z is None else z
        if not math.isfinite(zz):
            zz = max([v for v in votes.values()] + [0.0]) * (1 if direction == "up" else -1)
        if pval is None or not math.isfinite(pval):
            pv = float("nan") if kind == "pattern_shift" else 1.0
        else:
            pv = max(float(pval), fdr.P_MIN)
        share = self.traffic_share if self.kind == "traffic" else 0.0
        return _Pending(key=self.key, meta=self.meta, kind=kind, direction=direction,
                        start=int(self.t_rep[s]), end=int(self.t_rep[e]) + self.step,
                        peak_ts=int(self.t_rep[pk]), observed=observed, expected=expected,
                        band_lo=lo, band_hi=hi, z=zz, p=pv, votes=dict(votes),
                        applicable=applicable, hard=tuple(hard), fdr=fdr_on, budget=budget,
                        traffic_share=share, step_s=self.step,
                        notes=[n for n in notes if n] + list(self.notes),
                        learning=self.bl.mode != "weekly" or self.bl.strict > 1)

    def _single(self, c: Candidate, kind: str, *, fdr_on: bool, notes, z=None, p=None):
        return self._pending(c.direction, c.s, c.e, c.peak, {c.detector: c.score}, 1,
                             c.p_value if p is None else p, kind, fdr_on=fdr_on, notes=notes,
                             z=z if z is not None else c.score)


# ---------------------------------------------------------------------------------------------

def _traffic_shares(series_list: Sequence[Series]) -> dict[SeriesKey, float]:
    """Each traffic series' share of its region's traffic in this call (severity impact)."""
    tot: dict[Optional[str], float] = {}
    own: dict[SeriesKey, float] = {}
    for s in series_list:
        if s.meta.kind != "traffic":
            continue
        v = s.v[np.isfinite(s.v)]
        own[s.key] = float(v.sum()) if v.size else 0.0
        tot[s.key.region] = tot.get(s.key.region, 0.0) + own[s.key]
    return {k: (v / tot[k.region] if tot.get(k.region) else 0.0) for k, v in own.items()}


def _tz_for(region: Optional[str], timezones: Mapping[str, str], settings: VigilSettings):
    if region is not None and timezones.get(region):
        return timezones[region]
    return settings.timezone


def detect(series_list: Sequence[Series], settings: Optional[VigilSettings] = None,
           baseline: BaselineArg = None, peers: Optional[Mapping[str, Sequence[str]]] = None,
           *, tiers: Optional[Mapping[str, int]] = None,
           timezones: Optional[Mapping[str, str]] = None,
           skipped: Optional[list] = None,
           summaries: Optional[list] = None,
           notices: Optional[list] = None) -> list[Finding]:
    """Detect anomalies in ``series_list`` and return sorted, deterministic findings.

    ``baseline``: the re-pulled baseline weeks, as series with the same keys (a mapping or a
    list), covering the weeks before the report period. ``peers``: region groups
    (group -> regions) for peer comparison; pass all regions' series in one call to use it,
    or use ``summaries`` + :func:`peers_fan_in`. ``tiers``: region -> tier (0 critical .. 3 low).
    ``timezones``: region -> IANA timezone (default: the task's ``settings.timezone``, else
    UTC). ``skipped``: a list that receives ``{"key", "reason"}`` for every series that could
    not be scored, or was only partly scored. ``summaries``: a list that receives a
    :class:`~.peers.PeerSummary` per scored series with peers enabled. ``notices``: a list
    that receives region-level notices, today ``{"kind": "timezone_suspect", "region",
    "suggested_timezone", "suggested_offset_h", "gain"}`` when a region read in UTC looks much
    more like local time elsewhere (the same text is added to that region's findings).
    """
    settings = settings or VigilSettings()
    bmap = _baseline_map(baseline)
    series_list, based = resolve_units(series_list, list(bmap.values()))
    bmap = {b.key: b for b in based or ()}
    tiers = tiers or {}
    timezones = timezones or {}
    shares = _traffic_shares(series_list)
    pending: list[_Pending] = []
    summ: list[peers_mod.PeerSummary] = []
    rejected = 0
    tz_samples: dict[Optional[str], list] = {}
    replicas = replica_groups(series_list)
    for s in sorted(series_list, key=lambda s: s.key.sort_tuple()):
        try:
            b = _check_inputs(s, bmap.get(s.key))
            tier = tiers.get(s.key.region) if s.key.region is not None else None
            rs = settings.resolve(s.key, s.meta.kind, tier)
            prep = prepare(s, b, rs)
            sibs = replicas.get(s.key) or []
            peer_hist = [bmap[k].v for k in sibs if k in bmap] if (
                s.meta.sev2 is not None or s.meta.sev3 is not None) else []
            run = _SeriesRun(prep, rs, _tz_for(s.key.region, timezones, settings),
                             shares.get(s.key, 0.0), peer_hist=peer_hist)
            pending += run.run()
            rejected += run.rejected
            tzn = _tz_for(s.key.region, timezones, settings)
            if (tzn is None or tzn in UTC_NAMES) and prep.n_hist and \
                    (prep.profile.seasonal_daily or prep.profile.seasonal_weekly) and \
                    len(tz_samples.setdefault(s.key.region, [])) < 10:
                tz_samples[s.key.region].append((prep.t, prep.x))
            if run.summary is not None:
                summ.append(run.summary)
            if skipped is not None:
                why = next((n for n in prep.profile.notes if n.startswith(("learning",
                                                                             "not scored"))),
                           None)
                if why:
                    skipped.append({"key": s.key, "reason": why})
        except Exception as e:  # one bad series never aborts the batch
            reason = str(e) if isinstance(e, SeriesRejected) else \
                f"internal error: {type(e).__name__}: {e}"
            if not isinstance(e, SeriesRejected):
                log.exception("vigil: series %s failed", s.key)
            if skipped is not None:
                skipped.append({"key": s.key, "reason": reason})
    if summaries is not None:
        summaries.extend(summ)
    suspects = {}
    for region in sorted(tz_samples, key=lambda r: r or ""):
        sug = suggest_timezone(tz_samples[region]) if tz_samples[region] else None
        if sug:
            suspects[region] = sug
            if notices is not None:
                notices.append({"kind": "timezone_suspect", "region": region, **sug})
    for p in pending:
        sug = suspects.get(p.key.region)
        if sug:
            p.notes.append(_suspect_text(sug))
    by_key = {s.key: s for s in series_list}
    for q in pending:
        if (q.meta.informational and q.kind == "anomaly" and not q.hard and not q.explained
                and q.meta.sev2 is None and q.meta.sev3 is None):
            # A context panel (top-N, inventory): what moved there is context for the
            # problems the defended signals open, never a problem of its own.
            q.explained = True
            q.notes.append("an informational panel (top-N or inventory): context")
    pending = traffic_context(pending, by_key, bmap, replicas)
    pending = peer_gate(pending, by_key, bmap, replicas)
    steps = {s.key: s.step_s for s in series_list}
    findings = recurring(episodes(_finish(pending, rejected, settings.fdr_q), settings, tiers,
                                  steps))
    if peers:
        # Peer windows are their own false-discovery family, exactly as in peers_fan_in, so
        # one process and shards + fan-in report the same peer findings.
        findings = sort_findings(findings + episodes(
            _finish(_peer_pending(summ, peers, settings, tiers), 0, settings.fdr_q),
            settings, tiers, steps))
    return findings


#: A line the series is past for at least this share of its baseline weeks is a standing
#: condition: its breaches fold into one explained finding (alert hygiene, not incidents).
STANDING_SHARE = 0.25
#: A series that breaches its own Sev3 line at least this often a week in its baseline weeks
#: has routine breaches: one this week no bigger and no longer is context, not an incident.
ROUTINE_PER_WEEK = 1.0
#: How far past the baseline's usual (p90) breach a breach may go and still be folded.
WITHIN_MARGIN = 1.5

#: Labels that name one replica of a fleet: the same signal on each is a sibling.
REPLICA_LABELS = ("host", "instance", "pod", "node", "hostname", "nodename")
#: A replica's statistical window must stand out from its siblings by this many robust
#: deviations (against how it usually compares with them) to be its own finding.
STANDOUT_Z = 3.0
#: This share of a fleet (at least FLEET_MIN replicas) moving together is one fleet finding.
FLEET_SHARE = 0.5
FLEET_MIN = 3
#: A replica must track the region's traffic at least this well to be judged against it.
TRAFFIC_CORR = 0.6
#: This many minor windows on one series in a period are one recurring finding.
RECURRING_MIN = 3


def _replica_label(key: SeriesKey) -> Optional[str]:
    names = {k for k, _ in key.labels}
    return next((r for r in REPLICA_LABELS if r in names), None)


def replica_groups(series_list: Sequence[Series]) -> dict[SeriesKey, list[SeriesKey]]:
    """Each replica series (one host's, instance's or pod's) -> its siblings: the same signal,
    region and service, and the same other labels, on the other replicas. Only groups of at
    least three."""
    groups: dict[tuple, list[SeriesKey]] = {}
    for s in series_list:
        lab = _replica_label(s.key)
        if lab is None:
            continue
        rest = tuple((k, v) for k, v in s.key.labels if k != lab)
        groups.setdefault((s.key.signal, s.key.region, s.key.service, lab, rest),
                          []).append(s.key)
    out: dict[SeriesKey, list[SeriesKey]] = {}
    for keys in groups.values():
        if len(keys) < 3:
            continue
        for k in keys:
            out[k] = [o for o in keys if o != k]
    return out


def _rel(x: np.ndarray, ref: np.ndarray) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        return (x - ref) / np.maximum(np.abs(ref), 1e-9)


def _sib_median(keys: Sequence[SeriesKey], by: Mapping[SeriesKey, Series], t: np.ndarray
                ) -> Optional[np.ndarray]:
    rows = []
    for k in keys:
        s = by.get(k)
        if s is None or len(s.t) != len(t) or not np.array_equal(s.t, t):
            continue
        rows.append(np.asarray(s.v, dtype=float))
    if len(rows) < 2:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmedian(np.vstack(rows), axis=0)


def standout(q: "_Pending", sibs: Sequence[SeriesKey], series: Mapping[SeriesKey, Series],
             baseline: Mapping[SeriesKey, Series]) -> Optional[float]:
    """How far this replica's window stands out from its siblings, in robust deviations of
    how it usually compares with them (its value relative to the siblings' median, window vs
    baseline weeks), signed so positive is the finding's direction. None when it cannot say."""
    s, b = series.get(q.key), baseline.get(q.key)
    if s is None or b is None or s.meta.counter:
        return None
    med = _sib_median(sibs, series, s.t)
    med_b = _sib_median(sibs, baseline, b.t)
    if med is None or med_b is None:
        return None
    m = (s.t >= q.start) & (s.t < q.end)
    if not m.any():
        return None
    now = _rel(np.asarray(s.v, dtype=float)[m], med[m])
    usual = _rel(np.asarray(b.v, dtype=float), med_b)
    now, usual = now[np.isfinite(now)], usual[np.isfinite(usual)]
    if not now.size or usual.size < 12:
        return None
    centre = float(np.median(usual))
    spread = max(1.4826 * float(np.median(np.abs(usual - centre))), 0.02)
    z = (float(np.median(now)) - centre) / spread
    return z if q.direction == "up" else -z


def _statistical_replica(q: "_Pending", replicas: Mapping[SeriesKey, list]) -> bool:
    return (q.kind == "anomaly" and not q.hard and not q.explained and q.key in replicas
            and q.meta.sev2 is None and q.meta.sev3 is None)


def _log_ratio(x: np.ndarray, ref: np.ndarray) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        out = np.log(np.where(x > 0, x, np.nan)) - np.log(np.where(ref > 0, ref, np.nan))
    return out


def traffic_context(pending: list["_Pending"], series: Mapping[SeriesKey, Series],
                    baseline: Mapping[SeriesKey, Series],
                    replicas: Mapping[SeriesKey, list[SeriesKey]]) -> list["_Pending"]:
    """A replica's statistical window that only follows its region's traffic is context.

    The traffic reference is the region's traffic signal (kind traffic, not one replica's)
    that the replica tracks best over its baseline weeks (correlation at least
    TRAFFIC_CORR). When the replica's share of that traffic (its log ratio, window vs
    baseline, in robust deviations) moved less than STANDOUT_Z, the window just mirrors the
    load: explained, with the traffic signal named. A share that moved stays a finding."""
    traffic = [s for s in series.values() if s.meta.kind == "traffic"
               and _replica_label(s.key) is None]
    if not traffic:
        return pending
    best: dict[SeriesKey, Optional[SeriesKey]] = {}
    for q in pending:
        # any one replica's series (a host's, a container on a host): with or without siblings
        if not (q.kind == "anomaly" and not q.hard and not q.explained
                and _replica_label(q.key) is not None
                and q.meta.sev2 is None and q.meta.sev3 is None):
            continue
        if q.key not in best:
            best[q.key] = _best_traffic(q.key, traffic, baseline)
        ref = best[q.key]
        if ref is None:
            continue
        s, b, ts, tb = series[q.key], baseline.get(q.key), series[ref], baseline.get(ref)
        if b is None or tb is None or not (np.array_equal(s.t, ts.t) and
                                           np.array_equal(b.t, tb.t)):
            continue
        m = (s.t >= q.start) & (s.t < q.end)
        now = _log_ratio(np.asarray(s.v, float)[m], np.asarray(ts.v, float)[m])
        usual = _log_ratio(np.asarray(b.v, float), np.asarray(tb.v, float))
        now, usual = now[np.isfinite(now)], usual[np.isfinite(usual)]
        if not now.size or usual.size < 12:
            continue
        centre = float(np.median(usual))
        spread = max(1.4826 * float(np.median(np.abs(usual - centre))), 0.02)
        z = (float(np.median(now)) - centre) / spread
        z = z if q.direction == "up" else -z
        if z < STANDOUT_Z:
            q.explained = True
            q.notes.append(f"follows the region's traffic ({ref.signal}): its share of it is "
                           f"as usual (z {z:.1f}); context")
    return pending


def _best_traffic(key: SeriesKey, traffic: Sequence[Series],
                  baseline: Mapping[SeriesKey, Series]) -> Optional[SeriesKey]:
    b = baseline.get(key)
    if b is None:
        return None
    best, best_r = None, TRAFFIC_CORR
    for t in traffic:
        if t.key.region != key.region:
            continue
        tb = baseline.get(t.key)
        if tb is None or not np.array_equal(tb.t, b.t):
            continue
        x, y = np.asarray(b.v, float), np.asarray(tb.v, float)
        ok = np.isfinite(x) & np.isfinite(y)
        if ok.sum() < 48 or np.std(x[ok]) == 0 or np.std(y[ok]) == 0:
            continue
        r = float(np.corrcoef(x[ok], y[ok])[0, 1])
        if r > best_r:
            best, best_r = t.key, r
    return best


def recurring(findings: list[Finding]) -> list[Finding]:
    """At least RECURRING_MIN minor statistical windows (severity under 45, no line, no hard
    rule) on one series in the period, all the same way: one finding over their span, noted
    as recurring (a replica running hot or cold this week is one thing to look at, not k
    incidents). Its severity stays the highest of them."""
    by: dict[tuple, list[Finding]] = {}
    for f in findings:
        if (f.kind == "anomaly" and not f.explained and f.sev is None and not f.hard
                and f.severity < 45 and not f.below_threshold):
            by.setdefault((f.key, f.direction), []).append(f)
    merged_away: set[str] = set()
    out_new: list[Finding] = []
    for (_k, _d), fs in by.items():
        if len(fs) < RECURRING_MIN:
            continue
        fs.sort(key=lambda f: f.start)
        one = _merge(fs)
        one.notes = [n for n in one.notes if not n.startswith("one episode of")] + [
            f"recurring: {len(fs)} windows this period, the same way; one finding"]
        merged_away |= {f.id for f in fs}
        out_new.append(one)
    if not out_new:
        return findings
    return sort_findings([f for f in findings if f.id not in merged_away] + out_new)


def peer_gate(pending: list["_Pending"], series: Mapping[SeriesKey, Series],
              baseline: Mapping[SeriesKey, Series],
              replicas: Mapping[SeriesKey, list[SeriesKey]]) -> list["_Pending"]:
    """A replica's statistical window is its own finding only when the replica stands out
    from its siblings (STANDOUT_Z). One that moves with them is not about that host:

    - when at least FLEET_SHARE of the fleet (and FLEET_MIN replicas) has such a window at the
      same time, the strongest speaks for all of them as ONE fleet-wide finding (noted with
      how many replicas moved) and the rest are explained by it;
    - otherwise the window is context (explained): the host moved as its peers did.

    Only statistical windows on signals without Sev lines: a breach of a team's line, a hard
    rule, a leak or saturation stays as it is."""
    cand = [q for q in pending if _statistical_replica(q, replicas)]
    if not cand:
        return pending
    shared: list["_Pending"] = []
    for q in cand:
        z = standout(q, replicas[q.key], series, baseline)
        if z is None or z >= STANDOUT_Z:
            if z is not None:
                q.notes.append(f"stands out from its {len(replicas[q.key])} siblings "
                               f"(z {z:.1f})")
            continue
        shared.append(q)
    # Fleet-wide: windows on one group that overlap in time.
    by_group: dict[tuple, list["_Pending"]] = {}
    for q in shared:
        g = tuple(sorted([q.key] + list(replicas[q.key]), key=lambda k: k.sort_tuple()))
        by_group.setdefault((g, q.direction), []).append(q)
    for (g, _d), qs in by_group.items():
        qs.sort(key=lambda q: (q.start, q.end))
        clusters: list[list["_Pending"]] = []
        for q in qs:
            if clusters and q.start < max(x.end for x in clusters[-1]):
                clusters[-1].append(q)
            else:
                clusters.append([q])
        for cl in clusters:
            hosts = {q.key for q in cl}
            if len(hosts) >= max(FLEET_MIN, FLEET_SHARE * len(g)):
                lead = max(cl, key=lambda q: (abs(q.z), -q.start))
                lead.start, lead.end = min(q.start for q in cl), max(q.end for q in cl)
                lead.notes.append(f"fleet-wide: {len(hosts)} of {len(g)} replicas moved "
                                  "together; one finding speaks for them")
                for q in cl:
                    if q is not lead:
                        q.explained = True
                        q.notes.append("moved with the fleet: see the fleet-wide finding")
            else:
                for q in cl:
                    q.explained = True
                    q.notes.append(f"moved as its {len(replicas[q.key])} siblings did: not "
                                   "this replica alone (context)")
    return pending


#: Which finding speaks for an episode: the team's own line first, then hard limits, trends,
#: statistics, peers, and standing conditions last.
EPISODE_PRIORITY = {"threshold": 0, "saturation": 1, "leak": 2, "anomaly": 3, "peer_outlier": 4,
                    "chronic_burn": 5, "spike": 6}


def episodes(findings: Sequence[Finding], settings: VigilSettings,
             tiers: Optional[Mapping[str, int]] = None,
             steps: Optional[Mapping[SeriesKey, int]] = None) -> list[Finding]:
    """One finding per episode: findings on the same series (signal x labels x region) that
    overlap, or sit within one persistence gap (M points of the noise profile) of each other,
    become one finding. It spans the whole window and speaks with its strongest evidence: the
    representative is a threshold breach before a hard limit, a trend, a statistical window and
    a peer comparison (then the most severe); severity is the highest, the p-value the lowest,
    and every detector that voted is kept. Weekly pattern shifts are never merged; peer
    outliers merge only with peer outliers (their own false-discovery family)."""
    tiers = tiers or {}
    steps = steps or {}
    groups: dict[tuple, list[Finding]] = {}
    out: list[Finding] = []
    for f in findings:
        if f.kind == "pattern_shift":
            out.append(f)
            continue
        fam = "peer" if f.kind == "peer_outlier" else "series"
        # Explained findings (standing, routine, a pattern's trace) never merge with ones that
        # are not: the episode would take the wrong line or hide a real breach.
        groups.setdefault((f.key, fam, bool(f.explained)), []).append(f)
    for (key, _fam, _ex), fs in groups.items():
        fs = sorted(fs, key=lambda f: (f.start, f.end, f.id))
        tier = tiers.get(key.region) if key.region is not None else None
        rs = settings.resolve(key, "other", tier)
        gap = int(rs.persistence[1]) * int(steps.get(key, 300))
        cur: list[Finding] = []
        end = None
        for f in fs:
            if cur and f.start <= end + gap:
                cur.append(f)
                end = max(end, f.end)
                continue
            if cur:
                out.append(_merge(cur))
            cur, end = [f], f.end
        if cur:
            out.append(_merge(cur))
    return sort_findings(out)


def _merge(fs: list[Finding]) -> Finding:
    if len(fs) == 1:
        return fs[0]
    rep = min(fs, key=lambda f: (EPISODE_PRIORITY.get(f.kind, 9), f.sev or "sev9", -f.severity,
                                 f.start, f.id))
    start, end = min(f.start for f in fs), max(f.end for f in fs)
    detectors: dict[str, float] = {}
    for f in fs:
        for k, v in f.detectors.items():
            detectors[k] = max(detectors.get(k, float("-inf")), v)
    # The worst line breached speaks: Sev2 before Sev3.
    thr_f = min((f for f in fs if f.kind == "threshold" and f.sev),
                key=lambda f: (f.sev, -f.severity, f.start), default=None)
    kinds = sorted({f.kind for f in fs})
    notes = list(dict.fromkeys(rep.notes + [n for f in fs if f is not rep for n in f.notes]))
    notes = notes[:12] + [f"one episode of {len(fs)} findings ({', '.join(kinds)})"]
    return Finding(
        id=finding_id(rep.key, start, detectors.keys(), rep.kind), key=rep.key, kind=rep.kind,
        direction=rep.direction, start=start, end=end, peak_ts=rep.peak_ts,
        observed=rep.observed, expected=rep.expected, band_lo=rep.band_lo, band_hi=rep.band_hi,
        z=rep.z, p_value=min(f.p_value for f in fs if math.isfinite(f.p_value))
        if any(math.isfinite(f.p_value) for f in fs) else rep.p_value,
        magnitude_rel=rep.magnitude_rel, duration_s=end - start,
        detectors={k: float(v) for k, v in sorted(detectors.items())},
        severity=max(f.severity for f in fs), notes=notes,
        learning_baseline=any(f.learning_baseline for f in fs),
        explained=all(f.explained for f in fs),
        sev=thr_f.sev if thr_f else rep.sev, line=thr_f.line if thr_f else rep.line,
        below_threshold=all(f.below_threshold for f in fs),
        hard=any(f.hard for f in fs))


def _suspect_text(sug: dict) -> str:
    where = sug["suggested_timezone"] or f"UTC{sug['suggested_offset_h']:+g}"
    return (f"timezone suspect: this region is read in UTC but its busy hours and weekends "
            f"fit {where} much better; set the region's timezone")


def peers_fan_in(summaries: Sequence[peers_mod.PeerSummary],
                 groups: Mapping[str, Sequence[str]], settings: Optional[VigilSettings] = None,
                 *, tiers: Optional[Mapping[str, int]] = None) -> list[Finding]:
    """Peer outliers from per-region summaries (written by each region shard's ``detect``).

    The fan-in step never needs the raw series: each summary is the report-period timestamps,
    observed values and the region's own seasonal expectation. False-discovery control runs
    across the peer windows of this call, as their own family; ``detect(peers=...)`` does the
    same, so both paths give identical peer findings.
    """
    settings = settings or VigilSettings()
    steps = {s.key: s.step_s for s in summaries}
    return episodes(_finish(_peer_pending(list(summaries), groups, settings, tiers or {}), 0,
                            settings.fdr_q), settings, tiers, steps)


def _finish(pending: list[_Pending], rejected: int, q: float) -> list[Finding]:
    # Benjamini-Hochberg across every statistical window of this run. Windows the ensemble
    # turned down were tests too: they count towards m (as p = 1), which keeps BH honest.
    stat_idx = [i for i, p in enumerate(pending) if p.fdr]
    keep = fdr.benjamini_hochberg([pending[i].p for i in stat_idx] + [1.0] * rejected,
                                  q)[:len(stat_idx)]
    dropped = {stat_idx[j] for j, k in enumerate(keep) if not k}
    return sort_findings([_finding(p) for i, p in enumerate(pending) if i not in dropped])


def _peer_pending(summ: list, groups, settings: VigilSettings, tiers) -> list[_Pending]:
    rs_by_key = {}
    items = []
    for it in summ:
        tier = tiers.get(it.key.region) if it.key.region is not None else None
        rs = settings.resolve(it.key, it.meta.kind, tier)
        if rs.on("peers"):
            rs_by_key[it.key] = rs
            items.append(it)
    if not items:
        return []
    z_base = min(rs.p("peers", "z") * rs.z_scale for rs in rs_by_key.values())
    any_rs = next(iter(rs_by_key.values()))
    step = items[0].step_s
    merge_gap = _ceil_pts(any_rs.p("baseline_how", "merge_gap_s"), step)
    min_len = max(1, _ceil_pts(any_rs.min_dur_s, step))
    results = peers_mod.detect(items, groups, z_open=z_base,
                               min_peers=int(any_rs.p("peers", "min_peers")),
                               merge_gap=merge_gap, min_len=min_len)
    out = []
    nulls: dict[tuple, fdr.NullWindows] = {}
    for r in results:
        rs = rs_by_key[r.item.key]
        c = r.candidate
        if c.score < rs.p("peers", "z") * rs.z_scale:
            continue
        it = r.item
        st = it.step_s
        nk = (id(r.null_z), c.direction)
        if nk not in nulls:
            nulls[nk] = fdr.null_windows(r.null_z, c.direction, z_hold=z_base / 2.0,
                                         merge_gap=merge_gap, min_len=min_len)
        seg = r.z_report[c.s:c.e + 1]
        seg = seg[~np.isnan(seg)]
        sign = 1.0 if c.direction == "up" else -1.0
        nw = nulls[nk]
        pval = fdr.window_p(fdr.window_area(r.z_report, c.s, c.e, c.direction), nw,
                            len(it.t), mean_z=float(np.mean(sign * seg)) if seg.size else 0.0,
                            length=c.e - c.s + 1,
                            intensity=fdr.window_intensity(r.z_report, c.s, c.e, c.direction,
                                                           nw.k))
        below = _never_past_line(it.meta, it.observed[c.s:c.e + 1])
        out.append(_Pending(key=it.key, meta=it.meta, kind="peer_outlier", direction=c.direction,
                            start=int(it.t[c.s]), end=int(it.t[c.e]) + st,
                            peak_ts=int(it.t[c.peak]), observed=_f(it.observed[c.peak]),
                            expected=r.expected_at(c.peak), band_lo=float("nan"),
                            band_hi=float("nan"), z=float(r.z_report[c.peak]),
                            p=max(pval, fdr.P_MIN), votes={"peers": c.score}, applicable=1,
                            step_s=st,
                            notes=[f"against {r.n_peers - 1} other regions in {r.group}"]))
        if below:
            out[-1].below_threshold = True
            out[-1].notes.append(f"below the team's line: never reached {below}")
    return out


def _never_past_line(meta: SignalMeta, values: np.ndarray) -> Optional[str]:
    """``"the Sev3 line 10"`` when a thresholded signal's ``values`` never reach its first line
    (peer summaries hold error kinds as ratios: a percent line is compared at /100); None when
    they do, or the signal has no line."""
    if meta.sev2 is None and meta.sev3 is None:
        return None
    d = meta.threshold_direction or ("down" if meta.direction == "down_bad" else "up")
    lines = thr.Lines(sev2=meta.sev2, sev3=meta.sev3, direction=d)
    first = lines.first
    if first is None:
        return None
    if meta.kind == "errors" and (meta.unit or "").strip().lower() in ("%", "percent", "pct"):
        first = first / 100.0
    v = np.asarray(values, dtype=float)
    if lines.past(v, first).any():
        return None
    which = "Sev3" if meta.sev3 is not None else "Sev2"
    return f"the {which} line {lines.first:g}"


def _finding(p: _Pending) -> Finding:
    dur = p.end - p.start
    sev = severity.score(z=p.z, observed=p.observed, expected=p.expected, duration_s=dur,
                         voted=len(p.votes), applicable=p.applicable, kind=p.meta.kind,
                         direction=p.direction, plane=p.meta.plane, budget_consumed=p.budget,
                         traffic_share=p.traffic_share, hard=p.hard)
    if getattr(p.meta, "client_errors", False) and not p.hard:
        # 4xx: the caller's mistake, weighed below server errors
        sev = int(round(sev * severity.CLIENT_ERROR_WEIGHT))
    if p.kind in ("pattern_shift", "chronic_burn", "spike") or p.explained or p.minor:
        sev = min(sev, 44)   # a standing condition or a spike: worth knowing, never critical
    if math.isfinite(p.observed) and math.isfinite(p.expected):
        mag = (p.observed - p.expected) / max(abs(p.expected), 1e-12)
    else:
        mag = float("nan")
    fid = finding_id(p.key, p.start, p.votes.keys(), p.kind)
    notes = list(dict.fromkeys(p.notes))
    if p.hard:
        notes.append("hard rule: " + ", ".join(p.hard))
    return Finding(id=fid, key=p.key, kind=p.kind, direction=p.direction, start=p.start,
                   end=p.end, peak_ts=p.peak_ts, observed=p.observed, expected=p.expected,
                   band_lo=p.band_lo, band_hi=p.band_hi, z=float(p.z), p_value=float(p.p),
                   magnitude_rel=float(mag), duration_s=int(dur),
                   detectors={k: float(v) for k, v in sorted(p.votes.items())}, severity=sev,
                   notes=notes, learning_baseline=p.learning, explained=p.explained,
                   hard=is_hard(p.hard),
                   sev=p.sev, line=p.line, below_threshold=p.below_threshold)
