"""The labelled replay fixture set, generated deterministically from ``synth``.

``build()`` returns every case: ``N_PER_TYPE`` series for each injected anomaly type, the
must-stay-quiet types (data gap, counter reset, holiday baseline week, sparse counts), and
``N_SUBTLE`` subtle cases per type at or under the default thresholds (reported as
``<type>~``; recall is expected to drop there, precision is not), and ``N_CLEAN`` clean series
of every kind. ``write(dir)`` saves them in the layout
``boss_engine.vigil.replay`` reads, so the same set can be replayed from the CLI.

Run ``python3 engine/tests/vigil/replay_fixtures.py`` to print the precision/recall table.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(_HERE.parents[1]))

from boss_engine.vigil.replay import ReplayLabel, format_table, run  # noqa: E402
from boss_engine.vigil.series import to_parquet_bytes  # noqa: E402

try:
    from . import synth  # noqa: E402
except ImportError:  # run as a script
    sys.path.insert(0, str(_HERE))
    import synth  # type: ignore  # noqa: E402

N_PER_TYPE = 12
N_SUBTLE = 6         # per type, at or under the default thresholds (reported as "<type>~")
N_CLEAN = 20         # per kind
CLEAN_KINDS = ("traffic", "latency", "errors", "saturation", "other")


def build(n_per_type: int = N_PER_TYPE, n_clean: int = N_CLEAN, n_subtle: int = N_SUBTLE):
    cases = []
    for typ in synth.ALL_TYPES:
        for i in range(n_per_type):
            cases.append((typ, synth.injected(typ, 100 + i)))
    for typ in synth.SUBTLE:
        for i in range(n_subtle):
            c = synth.injected(typ, 200 + i, subtle=True)
            for lb in c.labels:
                lb.type = typ + "~"
            cases.append((typ + "~", c))
    for kind in CLEAN_KINDS:
        for i in range(n_clean):
            c = synth.make(500 + i, kind, signal=f"clean_{kind}_{i}")
            cases.append(("clean", c))
    series = [c.series for _, c in cases]
    baseline = [c.baseline for _, c in cases]
    labels = [ReplayLabel(type=lb.type, key=lb.key, start=lb.start, end=lb.end,
                          expect=lb.expect) for _, c in cases for lb in c.labels]
    types = {c.series.key: t for t, c in cases}
    return series, baseline, labels, types


def write(out_dir: str | Path, n_per_type: int = N_PER_TYPE, n_clean: int = N_CLEAN,
          n_subtle: int = N_SUBTLE) -> Path:
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    series, baseline, labels, _ = build(n_per_type, n_clean, n_subtle)
    (d / "series.parquet").write_bytes(to_parquet_bytes(series))
    (d / "baseline.parquet").write_bytes(to_parquet_bytes(baseline))
    (d / "labels.json").write_text(json.dumps(
        [{"type": lb.type, "key": lb.key.to_dict(), "start": lb.start, "end": lb.end,
          "expect": lb.expect} for lb in labels], indent=1))
    return d


def replay():
    series, baseline, labels, types = build()
    return run(series, baseline, labels, series_types=types)


if __name__ == "__main__":
    res = replay()
    print(format_table(res))
    if "-v" in sys.argv:
        for f in res.false_positives:
            print("FP", f.key.signal, f.kind, f.direction, f.start, f.end, round(f.z, 1),
                  f"{f.p_value:.1e}", f.severity, sorted(f.detectors), f.notes)
