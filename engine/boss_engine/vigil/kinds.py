"""The series contract's vocabularies, importable without numpy.

Configuration code that runs at API boot (settings, the settings store, the run index, the
/v1/vigil router) needs only these names. ``vigil.series`` (which imports numpy) re-exports them,
so the statistics libraries are loaded only when a Vigil step actually computes something
(engine/tests/vigil/test_api_boots_without_the_stats_libraries.py)."""
from __future__ import annotations

KINDS: tuple[str, ...] = ("availability", "latency", "errors", "traffic", "saturation", "queue",
                          "business", "other")
DIRECTIONS: tuple[str, ...] = ("up_bad", "down_bad", "both")
PLANES: tuple[str, ...] = ("control", "data")
