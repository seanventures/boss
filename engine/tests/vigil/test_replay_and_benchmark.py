"""The replay harness on the labelled synthetic fixture set, and the speed bound."""
from __future__ import annotations

import time

import pytest

from boss_engine.vigil.detect import detect
from boss_engine.vigil.replay import format_table, main

from . import replay_fixtures, synth


@pytest.fixture(scope="module")
def replay_result():
    return replay_fixtures.replay()


def test_replay_meets_the_precision_target(replay_result):
    r = replay_result
    print("\n" + format_table(r))
    assert r.overall.precision >= 0.8
    assert r.overall.recall >= 0.8
    for t, s in r.per_type.items():
        if s.labels and not t.endswith("~"):          # subtle cases may be missed by design
            assert s.recall >= 0.75, (t, s.recall)


def test_replay_must_stay_quiet_types_are_quiet(replay_result):
    for t in ("data_gap", "counter_reset", "holiday_baseline", "sparse"):
        assert replay_result.per_type[t].fp <= 1, t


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
    detect(series[:5], baseline=base[:5])           # warm imports
    t0 = time.process_time()
    detect(series, baseline=base)
    cpu = time.process_time() - t0
    print(f"\nbenchmark: 500 series x (7 + 28) days at 5 min: {cpu:.1f}s CPU")
    assert cpu < 45.0
