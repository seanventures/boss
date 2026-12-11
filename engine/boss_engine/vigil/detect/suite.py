"""The one entry point: ``detect(series_list, settings, baseline=..., peers=...)``.

For every series, in a fixed order:

1. **Resolve settings** (org defaults <- task <- region tier <- per-series overrides).
2. **Prepare and profile** (``profile.prepare``): join the baseline weeks, convert counters to
   rates, measure seasonality, sparsity and gaps, and plan which detectors can run.
3. **Run the planned detectors** for the signal kind and its bad direction:
   latency (log, upward), errors (binomial + burn rate, upward), counts (traffic, both ways,
   plus the traffic-stopped rule), the same-time-of-week baseline, CUSUM, saturation rules, and
   MSTL as a second opinion where another detector proposed a window.
4. **Ensemble**: overlapping candidates become one window; the ensemble rule decides.
5. **Boundaries**: PELT snaps each window's start and end to the nearest change point.
6. **Calibrate**: an empirical p-value per window from the series' own baseline weeks.

Across all series:

7. **Peers** (when region groups are given): each region against its group.
8. **Benjamini-Hochberg** at ``fdr_q`` over every statistical window; hard rules bypass it.
9. **Severity** 0-100, stable ids, and a deterministic sort (most severe first).

Leaks and weekly pattern shifts are reported as their own finding kinds; pattern shifts are
never incidents. The function is pure: same input, same settings, same output.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping, Optional, Sequence, Union

import numpy as np

from ..profile import Prepared, prepare
from ..series import Series, SeriesKey, SignalMeta
from ..settings import ResolvedSettings, VigilSettings
from . import baseline_how as bh
from . import changepoint, counts, cusum, ensemble, errors, fdr, latency, leak, mstl, pattern
from . import peers as peers_mod
from . import saturation, severity
from .windows import Candidate, Finding, finding_id, sort_findings

LEVEL_DETECTORS = ("baseline_how", "latency", "errors", "counts", "mstl", "cusum")
HARD_P = 1e-12

BaselineArg = Union[None, Mapping[SeriesKey, Series], Sequence[Series]]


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
    step_s: int = 300
    notes: list[str] = field(default_factory=list)
    explained: bool = False      # explained by a weekly pattern shift on the same series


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
    return {s.key: s for s in baseline}


def _f(x) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return float("nan")
    return v


# ---------------------------------------------------------------------------------------------

class _SeriesRun:
    """Detection for one prepared series."""

    def __init__(self, prep: Prepared, rs: ResolvedSettings):
        self.prep, self.rs = prep, rs
        s = prep.series
        self.key, self.meta, self.step = s.key, s.meta, s.step_s
        self.t_rep = s.t
        self.kind = s.meta.kind
        self.plan = set(prep.profile.plan)
        st = self.step
        self.merge_gap = _ceil_pts(rs.p("baseline_how", "merge_gap_s"), st)
        self.min_len = max(1, _ceil_pts(rs.min_dur_s, st))
        self.scale = rs.z_scale
        self.z_open = rs.p("baseline_how", "z_open") * self.scale
        self.z_hold = rs.p("baseline_how", "z_hold") * self.scale
        # bad direction: latency and errors only count upward
        self.direction = "up_bad" if self.kind in ("latency", "errors") else s.meta.direction
        self.notes: list[str] = list(prep.profile.notes)

    # -- the transformed signal and its baseline -----------------------------------------------
    def _baseline(self) -> None:
        p, rs = self.prep, self.rs
        bhp = lambda k: rs.p("baseline_how", k)  # noqa: E731
        common = dict(weeks=int(bhp("weeks")), smooth_s=bhp("smooth_s"),
                      spread_floor_rel=bhp("spread_floor_rel"))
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

    def _expected(self) -> np.ndarray:
        return np.exp(self.bl.b) if self.kind == "latency" else self.bl.b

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
        self.rejected = 0
        if prof.coverage < 0.5 or not self.plan:
            return out
        self._baseline()
        rs, p = self.rs, self.prep
        cands: list[Candidate] = []
        applicable = 0
        x_rep = p.report
        nh = p.n_hist
        self.budget_ratio = None

        if "baseline_how" in self.plan:
            applicable += 1
            if self.kind == "errors":
                cands += [dataclass_replace(c, detector="baseline_how") for c in
                          errors.detect(self.bl.z, self.xt[nh:], self._p0(),
                                        min_pp=rs.p("errors", "min_pp"),
                                        min_ratio=rs.p("errors", "min_ratio"),
                                        z_open=self.z_open * self.bl.strict,
                                        z_hold=self.z_hold * self.bl.strict,
                                        merge_gap=self.merge_gap, min_len=self.min_len)]
            elif self.kind == "latency":
                cands += [dataclass_replace(c, detector="baseline_how") for c in
                          self._latency_cands()]
            else:
                cands += bh.detect(self.bl, direction=self.direction, z_open=self.z_open,
                                   z_hold=self.z_hold, merge_gap=self.merge_gap,
                                   min_len=self.min_len)
        if "latency" in self.plan and self.kind == "latency":
            applicable += 1
            cands += self._latency_cands()
        if "errors" in self.plan and self.kind == "errors":
            applicable += 1
            cands += self._error_cands()
        if "counts" in self.plan and self.kind in ("traffic", "business") \
                and self.bl.mode != "none":
            applicable += 1
            cands += self._count_cands()
        if "saturation" in self.plan:
            cands += saturation.detect(x_rep, key=self.key, unit=self.meta.unit,
                                       limit=rs.p("saturation", "limit"),
                                       throttle=rs.p("saturation", "throttle"),
                                       min_len=max(1, _ceil_pts(rs.p("saturation", "min_dur_s"),
                                                                self.step)),
                                       merge_gap=self.merge_gap)
        if "cusum" in self.plan and self.bl.mode != "none":
            applicable += 1
            cands += cusum.detect(self.cal_z, direction=self.direction, k=rs.p("cusum", "k"),
                                  h=rs.p("cusum", "h") * self.scale, min_len=self.min_len,
                                  drift_min_len=_ceil_pts(rs.p("cusum", "drift_min_dur_s"),
                                                          self.step))
        if "mstl" in self.plan:
            applicable += 1
            if any(c.detector != "cusum" or c.note == "drift" for c in cands):
                cands += self._mstl_cands()

        out += self._windows(cands, applicable)
        if "leak" in self.plan:
            lr = leak.detect(x_rep, self.step, expected=self._expected() if self.bl.mode
                             == "weekly" else None, unit=self.meta.unit,
                             ttl_days=rs.p("leak", "ttl_days"),
                             min_growth_per_day=rs.p("leak", "min_growth_per_day"),
                             p_max=rs.p("leak", "p_max"))
            if lr is not None:
                out.append(self._single(lr.candidate, "leak", fdr_on=False,
                                        notes=[lr.candidate.note or ""]))
        if "pattern" in self.plan:
            pr = pattern.detect(p.x, nh, self.step, int(self.t_rep[0]),
                                weeks=int(rs.p("baseline_how", "weeks")),
                                corr=rs.p("pattern", "corr"), shift=rs.p("pattern", "shift"))
            if pr is not None:
                out.append(self._single(pr.candidate, "pattern_shift", fdr_on=False,
                                        notes=[pr.candidate.note or ""], z=pr.candidate.score,
                                        p=float("nan")))
                # Daily windows that merely trace the new weekly shape are explained by it:
                # keep them (they are real deviations) but out of the headline.
                daily = [q for q in out if q.kind == "anomaly" and not q.hard]
                if len(daily) >= 3:
                    for q in daily:
                        q.notes.append("part of the weekly pattern shift")
                        q.explained = True
        return out

    def _latency_cands(self) -> list[Candidate]:
        rs = self.rs
        return latency.detect(self.bl, self.prep.report, unit=self.meta.unit,
                              quantile=self.meta.quantile, min_rel=rs.p("latency", "min_rel"),
                              abs_floor_ms=rs.p("latency", "abs_floor_ms"), z_open=self.z_open,
                              z_hold=self.z_hold, merge_gap=self.merge_gap, min_len=self.min_len)

    def _p0(self) -> np.ndarray:
        nh = self.prep.n_hist
        vol = self.prep.volume
        base = errors.overall_rate(self.xt[:nh], None if vol is None else vol[:nh]) if nh \
            else errors.overall_rate(self.xt[nh:], None if vol is None else vol[nh:])
        self.base_rate = base
        return errors.expected_ratio(self.bl, base)

    def _error_cands(self) -> list[Candidate]:
        rs, p = self.rs, self.prep
        nh = p.n_hist
        ratio = self.xt[nh:]
        p0 = self._p0()
        vol = p.volume
        z_open = _norm_isf(rs.p("errors", "p_max")) * self.scale * self.bl.strict
        z_hold = self.z_hold * self.bl.strict
        if vol is not None and np.any(~np.isnan(vol[nh:])):
            phi = 1.0
            zh = None
            if nh and self.bl.null_b is not None:
                p0h = np.maximum(np.nan_to_num(self.bl.null_b, nan=self.base_rate), self.base_rate)
                zh = errors.binomial_z(self.xt[:nh], vol[:nh], p0h, 1.0)
                phi = errors.estimate_phi(zh)
                zh = zh / math.sqrt(phi)
            z = errors.binomial_z(ratio, vol[nh:], p0, phi)
            self.cal_z, self.cal_null = z, zh
        else:
            z = self.bl.z
        cands = errors.detect(z, ratio, p0, min_pp=rs.p("errors", "min_pp"),
                              min_ratio=rs.p("errors", "min_ratio"), z_open=z_open,
                              z_hold=z_hold, merge_gap=self.merge_gap, min_len=self.min_len)
        slo = rs.p("errors", "slo")
        if rs.hard_rules:
            page = errors.burn_rate_page(self.xt, nh, self.step, slo)
            cands += errors.burn_windows(page, ratio, self.merge_gap)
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
                            merge_gap=self.merge_gap, min_len=self.min_len)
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
                             clean_at=self.z_hold, spread_floor=floor)
        if z is None:
            return []
        zo = self.rs.p("mstl", "z") * self.scale
        return mstl.detect(z, direction=self.direction, z_open=zo, z_hold=self.z_hold,
                           merge_gap=self.merge_gap, min_len=self.min_len)

    # -- windows -------------------------------------------------------------------------------
    def _windows(self, cands: list[Candidate], applicable: int) -> list[_Pending]:
        rs = self.rs
        out = []
        strong = 1.5 * self.z_open * self.bl.strict
        self.rejected = 0
        for cl in ensemble.cluster(cands, self.merge_gap):
            ensemble.decide(cl, rule=rs.ensemble, primary=rs.primary,
                            applicable=max(1, applicable), hard_rules=rs.hard_rules,
                            strong_z=strong, strong_len=2 * self.min_len)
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
            seg = np.nan_to_num(sign * self.cal_z[s:e + 1], nan=-np.inf)
            pk = s + int(np.argmax(seg)) if np.isfinite(seg).any() else \
                max(cl.members, key=lambda c: c.score).peak
            hard = tuple(cl.hard) if rs.hard_rules else ()
            det_p = [c.p_value for c in cl.members if c.p_value is not None]
            fallback = min(det_p) if det_p else None
            if hard:
                pval = min([HARD_P] + det_p)
            else:
                pval = fdr.calibrate(self.cal_z, self.cal_null, s, e, cl.direction, fallback)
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
            out.append(self._pending(cl.direction, s, e, pk, cl.votes, applicable, pval,
                                     "anomaly", hard=hard, fdr_on=not hard, notes=notes,
                                     budget=budget))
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
            notes.append("short history: compared with previous days, stricter thresholds")
        return notes

    def _pending(self, direction, s, e, pk, votes, applicable, pval, kind, *, hard=(),
                 fdr_on=True, notes=(), budget=0.0, z=None) -> _Pending:
        x = self.prep.report
        exp = self._expected()
        if self.kind == "errors" and hasattr(self, "base_rate"):
            exp = errors.expected_ratio(self.bl, self.base_rate)
        observed = _f(self.xt[self.prep.n_hist + pk]) if self.kind == "errors" else _f(x[pk])
        expected = _f(exp[pk])
        lo, hi = self._band(pk) if self.bl.mode != "none" else (float("nan"), float("nan"))
        zz = _f(self.cal_z[pk]) if z is None else z
        if not math.isfinite(zz):
            zz = max([v for v in votes.values()] + [0.0]) * (1 if direction == "up" else -1)
        return _Pending(key=self.key, meta=self.meta, kind=kind, direction=direction,
                        start=int(self.t_rep[s]), end=int(self.t_rep[e]) + self.step,
                        peak_ts=int(self.t_rep[pk]), observed=observed, expected=expected,
                        band_lo=lo, band_hi=hi, z=zz, p=float(pval), votes=dict(votes),
                        applicable=applicable, hard=tuple(hard), fdr=fdr_on, budget=budget,
                        step_s=self.step, notes=[n for n in notes if n])

    def _single(self, c: Candidate, kind: str, *, fdr_on: bool, notes, z=None, p=None):
        return self._pending(c.direction, c.s, c.e, c.peak, {c.detector: c.score}, 1,
                             c.p_value if p is None else p, kind, fdr_on=fdr_on, notes=notes,
                             z=z if z is not None else c.score)


def dataclass_replace(c: Candidate, **kw) -> Candidate:
    from dataclasses import replace
    return replace(c, **kw)


# ---------------------------------------------------------------------------------------------

def detect(series_list: Sequence[Series], settings: Optional[VigilSettings] = None,
           baseline: BaselineArg = None, peers: Optional[Mapping[str, Sequence[str]]] = None,
           *, tiers: Optional[Mapping[str, int]] = None) -> list[Finding]:
    """Detect anomalies in ``series_list`` and return sorted, deterministic findings.

    ``baseline``: the re-pulled baseline weeks, as series with the same keys (a mapping or a
    list), covering the weeks before the report period. ``peers``: region groups
    (group -> regions) for peer comparison; pass all regions' series in one call to use it.
    ``tiers``: region -> tier (0 critical .. 3 low) for tier thresholds.
    """
    settings = settings or VigilSettings()
    bmap = _baseline_map(baseline)
    tiers = tiers or {}
    pending: list[_Pending] = []
    prepared: list[tuple[Prepared, ResolvedSettings]] = []
    rejected = 0
    for s in sorted(series_list, key=lambda s: s.key.sort_tuple()):
        s.validate()
        tier = tiers.get(s.key.region) if s.key.region is not None else None
        rs = settings.resolve(s.key, s.meta.kind, tier)
        prep = prepare(s, bmap.get(s.key), rs)
        prepared.append((prep, rs))
        run = _SeriesRun(prep, rs)
        pending += run.run()
        rejected += run.rejected

    if peers:
        pending += _peer_pending(prepared, peers, settings, tiers)

    # Benjamini-Hochberg across every statistical window of this run. Windows the ensemble
    # turned down were tests too: they count towards m (as p = 1), which keeps BH honest.
    stat_idx = [i for i, p in enumerate(pending) if p.fdr]
    keep = fdr.benjamini_hochberg([pending[i].p for i in stat_idx] + [1.0] * rejected,
                                  settings.fdr_q)[:len(stat_idx)]
    dropped = {stat_idx[j] for j, k in enumerate(keep) if not k}
    findings = []
    for i, p in enumerate(pending):
        if i in dropped:
            continue
        findings.append(_finding(p))
    return sort_findings(findings)


def _peer_pending(prepared, groups, settings: VigilSettings, tiers) -> list[_Pending]:
    items, rs_by_key = [], {}
    for prep, rs in prepared:
        if not rs.on("peers") or prep.profile.coverage < 0.5:
            continue
        s = prep.series
        x = errors.to_ratio(prep.x, s.meta.unit) if s.meta.kind == "errors" else prep.x
        items.append(peers_mod.PeerInput(key=s.key, meta=s.meta, step_s=s.step_s, t=prep.t,
                                         x=x, n_hist=prep.n_hist))
        rs_by_key[s.key] = rs
    if not items:
        return []
    out = []
    # thresholds per series can differ by tier; run with the most sensitive and filter after
    scales = {k: rs.z_scale for k, rs in rs_by_key.items()}
    z_base = min(rs.p("peers", "z") * rs.z_scale for rs in rs_by_key.values())
    any_rs = next(iter(rs_by_key.values()))
    step = items[0].step_s
    results = peers_mod.detect(items, groups, z_open=z_base,
                               min_peers=int(any_rs.p("peers", "min_peers")),
                               merge_gap=_ceil_pts(any_rs.p("baseline_how", "merge_gap_s"), step),
                               min_len=max(1, _ceil_pts(any_rs.min_dur_s, step)))
    for r in results:
        rs = rs_by_key[r.item.key]
        c = r.candidate
        if c.score < rs.p("peers", "z") * scales[r.item.key]:
            continue
        it = r.item
        st = it.step_s
        t_rep = it.t[it.n_hist:]
        pval = fdr.calibrate(r.z_report, r.z_hist, c.s, c.e, c.direction)
        x = it.x[it.n_hist:]
        exp = r.expected_at(c.peak)
        zp = float(r.z_report[c.peak])
        out.append(_Pending(key=it.key, meta=it.meta, kind="peer_outlier", direction=c.direction,
                            start=int(t_rep[c.s]), end=int(t_rep[c.e]) + st,
                            peak_ts=int(t_rep[c.peak]), observed=_f(x[c.peak]), expected=exp,
                            band_lo=float("nan"), band_hi=float("nan"), z=zp, p=pval,
                            votes={"peers": c.score}, applicable=1, step_s=st,
                            notes=[f"against {r.n_peers - 1} other regions in {r.group}"]))
    return out


def _finding(p: _Pending) -> Finding:
    dur = p.end - p.start
    sev = severity.score(z=p.z, observed=p.observed, expected=p.expected, duration_s=dur,
                         voted=len(p.votes), applicable=p.applicable, kind=p.meta.kind,
                         direction=p.direction, plane=p.meta.plane, budget_consumed=p.budget,
                         hard=p.hard)
    if p.kind == "pattern_shift" or p.explained:
        sev = min(sev, 44)   # a pattern shift is worth knowing, never critical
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
                   notes=notes)
