"""Deterministic validation checks for each finding (DESIGN §7 step 7). No model, no network
except the re-query, coverage and alternate-source checks, which read the same metric sources a
run collects from.

Each check answers ``agree`` (the finding holds), ``disagree`` (it does not), or ``skipped``
(the check could not run, with the reason):

- **requery**: the window re-queried at a finer step (1 minute where the source serves it) still
  deviates from the expected value in the finding's direction;
- **changepoint**: on that finer re-query (padded either side), the strongest single change in
  level sits where the finding says it starts (a step finding whose onset is somewhere else is a
  different event, or an artefact of 5-minute buckets);
- **coverage**: the data was there: under ``GAP_SHARE`` of the window is missing, no scrape
  targets were lost (``up``), and no counter reset explains it. A drop that is really missing
  data is a ``disagree`` that REJECTS the finding outright (missing is never zero);
- **alternate_source**: a second source for the same signal (when the health skill or the signal
  set names one) agrees;
- **baseline**: the finding survives detection against 3 baseline weeks, 5 when they were pulled,
  and with the most unusual ("suspect") baseline week dropped. It must survive 2 of the 3
  variants (both when only 2 could be built);
- **peers**: how the region's group moved at the same time, and how the series' sibling replicas
  or zones moved (informational: a fleet-wide move is still a problem; it never refutes a
  finding on its own);
- **changes**: known changes around the window. A deploy, release, merged PR or CI deploy within
  the lead time is a likely cause and AGREES (with the change named); a planned maintenance
  window from the health skill, or a holiday from settings for a traffic drop, DISAGREES
  (expected, not an incident);
- **exclusions**: a person said this series' window is not an anomaly (feedback, stored as a
  per-series exclusion in Vigil settings): the finding is REJECTED.

Verdict: ``rejected`` when coverage or an exclusion disagrees; ``confirmed`` when every check
that ran agrees; ``inconclusive`` when checks disagree. Disagreements are what the validator
agent adjudicates (``vigil.validator``): it is called for those findings only, and whenever the
org turns adjudication off they stay inconclusive.

TOKENS ONLY WHERE JUDGEMENT IS NEEDED (v1.5.3, egress evaluation: 163 of 233 findings were
chronic burns, and 81% of the validator spend went on them). Two cases are settled here, never
by the agent:

- a finding whose kind the detector itself classes as NOT AN INCIDENT (``NOT_INCIDENTS``: a
  chronic burn, a weekly pattern shift, a spike) is ``context``: it stays in the report as
  context, never becomes a problem, and is never queued for the agent;
- on a SPARSE RATE (a per-second rate under one event a minute at its expected level), a finer
  re-query whose deviation is REVERSED and a change point somewhere else together mean a
  5-minute bucket artefact: ``rejected``, deterministically.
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
CHECKS = ("requery", "changepoint", "coverage", "alternate_source", "baseline", "peers",
          "changes", "exclusions")
#: Up-share under which a region is said to have lost scrape targets in the window.
UP_MIN = 0.95
#: A change this long before a finding starts (or inside it) is a candidate cause.
CHANGE_LEAD_S = 2 * 3600
#: Labels that name a replica or a zone of the same series (peers within a region).
REPLICA_LABELS = ("zone", "availability_zone", "az", "replica", "instance", "pod", "node", "host")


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
    #: The validator agent's run: engine, model, tokens and cost (only when it adjudicated).
    cost: Optional[dict] = None
    #: The validator agent may move the finding's window: {start, end} epoch seconds.
    bounds: Optional[dict] = None
    #: A label for the report: "not agent-checked" when the run's validation budget ran out
    #: before the agent reached this finding.
    label: str = ""

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Verdict":
        return cls(str(d["finding_id"]), str(d["verdict"]),
                   [Check(str(c.get("check")), str(c.get("result")), str(c.get("detail") or ""))
                    for c in d.get("checks") or []],
                   adjudicated_by=d.get("adjudicated_by"), note=str(d.get("note") or ""),
                   cost=d.get("cost"), bounds=d.get("bounds"), label=str(d.get("label") or ""))

    def as_dict(self) -> dict:
        out = {"finding_id": self.finding_id, "verdict": self.verdict,
               "checks": [c.as_dict() for c in self.checks],
               "adjudicated_by": self.adjudicated_by, "note": self.note}
        if self.cost is not None:
            out["cost"] = dict(self.cost)
        if self.bounds is not None:
            out["bounds"] = dict(self.bounds)
        if self.label:
            out["label"] = self.label
        return out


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
    #: (key, start, end) -> the share of the region's scrape targets up per step (``up``), or
    #: None when the source cannot say.
    up: Optional[Callable[[SeriesKey, int, int], Optional[Series]]] = None
    #: (key, start, end) -> how many counter resets the signal's counters had in the window, or
    #: None when the source cannot say (or the signal is not a counter).
    resets: Optional[Callable[[SeriesKey, int, int], Optional[int]]] = None
    #: Known changes in and around the period: {kind, at, end?, title, service?, region?, ref?}
    #: with kind deploy | release | pr_merged | ci_deploy | maintenance (``vigil.changes``).
    changes: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    #: Holidays (ISO dates) from Vigil settings.
    holidays: Sequence[str] = field(default_factory=tuple)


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
    notes = []
    if ctx.up is not None:
        try:
            up = ctx.up(f.key, f.start, f.end)
        except Exception:  # noqa: BLE001 — a source that cannot say skips this part
            up = None
        if up is not None and len(up.t):
            uw = _window(up, f.start, f.end)
            uw = uw[~np.isnan(uw)]
            if uw.size:
                share = float(np.min(uw))
                if share < UP_MIN and f.direction == "down":
                    return Check("coverage", "disagree",
                                 f"only {share:.0%} of the region's scrape targets were up during "
                                 "the window: lost targets, not lost traffic")
                notes.append(f"scrape targets up {share:.0%}")
    if ctx.resets is not None and s.meta.counter:
        try:
            n = ctx.resets(f.key, f.start, f.end)
        except Exception:  # noqa: BLE001
            n = None
        if n:
            return Check("coverage", "disagree",
                         f"the counter reset {int(n)} time(s) in the window (a restart): the rate "
                         "around a reset is not a real change")
        if n == 0:
            notes.append("no counter resets")
    return Check("coverage", "agree", f"{1 - missing:.0%} of the window has data"
                 + (f"; {', '.join(notes)}" if notes else ""))


#: The finer re-query is padded this much either side (at most), so the change-point re-check
#: sees the level before and after the window.
REQUERY_PAD_S = 3600
REQUERY_MAX_S = 6 * 3600


def _requery_padded(f: Finding, ctx: Context) -> tuple[Optional[Series], str]:
    """The finer re-query of the window, padded either side when the source allows. Memoised on
    the context so the requery and change-point checks share one source call."""
    memo = ctx.__dict__.setdefault("_fine", {})
    if f.id in memo:
        return memo[f.id]
    if ctx.requery is None:
        memo[f.id] = (None, "no source to re-query")
        return memo[f.id]
    dur = max(int(f.end) - int(f.start), 0)
    pad = max(0, min(REQUERY_PAD_S, max(dur, 1800), (REQUERY_MAX_S - dur) // 2))
    try:
        fine = ctx.requery(f.key, int(f.start) - pad, int(f.end) + pad)
        if fine is None and pad:
            fine = ctx.requery(f.key, int(f.start), int(f.end))
    except Exception as error:  # noqa: BLE001 — a source that fails here skips the check
        memo[f.id] = (None, f"re-query failed: {str(error)[:160]}")
        return memo[f.id]
    if fine is None or not len(fine.t):
        memo[f.id] = (None, "the source returned nothing at a finer step")
        return memo[f.id]
    memo[f.id] = (fine, "")
    return memo[f.id]


def check_requery(f: Finding, ctx: Context) -> Check:
    if ctx.requery is None:
        return Check("requery", "skipped", "no source to re-query")
    if not math.isfinite(f.expected):
        return Check("requery", "skipped", "the finding has no expected value to compare")
    fine, why = _requery_padded(f, ctx)
    if fine is None:
        return Check("requery", "skipped", why)
    dev = _deviation(f, _window(fine, f.start, f.end))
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
                                        f"{REVERSED if not same_way else f'{kept:.0%}'} of "
                                        "what was reported")


def change_point(t: np.ndarray, v: np.ndarray) -> Optional[tuple[int, float]]:
    """The strongest single change in level (binary segmentation on the mean): (time, score),
    score = |mean after - mean before| / pooled robust spread * sqrt(n_l * n_r / n). None when
    there are too few points."""
    m = ~np.isnan(v)
    t, v = t[m], v[m]
    n = len(v)
    if n < 8:
        return None
    c = np.cumsum(v)
    total = c[-1]
    k = np.arange(2, n - 1)
    left = c[k - 1] / k
    right = (total - c[k - 1]) / (n - k)
    mad = float(np.median(np.abs(np.diff(v)))) / 0.6745 / math.sqrt(2) if n > 2 else 0.0
    spread = mad if mad > 0 else (float(np.std(v)) or 1e-9)
    score = np.abs(right - left) / spread * np.sqrt(k * (n - k) / n)
    i = int(np.argmax(score))
    return int(t[k[i]]), float(score[i])


COARSE_STEP_S = 300


def blip_free(v: np.ndarray, step_s: int, bucket_s: int = COARSE_STEP_S) -> np.ndarray:
    """``v`` with blips of up to one coarse bucket removed: a centred rolling median over two
    buckets (and at least 3 points), so a single 5-minute artefact cannot be the change."""
    w = max(3, 2 * int(math.ceil(bucket_s / max(int(step_s), 1))) + 1)
    if len(v) < w:
        return v
    half = w // 2
    pad = np.concatenate([np.full(half, np.nan), np.asarray(v, dtype=float),
                          np.full(half, np.nan)])
    win = np.lib.stride_tricks.sliding_window_view(pad, w)
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            out = np.nanmedian(win, axis=1)
    out[np.isnan(v)] = np.nan
    return out


def check_changepoint(f: Finding, ctx: Context) -> Check:
    """Does the strongest change in the finer re-query sit at the finding's onset?"""
    if f.kind in ("leak", "pattern_shift", "saturation"):
        return Check("changepoint", "skipped", f"a {f.kind.replace('_', ' ')} has no single onset")
    if ctx.requery is None:
        return Check("changepoint", "skipped", "no source to re-query")
    fine, why = _requery_padded(f, ctx)
    if fine is None:
        return Check("changepoint", "skipped", why)
    if int(fine.t[0]) >= int(f.start) - fine.step_s:
        return Check("changepoint", "skipped", "the re-query has no data before the window")
    # A single coarse-bucket blip is not an onset: persistence would never count it. Smooth
    # the finer data with a rolling median as wide as two buckets before looking for the
    # strongest change, and allow a bucket either side of the reported edges.
    v = blip_free(fine.v, fine.step_s, COARSE_STEP_S)
    got = change_point(fine.t, v)
    if got is None:
        return Check("changepoint", "skipped", "too few points at the finer step")
    at, score = got
    dur = max(int(f.end) - int(f.start), 0)
    tol = max(900, 2 * fine.step_s, dur // 4) + COARSE_STEP_S
    near_start = abs(at - int(f.start)) <= tol
    near_end = abs(at - int(f.end)) <= tol
    if near_start or near_end:
        return Check("changepoint", "agree",
                     f"at {fine.step_s}s the level changes {abs(at - int(f.start if near_start else f.end)) // 60} min "
                     f"from the reported {'start' if near_start else 'end'} (score {score:.1f})")
    return Check("changepoint", "disagree",
                 f"at {fine.step_s}s the strongest change is {abs(at - int(f.start)) // 60} min from "
                 "the reported start: another event, or an artefact of 5-minute buckets")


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


def _suspect_week(b: Series) -> Optional[int]:
    """Which baseline week (0 = oldest) is most unlike the others: the one whose median level is
    furthest from the median of the weekly medians. None with fewer than 3 weeks."""
    from .detect.baseline_how import WEEK_S

    n_week = WEEK_S // b.step_s
    weeks = len(b.t) // n_week
    if weeks < 3:
        return None
    meds = []
    for w in range(weeks):
        seg = b.v[w * n_week:(w + 1) * n_week]
        seg = seg[~np.isnan(seg)]
        meds.append(float(np.median(seg)) if seg.size else math.nan)
    arr = np.array(meds)
    if np.isnan(arr).all():
        return None
    centre = float(np.nanmedian(arr))
    dev = np.abs(arr - centre)
    dev[np.isnan(dev)] = np.inf
    return int(np.argmax(dev))


def _drop_week(b: Series, week: int) -> Optional[Series]:
    from .detect.baseline_how import WEEK_S

    n_week = WEEK_S // b.step_s
    keep = np.ones(len(b.t), dtype=bool)
    keep[week * n_week:(week + 1) * n_week] = False
    if keep.sum() < n_week:
        return None
    # The dropped week's slots stay on the grid as missing, so the weekly alignment holds.
    v = b.v.copy()
    v[~keep] = np.nan
    vol = None if b.volume is None else b.volume.copy()
    if vol is not None:
        vol[~keep] = np.nan
    return Series(b.key, b.meta, b.step_s, b.t.copy(), v, vol)


def baseline_variants(b: Series, pulled: int) -> list[tuple[str, Optional[Series]]]:
    """The baseline variants a finding must survive: 3 weeks, 5 weeks (when 5 were pulled) and
    the suspect week dropped."""
    from .detect.baseline_how import WEEK_S

    weeks = len(b.t) * b.step_s // WEEK_S
    out: list[tuple[str, Optional[Series]]] = []
    if weeks >= 4:
        out.append(("3 weeks", _trim_weeks(b, keep_oldest_out=weeks - 3)))
    if weeks >= 5 and pulled >= 5:
        out.append(("5 weeks", _trim_weeks(b, keep_oldest_out=weeks - 5)))
    suspect = _suspect_week(b)
    if suspect is not None:
        out.append((f"suspect week {suspect + 1} of {weeks} dropped", _drop_week(b, suspect)))
    elif weeks >= 2:
        out.append(("last week dropped", _trim_weeks(b, drop_recent=1)))
    return [(n, v) for n, v in out if v is not None]


def check_baseline(f: Finding, ctx: Context) -> Check:
    """Does the finding survive a different baseline? 3 weeks, 5 weeks and the suspect week
    dropped; it must survive 2 of 3 (all, when fewer variants could be built)."""
    s, b = ctx.series.get(f.key), ctx.baseline.get(f.key)
    if s is None or b is None:
        return Check("baseline", "skipped", "no baseline weeks to vary")
    if f.kind == "peer_outlier":
        return _peer_history(f, ctx)
    variants = baseline_variants(b, ctx.baseline_weeks_pulled)
    if not variants:
        from .detect.baseline_how import WEEK_S

        return Check("baseline", "skipped",
                     f"only {len(b.t) * b.step_s // WEEK_S} baseline week(s) were pulled")
    held = [n for n, v in variants if _survives(f, s, v, ctx)]
    need = min(2, len(variants))
    note = "" if any(n == "5 weeks" for n, _v in variants) else "; 5 weeks not pulled"
    lost = [n for n, _v in variants if n not in held]
    if len(held) >= need:
        return Check("baseline", "agree", f"holds with {', '.join(held)} ({len(held)} of "
                                          f"{len(variants)}){note}"
                     + (f"; gone with {', '.join(lost)}" if lost else ""))
    return Check("baseline", "disagree", f"gone with {', '.join(lost)} (holds with "
                                         f"{len(held)} of {len(variants)}){note}")


def _moved(f: Finding, s: Series, b: Optional[Series]) -> Optional[bool]:
    w = _window(s, f.start, f.end)
    w = w[~np.isnan(w)]
    if b is None or not w.size:
        return None
    ref = b.v[~np.isnan(b.v)]
    if not ref.size:
        return None
    med, spread = float(np.median(ref)), float(np.median(np.abs(ref - np.median(ref)))) or 1e-9
    dev = (float(np.median(w)) - med) / (1.4826 * spread)
    return (dev > 3) if f.direction == "up" else (dev < -3)


def _replica_peers(f: Finding, ctx: Context) -> Optional[str]:
    """Siblings of the series in the same region: the same signal and service, differing only
    in a replica or zone label. None when there are none."""
    names = {k for k, _v in f.key.labels if k in REPLICA_LABELS}
    if not names:
        return None
    rest = tuple((k, v) for k, v in f.key.labels if k not in names)
    sibs = [k for k in ctx.series if k != f.key and k.signal == f.key.signal
            and k.region == f.key.region and k.service == f.key.service
            and tuple((a, b) for a, b in k.labels if a not in names) == rest]
    moved = seen = 0
    for k in sibs:
        got = _moved(f, ctx.series[k], ctx.baseline.get(k))
        if got is None:
            continue
        seen += 1
        moved += int(got)
    if not seen:
        return None
    label = sorted(names)[0]
    return (f"{moved} of {seen} other {label}s moved too"
            + (" (all of them: region-wide)" if moved == seen else
               " (only this one)" if moved == 0 else ""))


def check_peers(f: Finding, ctx: Context) -> Check:
    region = f.key.region
    peers = sorted({r for g, rs in ctx.groups.items() if region in rs for r in rs} - {region})
    replicas = _replica_peers(f, ctx)
    if not region or not peers:
        if replicas:
            return Check("peers", "agree", replicas)
        return Check("peers", "skipped", "no peer regions")
    moved, seen = 0, 0
    for r in peers:
        k = SeriesKey(f.key.signal, r, f.key.service, f.key.labels)
        s, b = ctx.series.get(k), ctx.baseline.get(k)
        if s is None:
            continue
        got = _moved(f, s, b)
        if got is None:
            continue
        seen += 1
        moved += int(got)
    if not seen:
        if replicas:
            return Check("peers", "agree", replicas)
        return Check("peers", "skipped", "no peer data for this signal")
    return Check("peers", "agree",
                 f"{moved} of {seen} peer regions moved the same way at the same time"
                 + (" (fleet-wide)" if moved > seen / 2 else " (local to this region)")
                 + (f"; {replicas}" if replicas else ""))


CAUSE_KINDS = ("deploy", "release", "pr_merged", "ci_deploy", "config")


def _applies(c: Mapping[str, Any], key: SeriesKey) -> bool:
    """A change applies to a series when it names no service/region, or names its own."""
    svc, reg = c.get("service"), c.get("region")
    services = svc if isinstance(svc, (list, tuple)) else ([svc] if svc else [])
    regions = reg if isinstance(reg, (list, tuple)) else ([reg] if reg else [])
    return ((not services or key.service in services or "*" in services)
            and (not regions or key.region in regions or "*" in regions))


def _day(ts: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def check_changes(f: Finding, ctx: Context) -> Check:
    """Known changes: a planned maintenance window or a holiday explains the finding (disagree);
    a deploy/release/merged PR just before or inside it is a likely cause (agree, named)."""
    if not ctx.changes and not ctx.holidays:
        return Check("changes", "skipped", "no change feed, maintenance windows or holidays")
    for c in ctx.changes:
        if str(c.get("kind")) != "maintenance" or not _applies(c, f.key):
            continue
        cs, ce = int(c.get("at") or 0), int(c.get("end") or c.get("at") or 0)
        if cs - 300 <= f.start and f.end <= ce + 300:
            return Check("changes", "disagree",
                         f"inside planned maintenance: {str(c.get('title') or 'maintenance')[:120]}")
    if ctx.holidays and f.direction == "down" and f.key and _kind_of(f, ctx) in (
            "traffic", "business", "other"):
        days = {_day(f.start), _day(max(f.start, f.end - 1))}
        hit = sorted(days & set(ctx.holidays))
        if hit:
            return Check("changes", "disagree", f"a traffic drop on a holiday ({hit[0]})")
    # A slow problem (a leak, a drift) shows hours after the change that started it.
    lead = 24 * 3600 if f.kind in ("leak", "pattern_shift", "saturation") else CHANGE_LEAD_S
    near = [c for c in ctx.changes if str(c.get("kind")) in CAUSE_KINDS and _applies(c, f.key)
            and f.start - lead <= int(c.get("at") or 0) <= f.end]
    near.sort(key=lambda c: abs(int(f.start) - int(c.get("at") or 0)))
    if near:
        c = near[0]
        lead = (int(f.start) - int(c.get("at") or 0)) // 60
        when = f"{lead} min before it started" if lead >= 0 else f"{-lead} min after it started"
        more = f" (+{len(near) - 1} more)" if len(near) > 1 else ""
        return Check("changes", "agree",
                     f"{str(c.get('kind')).replace('_', ' ')} {str(c.get('title') or c.get('ref') or '')[:100]}"
                     f" {when}{more}: a likely cause")
    return Check("changes", "agree", "no known change around the window")


def _kind_of(f: Finding, ctx: Context) -> str:
    s = ctx.series.get(f.key)
    return s.meta.kind if s is not None else "other"


def check_exclusions(f: Finding, ctx: Context) -> Check:
    settings = ctx.settings
    if settings is None or not getattr(settings, "series_overrides", None):
        return Check("exclusions", "skipped", "no exclusion windows")
    w = settings.excluded(f.key, int(f.start), int(f.end))
    if w is None:
        return Check("exclusions", "skipped", "not in an exclusion window")
    return Check("exclusions", "disagree",
                 "a person marked this window as not an anomaly"
                 + (f" ({w.get('reason')})" if w.get("reason") else ""))


#: The word the requery check uses for a deviation the other way round (the reject rule reads it).
REVERSED = "reversed"
#: Units of a per-second rate (Grafana's names and the usual spellings).
RATE_UNITS = frozenset({"reqps", "rps", "ops", "opsps", "cps", "iops", "wps", "rate", "persec",
                        "/s", "short/s", "eps", "mps", "pps"})
#: A rate under this many events a minute at its expected level is sparse: at a 1-minute step
#: most buckets hold zero or one event, and a 5-minute bucket's "deviation" is noise.
SPARSE_EVENTS_PER_MIN = 1.0
CONTEXT_NOTE = ("a {kind} is context, not an incident (the detector classes it so): settled "
                "without the agent, kept in the report, never a problem")
REJECT_NOTE = ("rejected without the agent: on a sparse rate, the finer re-query reverses the "
               "deviation and the change point is elsewhere (a 5-minute bucket artefact)")


def is_sparse_rate(f: Finding, ctx: Context) -> bool:
    """A per-second rate (a counter's rate, or a rate unit) whose expected level is under
    ``SPARSE_EVENTS_PER_MIN`` events a minute."""
    s = ctx.series.get(f.key)
    meta = s.meta if s is not None else None
    unit = str(getattr(meta, "unit", "") or "").strip().lower()
    rate = bool(getattr(meta, "counter", False)) or unit in RATE_UNITS or unit.endswith("/s")
    if not rate or not math.isfinite(f.expected):
        return False
    return abs(float(f.expected)) * 60.0 < SPARSE_EVENTS_PER_MIN


def artefact_on_sparse_rate(f: Finding, checks: Sequence[Check], ctx: Context) -> bool:
    """The deterministic reject: the requery came back reversed AND the change point disagrees,
    on a sparse rate signal. Reads the checks' own results; queries nothing."""
    by = {c.check: c for c in checks}
    rq, cp = by.get("requery"), by.get("changepoint")
    return (rq is not None and rq.result == "disagree" and f" {REVERSED} " in f" {rq.detail} "
            and cp is not None and cp.result == "disagree" and is_sparse_rate(f, ctx))


def settle(f: Finding, checks: Sequence[Check]) -> tuple[str, str]:
    """The verdict and note for a finding whose checks are in (no agent): ``context`` for a kind
    that is not an incident, else :func:`decide`."""
    from .detect.windows import NOT_INCIDENTS

    if f.kind in NOT_INCIDENTS:
        return "context", CONTEXT_NOTE.format(kind=f.kind.replace("_", " "))
    return decide(checks), ""


def verify(findings: Sequence[Finding], ctx: Context) -> list[Verdict]:
    """Run every check on every finding; deterministic for the same input."""
    out = []
    for f in findings:
        checks = [check_requery(f, ctx), check_changepoint(f, ctx), check_coverage(f, ctx),
                  check_alternate(f, ctx), check_baseline(f, ctx), check_peers(f, ctx),
                  check_changes(f, ctx), check_exclusions(f, ctx)]
        verdict, note = settle(f, checks)
        if verdict == "inconclusive" and artefact_on_sparse_rate(f, checks, ctx):
            verdict, note = "rejected", REJECT_NOTE
        out.append(Verdict(f.id, verdict, checks, note=note))
    return out


def decide(checks: Sequence[Check]) -> str:
    by = {c.check: c for c in checks}
    for hard in ("coverage", "exclusions"):
        if by.get(hard) and by[hard].result == "disagree":
            return "rejected"
    ran = [c for c in checks if c.result != "skipped" and c.check != "peers"]
    if any(c.result == "disagree" for c in ran):
        return "inconclusive"
    return "confirmed" if ran else "inconclusive"


def disagreements(verdicts: Sequence[Verdict]) -> list[Verdict]:
    """What the validator agent adjudicates: findings whose checks disagree (inconclusive)."""
    return [v for v in verdicts if v.verdict == "inconclusive"]
