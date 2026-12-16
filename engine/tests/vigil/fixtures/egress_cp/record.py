"""Record the "Egress · API GW CP" evaluation run's series as a query cache (one-off).

Reads the egress sample's VictoriaMetrics (Prometheus API) for the run's own scope (signals,
period, 4 baseline weeks, 5-minute step) exactly as the pipeline's collect step does, and
writes one Parquet file per region (report period and baseline) plus the scope. Values are
rounded to 5 significant digits so the cache stays small.

    python3 engine/tests/vigil/fixtures/egress_cp/record.py <scope.json> [base_url]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3]))

from boss_engine.vigil.pipeline import collect_region  # noqa: E402
from boss_engine.vigil.series import to_parquet_bytes  # noqa: E402
from boss_engine.vigil.sources.prometheus import PrometheusMetricSource  # noqa: E402

KEEP = ("step_s", "period", "baseline_weeks", "signals", "region_variable", "region_label",
        "variables", "service_label", "regions", "groups", "timezone")


def _round(s):
    v = s.v.copy()
    ok = np.isfinite(v) & (v != 0)
    mag = np.floor(np.log10(np.abs(v[ok])))
    v[ok] = np.round(v[ok] / 10 ** (mag - 4)) * 10 ** (mag - 4)
    return s.copy(v=v)


def main(scope_path: str, base: str = "http://127.0.0.1:8428") -> None:
    scope = json.loads(Path(scope_path).read_text())
    keep = {k: scope[k] for k in KEEP if k in scope}
    (HERE / "scope.json").write_text(json.dumps(keep, indent=1, sort_keys=True))
    src = PrometheusMetricSource(base, rate_limit_per_s=50, max_points_per_query=1_000_000)
    for region in scope["regions"]:
        got = collect_region(region, scope, src, sleep=lambda s: None)
        cov = got["coverage"]
        print(region["key"], cov["status"], cov["series"], "series",
              len(cov["signals_failed"]), "failed")
        (HERE / f"{region['key']}.report.parquet").write_bytes(
            to_parquet_bytes([_round(s) for s in got["series"]]))
        (HERE / f"{region['key']}.baseline.parquet").write_bytes(
            to_parquet_bytes([_round(s) for s in got["baseline"]]))


if __name__ == "__main__":
    main(*sys.argv[1:])
