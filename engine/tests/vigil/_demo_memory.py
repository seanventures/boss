"""The demo fleet as an in-memory Prometheus-compatible source (no database): the same
promql_lite evaluation the BOSS floor source runs, over a ``promql_lite.Store`` built from
``vigil.demo.fleet``. For pipeline tests that must not load millions of points into Postgres."""
from __future__ import annotations

from typing import Any, Optional

import numpy as np

from boss_engine.services import promql_lite as pq
from boss_engine.vigil.demo import fleet
from boss_engine.vigil.sources.base import (Capabilities, SignalQuery, apply_dims_promql,
                                            as_signal_query, expand_variables, points_to_series,
                                            unresolved_variables)
from boss_engine.vigil.sources.floor import evaluate_range


def demo_store(p) -> pq.Store:
    st = pq.Store()
    for r in p.regions:
        for s in p.services:
            for raw in fleet.generate(p, r, s):
                ok = ~np.isnan(raw.v)
                st.add({**raw.labels, "__name__": raw.name, "service": s},
                       list(zip((raw.t[ok] * 1000).tolist(), raw.v[ok].tolist())))
    return st


class MemorySource:
    kind = "memory"

    def __init__(self, store: pq.Store, *, name: str = "demo-memory", fail_regions=()):
        self.store, self.name = store, name
        self.fail_regions = set(fail_regions)
        self.calls = 0
        self._caps = Capabilities(promql=True, min_step_s=60, rate_limit_per_s=50.0,
                                  scrape_interval_s=fleet.STEP_S)

    def capabilities(self) -> Capabilities:
        return self._caps

    def query_range(self, signal_query, start, end, step_s, dims=None):
        from boss_engine.vigil.sources.base import SourceUnreachable

        self.calls += 1
        if dims and set(dims.values()) & self.fail_regions:
            raise SourceUnreachable("demo: this region's source is down", source=self.name)
        sq = as_signal_query(signal_query)
        expr = expand_variables(sq.query, sq.variables, step_s=step_s,
                                scrape_interval_s=fleet.STEP_S, range_s=int(end) - int(start))
        assert not unresolved_variables(expr), expr
        expr = apply_dims_promql(expr, dims)
        got = evaluate_range(expr, self.store, int(start), int(end), int(step_s))
        return sorted((points_to_series(sq, labels, pts, start, end, step_s)
                       for labels, pts in got.values()),
                      key=lambda s: (s.key.region or "", s.key.service or "", s.key.labels))

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        return sorted({str(s.labels.get(label)) for s in self.store.series(None)
                       if s.labels.get(label)})
