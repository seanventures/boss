"""Any Grafana-backed datasource as a Vigil metric source, through Grafana's query API.

``POST /api/ds/query`` runs a panel target against its datasource server-side, so Prometheus,
Loki, CloudWatch, Azure Monitor, InfluxDB, Elasticsearch and SQL datasources all answer the same
way: data frames. This module turns frames into contract Series.

Also here: the small Grafana API client the dashboard import uses (dashboard by uid, library
panel by uid, search) and ``label_values`` (through the datasource proxy for Prometheus-type
datasources, as the existing ``telemetry_connectors.GrafanaSource`` reaches them).

Credentials follow the telemetry adapters: ``bearer_env`` is the NAME of the env var holding a
Grafana service-account token, refused at construction unless it may go to ``base_url``
(``telemetry_connectors._require_destination``), or a stored ``secret_ref`` resolved per request
(:func:`base.secret_ref_auth`).
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Optional, Union

from ..series import Series
from .base import (
    AuthProvider,
    Capabilities,
    Dims,
    RateLimiter,
    SignalQuery,
    SourceBadQuery,
    apply_dims_promql,
    check_label_name,
    as_signal_query,
    chunk_ranges,
    expand_variables,
    http_json,
    matches_dims,
    merge_chunks,
    points_to_series,
    unresolved_variables,
)

STRUCTURED_TYPES = ("cloudwatch", "azuremonitor", "grafana-azure-monitor-datasource")
PROM_TYPES = ("prometheus", "mimir", "victoriametrics", "victoriametrics-datasource", "thanos")


def dashboard_uid_from_url(url: str) -> Optional[str]:
    """``https://grafana.example.com/d/<uid>/<slug>?orgId=1`` -> ``<uid>``."""
    m = re.search(r"/d(?:-solo)?/([A-Za-z0-9_\-]+)", urllib.parse.urlsplit(url or "").path)
    return m.group(1) if m else None


#: The most a /api/annotations answer may hold (500 annotations with long texts and tags).
ANNOTATIONS_MAX_BYTES = 4 * 1024 * 1024

class GrafanaMetricSource:
    """One Grafana datasource (by uid and type) behind one Grafana."""

    kind = "grafana"
    #: Set by vigil.sources_config for a user-configured source: every request re-checks it.
    allowed_hosts: Optional[tuple[str, ...]] = None

    def __init__(self, base_url: str, *, datasource_uid: str = "", datasource_type: str = "prometheus",
                 bearer_env: str = "", name: str = "", timeout_s: float = 30.0,
                 rate_limit_per_s: float = 3.0, scrape_interval_s: int = 60,
                 max_data_points: int = 11_000, org_id: Optional[int] = None,
                 auth: Optional[AuthProvider] = None):
        from ...services.telemetry_connectors import _require_destination

        self.base = base_url.rstrip("/")
        _require_destination("grafana", bearer_env, self.base)
        self.bearer_env = bearer_env
        self.uid = datasource_uid
        self.ds_type = (datasource_type or "prometheus").lower()
        self.name = name or f"grafana:{datasource_uid or 'default'}"
        self.org_id = org_id
        self._auth = auth
        self._caps = Capabilities(promql_pushdown=False, promql=self.ds_type in PROM_TYPES,
                                  max_step_s=86400, min_step_s=10,
                                  max_points_per_query=int(max_data_points),
                                  rate_limit_per_s=float(rate_limit_per_s),
                                  timeout_s=float(timeout_s),
                                  scrape_interval_s=int(scrape_interval_s),
                                  label_values=self.ds_type in PROM_TYPES)
        self._limiter = RateLimiter(rate_limit_per_s)

    # -- wire ----------------------------------------------------------------
    def _allow(self) -> dict[str, Any]:
        """The allowlist re-check on every request, for a user-configured source only."""
        return {} if self.allowed_hosts is None else {"allowed_hosts": self.allowed_hosts}

    def _headers(self) -> dict[str, str]:
        from ...services.telemetry_connectors import _auth_headers

        h = self._auth() if self._auth is not None else _auth_headers(self.bearer_env)
        if self.org_id is not None:
            h = {**h, "X-Grafana-Org-Id": str(int(self.org_id))}
        return h

    def _call(self, path: str, *, body: Optional[dict[str, Any]] = None,
              params: Optional[list[tuple[str, Any]]] = None) -> Any:
        self._limiter.acquire(self.name)
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return http_json(url, method="POST" if body is not None else "GET", body=body,
                         headers=self._headers(), timeout_s=self._caps.timeout_s,
                         source=self.name,
                         **self._allow())

    # -- dashboards (used by grafana_import) ---------------------------------
    def fetch_dashboard(self, uid_or_url: str) -> dict[str, Any]:
        uid = dashboard_uid_from_url(uid_or_url) if "/" in uid_or_url else uid_or_url
        if not uid:
            raise SourceBadQuery(f"not a dashboard uid or URL: {uid_or_url!r}", source=self.name)
        got = self._call(f"/api/dashboards/uid/{urllib.parse.quote(uid, safe='')}")
        return (got or {}).get("dashboard") or got

    def fetch_library_panel(self, uid: str) -> Optional[dict[str, Any]]:
        got = self._call(f"/api/library-elements/{urllib.parse.quote(uid, safe='')}")
        model = ((got or {}).get("result") or {}).get("model")
        return model if isinstance(model, dict) else None

    def fetch_alert_rules(self) -> Any:
        """Grafana unified alert rules (provisioning API). Read-only; the caller treats a
        refusal (no alerting permission, older Grafana, a response over
        ``ALERT_RULES_MAX_BYTES``) as "no rules"."""
        from ..grafana_import import ALERT_RULES_MAX_BYTES

        self._limiter.acquire(self.name)
        return http_json(f"{self.base}/api/v1/provisioning/alert-rules", headers=self._headers(),
                         timeout_s=self._caps.timeout_s, source=self.name,
                         max_bytes=ALERT_RULES_MAX_BYTES, **self._allow())

    def fetch_annotations(self, *, dashboard_uid: Optional[str] = None,
                          tags: Optional[list] = None, match_any: bool = False,
                          start: int, end: int, limit: int = 500) -> list[dict[str, Any]]:
        """Grafana annotations in [start, end] (``/api/annotations``, read-only): those made on
        ``dashboard_uid``, or the organisation's with ``tags``. Alert-state annotations are left
        out (``type=annotation``)."""
        params: list = [("from", int(start) * 1000), ("to", int(end) * 1000),
                        ("type", "annotation"), ("limit", int(limit))]
        if dashboard_uid:
            params.append(("dashboardUID", str(dashboard_uid)))
        for t in tags or []:
            params.append(("tags", str(t)))
        if tags:
            params.append(("matchAny", "true" if match_any else "false"))
        self._limiter.acquire(self.name)
        got = http_json(f"{self.base}/api/annotations?" + urllib.parse.urlencode(params),
                        headers=self._headers(), timeout_s=self._caps.timeout_s,
                        source=self.name, max_bytes=ANNOTATIONS_MAX_BYTES, **self._allow())
        return [a for a in (got or []) if isinstance(a, dict)]

    def search_dashboards(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        got = self._call("/api/search", params=[("type", "dash-db"), ("query", query),
                                                ("limit", int(limit))])
        return [{"uid": d.get("uid"), "title": d.get("title"), "url": d.get("url")}
                for d in (got or []) if isinstance(d, dict)]

    # -- protocol --------------------------------------------------------------
    def capabilities(self) -> Capabilities:
        return self._caps

    def _target(self, sq: SignalQuery, step_s: int, dims: Dims, range_s: int) -> dict[str, Any]:
        ds = dict(sq.datasource or {"uid": self.uid, "type": self.ds_type})
        ds.setdefault("uid", self.uid)
        ds.setdefault("type", self.ds_type)
        target: dict[str, Any] = {k: v for k, v in (sq.target or {}).items()
                                  if k not in ("datasource", "refId", "hide")}
        ds_type = str(ds.get("type") or "").lower()
        text_key = "expr" if ds_type in PROM_TYPES or ds_type == "loki" else (
            "rawSql" if "sql" in ds_type or ds_type in ("mysql", "postgres", "mssql") else "query")
        structured = ds_type in STRUCTURED_TYPES and bool(sq.target)
        # A structured target (CloudWatch, Azure Monitor) is the query; its fields may hold
        # template variables too ($region, $lb).
        if structured:
            target = _expand_obj(target, sq.variables, step_s)
        text = ("" if structured else sq.query) or str(target.get(text_key) or "")
        if text:
            text = expand_variables(text, sq.variables, step_s=step_s,
                                    scrape_interval_s=self._caps.scrape_interval_s,
                                    range_s=range_s)
            left = unresolved_variables(text)
            if left:
                raise SourceBadQuery(f"{sq.id}: template variables without a value: "
                                     f"{', '.join(left)}", source=self.name)
            if ds_type in PROM_TYPES:
                text = apply_dims_promql(text, dims)
            target[text_key] = text
        if ds_type in PROM_TYPES:
            target.update({"range": True, "instant": False})
        if ds_type == "loki":
            target.setdefault("queryType", "range")
        if ds_type == "cloudwatch" and dims:
            dimensions = dict(target.get("dimensions") or {})
            for k, v in dims.items():
                if k == sq.region_label and isinstance(v, str):
                    target["region"] = v            # a CloudWatch region is the query's region
                elif k in dimensions:
                    dimensions[k] = v if isinstance(v, str) else list(v)
            target["dimensions"] = dimensions
        if structured:
            left = unresolved_variables(json.dumps(target))
            if left:
                raise SourceBadQuery(f"{sq.id}: template variables without a value: "
                                     f"{', '.join(left)}", source=self.name)
        target.update({"refId": "A", "datasource": ds, "intervalMs": int(step_s) * 1000,
                       "interval": f"{int(step_s)}s"})
        target.setdefault("maxDataPoints", self._caps.max_points_per_query)
        return target

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        sq = as_signal_query(signal_query)
        if not sq.query.strip() and not sq.target:
            raise SourceBadQuery(f"{sq.id}: no query", source=self.name)
        step_s = max(int(step_s), self._caps.min_step_s)
        parts = []
        for lo, hi in chunk_ranges(start, end, step_s, self._caps.max_points_per_query):
            body = {"queries": [self._target(sq, step_s, dims, int(end) - int(start))],
                    "from": str(int(lo) * 1000), "to": str(int(hi) * 1000)}
            got = self._call("/api/ds/query", body=body)
            # A single-valued dim the datasource applied in the query (a CloudWatch region)
            # but does not echo as a label still names the series.
            fixed = {k: v for k, v in (dims or {}).items() if isinstance(v, str)}
            series = frames_to_series(sq, got, lo, hi, step_s, source=self.name, fixed=fixed)
            # Non-PromQL datasources cannot be scoped in the query text: filter on labels.
            if dims and str((sq.datasource or {}).get("type") or self.ds_type).lower() not in PROM_TYPES:
                series = [s for s in series if matches_dims(_key_labels(s, sq), dims)]
            parts.append(series)
        return merge_chunks(parts, start, end, step_s)

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        check_label_name(label)
        if self.ds_type not in PROM_TYPES:
            raise SourceBadQuery(f"{self.name}: label values need a Prometheus-type datasource "
                                 f"(this one is {self.ds_type})", source=self.name)
        params = [("match[]", match)] if match else []
        got = self._call(f"/api/datasources/proxy/uid/{urllib.parse.quote(self.uid, safe='')}"
                         f"/api/v1/label/{urllib.parse.quote(label, safe='')}/values",
                         params=params)
        data = (got or {}).get("data") if isinstance(got, dict) else got
        return sorted({str(v) for v in (data or []) if str(v)})


def _expand_obj(obj: Any, variables: dict, step_s: int) -> Any:
    if isinstance(obj, str):
        return expand_variables(obj, variables, step_s=step_s, raw=True)
    if isinstance(obj, list):
        return [_expand_obj(x, variables, step_s) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand_obj(v, variables, step_s) for k, v in obj.items()}
    return obj


def _key_labels(s: Series, sq: SignalQuery) -> dict[str, str]:
    out = dict(s.key.labels)
    if s.key.region:
        out[sq.region_label] = s.key.region
    if s.key.service:
        out[sq.service_label] = s.key.service
    return out


def frames_to_series(sq: SignalQuery, response: Any, start: int, end: int, step_s: int, *,
                     source: str = "", fixed: Optional[dict[str, str]] = None) -> list[Series]:
    """Grafana data frames -> Series. Handles the long ("one frame per series") and wide
    ("one time field, many number fields") shapes; a field's ``labels`` identify the series,
    else the frame name. A per-query ``error`` is a bad query."""
    results = (response or {}).get("results") or {}
    out: list[Series] = []
    for ref, res in results.items():
        if not isinstance(res, dict):
            continue
        if res.get("error"):
            status = res.get("status")
            raise SourceBadQuery(f"{sq.id} ({ref}): {str(res['error'])[:300]}"
                                 + (f" [{status}]" if status else ""), source=source)
        for frame in res.get("frames") or []:
            fields = ((frame.get("schema") or {}).get("fields")) or []
            values = ((frame.get("data") or {}).get("values")) or []
            if not fields or not values:
                continue
            ti = next((i for i, f in enumerate(fields) if f.get("type") == "time"), None)
            if ti is None or ti >= len(values):
                continue
            ts = [float(x) / 1000.0 for x in values[ti]]
            for i, f in enumerate(fields):
                if i == ti or f.get("type") not in ("number", None) or i >= len(values):
                    continue
                labels = {str(k): str(v) for k, v in (f.get("labels") or {}).items()}
                if not labels and (frame.get("schema") or {}).get("name"):
                    labels = {"series": str(frame["schema"]["name"])}
                if not labels and f.get("name") not in (None, "Value", "value"):
                    labels = {"series": str(f.get("name"))}
                labels = {**(fixed or {}), **labels}
                out.append(points_to_series(sq, labels, zip(ts, values[i]), start, end, step_s))
    return out


def from_spec(spec: dict[str, Any], *, auth: Optional[AuthProvider] = None) -> GrafanaMetricSource:
    """From a telemetry source spec: base_url + bearer_env + a datasource (``datasource_uid`` /
    ``datasource_type``; ``prometheus_uid`` as the existing Grafana adapter names it)."""
    uid = str(spec.get("datasource_uid") or spec.get("prometheus_uid") or "")
    ds_type = str(spec.get("datasource_type") or ("prometheus" if spec.get("prometheus_uid") else "prometheus"))
    return GrafanaMetricSource(spec["base_url"], datasource_uid=uid, datasource_type=ds_type,
                               bearer_env=spec.get("bearer_env", ""),
                               name=str(spec.get("name") or ""),
                               timeout_s=float(spec.get("timeout_s", 30)),
                               rate_limit_per_s=float(spec.get("rate_limit_per_s", 3)),
                               scrape_interval_s=int(spec.get("scrape_interval_s", 60)),
                               org_id=spec.get("org_id"), auth=auth)
