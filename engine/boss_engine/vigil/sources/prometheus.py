"""Prometheus, Mimir, Thanos and VictoriaMetrics as a Vigil metric source.

Built on the read-only telemetry adapter (``services.telemetry_connectors.PrometheusSource``):
its constructor holds the credential rule (``bearer_env`` is an env-var NAME that may only go to
its own ``base_url``), and its ``base`` already carries a datasource-proxy prefix when the
Prometheus sits behind Grafana. Vigil adds what a fleet run needs on top: 5-minute aggregates,
``label_values`` for region discovery, per-source rate limit and timeout, chunking past the
11,000-points-per-query cap, typed errors, and the recording-rule push-down
(:mod:`boss_engine.vigil.sources.pushdown`).

Aggregates (``aggregate_query``)
--------------------------------
* a counter is ``rate()``-ed BEFORE it is summed (summing counters first hides resets), over a
  window of at least four scrapes (``$__rate_interval``), never shorter than the step;
* a latency histogram is ``histogram_quantile(q, sum by (le, <dims>) (rate(x_bucket[w])))``:
  ``le`` is kept through the sum, the rate is of the buckets, never of a quantile;
* a gauge is ``avg_over_time`` over the step, then averaged (or ``max``-ed for saturation)
  across the instances of one region/service.
"""
from __future__ import annotations

import urllib.parse
from typing import Any, Optional, Sequence, Union

from ..series import Series, SignalMeta
from .base import (
    AuthProvider,
    Capabilities,
    Dims,
    RateLimiter,
    SignalQuery,
    SourceBadQuery,
    apply_dims_promql,
    as_signal_query,
    check_label_name,
    chunk_ranges,
    expand_variables,
    fmt_duration,
    http_json,
    merge_chunks,
    points_to_series,
    rate_interval_s,
    unresolved_variables,
)


def aggregate_query(metric: str, meta: SignalMeta, *, by: Sequence[str] = ("region", "service"),
                    matchers: str = "", step_s: int = 300, scrape_interval_s: int = 60,
                    gauge_agg: Optional[str] = None) -> str:
    """The 5-minute aggregate PromQL for one metric, by its meta.

    ``metric`` is a bare metric name (``http_request_duration_seconds`` for a histogram, with or
    without ``_bucket``); ``matchers`` the inside of ``{...}``."""
    w = fmt_duration(max(rate_interval_s(step_s, scrape_interval_s), step_s))
    sel = "{" + matchers + "}" if matchers else ""
    by_s = ", ".join(by)
    if meta.kind == "latency" and meta.quantile:
        base = metric[:-7] if metric.endswith("_bucket") else metric
        by_le = ", ".join(["le", *by])
        return (f"histogram_quantile({meta.quantile:g}, "
                f"sum by ({by_le}) (rate({base}_bucket{sel}[{w}])))")
    if meta.counter:
        return f"sum by ({by_s}) (rate({metric}{sel}[{w}]))"
    agg = gauge_agg or ("max" if meta.kind in ("saturation", "queue") else "avg")
    return f"{agg} by ({by_s}) (avg_over_time({metric}{sel}[{fmt_duration(step_s)}]))"


def ratio_query(numerator: str, denominator: str, *, by: Sequence[str] = ("region", "service"),
                window: str = "5m") -> str:
    """An error ratio as Prometheus wants it: sum of rates over sum of rates, matched on the
    same ``by`` labels (never a rate of a ratio)."""
    by_s = ", ".join(by)
    return (f"sum by ({by_s}) (rate({numerator}[{window}])) / "
            f"sum by ({by_s}) (rate({denominator}[{window}]))")


class PrometheusMetricSource:
    """A Prometheus-compatible HTTP API (``/api/v1/query_range``, ``/api/v1/label/.../values``)."""

    kind = "prometheus"
    #: Set by vigil.sources_config for a user-configured source: every request re-checks it.
    allowed_hosts: Optional[tuple[str, ...]] = None

    def __init__(self, base_url: str, *, bearer_env: str = "", proxy_prefix: str = "",
                 connector: str = "prometheus", name: str = "", timeout_s: float = 20.0,
                 rate_limit_per_s: float = 5.0, scrape_interval_s: int = 60,
                 max_points_per_query: int = 11_000, auth: Optional[AuthProvider] = None):
        from ...services.telemetry_connectors import PrometheusSource

        # The adapter's constructor refuses a credential that may not go to this host.
        self._adapter = PrometheusSource(base_url, bearer_env=bearer_env,
                                         proxy_prefix=proxy_prefix, connector=connector)
        self.base = self._adapter.base
        self.name = name or connector
        self._auth = auth
        self._caps = Capabilities(promql_pushdown=True, promql=True, max_step_s=3600,
                                  min_step_s=15, max_points_per_query=int(max_points_per_query),
                                  rate_limit_per_s=float(rate_limit_per_s),
                                  timeout_s=float(timeout_s),
                                  scrape_interval_s=int(scrape_interval_s))
        self._limiter = RateLimiter(rate_limit_per_s)

    # -- wire ----------------------------------------------------------------
    def _allow(self) -> dict[str, Any]:
        """The allowlist re-check on every request, for a user-configured source only."""
        return {} if self.allowed_hosts is None else {"allowed_hosts": self.allowed_hosts}

    def _headers(self) -> dict[str, str]:
        from ...services.telemetry_connectors import _auth_headers

        if self._auth is not None:
            return self._auth()
        return _auth_headers(self._adapter.bearer_env)

    def _get(self, path: str, params: list[tuple[str, Any]]) -> Any:
        self._limiter.acquire(self.name)
        url = f"{self.base}{path}?{urllib.parse.urlencode(params)}"
        data = http_json(url, headers=self._headers(), timeout_s=self._caps.timeout_s,
                         source=self.name,
                         **self._allow())
        if not isinstance(data, dict) or data.get("status", "success") != "success":
            err = (data or {}).get("error") if isinstance(data, dict) else None
            raise SourceBadQuery(f"{self.name}: {err or 'the answer was not a Prometheus result'}",
                                 source=self.name)
        return data.get("data")

    # -- protocol --------------------------------------------------------------
    def capabilities(self) -> Capabilities:
        return self._caps

    def render(self, sq: SignalQuery, step_s: int, dims: Dims, range_s: int = 0) -> str:
        expr = expand_variables(sq.query, sq.variables, step_s=step_s,
                                scrape_interval_s=self._caps.scrape_interval_s, range_s=range_s)
        left = unresolved_variables(expr)
        if left:
            raise SourceBadQuery(f"{sq.id}: template variables without a value: {', '.join(left)}",
                                 source=self.name)
        return apply_dims_promql(expr, dims)

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        sq = as_signal_query(signal_query)
        if not sq.query.strip():
            raise SourceBadQuery(f"{sq.id}: no query", source=self.name)
        step_s = max(int(step_s), self._caps.min_step_s)
        expr = self.render(sq, step_s, dims, range_s=int(end) - int(start))
        parts = []
        for lo, hi in chunk_ranges(start, end, step_s, self._caps.max_points_per_query):
            data = self._get("/api/v1/query_range",
                             [("query", expr), ("start", lo), ("end", hi), ("step", step_s)])
            parts.append(self._series(sq, data, lo, hi, step_s))
        return merge_chunks(parts, start, end, step_s)

    def query_raw(self, expr: str, start: int, end: int, step_s: int) -> list[dict[str, Any]]:
        """The bare matrix (labels + values) of an expression: push-down reads use it."""
        out: list[dict[str, Any]] = []
        for lo, hi in chunk_ranges(start, end, step_s, self._caps.max_points_per_query):
            data = self._get("/api/v1/query_range",
                             [("query", expr), ("start", lo), ("end", hi), ("step", step_s)])
            out.extend((data or {}).get("result") or [])
        return out

    def _series(self, sq: SignalQuery, data: Any, start: int, end: int, step_s: int) -> list[Series]:
        if not isinstance(data, dict):
            return []
        if data.get("resultType") not in (None, "matrix"):
            raise SourceBadQuery(f"{sq.id}: a range query must give a matrix, got "
                                 f"{data.get('resultType')}", source=self.name)
        out = []
        for r in data.get("result") or []:
            labels = {str(k): str(v) for k, v in (r.get("metric") or {}).items()}
            out.append(points_to_series(sq, labels, r.get("values") or [], start, end, step_s))
        return out

    def label_values(self, label: str, match: Optional[str] = None, *,
                     start: Optional[int] = None, end: Optional[int] = None) -> list[str]:
        check_label_name(label)
        params: list[tuple[str, Any]] = []
        if match:
            params.append(("match[]", match))
        if start is not None:
            params.append(("start", int(start)))
        if end is not None:
            params.append(("end", int(end)))
        data = self._get(f"/api/v1/label/{urllib.parse.quote(label, safe='')}/values", params)
        return sorted({str(v) for v in (data or []) if str(v)})


def from_spec(spec: dict[str, Any], *, auth: Optional[AuthProvider] = None) -> PrometheusMetricSource:
    """Build from a telemetry source spec (``telemetry_sources.config`` + kind), the same fields
    ``reliability.build_source`` reads. Grafana specs reach their Prometheus datasource through
    the datasource proxy, as the Grafana adapter does."""
    kind = str(spec.get("kind") or "prometheus")
    common = dict(timeout_s=float(spec.get("timeout_s", 20)),
                  rate_limit_per_s=float(spec.get("rate_limit_per_s", 5)),
                  scrape_interval_s=int(spec.get("scrape_interval_s", 60)),
                  name=str(spec.get("name") or kind), auth=auth)
    if kind == "grafana":
        uid = str(spec.get("prometheus_uid") or "")
        if not uid:
            raise SourceBadQuery("a Grafana source needs prometheus_uid for PromQL")
        return PrometheusMetricSource(spec["base_url"], bearer_env=spec.get("bearer_env", ""),
                                      proxy_prefix=f"/api/datasources/proxy/uid/{uid}",
                                      connector="grafana", **common)
    if kind not in ("prometheus", "mimir", "victoriametrics", "thanos"):
        raise SourceBadQuery(f"not a Prometheus-compatible kind: {kind!r}")
    return PrometheusMetricSource(spec["base_url"], bearer_env=spec.get("bearer_env", ""),
                                  proxy_prefix=str(spec.get("proxy_prefix") or ""),
                                  connector="prometheus", **common)
