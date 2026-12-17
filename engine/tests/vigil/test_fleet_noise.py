"""Per-host noise on data-plane fleets (egress AFTER scorecard: DP tasks at 12-26% precision,
most unmatched problems on per-host series): a replica is judged against its siblings and its
region's traffic, a fleet moving together is one finding, recurring minor windows are one
finding, informational panels are context, and what is routine for the fleet is routine for
each of its hosts."""
from __future__ import annotations

import numpy as np

from boss_engine.vigil.detect import detect
from boss_engine.vigil.detect.suite import replica_groups
from boss_engine.vigil.group import group
from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series

STEP = 300
WEEK = 7 * 86400 // STEP
T0 = 1_800_000_000 - (1_800_000_000 % 604800)
T_HIST = T0 + STEP * np.arange(4 * WEEK)
T_REP = T_HIST[-1] + STEP * np.arange(1, WEEK + 1)


def _daily(t, base, amp=0.4):
    return base * (1 + amp * np.sin(2 * np.pi * ((t % 86400) / 86400.0)))


def _fleet(n=6, signal="rx", meta=None, region="r1", seed=1, base=1000.0, noise=0.03):
    rng = np.random.default_rng(seed)
    meta = meta or SignalMeta(kind="saturation", direction="up_bad", unit="Bps")
    rep, hist = [], []
    for i in range(n):
        key = SeriesKey(signal, region, labels=(("host", f"h{i}"),))
        scale = base * (1 + 0.1 * i)
        hist.append(make_series(key, meta, STEP, T_HIST,
                                _daily(T_HIST, scale) * (1 + noise * rng.standard_normal(len(T_HIST)))))
        rep.append(make_series(key, meta, STEP, T_REP,
                               _daily(T_REP, scale) * (1 + noise * rng.standard_normal(len(T_REP)))))
    return rep, hist


def _traffic(region="r1", seed=9):
    rng = np.random.default_rng(seed)
    meta = SignalMeta(kind="traffic", direction="both", unit="reqps")
    key = SeriesKey("rps", region)
    h = make_series(key, meta, STEP, T_HIST,
                    _daily(T_HIST, 5000.0) * (1 + 0.02 * rng.standard_normal(len(T_HIST))))
    r = make_series(key, meta, STEP, T_REP,
                    _daily(T_REP, 5000.0) * (1 + 0.02 * rng.standard_normal(len(T_REP))))
    return r, h


def _live(fs, signal=None):
    return [f for f in fs if not f.explained and (signal is None or f.key.signal == signal)
            and f.kind in ("anomaly", "peer_outlier", "threshold")]


W = slice(1000, 1060)       # a 5-hour window in the report week


def test_replica_groups_need_three():
    rep, _ = _fleet(3)
    g = replica_groups(rep)
    assert len(g) == 3 and all(len(v) == 2 for v in g.values())
    assert replica_groups(rep[:2]) == {}


def test_one_host_standing_out_stays_a_finding():
    rep, hist = _fleet(6)
    rep[2].v[W] *= 2.0                                   # only h2 doubles
    live = _live(detect(rep, baseline=hist), "rx")
    assert live and {dict(f.key.labels)["host"] for f in live} == {"h2"}
    assert any("stands out from its siblings' median" in n for f in live for n in f.notes)


def test_a_fleet_moving_together_is_one_finding():
    rep, hist = _fleet(6)
    for s in rep:
        s.v[W] *= 2.0                                    # every host doubles at once
    fs = detect(rep, baseline=hist)
    live = _live(fs, "rx")
    assert len(live) == 1 and any("fleet-wide: " in n for n in live[0].notes)
    assert sum(1 for f in fs if f.explained and any("moved with the fleet" in n
                                                     for n in f.notes)) >= 2
    assert len(group(live).problems) == 1


def test_a_host_that_only_follows_its_regions_traffic_is_context():
    rep, hist = _fleet(6)
    tr, th = _traffic()
    tr.v[W] *= 1.8                                       # the region's traffic rises...
    rep[1].v[W] *= 1.8                                   # ...and one host carries its share
    rep[3].v[W] *= 1.8
    fs = detect(rep + [tr], baseline=hist + [th])
    assert not _live(fs, "rx")
    assert any("follows the region's traffic (rps)" in n for f in fs for n in f.notes)


def test_a_host_whose_share_of_traffic_moved_stays():
    rep, hist = _fleet(6)
    tr, th = _traffic()
    rep[1].v[W] *= 2.5                                   # traffic flat, one host 2.5x
    live = _live(detect(rep + [tr], baseline=hist + [th]), "rx")
    assert live and {dict(f.key.labels)["host"] for f in live} == {"h1"}


def test_recurring_minor_windows_are_one_finding():
    from boss_engine.vigil.detect.suite import recurring
    from boss_engine.vigil.detect.windows import Finding

    key = SeriesKey("rx", "r1", labels=(("host", "h1"),))

    def f(i, sev=40):
        return Finding(id=f"f{i}", key=key, kind="anomaly", direction="up",
                       start=1000 + 10000 * i, end=4000 + 10000 * i, peak_ts=1000 + 10000 * i,
                       observed=2, expected=1, band_lo=0, band_hi=1.5, z=4, p_value=1e-5,
                       magnitude_rel=0.2, duration_s=3000, detectors={"baseline_how": 4},
                       severity=sev)
    out = recurring([f(0), f(1), f(2), f(3)])
    assert len(out) == 1 and "recurring: 4 windows" in out[0].notes[-1]
    assert (out[0].start, out[0].end) == (1000, 34000)
    assert len(recurring([f(0), f(1), f(2, sev=60)])) == 3       # a major one stays apart
    assert len(recurring([f(0), f(1)])) == 2


def test_informational_panels_are_context_but_their_lines_count():
    meta = SignalMeta(kind="saturation", direction="up_bad", unit="short", informational=True)
    rep, hist = _fleet(1, signal="top", meta=meta)
    rep[0].v[W] *= 3.0
    fs = detect(rep, baseline=hist)
    assert not _live(fs, "top")
    assert any("informational panel" in n for f in fs for n in f.notes)
    lined = SignalMeta(kind="saturation", direction="up_bad", unit="short", informational=True,
                       sev2=2600.0, sev3=2200.0, threshold_direction="up")
    rep, hist = _fleet(1, signal="top", meta=lined)
    rep[0].v[W] = 3000.0
    assert any(f.kind == "threshold" for f in _live(detect(rep, baseline=hist), "top"))


def test_what_the_fleet_breaches_weekly_is_routine_for_a_quiet_host():
    meta = SignalMeta(kind="errors", direction="up_bad", unit="short", sev2=5.0, sev3=1.0,
                      threshold_direction="up")
    rng = np.random.default_rng(3)
    rep, hist = [], []
    for i in range(6):
        key = SeriesKey("oom", "r1", labels=(("host", f"h{i}"),))
        hv, rv = np.zeros(len(T_HIST)), np.zeros(len(T_REP))
        if i:                                            # h0 was quiet in its baseline
            for w in range(4):                           # twice a week on the others
                for _ in range(2):
                    s = w * WEEK + int(rng.integers(100, WEEK - 100))
                    hv[s:s + 12] = 1.0
        rv[700:712] = 1.0                                # this week: one OOM on each host
        rep.append(make_series(key, meta, STEP, T_REP, rv))
        hist.append(make_series(key, meta, STEP, T_HIST, hv))
    fs = detect(rep, baseline=hist)
    h0 = [f for f in fs if f.kind == "threshold" and dict(f.key.labels)["host"] == "h0"]
    assert h0 and all(f.explained for f in h0)
    assert any("routine breach" in n for n in h0[0].notes)
    rep[0].v[900:912] = 4.0                              # halfway past Sev2: deeper than usual
    rep[0].v[912:960] = 4.0
    h0 = [f for f in _live(detect(rep, baseline=hist), "oom") if dict(f.key.labels)["host"] == "h0"]
    assert h0


# --- review: a fleet-wide degradation is never explained away ------------------------------

def _hosts(fs):
    return {dict(f.key.labels).get("host") for f in fs}


def test_a_rollout_in_three_waves_surfaces():
    rep, hist = _fleet(9)
    for wave in range(3):                       # 3 hosts a wave, 3 h apart, and they stay bad
        for i in range(3 * wave, 3 * wave + 3):
            rep[i].v[1000 + 36 * wave:1200] *= 1.6
    fs = detect(rep, baseline=hist)
    live = _live(fs, "rx")
    assert live and group(live).problems
    assert not any("the fleet as a whole did not move" in n for f in fs for n in f.notes)


def test_four_of_ten_detected_and_the_rest_just_below_still_surfaces():
    # The whole fleet moves by the same 20%; four quiet hosts cross detection, six noisy ones
    # stay just under it. Each detected host moved exactly as its siblings' median: it does
    # not stand out, and 4 of 10 is under half a fleet. The fleet itself moved: it surfaces.
    rep, hist = [], []
    q_rep, q_hist = _fleet(4, noise=0.01, seed=2)
    n_rep, n_hist = _fleet(6, noise=0.20, seed=3)
    for i, (r, h) in enumerate(list(zip(q_rep, q_hist)) + list(zip(n_rep, n_hist))):
        key = SeriesKey("rx", "r1", labels=(("host", f"h{i}"),))
        rep.append(r.copy(key=key))
        hist.append(h.copy(key=key))
    for r in rep:
        r.v[W] *= 1.2
    fs = detect(rep, baseline=hist)
    live = _live(fs, "rx")
    assert live and group(live).problems
    assert not any("the fleet as a whole did not move" in n for f in fs for n in f.notes)
    assert {dict(f.key.labels)["host"] for f in fs if f.kind == "anomaly"} == {"h0", "h1", "h2",
                                                                                "h3"}
    assert any("fleet-wide: the fleet moved" in n for f in live for n in f.notes)


def test_two_of_three_broken_hosts_are_both_reported():
    rep, hist = _fleet(3)
    rep[0].v[W] *= 2.0
    rep[1].v[W] *= 2.0                          # h2 healthy: a median would be half broken
    live = _live(detect(rep, baseline=hist), "rx")
    assert _hosts(live) == {"h0", "h1"}
    assert any("steadiest sibling (h2)" in n for f in live for n in f.notes)


def test_a_replica_is_not_explained_by_traffic_that_did_not_move():
    rep, hist = _fleet(6)
    tr, th = _traffic()                          # traffic as usual
    rep[1].v[W] *= 1.8
    live = _live(detect(rep + [tr], baseline=hist + [th]), "rx")
    assert _hosts(live) == {"h1"}
