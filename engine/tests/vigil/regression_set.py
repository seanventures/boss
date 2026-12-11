"""Regression set for the review's hard situations (built on ``synth``).

It was written after the first review round and is not tuned on, but it shares the ``synth``
generator with the code it tests, so it is a **regression set**, not a held-out check. The
held-out check is ``reviewer_fixtures.py``, built on the independent reviewer's own generator.
It mixes the situations the review found hard, in combinations the other fixtures do not
have, and is scored with the replay harness:

- ``dst_outage``: local-time traffic in the week after a daylight-saving change (EU autumn,
  US spring) with a 2-hour x0.3 outage in local business hours;
- ``dst_clean``: the same weeks with nothing injected (must stay quiet);
- ``short_shift``: 1, 2 or 3 baseline weeks of bursty noise (day-level variance) and a 6-hour
  x1.6 level shift;
- ``short_clean``: the same histories, nothing injected;
- ``partial_day``: traffic at x0.5 from 09:00 to 13:00 local on two consecutive weekdays;
- ``gap_outage``: a 2-hour x0.2 outage whose middle 40 minutes are missing;
- ``peer_tz``: one latency signal in four regions in four timezones, one region x1.6 for
  4 hours (the other regions must stay quiet);
- ``mixed_clean``: clean series of every kind in random timezones.

Run ``python3 engine/tests/vigil/regression_set.py`` for the table.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

_HERE = Path(__file__).resolve().parent
if str(_HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(_HERE.parents[1]))

from boss_engine.vigil.detect import detect  # noqa: E402
from boss_engine.vigil.replay import ReplayLabel, format_table, score  # noqa: E402
from boss_engine.vigil.tz import local_seconds, utc_offsets  # noqa: E402

try:
    from . import review_cases as R, synth  # noqa: E402
except ImportError:  # run as a script
    sys.path.insert(0, str(_HERE.parents[2]))
    from engine.tests.vigil import review_cases as R, synth  # type: ignore  # noqa: E402

STEP = synth.STEP
TZS = ("Europe/Berlin", "America/New_York", "Asia/Tokyo", "Australia/Sydney", "UTC")


def _local_window(case, day: int, h0: float, h1: float, tz: str) -> np.ndarray:
    t = case.series.t
    off = utc_offsets(tz, t)
    loc = local_seconds(t, off)
    days = (loc - loc[0] // 86400 * 86400) // 86400
    hour = (loc % 86400) / 3600
    return (days == day) & (hour >= h0) & (hour < h1)


def _label(case, typ, mask, expect="anomaly"):
    idx = np.flatnonzero(mask)
    t = case.series.t
    return ReplayLabel(type=typ, key=case.series.key, start=int(t[idx[0]]),
                       end=int(t[idx[-1]]) + STEP, expect=expect)


def _whole(case, typ):
    t = case.series.t
    return ReplayLabel(type=typ, key=case.series.key, start=int(t[0]), end=int(t[-1]) + STEP,
                       expect=None)


def build(n: int = 6):
    """Cases for the main detect call: (series, baselines, labels, types, timezones)."""
    rng = np.random.default_rng(7777)
    series, base, labels, types, tzs = [], [], [], {}, {}
    k = 0

    def add(case, typ, tz, lab):
        nonlocal k
        series.append(case.series)
        if len(case.baseline):
            base.append(case.baseline)
        labels.append(lab)
        types[case.series.key] = typ
        if tz:
            tzs[case.series.key.region] = tz

    for i in range(n):
        for name in ("eu_autumn", "us_spring"):
            tz, rs = R.DST_WEEKS[name]
            region = f"dst-{name}-{i}"
            c = synth.make(7000 + i, "traffic", signal=f"ho_dst_{name}_{i}", region=region,
                           tz=tz, report_start=rs, noise_model="iid")
            m = _local_window(c, 2, 10, 12, tz)
            c.series.v[m] *= 0.3
            add(c, "dst_outage", tz, _label(c, "dst_outage", m))
            c2 = synth.make(7100 + i, "traffic", signal=f"ho_dstc_{name}_{i}",
                            region=region + "c", tz=tz, report_start=rs, noise_model="iid")
            add(c2, "dst_clean", tz, _whole(c2, "dst_clean"))
        for hw in (1, 2, 3):
            region = f"short-{hw}-{i}"
            c = synth.make(7200 + 10 * i + hw, "other", signal=f"ho_short_{hw}_{i}",
                           region=region, hist_weeks=hw, noise_model="bursty")
            a = int(rng.integers(300, 1500))
            c.series.v[a:a + 72] *= 1.6
            add(c, "short_shift", None, ReplayLabel("short_shift", c.series.key,
                                                    int(c.series.t[a]),
                                                    int(c.series.t[a + 71]) + STEP, "anomaly"))
            c2 = synth.make(7300 + 10 * i + hw, "other", signal=f"ho_shortc_{hw}_{i}",
                            region=region + "c", hist_weeks=hw, noise_model="bursty")
            add(c2, "short_clean", None, _whole(c2, "short_clean"))
        tz = TZS[i % len(TZS)]
        c = synth.make(7400 + i, "traffic", signal=f"ho_partial_{i}", region=f"pd-{i}", tz=tz)
        m = _local_window(c, 1, 9, 13, tz) | _local_window(c, 2, 9, 13, tz)
        c.series.v[m] *= 0.5
        add(c, "partial_day", tz, _label(c, "partial_day", m))
        c = synth.make(7500 + i, "traffic", signal=f"ho_gap_{i}", region=f"gap-{i}")
        a = 3 * 288 + 15 * 12
        c.series.v[a:a + 24] *= 0.2
        c.series.v[a + 8:a + 16] = np.nan
        add(c, "gap_outage", None, ReplayLabel("gap_outage", c.series.key, int(c.series.t[a]),
                                               int(c.series.t[a + 23]) + STEP, "anomaly"))
        for kind in ("traffic", "latency", "errors", "saturation", "other"):
            tz = TZS[int(rng.integers(0, len(TZS)))]
            c = synth.make(7600 + 10 * i + len(kind), kind, signal=f"ho_clean_{kind}_{i}",
                           region=f"mc-{kind}-{i}", tz=tz)
            add(c, "mixed_clean", tz, _whole(c, "mixed_clean"))
    return series, base, labels, types, tzs


def build_peers(n: int = 6):
    """Peer groups across four timezones; one region slower for 4 hours."""
    regions = ["p-ber", "p-nyc", "p-tyo", "p-syd"]
    tzmap = dict(zip(regions, ("Europe/Berlin", "America/New_York", "Asia/Tokyo",
                               "Australia/Sydney")))
    groups = []
    for g in range(n):
        series, base, labels, types = [], [], [], {}
        bad = regions[g % 4]
        for j, r in enumerate(regions):
            c = synth.make(7700 + 10 * g + j, "latency", signal=f"ho_peer_{g}", region=r,
                           service="api", tz=tzmap[r])
            if r == bad:
                a = 3 * 288 + 6 * 12
                c.series.v[a:a + 48] *= 1.6
                labels.append(ReplayLabel("peer_tz", c.series.key, int(c.series.t[a]),
                                          int(c.series.t[a + 47]) + STEP, "anomaly"))
            else:
                labels.append(_whole(c, "peer_tz"))
            types[c.series.key] = "peer_tz"
            series.append(c.series)
            base.append(c.baseline)
        groups.append((series, base, labels, types))
    return groups, tzmap, {"world": regions}


def replay(n: int = 6):
    import time

    series, base, labels, types, tzs = build(n)
    t0 = time.perf_counter()
    findings = detect(series, baseline=base, timezones=tzs)
    pgroups, tzmap, groups = build_peers(n)
    for s, b, lab, ty in pgroups:
        findings += detect(s, baseline=b, peers=groups, timezones=tzmap)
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
            print("FP", f.key.signal, f.key.region, f.kind, f.direction, round(f.z, 1),
                  f"{f.p_value:.1e}", f.severity, sorted(f.detectors), f.notes[:2])
