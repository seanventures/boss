"""Held-out fixtures from the independent statistics review of PR #539.

The generator below is the reviewer's own (``/tmp/vexp2/hard.py`` in the review), kept as
written apart from packaging: it shares no code with ``synth.py``, uses its own noise models
(iid, AR(1), Student t2, and "bursty" with 8% day-level effects and hour-scale AR bursts) and
its own daily/weekly shape in local time (fixed UTC-5, or US daylight saving). Nothing in the
detector was tuned on these numbers after they were reported; they are the real held-out check.
``synth``-based sets (``regression_set.py``, ``replay_fixtures.py``) are regression sets.

Run ``python3 engine/tests/vigil/reviewer_fixtures.py`` for the table.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

_HERE = Path(__file__).resolve().parent
if str(_HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(_HERE.parents[1]))

from boss_engine.vigil.detect import detect  # noqa: E402
from boss_engine.vigil.replay import ReplayLabel, format_table, score  # noqa: E402
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series  # noqa: E402

STEP = 300
DAY = 86400
WEEK = 7 * DAY
N = WEEK // STEP
RS = 1_764_460_800                 # the reviewer's report start (2025-11-30 00:00 UTC)
RS_DST = RS - 4 * WEEK             # report week right after US DST ended (2025-11-02)
DST_END = 1_762_063_200            # 2025-11-02 06:00 UTC


def _utc_offset_h(t, dst):
    if not dst:
        return np.full(t.shape, -5.0)
    return np.where(t < DST_END, -4.0, -5.0)


def gen(seed, kind="traffic", noise="iid", dst=False, rs=RS, hist_weeks=4, base=None, amp=0.5,
        sd=0.04):
    """The reviewer's generator (unchanged logic)."""
    rng = np.random.default_rng(seed)
    n = (hist_weeks + 1) * N
    t = rs - hist_weeks * WEEK + STEP * np.arange(n)
    loc = t + (_utc_offset_h(t, dst) * 3600).astype(np.int64)
    hour = (loc % DAY) / 3600.0
    dow = ((loc // DAY) + 3) % 7
    shape = (1 + amp * np.cos(2 * np.pi * (hour - 14) / 24)) * np.where(dow >= 5, 0.7, 1.0)
    lvl = (base or (60.0 if kind == "traffic" else 120.0 if kind == "latency" else 1000.0)) * shape
    if noise == "iid":
        eps = rng.normal(0, sd, n)
    elif noise == "ar1":
        e = rng.normal(0, sd * np.sqrt(1 - 0.9 ** 2), n)
        eps = np.zeros(n)
        for i in range(1, n):
            eps[i] = 0.9 * eps[i - 1] + e[i]
    elif noise == "t2":
        eps = np.clip(rng.standard_t(2, n) * sd * 0.7, -2, 2)
    else:  # bursty
        day_eff = np.repeat(rng.normal(0, 0.08, n // 288 + 1), 288)[:n]
        h = rng.normal(0, 0.06 * np.sqrt(1 - 0.8 ** 2), n // 12 + 1)
        hh = np.zeros_like(h)
        for i in range(1, len(h)):
            hh[i] = 0.8 * hh[i - 1] + h[i]
        eps = day_eff + np.repeat(hh, 12)[:n] + rng.normal(0, sd / 2, n)
    if kind == "traffic":
        v = rng.poisson(np.maximum(lvl * np.exp(eps), 0) * STEP) / STEP
        unit, d, q = "req/s", "both", None
    elif kind == "latency":
        v = lvl * np.exp(eps)
        unit, d, q = "ms", "up_bad", 0.95
    else:
        v = lvl * np.exp(eps)
        unit, d, q = None, "both", None
    return t, v, unit, d, q


def build(seed, kind, noise, *, name, dst=False, inject=None, rs=RS, hist_weeks=4, **kw):
    t, v, unit, d, q = gen(seed, kind, noise, dst, rs, hist_weeks, **kw)
    split = hist_weeks * N
    lab = inject(v[split:]) if inject else None
    k = SeriesKey(signal=f"{name}_{seed}", region="r1", service="s")
    m = SignalMeta(kind=kind, direction=d, unit=unit, quantile=q)
    b = make_series(k, m, STEP, t[:split], v[:split]) if split else None
    c = make_series(k, m, STEP, t[split:], v[split:])
    return c, b, lab


def window(frac, hours, day=1.6):
    """Multiply by ``frac`` for ``hours`` from ``day`` (the reviewer's ``spike``)."""
    def inj(v):
        a = int(day * 288)
        e = a + int(hours * 12) - 1
        v[a:e + 1] *= frac
        return a, e
    return inj


def _add(out, c, b, lab, typ, expect):
    series, base, labels, types = out
    series.append(c)
    if b is not None:
        base.append(b)
    types[c.key] = typ
    if lab is None:
        labels.append(ReplayLabel(typ, c.key, int(c.t[0]), int(c.t[-1]) + STEP, None))
    else:
        a, e = lab
        labels.append(ReplayLabel(typ, c.key, int(c.t[a]), int(c.t[e]) + STEP, expect))


def fleet():
    """The reviewer's mixed fleet: 100 clean bursty series + 100 strong anomalies, one call."""
    out = ([], [], [], {})
    for i in range(100):
        c, b, _ = build(7000 + i, "other", "bursty", name="fleet_clean")
        _add(out, c, b, None, "fleet_clean_bursty", None)
    for i in range(100):
        c, b, lab = build(8000 + i, "other", "iid", name="fleet_anom", inject=window(0.3, 4))
        _add(out, c, b, lab, "fleet_anomaly", "anomaly")
    return out


def bursty_recall(n=20):
    """Short changes through bursty noise (the reviewer's recall cases), one call per type."""
    cases = (("bursty traffic x0.6 3h", "traffic", 0.6, 3), ("bursty traffic x1.8 1h",
             "traffic", 1.8, 1), ("bursty other x0.6 3h", "other", 0.6, 3),
             ("bursty traffic x0.5 3h", "traffic", 0.5, 3), ("bursty traffic x2.2 1h",
             "traffic", 2.2, 1))
    sets = []
    for typ, kind, frac, hours in cases:
        out = ([], [], [], {})
        for i in range(n):
            c, b, lab = build(1000 + i, kind, "bursty", name=typ.replace(" ", "_"),
                              inject=window(frac, hours))
            _add(out, c, b, lab, typ, "anomaly")
        sets.append((out, None))
    return sets


def clean_batteries(n=20):
    sets = []
    for kind in ("traffic", "other", "latency"):
        for noise in ("iid", "ar1", "t2", "bursty"):
            out = ([], [], [], {})
            for i in range(n):
                c, b, _ = build(1000 + i, kind, noise, name=f"clean_{kind}_{noise}")
                _add(out, c, b, None, f"clean {kind}/{noise}", None)
            sets.append((out, None))
        out = ([], [], [], {})
        for i in range(n):
            c, b, _ = build(1000 + i, kind, "iid", name=f"dst_{kind}", dst=True, rs=RS_DST)
            _add(out, c, b, None, f"DST week {kind} (tz set)", None)
        sets.append((out, {"r1": "America/New_York"}))
    return sets


def replay(n: int = 20):
    """Every reviewer set, each through its own ``detect`` call, scored together."""
    t0 = time.perf_counter()
    findings, labels, types = [], [], {}
    for (series, base, lab, ty), tzs in [(fleet(), None)] + bursty_recall(n) + \
            clean_batteries(n):
        findings += detect(series, baseline=base or None, timezones=tzs)
        labels += lab
        types.update(ty)
    res = score(findings, labels, types)
    res.seconds = time.perf_counter() - t0
    return res


if __name__ == "__main__":
    res = replay()
    print(format_table(res))
    if "-v" in sys.argv:
        for f in res.false_positives:
            print("FP", f.key.signal, f.kind, f.direction, round(f.z, 1), f"{f.p_value:.1e}",
                  f.severity, sorted(f.detectors), f.notes[:2])
