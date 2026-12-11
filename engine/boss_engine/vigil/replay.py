"""Replay harness: precision and recall of the detection suite on labelled series.

Feed it labelled cases (a report-period series, its baseline weeks, and labels saying where
anomalies were and what kind of finding each should produce). It runs ``detect`` exactly as a
Vigil task would, at the given settings, and scores the findings:

- A **finding** is a true positive when it overlaps (within ``tolerance_s``) a labelled
  anomaly on the same series; otherwise it is a false positive. Labels with ``expect: null``
  (a data gap, a counter reset, a holiday baseline week, a quiet series) mark places that must
  stay quiet, so any finding there is a false positive.
- **Per-label precision** counts events, not windows: a label matched by several fragments
  counts once, and unmatched findings on one series that overlap or come within
  ``tolerance_s`` of each other count as one false event. A fragmented detector cannot
  inflate it.
- A **label** is recalled when an overlapping finding of the expected kind exists
  (``anomaly`` is met by anomaly, peer_outlier or saturation findings; ``leak`` by a leak or
  an anomaly; ``pattern_shift`` only by a pattern shift).

Precision, recall and F1 are reported per anomaly type (the label's ``type``) and overall.
This is also the pilot tuning gate (DESIGN 11): replay the pilot's weeks against their
engineers' labels and aim for at least 0.8 precision.

CLI: ``python -m boss_engine.vigil.replay DIR`` where ``DIR`` holds ``series.parquet``,
``baseline.parquet`` and ``labels.json`` (a list of label objects with ``type``, ``key``,
``start``, ``end``, ``expect``), optionally ``settings.json``.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from .detect.suite import detect
from .detect.windows import Finding
from .series import Series, SeriesKey, from_parquet_bytes
from .settings import VigilSettings

ANOMALY_FAMILY = frozenset({"anomaly", "peer_outlier", "saturation"})
MEETS = {"anomaly": ANOMALY_FAMILY, "leak": frozenset({"leak", "anomaly"}),
         "pattern_shift": frozenset({"pattern_shift"}), "saturation": frozenset({"saturation"}),
         "peer_outlier": frozenset({"peer_outlier"})}


@dataclass
class ReplayLabel:
    type: str
    key: SeriesKey
    start: int
    end: int
    expect: Optional[str]

    @classmethod
    def from_dict(cls, d: dict) -> "ReplayLabel":
        return cls(type=d["type"], key=SeriesKey.from_dict(d["key"]), start=int(d["start"]),
                   end=int(d["end"]), expect=d.get("expect"))


@dataclass
class TypeScore:
    type: str
    labels: int = 0
    recalled: int = 0
    tp: int = 0
    fp: int = 0
    label_tp: int = 0       # labels matched by at least one finding (fragments merged)
    fp_events: int = 0      # unmatched findings, merged when they touch on the same series

    @property
    def precision(self) -> Optional[float]:
        n = self.tp + self.fp
        return self.tp / n if n else None

    @property
    def label_precision(self) -> Optional[float]:
        """Precision per event: each label counts once however many windows matched it, and
        unmatched findings that touch on the same series count as one false event."""
        n = self.label_tp + self.fp_events
        return self.label_tp / n if n else None

    @property
    def recall(self) -> Optional[float]:
        return self.recalled / self.labels if self.labels else None

    @property
    def f1(self) -> Optional[float]:
        p, r = self.precision, self.recall
        if p is None or r is None or p + r == 0:
            return None
        return 2 * p * r / (p + r)


@dataclass
class ReplayResult:
    per_type: dict[str, TypeScore]
    overall: TypeScore
    findings: list[Finding]
    seconds: float
    series: int
    false_positives: list[Finding] = field(default_factory=list)


def score(findings: Sequence[Finding], labels: Sequence[ReplayLabel], series_types: dict,
          tolerance_s: int = 1800) -> ReplayResult:
    """Score findings against labels. ``series_types`` maps each key to its case type."""
    by_key: dict[SeriesKey, list[ReplayLabel]] = {}
    for lb in labels:
        by_key.setdefault(lb.key, []).append(lb)
    per: dict[str, TypeScore] = {}
    overall = TypeScore("overall")
    fps = []

    def ts(t: str) -> TypeScore:
        return per.setdefault(t, TypeScore(t))

    for t in sorted(set(series_types.values())):
        ts(t)
    for f in findings:
        typ = series_types.get(f.key, "unlabelled")
        hit = any(lb.expect is not None and f.start <= lb.end + tolerance_s
                  and lb.start - tolerance_s <= f.end for lb in by_key.get(f.key, []))
        if hit:
            ts(typ).tp += 1
            overall.tp += 1
        else:
            ts(typ).fp += 1
            overall.fp += 1
            fps.append(f)
    fmap: dict[SeriesKey, list[Finding]] = {}
    for f in findings:
        fmap.setdefault(f.key, []).append(f)
    # false events: unmatched findings merged per series
    fp_by_key: dict[SeriesKey, list[Finding]] = {}
    for f in fps:
        fp_by_key.setdefault(f.key, []).append(f)
    for key, fl in fp_by_key.items():
        fl.sort(key=lambda f: f.start)
        events, end = 0, None
        for f in fl:
            if end is None or f.start > end + tolerance_s:
                events += 1
                end = f.end
            else:
                end = max(end, f.end)
        typ = series_types.get(key, "unlabelled")
        ts(typ).fp_events += events
        overall.fp_events += events
    for lb in labels:
        if lb.expect is None:
            continue
        if any(f.start <= lb.end + tolerance_s and lb.start - tolerance_s <= f.end
               for f in fmap.get(lb.key, [])):
            ts(lb.type).label_tp += 1
            overall.label_tp += 1
    for lb in labels:
        if lb.expect is None:
            continue
        s = ts(lb.type)
        s.labels += 1
        overall.labels += 1
        ok = MEETS.get(lb.expect, frozenset({lb.expect}))
        if any(f.kind in ok and f.start <= lb.end + tolerance_s and lb.start - tolerance_s <= f.end
               for f in fmap.get(lb.key, [])):
            s.recalled += 1
            overall.recalled += 1
    return ReplayResult(per_type=dict(sorted(per.items())), overall=overall,
                        findings=list(findings), seconds=0.0, series=len(series_types),
                        false_positives=fps)


def run(series: Sequence[Series], baseline: Sequence[Series], labels: Sequence[ReplayLabel],
        settings: Optional[VigilSettings] = None, *, series_types: Optional[dict] = None,
        tolerance_s: int = 1800) -> ReplayResult:
    """Run detection over all series in one call (as one region would) and score it."""
    t0 = time.perf_counter()
    findings = detect(list(series), settings or VigilSettings(), baseline=list(baseline))
    secs = time.perf_counter() - t0
    if series_types is None:
        series_types = {}
        for lb in labels:
            series_types.setdefault(lb.key, lb.type)
        for s in series:
            series_types.setdefault(s.key, "clean")
    res = score(findings, labels, series_types, tolerance_s)
    res.seconds = secs
    return res


def _fmt(x: Optional[float]) -> str:
    return "  -  " if x is None else f"{x:.3f}"


def format_table(res: ReplayResult) -> str:
    """A fixed-width table of precision, recall and F1 per type and overall."""
    lines = [f"{'type':<28} {'labels':>6} {'found':>6} {'TP':>5} {'FP':>5} "
             f"{'precision':>9} {'P/label':>7} {'FPev':>4} {'recall':>7} {'F1':>6}"]
    for s in list(res.per_type.values()) + [res.overall]:
        if s is res.overall:
            lines.append("-" * len(lines[0]))
        lines.append(f"{s.type:<28} {s.labels:>6} {s.recalled:>6} {s.tp:>5} {s.fp:>5} "
                     f"{_fmt(s.precision):>9} {_fmt(s.label_precision):>7} {s.fp_events:>4} "
                     f"{_fmt(s.recall):>7} {_fmt(s.f1):>6}")
    lines.append(f"{res.series} series, {len(res.findings)} findings, detect took "
                 f"{res.seconds:.1f}s")
    return "\n".join(lines)


def load_dir(path: str | Path):
    """Read ``series.parquet``, ``baseline.parquet``, ``labels.json`` (+ ``settings.json``)."""
    p = Path(path)
    series = from_parquet_bytes((p / "series.parquet").read_bytes())
    baseline = from_parquet_bytes((p / "baseline.parquet").read_bytes()) \
        if (p / "baseline.parquet").exists() else []
    labels = [ReplayLabel.from_dict(d) for d in json.loads((p / "labels.json").read_text())]
    settings = VigilSettings.from_dict(json.loads((p / "settings.json").read_text())) \
        if (p / "settings.json").exists() else VigilSettings()
    return series, baseline, labels, settings


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m boss_engine.vigil.replay",
                                 description="Precision/recall of Vigil detection on labels.")
    ap.add_argument("dir", help="directory with series.parquet, baseline.parquet, labels.json")
    ap.add_argument("--tolerance", type=int, default=1800, help="match tolerance in seconds")
    a = ap.parse_args(argv)
    series, baseline, labels, settings = load_dir(a.dir)
    types = {}
    for lb in labels:
        types.setdefault(lb.key, lb.type)
    for s in series:
        types.setdefault(s.key, "clean")
    res = run(series, baseline, labels, settings, series_types=types, tolerance_s=a.tolerance)
    print(format_table(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
