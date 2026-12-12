"""Synthetic series with known injected anomalies, for Vigil's tests and replay fixtures.

Every series has a daily cycle (busiest mid-afternoon), a weekend dip, optional weekly growth
and noise appropriate to its kind. ``make`` returns the report period, the baseline weeks
before it, and the labels of anything injected. All randomness comes from a seeded
``numpy.random.Generator``, so a seed always yields the same series.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from boss_engine.vigil.series import Series, SeriesKey, SignalMeta
from boss_engine.vigil.tz import local_seconds, local_weekday, utc_offsets

STEP = 300
DAY = 86400
WEEK = 7 * DAY
# Monday 2026-11-30 00:00 UTC: report periods start on a Monday (real calendar, so weekday and
# weekend classes in local time line up with the detectors' own).
REPORT_START = 1_795_996_800
DAY_PTS = DAY // STEP


@dataclass
class Label:
    type: str
    key: SeriesKey
    start: int
    end: int
    expect: Optional[str]            # finding kind expected, or None (must stay quiet)

    def to_dict(self) -> dict:
        return {"type": self.type, "key": self.key.to_dict(), "start": self.start,
                "end": self.end, "expect": self.expect}


@dataclass
class Case:
    series: Series
    baseline: Series
    labels: list[Label] = field(default_factory=list)
    name: str = ""


KIND_DEFAULTS = {
    "traffic": dict(base=60.0, daily_amp=0.5, weekly_amp=0.3, noise=0.04, unit="req/s",
                    direction="both"),
    "latency": dict(base=120.0, daily_amp=0.12, weekly_amp=0.05, noise=0.05, unit="ms",
                    direction="up_bad", quantile=0.95),
    "errors": dict(base=0.0004, daily_amp=0.1, weekly_amp=0.0, noise=0.0, unit="ratio",
                   direction="up_bad"),
    "saturation": dict(base=55.0, daily_amp=0.08, weekly_amp=0.05, noise=0.01, unit="%",
                       direction="up_bad"),
    "other": dict(base=1000.0, daily_amp=0.3, weekly_amp=0.15, noise=0.03, unit=None,
                  direction="both"),
}


def _shape(t: np.ndarray, daily_amp: float, weekly_amp: float,
           tz: Optional[str] = None) -> np.ndarray:
    """Busiest at 14:00 local time, quieter at weekends (local calendar)."""
    off = utc_offsets(tz, t)
    hour = (local_seconds(t, off) % DAY) / 3600.0
    dow = local_weekday(t, off)                     # 0 = Monday
    daily = 1.0 + daily_amp * np.cos(2 * np.pi * (hour - 14.0) / 24.0)
    weekend = np.where(dow >= 5, 1.0 - weekly_amp, 1.0)
    return daily * weekend


def _noise(rng: np.random.Generator, model: str, n: int, sd: float) -> np.ndarray:
    if model == "iid":
        return rng.normal(0, sd, n)
    if model == "ar1":
        e = rng.normal(0, sd * np.sqrt(1 - 0.9 ** 2), n)
        out = np.zeros(n)
        for i in range(1, n):
            out[i] = 0.9 * out[i - 1] + e[i]
        return out
    if model == "t2":
        return np.clip(rng.standard_t(2, n) * sd * 0.7, -2, 2)
    if model == "bursty":
        day_eff = np.repeat(rng.normal(0, 0.08, n // DAY_PTS + 1), DAY_PTS)[:n]
        h = rng.normal(0, 0.06 * np.sqrt(1 - 0.8 ** 2), n // 12 + 1)
        hh = np.zeros_like(h)
        for i in range(1, len(h)):
            hh[i] = 0.8 * hh[i - 1] + h[i]
        return day_eff + np.repeat(hh, 12)[:n] + rng.normal(0, sd / 2, n)
    raise ValueError(f"unknown noise model {model!r}")


def make(seed: int, kind: str = "traffic", *, signal: Optional[str] = None,
         region: str = "r1", service: str = "svc", hist_weeks: int = 4, report_days: int = 7,
         trend_per_week: float = 0.0, base: Optional[float] = None, volume_base: float = 4000.0,
         counter: bool = False, jitter: bool = True, heavy_tails: bool = True,
         missing: float = 0.005, tz: Optional[str] = None, noise_model: str = "default",
         report_start: int = REPORT_START, **over) -> Case:
    """A clean series of ``kind`` with ``hist_weeks`` of baseline before a report period.

    With ``jitter`` the daily amplitude and noise level vary by series (+/-30%, 0.6-1.6x);
    ``heavy_tails`` draws gauge noise from a Student t (5 degrees of freedom) instead of a
    normal, so natural outliers occur; ``missing`` drops that share of points at random.
    ``tz`` puts the daily and weekly shape in that local time (daylight saving included).
    ``noise_model`` replaces the kind's noise with ``iid`` (normal), ``ar1`` (autocorrelated,
    phi 0.9), ``t2`` (Student t, 2 degrees of freedom, clipped) or ``bursty`` (a level effect
    per day of 8%, hour-scale AR bursts, and white noise), as multiplicative noise.
    """
    rng = np.random.default_rng(seed)
    p = dict(KIND_DEFAULTS[kind])
    if jitter:
        p["daily_amp"] *= float(rng.uniform(0.7, 1.3))
        p["noise"] *= float(rng.uniform(0.6, 1.6))
    p.update(over)
    if base is not None:
        p["base"] = base
    start = report_start - hist_weeks * WEEK
    n = (hist_weeks * WEEK + report_days * DAY) // STEP
    t = start + STEP * np.arange(n, dtype=np.int64)
    weeks_from_report = (t - report_start) / WEEK
    growth = (1.0 + trend_per_week) ** weeks_from_report
    shape = _shape(t, p["daily_amp"], p["weekly_amp"], tz)
    level = p["base"] * shape * growth
    if noise_model != "default":
        level = level * np.exp(_noise(rng, noise_model, n, p["noise"]))
        p["noise"] = 0.0
    volume = None
    if kind == "traffic":
        lam = level * STEP
        v = rng.poisson(lam) * (1.0 + rng.normal(0, p["noise"], n)) / STEP
    elif kind == "latency":
        eps = rng.standard_t(5, n) * 0.8 if heavy_tails else rng.normal(0, 1, n)
        v = level * np.exp(p["noise"] * eps)
        volume = np.round(volume_base * _shape(t, 0.5, 0.3, tz))
    elif kind == "errors":
        volume = rng.poisson(volume_base * _shape(t, 0.5, 0.3, tz)).astype(float)
        e = rng.binomial(volume.astype(np.int64), np.clip(level, 0, 1))
        v = np.where(volume > 0, e / np.maximum(volume, 1), np.nan)
    else:
        eps = rng.standard_t(5, n) * 0.8 if heavy_tails else rng.normal(0, 1, n)
        v = level * (1.0 + p["noise"] * eps)
    miss = rng.random(n) < missing if missing > 0 else np.zeros(n, dtype=bool)
    meta = SignalMeta(kind=kind, direction=p["direction"], unit=p["unit"], counter=counter,
                      quantile=p.get("quantile"), plane=p.get("plane"))
    key = SeriesKey(signal=signal or f"{kind}_{seed}", region=region, service=service)
    split = hist_weeks * WEEK // STEP
    vol_h = None if volume is None else volume[:split].astype(float)
    vol_r = None if volume is None else volume[split:].astype(float)
    if counter:   # a cumulative counter: events keep counting while a scrape is missed
        v = np.cumsum(np.nan_to_num(v) * STEP)
    v = np.where(miss, np.nan, v)
    bl = Series(key=key, meta=meta, step_s=STEP, t=t[:split].copy(), v=v[:split].astype(float),
                volume=vol_h)
    cur = Series(key=key, meta=meta, step_s=STEP, t=t[split:].copy(), v=v[split:].astype(float),
                 volume=vol_r)
    return Case(series=cur, baseline=bl, name=f"{kind}-{seed}")


# ---------------------------------------------------------------------------------------------
# Injections: each mutates the report period (or the baseline) and appends a label.
# ---------------------------------------------------------------------------------------------

def _idx(case: Case, start_s: int) -> int:
    return int((start_s - case.series.start) // STEP)


def _label(case: Case, typ: str, a: int, b: int, expect: Optional[str]) -> Case:
    t = case.series.t
    case.labels.append(Label(type=typ, key=case.series.key, start=int(t[a]),
                             end=int(t[min(b, len(t) - 1)]) + STEP, expect=expect))
    return case


def _at(case: Case, rng: np.random.Generator, dur_pts: int, *, busy: bool = True) -> int:
    """A start index inside the report, on a weekday during busy hours (when ``busy``)."""
    n = len(case.series)
    for _ in range(200):
        a = int(rng.integers(DAY_PTS // 2, n - dur_pts - DAY_PTS // 4))
        hour = (int(case.series.t[a]) % DAY) / 3600
        dow = ((int(case.series.t[a]) // DAY) + 3) % 7
        if not busy or (9 <= hour <= 18 and dow < 5):
            return a
    return n // 2


def spike(case: Case, rng, mag: float = 1.5, dur_min: int = 30) -> Case:
    k = dur_min * 60 // STEP
    a = _at(case, rng, k)
    case.series.v[a:a + k] *= 1.0 + mag
    return _label(case, "spike", a, a + k - 1, "anomaly")


def dip(case: Case, rng, mag: float = 0.6, dur_min: int = 45) -> Case:
    k = dur_min * 60 // STEP
    a = _at(case, rng, k)
    case.series.v[a:a + k] *= 1.0 - mag
    return _label(case, "dip", a, a + k - 1, "anomaly")


def level_shift(case: Case, rng, mag: float = 0.6, dur_h: float = 30) -> Case:
    k = int(dur_h * 3600 // STEP)
    a = _at(case, rng, k)
    case.series.v[a:a + k] *= 1.0 + mag
    return _label(case, "level_shift", a, a + k - 1, "anomaly")


def leak(case: Case, rng, per_day: float = 6.0) -> Case:
    """Linear rise (in the series' units per day) from day 1.5 to the end."""
    n = len(case.series)
    a = int(1.5 * DAY_PTS)
    ramp = np.arange(n - a) * STEP / DAY * per_day
    case.series.v[a:] += ramp
    return _label(case, "leak", a, n - 1, "leak")


def drop_to_zero(case: Case, rng, dur_min: int = 60) -> Case:
    k = dur_min * 60 // STEP
    a = _at(case, rng, k)
    case.series.v[a:a + k] = 0.0
    return _label(case, "drop_to_zero", a, a + k - 1, "anomaly")


def gradual_decline(case: Case, rng, floor: float = 0.3, ramp_h: int = 10,
                    hold_h: int = 10) -> Case:
    r, h = ramp_h * 3600 // STEP, hold_h * 3600 // STEP
    a = _at(case, rng, r + h, busy=False)
    f = np.concatenate([np.linspace(1.0, floor, r), np.full(h, floor)])
    case.series.v[a:a + r + h] *= f
    return _label(case, "gradual_decline", a, a + r + h - 1, "anomaly")


def pattern_change(case: Case, rng, shift_h: float = 10.0) -> Case:
    """The daily peak moves by ``shift_h`` hours for the whole report period.

    A balanced reshape: the week's total is kept (the series' own amplitude may differ from
    the kind's default, so the reshaped values are rescaled to the original total).
    """
    s = case.series
    p = KIND_DEFAULTS[s.meta.kind]
    old = _shape(s.t, p["daily_amp"], p["weekly_amp"])
    new = _shape(s.t - int(shift_h * 3600), p["daily_amp"], p["weekly_amp"])
    total = float(np.nansum(s.v))
    s.v[:] = s.v * new / old
    s.v[:] *= total / float(np.nansum(s.v))
    return _label(case, "pattern_change", 0, len(s) - 1, "pattern_shift")


def latency_regression(case: Case, rng, factor: float = 1.8, dur_h: float = 3.0) -> Case:
    k = int(dur_h * 3600 // STEP)
    a = _at(case, rng, k)
    case.series.v[a:a + k] *= factor
    return _label(case, "latency_regression", a, a + k - 1, "anomaly")


def error_burst(case: Case, rng, ratio: float = 0.03, dur_min: int = 45) -> Case:
    k = dur_min * 60 // STEP
    a = _at(case, rng, k)
    s = case.series
    n = s.volume[a:a + k].astype(np.int64)
    s.v[a:a + k] = rng.binomial(n, ratio) / np.maximum(n, 1)
    return _label(case, "error_burst", a, a + k - 1, "anomaly")


def counter_reset(case: Case, rng) -> Case:
    """A process restart: the counter drops to zero and counts up again (must stay quiet)."""
    assert case.series.meta.counter
    a = _at(case, rng, 6)
    v = case.series.v
    v[a:] -= v[a - 1]
    v[a:] = np.maximum(v[a:], 0.0)
    return _label(case, "counter_reset", a, a, None)


def data_gap(case: Case, rng, dur_h: float = 2.0) -> Case:
    k = int(dur_h * 3600 // STEP)
    a = _at(case, rng, k)
    case.series.v[a:a + k] = np.nan
    return _label(case, "data_gap", a, a + k - 1, None)


def holiday_baseline(case: Case, rng, factor: float = 0.4) -> Case:
    """One baseline week at 40% of normal (a holiday); the report must stay quiet."""
    b = case.baseline
    w = int(rng.integers(0, max(1, len(b) // (WEEK // STEP))))
    a = w * (WEEK // STEP)
    b.v[a:a + WEEK // STEP] *= factor
    return _label(case, "holiday_baseline", 0, len(case.series) - 1, None)


# Magnitude ranges drawn per seed when the caller does not fix them: from obvious down to
# below the default floors (e.g. latency +15%, errors +0.2pp), so the replay measures the
# detectors rather than the generator, and recall below 1.0 is expected.
RANGES: dict[str, dict[str, tuple[float, float]]] = {
    "spike": {"mag": (0.15, 2.0), "dur_min": (15, 60)},
    "dip": {"mag": (0.15, 0.7), "dur_min": (20, 90)},
    "level_shift": {"mag": (0.1, 0.8), "dur_h": (3, 40)},
    "leak": {"per_day": (2.0, 8.0)},
    "drop_to_zero": {"dur_min": (20, 120)},
    "gradual_decline": {"floor": (0.15, 0.55), "ramp_h": (3, 16), "hold_h": (2, 12)},
    "pattern_change": {"shift_h": (4.0, 12.0)},
    "latency_regression": {"factor": (1.15, 2.5), "dur_h": (0.5, 6.0)},
    "error_burst": {"ratio": (0.004, 0.05), "dur_min": (15, 90)},
    "data_gap": {"dur_h": (0.5, 6.0)},
    "holiday_baseline": {"factor": (0.3, 0.7)},
}
# Subtle variants: at or under the default floors and thresholds. Recall is expected to drop
# here; precision must not.
SUBTLE: dict[str, dict[str, tuple[float, float]]] = {
    "spike": {"mag": (0.08, 0.3), "dur_min": (10, 30)},
    "dip": {"mag": (0.08, 0.3), "dur_min": (10, 40)},
    "level_shift": {"mag": (0.05, 0.2), "dur_h": (1, 8)},
    "leak": {"per_day": (0.5, 2.5)},
    "drop_to_zero": {"dur_min": (10, 25)},
    "gradual_decline": {"floor": (0.5, 0.8), "ramp_h": (4, 16), "hold_h": (2, 8)},
    "pattern_change": {"shift_h": (1.5, 4.0)},
    "latency_regression": {"factor": (1.08, 1.35), "dur_h": (0.25, 2.0)},
    "error_burst": {"ratio": (0.002, 0.008), "dur_min": (10, 30)},
}
_INT_PARAMS = {"dur_min", "dur_h", "ramp_h", "hold_h"}

INJECTIONS: dict[str, tuple[str, Callable]] = {
    # type: (series kind, injector)
    "spike": ("other", spike),
    "dip": ("other", dip),
    "level_shift": ("other", level_shift),
    "leak": ("saturation", leak),
    "drop_to_zero": ("traffic", drop_to_zero),
    "gradual_decline": ("traffic", gradual_decline),
    "pattern_change": ("traffic", pattern_change),
    "latency_regression": ("latency", latency_regression),
    "error_burst": ("errors", error_burst),
    "data_gap": ("traffic", data_gap),
    "holiday_baseline": ("traffic", holiday_baseline),
}


def injected(typ: str, seed: int, *, region: str = "r1", subtle: bool = False, **kw) -> Case:
    """A series with one injection of ``typ`` (see INJECTIONS, plus counter_reset, sparse).

    The signal is named ``<type>_<seed>`` so cases of different types never share a key.
    Magnitudes are drawn from ``RANGES`` (or ``SUBTLE`` with ``subtle=True``) unless given.
    """
    rng = np.random.default_rng(10_000 + seed)
    sig = f"{typ}_{'subtle_' if subtle else ''}{seed}"
    if typ == "sparse":
        c = make(seed, "traffic", signal=sig, region=region, base=0.3, unit="count", noise=0.0)
        return _label(c, "sparse", 0, len(c.series) - 1, None)
    if typ == "counter_reset":
        c = make(seed, "traffic", signal=sig, region=region, counter=True, unit="count")
        return counter_reset(c, rng)
    kind, fn = INJECTIONS[typ]
    c = make(seed, kind, signal=sig, region=region)
    params = {}
    for name, (lo, hi) in (SUBTLE if subtle else RANGES).get(typ, {}).items():
        val = float(rng.uniform(lo, hi))
        params[name] = int(round(val)) if name in _INT_PARAMS and typ != "data_gap" \
            and name != "dur_h" else val
    params.update(kw)
    return fn(c, rng, **params)


ALL_TYPES = tuple(INJECTIONS) + ("counter_reset", "sparse")
