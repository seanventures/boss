"""Cases from the independent statistics review of the detection suite (PR #539).

Each helper builds a batch of series with ``synth.make`` (noise models iid, ar1, t2 and
bursty; local-time shapes with daylight saving; 0-4 baseline weeks), optionally injects one
change per series, runs ``detect`` once over the batch and counts what came back. The tests in
``test_review_cases.py`` pin the outcomes the review asked for.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from boss_engine.vigil.detect import detect
from boss_engine.vigil.series import make_series

from . import synth

STEP = synth.STEP
DAY_PTS = synth.DAY_PTS
# The report week right after a change, in each direction and on both sides of the Atlantic.
# Report periods start on the Monday after the change; four baseline weeks precede it.
DST_WEEKS = {
    "us_autumn": ("America/New_York", 1_793_577_600),   # Mon 2026-11-02 (change Sun 11-01)
    "us_spring": ("America/New_York", 1_773_014_400),   # Mon 2026-03-09 (change Sun 03-08)
    "eu_autumn": ("Europe/Berlin", 1_792_972_800),      # Mon 2026-10-26 (change Sun 10-25)
    "eu_spring": ("Europe/Berlin", 1_774_828_800),      # Mon 2026-03-30 (change Sun 03-29)
}

Inject = Callable[[np.ndarray, np.random.Generator], tuple[int, int]]


@dataclass
class Outcome:
    n: int
    series_with_fp: int = 0
    fp_findings: int = 0
    detected: int = 0
    pattern_shifts: int = 0
    severities: list[int] = field(default_factory=list)   # max severity per detected series
    findings: list = field(default_factory=list)


def batch(n: int, kind: str, model: str = "iid", *, inject: Optional[Inject] = None,
          tz: Optional[str] = None, report_start: int = synth.REPORT_START,
          hist_weeks: int = 4, settings=None, seed0: int = 1000, pass_tz: bool = True,
          **make_kw) -> Outcome:
    series, base, labels = [], [], {}
    for i in range(n):
        c = synth.make(seed0 + i, kind, signal=f"{kind}_{model}_{seed0 + i}", tz=tz,
                       noise_model=model, report_start=report_start, hist_weeks=hist_weeks,
                       missing=0.0, jitter=False, **make_kw)
        s = c.series
        if inject is not None:
            labels[s.key] = inject(s.v, np.random.default_rng(seed0 + i + 99))
        series.append(s)
        if hist_weeks:
            base.append(c.baseline)
    tzs = {"r1": tz} if tz and pass_tz else None
    f = detect(series, settings, baseline=base or None, timezones=tzs)
    out = Outcome(n=n, findings=f)
    by: dict = {}
    for x in f:
        by.setdefault(x.key, []).append(x)
    out.pattern_shifts = sum(1 for x in f if x.kind == "pattern_shift")
    for s in series:
        mine = [x for x in by.get(s.key, []) if x.kind != "pattern_shift"]
        if inject is None:
            if mine:
                out.series_with_fp += 1
                out.fp_findings += len(mine)
            continue
        a, e = labels[s.key]
        t0, t1 = int(s.t[a]), int(s.t[e]) + STEP
        hit = [x for x in mine if x.start < t1 and x.end > t0]
        out.fp_findings += len(mine) - len(hit)
        if hit:
            out.detected += 1
            out.severities.append(max(x.severity for x in hit))
    return out


def shift(frac: float, start_day: float = 2.5, hours: Optional[float] = None) -> Inject:
    """Multiply by ``frac`` from ``start_day`` (2.5 = Wednesday noon) to the end, or for
    ``hours``."""
    def inj(v, rng):
        a = int(start_day * DAY_PTS)
        e = len(v) - 1 if hours is None else a + int(hours * 12) - 1
        v[a:e + 1] *= frac
        return a, e
    return inj


def daytime(frac: float, h0: int = 12, h1: int = 4) -> Inject:
    """Multiply by ``frac`` from ``h0`` to ``h1`` (next day) UTC, every day: a 16-hour outage
    of the busy part of each day, which reshapes the weekly profile."""
    def inj(v, rng):
        idx = np.arange(len(v))
        hour = (idx % DAY_PTS) / 12
        m = (hour >= h0) | (hour < h1)
        v[m] *= frac
        a = np.flatnonzero(m)
        return int(a[0]), int(a[-1])
    return inj


def region_set(seed: int, regions, kind: str = "traffic", model: str = "iid",
               phase_h=None, bad: Optional[str] = None, frac: float = 1.0,
               tzs: Optional[dict] = None):
    """One signal in several regions of different size (and optionally daily phase or
    timezone); ``bad`` is multiplied by ``frac`` for 3 hours on Wednesday afternoon."""
    series, base = [], []
    for j, r in enumerate(regions):
        tz = (tzs or {}).get(r)
        c = synth.make(seed * 10 + j, kind, signal=f"{kind}_sig{seed}", region=r, service="s",
                       noise_model=model, missing=0.0, jitter=False, tz=tz,
                       base=(60.0 if kind == "traffic" else 120.0) * (1 + j * 0.7))
        v = np.concatenate([c.baseline.v, c.series.v])
        if phase_h:
            v = np.roll(v, int(phase_h[j] * 12))
        if r == bad:
            a = len(c.baseline.v) + int(2.5 * DAY_PTS)
            v[a:a + 36] *= frac
        nb = len(c.baseline.v)
        base.append(make_series(c.series.key, c.series.meta, STEP, c.baseline.t, v[:nb]))
        series.append(make_series(c.series.key, c.series.meta, STEP, c.series.t, v[nb:]))
    return series, base
