"""The replay harness on the labelled synthetic fixture set, and the speed bound."""
from __future__ import annotations

import sys
import time

import pytest

from boss_engine.vigil.detect import detect
from boss_engine.vigil.replay import format_table, main

from . import regression_set, replay_fixtures, reviewer_fixtures, synth


@pytest.fixture(scope="module")
def replay_result():
    return replay_fixtures.replay()


def test_replay_meets_the_precision_target(replay_result):
    r = replay_result
    print("\n" + format_table(r))
    assert r.overall.precision >= 0.8 and r.overall.label_precision >= 0.8
    assert r.overall.recall >= 0.8
    for t, s in r.per_type.items():
        if s.labels and not t.endswith("~"):          # subtle cases may be missed by design
            assert s.recall >= 0.75, (t, s.recall)


def test_replay_must_stay_quiet_types_are_quiet(replay_result):
    for t in ("data_gap", "counter_reset", "holiday_baseline", "sparse"):
        assert replay_result.per_type[t].fp <= 1, t


def test_reviewer_held_out_fixtures():
    """The independent reviewer's generator (reviewer_fixtures.py): the mixed bursty fleet,
    short changes through bursty noise, clean batteries in four noise models and a DST week."""
    r = reviewer_fixtures.replay()
    print("\n" + format_table(r))
    assert r.overall.precision >= 0.8 and r.overall.label_precision >= 0.8
    assert r.per_type["fleet_anomaly"].recalled >= 98
    assert r.per_type["fleet_clean_bursty"].fp_events <= 2       # was 11 series
    for t, s in r.per_type.items():
        if t.startswith(("clean", "DST")):
            assert s.fp_events <= 1, t
    assert r.per_type["bursty traffic x1.8 1h"].recalled >= 15     # was 7/20
    assert r.per_type["bursty traffic x0.6 3h"].recalled >= 8      # was 1/20


def test_regression_set_meets_the_precision_target():
    """regression_set.py (synth-based, not tuned on); precision is guarded, recall reported."""
    r = regression_set.replay()
    print("\n" + format_table(r))
    assert r.overall.precision >= 0.8 and r.overall.label_precision >= 0.8
    for t in ("dst_clean", "short_clean", "mixed_clean"):
        assert r.per_type[t].fp_events <= 1, t


def test_replay_cli_reads_a_fixture_directory(tmp_path, capsys):
    replay_fixtures.write(tmp_path, n_per_type=1, n_clean=1, n_subtle=0)
    assert main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "overall" in out and "precision" in out


def test_benchmark_500_series_week_with_4_baseline_weeks_on_one_core():
    """500 series x 7 days at 5 minutes plus 4 baseline weeks (10,080 points each), with 5%
    of them carrying an anomaly. Measured ~8 s of CPU on a laptop core; the bound is generous
    so a slow CI host does not flake."""
    kinds = ("traffic", "latency", "errors", "saturation", "other")
    types = list(synth.INJECTIONS)
    series, base = [], []
    for i in range(500):
        c = synth.injected(types[(i // 20) % len(types)], 3000 + i) if i % 20 == 0 else \
            synth.make(3000 + i, kinds[i % 5], signal=f"s{i}")
        series.append(c.series)
        base.append(c.baseline)
    assert len(series[0]) == 2016 and len(base[0]) == 4 * 2016
    import resource

    detect(series[:5], baseline=base[:5])           # warm imports
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t0 = time.process_time()
    detect(series, baseline=base, peers={"all": ["r1"]})
    cpu = time.process_time() - t0
    grew = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss0
    grew_mb = grew / (1024 * 1024 if sys.platform == "darwin" else 1024)
    print(f"\nbenchmark: 500 series x (7 + 28) days at 5 min: {cpu:.1f}s CPU, "
          f"peak RSS grew {grew_mb:.0f} MB")
    assert cpu < 45.0
    assert grew_mb < 400
