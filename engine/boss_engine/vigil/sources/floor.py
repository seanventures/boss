"""BOSS's own metric floor (``metric_series`` / ``metric_points``) as a Prometheus-compatible
Vigil source, evaluated by ``services.promql_lite``, BOSS's PromQL evaluator with Prometheus'
semantics (rate extrapolation, counter resets, histogram_quantile).

This is what serves the seeded demo fleet (``vigil.demo``) to e2e runs and demos with no
external Prometheus. Tenancy is by construction: every read is filtered by ``project_id``.

Range evaluation: promql_lite evaluates at one instant; a range is the instant evaluated at each
step over a windowed view of the series (bisected, so a 5-week range stays linear in the points
read). Selector equality matchers are pushed into the SQL as a JSONB containment, so one
region's query reads one region's rows.
"""
from __future__ import annotations

import bisect
import json
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Union

from ...services import promql_lite as pq
from ..series import Series
from .base import (
    Capabilities,
    Dims,
    SignalQuery,
    SourceBadQuery,
    apply_dims_promql,
    as_signal_query,
    check_label_name,
    expand_variables,
    grid,
    points_to_series,
    unresolved_variables,
)


class _WindowStore(pq.Store):
    """A Store whose ``series()`` returns each series cut to (lo, hi] ms (bisected)."""

    def __init__(self, base: pq.Store):
        super().__init__()
        self._base = base
        self._ts = {id(s): [t for t, _v in s.samples] for s in base.series(None)}
        self.lo = self.hi = 0

    def series(self, name):
        out = []
        for s in self._base.series(name):
            ts = self._ts[id(s)]
            i, j = bisect.bisect_right(ts, self.lo), bisect.bisect_right(ts, self.hi)
            out.append(pq.Series(s.labels, s.samples[i:j]))
        return out

    def names(self):
        return self._base.names()


def _selectors(node) -> list:
    out = []

    def walk(n):
        if isinstance(n, pq.Selector):
            out.append(n)
        elif isinstance(n, pq.Call):
            for a in n.args:
                walk(a)
        elif isinstance(n, pq.Agg):
            walk(n.expr)
        elif isinstance(n, pq.Bin):
            walk(n.lhs)
            walk(n.rhs)
        elif isinstance(n, pq.Neg):
            walk(n.expr)
    walk(node)
    return out


def evaluate_range(expr: Union[str, Any], store: pq.Store, start_s: int, end_s: int,
                   step_s: int) -> dict[tuple, tuple[dict[str, str], list[tuple[int, float]]]]:
    """``expr`` at every step of [start, end] -> {label signature: (labels, [(t s, v)])}."""
    node = pq.parse(expr) if isinstance(expr, str) else expr
    sels = _selectors(node)
    look = max([(s.range_ms or pq.LOOKBACK_MS) + max(s.offset_ms or 0, 0) for s in sels] or [pq.LOOKBACK_MS])
    min_off = min([min(s.offset_ms or 0, 0) for s in sels] or [0])
    view = _WindowStore(store)
    out: dict[tuple, tuple[dict[str, str], list[tuple[int, float]]]] = {}
    for t in grid(start_s, end_s, step_s):
        t_ms = int(t) * 1000
        view.lo, view.hi = t_ms - look, t_ms - min_off
        val = pq.evaluate(node, view, t_ms)
        if isinstance(val, pq.Scalar):
            samples = [pq.Sample({}, val.value)]
        elif isinstance(val, pq.Vector):
            samples = val.samples
        else:
            raise SourceBadQuery("a range query must give an instant vector or a number per step")
        for s in samples:
            key = tuple(sorted(s.labels.items()))
            out.setdefault(key, (dict(s.labels), []))[1].append((int(t), s.value))
    return out


class BossFloorSource:
    """``connect`` opens a DB connection context (``engine.connect`` / ``engine.begin``)."""

    kind = "boss_floor"

    def __init__(self, connect: Callable[[], Any], project_id: str, *, name: str = "boss",
                 scrape_interval_s: int = 60):
        self.connect, self.project_id, self.name = connect, project_id, name
        self._caps = Capabilities(promql_pushdown=False, promql=True, max_step_s=3600,
                                  min_step_s=60, max_points_per_query=20_000,
                                  rate_limit_per_s=50.0, timeout_s=120.0,
                                  scrape_interval_s=int(scrape_interval_s))

    def capabilities(self) -> Capabilities:
        return self._caps

    def _store(self, node, start_s: int, end_s: int) -> pq.Store:
        """The rows every selector can reach, one SQL read per distinct (name, equality set)."""
        from sqlalchemy import text as sql

        store = pq.Store()
        seen = set()
        for sel in _selectors(node):
            eq = {k: v for k, op, v in sel.matchers if op == "=" and k != "__name__" and v != ""}
            name = sel.name or next((v for k, op, v in sel.matchers
                                     if k == "__name__" and op == "="), None)
            if not name:
                raise SourceBadQuery("every selector needs a metric name on the BOSS floor")
            key = (name, tuple(sorted(eq.items())))
            if key in seen:
                continue
            seen.add(key)
            back = (sel.range_ms or pq.LOOKBACK_MS) + max(sel.offset_ms or 0, 0)
            lo = datetime.fromtimestamp(start_s - back / 1000.0, tz=timezone.utc)
            hi = datetime.fromtimestamp(end_s - min(sel.offset_ms or 0, 0) / 1000.0, tz=timezone.utc)
            with self.connect() as c:
                rows = c.execute(sql(
                    "SELECT s.id, s.labels, p.t, p.v FROM metric_series s JOIN metric_points p "
                    " ON p.series_id = s.id WHERE s.project_id = :p AND s.name = :n "
                    " AND s.labels @> CAST(:eq AS JSONB) AND p.t > :a AND p.t <= :z "
                    " ORDER BY s.id, p.t"),
                    {"p": self.project_id, "n": name, "eq": json.dumps(eq), "a": lo, "z": hi}).all()
            cur, labels, pts = None, None, []
            for sid, lab, t, v in rows:
                if sid != cur:
                    if cur is not None:
                        store.add(labels, pts)
                    cur, pts = sid, []
                    labels = lab if isinstance(lab, dict) else json.loads(lab or "{}")
                pts.append((int(t.timestamp() * 1000), float(v)))
            if cur is not None:
                store.add(labels, pts)
        return store

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        sq = as_signal_query(signal_query)
        step_s = max(int(step_s), self._caps.min_step_s)
        expr = expand_variables(sq.query, sq.variables, step_s=step_s,
                                scrape_interval_s=self._caps.scrape_interval_s,
                                range_s=int(end) - int(start))
        left = unresolved_variables(expr)
        if left:
            raise SourceBadQuery(f"{sq.id}: template variables without a value: {', '.join(left)}")
        expr = apply_dims_promql(expr, dims)
        try:
            node = pq.parse(expr)
            store = self._store(node, int(start), int(end))
            got = evaluate_range(node, store, int(start), int(end), step_s)
        except pq.PromQLError as exc:
            raise SourceBadQuery(f"{sq.id}: {exc}", source=self.name) from None
        return sorted((points_to_series(sq, labels, pts, start, end, step_s)
                       for labels, pts in got.values()),
                      key=lambda s: (s.key.region or "", s.key.service or "", s.key.labels))

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        """Values of ``label`` on this project's floor; ``match`` is a metric name or a
        ``name{k="v",...}`` selector (equality matchers only)."""
        from sqlalchemy import text as sql

        check_label_name(label)
        name, eq = None, {}
        if match:
            try:
                node = pq.parse(match)
            except pq.PromQLError as exc:
                raise SourceBadQuery(f"match: {exc}") from None
            if not isinstance(node, pq.Selector):
                raise SourceBadQuery("match must be a series selector")
            name = node.name
            eq = {k: v for k, op, v in node.matchers if op == "="}
        with self.connect() as c:
            rows = c.execute(sql(
                "SELECT DISTINCT labels->>:l FROM metric_series WHERE project_id = :p "
                " AND labels ? :l AND labels @> CAST(:eq AS JSONB)"
                + (" AND name = :n" if name else "")),
                {"l": label, "p": self.project_id, "eq": json.dumps(eq),
                 **({"n": name} if name else {})}).all()
        return sorted({str(r[0]) for r in rows if r[0]})
