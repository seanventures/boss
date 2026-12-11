"""#544 review cases (reviewer's scripts, on the reviewer's generator in reviewer_fixtures.py):
an unbalanced reshape must not hide lost traffic, and a worsening burn must not be chronic."""
from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from boss_engine.vigil.detect import detect
from boss_engine.vigil.group import group
from boss_engine.vigil.health import compute_health
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series
from boss_engine.vigil.settings import PARAMS

from . import reviewer_fixtures as RF

STEP, DAY, WEEK, N = RF.STEP, RF.DAY, RF.WEEK, RF.N


def _loc_hour(idx):
    return ((idx * STEP / 3600) - 5) % 24          # the generator's local clock is UTC-5


def _dow(idx):
    return (((idx * STEP - 5 * 3600) // DAY) + 3 + (RF.RS // DAY)) % 7


def window(frac, h0, h1, weekdays=None, surplus=0.0):
    def inj(v):
        idx = np.arange(len(v))
        h = _loc_hour(idx)
        m = (h >= h0) & (h < h1)
        if weekdays is not None:
            m &= np.isin(_dow(idx), weekdays)
        v[m] *= frac
        if surplus:
            v[~m & ((h >= h1) & (h < h1 + (h1 - h0)))] *= 1 + surplus
        a = np.flatnonzero(m)
        return int(a[0]), int(a[-1])
    return inj


def day_night(frac, night):
    def inj(v):
        idx = np.arange(len(v))
        h = _loc_hour(idx)
        m = (h >= 8) & (h < 20)
        v[m] *= frac
        v[~m] *= night
        a = np.flatnonzero(m)
        return int(a[0]), int(a[-1])
    return inj


def outcome(inj, n=4):
    out = dict(explained_down=0, down=0, problems=0, lost=[], grades=[])
    for i in range(n):
        c, b, _ = RF.build(4000 + i, "traffic", "iid", name="reshape", inject=inj)
        meta = dataclasses.replace(c.meta, plane="data")
        c, b = c.copy(meta=meta), b.copy(meta=meta)
        f = detect([c], baseline=[b])
        down = [x for x in f if x.kind == "anomaly" and x.direction == "down"]
        out["down"] += len(down)
        out["explained_down"] += sum(x.explained for x in down)
        out["problems"] += len(group(f).problems)
        av = make_series(SeriesKey("avail", "r1", "s"), SignalMeta(kind="availability",
                                                                  unit="ratio"),
                         STEP, c.t, np.full(len(c.t), 0.9999))
        u = compute_health([c, av], f).units[0]
        out["grades"].append(u.grade)
        out["lost"].append(any(w.startswith("traffic") and "below expected" in w
                               for w in u.why))
    return out


@pytest.mark.parametrize("frac, night", [(0.5, 1.6), (0.6, 1.3), (0.7, 1.3)])
def test_an_unbalanced_reshape_costs_traffic_and_forms_problems(frac, night):
    o = outcome(day_night(frac, night))
    assert o["down"] and o["explained_down"] == 0
    assert o["problems"] > 0 and all(o["lost"])
    assert "Healthy" not in o["grades"]


def test_a_balanced_reshape_stays_explained():
    o = outcome(day_night(0.5, 2.0))                 # weekly level ~1.01
    assert o["down"] and o["explained_down"] == o["down"]
    assert o["problems"] == 0 and not any(o["lost"])


@pytest.mark.parametrize("inj", [window(0.4, 7, 23), window(0.4, 13, 16),
                                 window(0.4, 13, 16, weekdays=[2]), window(0.7, 8, 21),
                                 window(0.5, 8, 20, surplus=0.5)],
                         ids=["x0.4-16h-daily", "x0.4-3h-afternoons", "x0.4-3h-wednesday",
                              "x0.7-13h-no-surplus", "x0.5-12h-small-surplus"])
def test_the_reviewers_not_hidden_cases_stay_visible(inj):
    o = outcome(inj, n=2)
    assert o["down"] and o["explained_down"] == 0 and o["problems"] > 0


def test_balance_tolerance_is_a_documented_setting():
    spec = PARAMS["pattern"]["balance_tol"]
    assert spec.default == 0.05 and "balanced" in spec.doc


# --- worsening burn -----------------------------------------------------------------------

def _errs(seed, week_rates, week_hours, base=0.0004):
    rng = np.random.default_rng(seed)
    n = 5 * N
    t = RF.RS - 4 * WEEK + STEP * np.arange(n)
    vol = rng.poisson(4000, n).astype(float)
    p = np.full(n, base)
    hour = (t % DAY) / 3600
    for w in range(5):
        sl = slice(w * N, (w + 1) * N)
        hh, pw = hour[sl], p[sl]
        pw[(hh >= 14) & (hh < 14 + week_hours[w])] = week_rates[w]
        p[sl] = pw
    v = rng.binomial(vol.astype(np.int64), p) / vol
    k = SeriesKey(signal=f"err{seed}", region="r1", service="s")
    m = SignalMeta(kind="errors", direction="up_bad", unit="ratio")
    return (make_series(k, m, STEP, t[4 * N:], v[4 * N:], volume=vol[4 * N:]),
            make_series(k, m, STEP, t[:4 * N], v[:4 * N], volume=vol[:4 * N]))


def _kinds(rates, hours, n=3):
    kinds, notes, sev = {}, [], []
    for i in range(n):
        c, b = _errs(9000 + i, rates, hours)
        for x in detect([c], baseline=[b]):
            kinds[x.kind] = kinds.get(x.kind, 0) + 1
            notes += x.notes
            sev.append(x.severity)
    return kinds, notes, sev


def test_a_steady_burn_is_still_chronic():
    kinds, _, sev = _kinds([0.02] * 5, [2] * 5)
    assert set(kinds) == {"chronic_burn"} and max(sev) < 45


def test_a_slowly_worsening_burn_is_an_incident():
    kinds, notes, sev = _kinds([0.02, 0.025, 0.03, 0.035, 0.045], [2] * 5)
    assert set(kinds) == {"anomaly"} and max(sev) >= 70
    assert any("burn worsening week over week" in n for n in notes)


@pytest.mark.parametrize("rates, hours", [
    ([0.02] * 4 + [0.06], [2] * 5),                 # 3x harder in the report
    ([0.02] * 5, [2, 2.5, 3, 3.5, 4]),              # burning for longer each week
])
def test_a_harder_or_longer_burn_is_an_incident(rates, hours):
    kinds, _, _ = _kinds(rates, hours, n=2)
    assert "chronic_burn" not in kinds and kinds.get("anomaly")
