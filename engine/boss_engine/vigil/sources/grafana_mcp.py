"""The ``grafana_mcp`` metric profile: Vigil reads a Prometheus-compatible datasource through
Grafana's official MCP server (grafana/mcp-grafana), the usual enterprise set-up.

A profile translates DATA, never authority: every call still goes through the governed MCP
transport (sources/governed_mcp.GovernedSource._read: the person's or the run's delegated
account, the reviewed read-only tool, its timeout and caps).

Tools (mcp-grafana 2.x):
  get_dashboard_by_uid           {uid}                 -> {dashboard, meta, ...}
  query_prometheus               {datasourceUid, expr, startTime, endTime (RFC3339),
                                  stepSeconds, queryType: "range"}
                                                       -> {data: [{metric, values: [[ts, "v"]]}]}
  list_prometheus_label_values   {datasourceUid, labelName, matches?, startRfc3339?, endRfc3339?}
  list_datasources               {type?, limit?, offset?} -> {datasources: [{uid, name, type,
                                                                              isDefault}]}
  alerting_rules_read            {operation: "list", limit_alerts: 0, cursor?}
                                                       -> {rules: [{uid, title, for, labels,
                                                           annotations}], next_cursor?}
                                 {operation: "get", rule_uid, limit_alerts: 1}
                                                       -> {uid, title, for, labels,
                                                           annotations, condition, data: [...]}

Alert rules are optional context for a dashboard import: when the source's account has a
reviewed grant for ``alerting_rules_read``, the rules whose annotations name the dashboard are
read and their threshold and ``for:`` become the signals' lines and persistence.

The expression is built exactly as the direct Prometheus source builds it (template variables
filled and escaped, anything left unresolved refused, dims pinned on every selector), and long
ranges are chunked under Prometheus' point cap.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping, Optional

from .base import (SourceBadQuery, apply_dims_promql, check_label_name, chunk_ranges,
                   expand_variables, unresolved_variables)

NAME = "grafana_mcp"
QUERY_TOOL = "query_prometheus"
DASHBOARD_TOOL = "get_dashboard_by_uid"
LABEL_TOOL = "list_prometheus_label_values"
DATASOURCES_TOOL = "list_datasources"
#: Grafana annotations (mcp-grafana ``get_annotations``: dashboardUid, tags, matchAny, from, to
#: in epoch ms, type "annotation" | "alert", limit).
ANNOTATIONS_TOOL = "get_annotations"
#: Grafana-managed alert rules (mcp-grafana ``alerting_rules_read``: operation list | get).
ALERT_RULES_TOOL = "alerting_rules_read"
#: At most this many rule pages, and full rules fetched, per dashboard import.
ALERT_RULE_PAGES = 10
ALERT_RULE_GETS = 100
#: Prometheus' own per-query point cap (a range is chunked under it).
MAX_POINTS = 11_000
#: How far back a label-values listing looks (Regions › Discover).
LABEL_LOOKBACK_S = 7 * 86400
DATASOURCE_UID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
#: Datasource types that answer PromQL (list_datasources ``type``).
PROMQL_TYPES = ("prometheus",)


def rfc3339(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_options(options: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """``profile_options`` for this profile: ``datasource_uid`` (required, the Prometheus
    datasource's UID; never read from the environment)."""
    options = dict(options or {})
    extra = sorted(set(options) - {"datasource_uid"})
    if extra:
        raise ValueError(f"unknown grafana_mcp option(s): {', '.join(extra)}")
    uid = options.get("datasource_uid")
    if not isinstance(uid, str) or not DATASOURCE_UID.fullmatch(uid):
        raise ValueError("grafana_mcp needs profile_options.datasource_uid: the UID of a "
                         "Prometheus-compatible datasource (Detect lists them)")
    return {"datasource_uid": uid}


def _error_of(resp: Any) -> Optional[str]:
    """Grafana's error shapes (a tool error text, ``{"error"}``, ``{"status": "error"}``)."""
    if isinstance(resp, str):
        return resp.strip()[:300] or "an empty answer"
    if isinstance(resp, Mapping):
        if resp.get("status") == "error" or resp.get("error"):
            return str(resp.get("error") or resp.get("message") or "error")[:300]
    return None


class GrafanaMcpProfile:
    """``options``: the source's ``profile_options`` (check_options)."""

    name = NAME
    max_points = MAX_POINTS
    default_tools = {"query_tool": QUERY_TOOL, "dashboard_tool": DASHBOARD_TOOL}

    def __init__(self, options: Optional[Mapping[str, Any]] = None,
                 scrape_interval_s: int = 60) -> None:
        self.options = check_options(options)
        self.datasource_uid = self.options["datasource_uid"]
        self.scrape_interval_s = int(scrape_interval_s)

    # ── dashboards ────────────────────────────────────────────────────────────────────────
    def dashboard_args(self, uid: str) -> dict[str, Any]:
        return {"uid": uid}

    def dashboard(self, document: Any) -> Any:
        if _error_of(document):
            raise SourceBadQuery(f"{DASHBOARD_TOOL}: {_error_of(document)}")
        return (document.get("dashboard") or document) if isinstance(document, Mapping) \
            else document

    # ── range queries ─────────────────────────────────────────────────────────────────────
    def expression(self, signal: Any, step_s: int, dims: Any, range_s: int) -> str:
        """As PrometheusMetricSource.render: variables filled, none left, dims pinned."""
        expr = expand_variables(signal.query, signal.variables, step_s=int(step_s),
                                scrape_interval_s=self.scrape_interval_s, range_s=int(range_s))
        left = unresolved_variables(expr)
        if left:
            raise SourceBadQuery(f"{signal.id}: template variables without a value: "
                                 f"{', '.join(left)}")
        return apply_dims_promql(expr, dims)

    def requests(self, signal: Any, start: int, end: int, step: int, dims: Any
                 ) -> Iterator[dict[str, Any]]:
        if not str(signal.query or "").strip():
            raise SourceBadQuery(f"{signal.id}: no query")
        step = max(1, int(step))
        expr = self.expression(signal, step, dims, int(end) - int(start))
        for lo, hi in chunk_ranges(int(start), int(end), step, self.max_points):
            yield {"datasourceUid": self.datasource_uid, "expr": expr,
                   "startTime": rfc3339(lo), "endTime": rfc3339(hi), "stepSeconds": step,
                   "queryType": "range"}

    def split_request(self, args: Mapping[str, Any]) -> Optional[list[dict[str, Any]]]:
        """The two halves of a range request's window (an answer over the point cap), each on
        the step grid; None when the window is a single step."""
        from .governed_mcp import split_window

        step = max(1, int(args.get("stepSeconds") or 60))

        def parse(v: str) -> int:
            return int(datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ")
                       .replace(tzinfo=timezone.utc).timestamp())

        def render(ts: int) -> str:
            return rfc3339(ts - ts % step)

        halves = split_window(dict(args), "startTime", "endTime", parse, render)
        if halves and halves[0]["endTime"] in (args["startTime"], args["endTime"]):
            return None
        return halves

    def series(self, response: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """``{data: [{metric, values: [[ts, "v"], ...]}]}`` -> ``{series: [{labels, points}]}``.
        NaN and ±Inf samples are left out (a gap, never a value)."""
        err = _error_of(response)
        if err:
            raise SourceBadQuery(f"{QUERY_TOOL}: {err}")
        data = response.get("data") if isinstance(response, Mapping) else response
        if data is None and isinstance(response, Mapping) and response.get("warnings"):
            raise SourceBadQuery(f"{QUERY_TOOL}: " + "; ".join(
                str(w) for w in response["warnings"])[:300])
        if isinstance(data, Mapping):                  # a raw Prometheus envelope
            data = data.get("result")
        if not isinstance(data, list):
            raise SourceBadQuery(f"{QUERY_TOOL}: the answer has no data list")
        out = []
        for i, row in enumerate(data):
            if not isinstance(row, Mapping) or not isinstance(row.get("values"), list):
                raise SourceBadQuery(f"{QUERY_TOOL}: result {i} has no values")
            points = []
            for pair in row["values"]:
                try:
                    ts, raw = pair[0], float(pair[1])
                except (TypeError, ValueError, IndexError):
                    raise SourceBadQuery(f"{QUERY_TOOL}: result {i} has an unreadable "
                                         "sample") from None
                if math.isfinite(raw):
                    points.append([float(ts), raw])
            out.append({"labels": {str(k): str(v) for k, v in (row.get("metric") or {}).items()
                                   if k != "__name__"},
                        "points": points})
        return {"series": out}

    # ── label values (Regions › Discover) ─────────────────────────────────────────────────
    def label_values_request(self, label: str, match: Optional[str], now: float
                             ) -> tuple[str, dict[str, Any]]:
        check_label_name(label)
        args: dict[str, Any] = {"datasourceUid": self.datasource_uid, "labelName": label,
                                "startRfc3339": rfc3339(now - LABEL_LOOKBACK_S),
                                "endRfc3339": rfc3339(now)}
        if match:
            args["matches"] = [str(match)]
        return LABEL_TOOL, args

    def label_values(self, response: Any) -> list[str]:
        err = _error_of(response)
        if err:
            raise SourceBadQuery(f"{LABEL_TOOL}: {err}")
        vals = response
        if isinstance(response, Mapping):
            vals = response.get("values", response.get("data", response.get("labelValues")))
        if not isinstance(vals, list):
            raise SourceBadQuery(f"{LABEL_TOOL}: the answer has no list of values")
        return sorted({str(v) for v in vals if str(v)})

    # ── alert rules (dashboard import) ─────────────────────────────────────────────────────
    @staticmethod
    def alert_rules_list_request(cursor: Optional[str] = None) -> tuple[str, dict[str, Any]]:
        args: dict[str, Any] = {"operation": "list", "limit_alerts": 0}
        if cursor:
            args["cursor"] = str(cursor)
        return ALERT_RULES_TOOL, args

    @staticmethod
    def alert_rules_get_request(uid: str) -> tuple[str, dict[str, Any]]:
        return ALERT_RULES_TOOL, {"operation": "get", "rule_uid": str(uid), "limit_alerts": 1}

    @staticmethod
    def alert_rules_page(response: Any) -> tuple[list[dict[str, Any]], Optional[str]]:
        err = _error_of(response)
        if err:
            raise SourceBadQuery(f"{ALERT_RULES_TOOL}: {err}")
        rows = response.get("rules") if isinstance(response, Mapping) else response
        if not isinstance(rows, list):
            raise SourceBadQuery(f"{ALERT_RULES_TOOL}: the answer has no rules list")
        nxt = response.get("next_cursor") if isinstance(response, Mapping) else None
        return [r for r in rows if isinstance(r, Mapping)], (str(nxt) if nxt else None)

    @staticmethod
    def alert_rule(response: Any) -> dict[str, Any]:
        err = _error_of(response)
        if err:
            raise SourceBadQuery(f"{ALERT_RULES_TOOL}: {err}")
        if not isinstance(response, Mapping):
            raise SourceBadQuery(f"{ALERT_RULES_TOOL}: the answer is not a rule")
        return {k: v for k, v in response.items() if k != "alerts"}

    # ── annotations (planned maintenance, deploys) ────────────────────────────────────────
    @staticmethod
    def annotations_request(dashboard_uid: Optional[str], tags: Optional[list],
                            match_any: bool, start: int, end: int, limit: int = 500
                            ) -> tuple[str, dict[str, Any]]:
        args: dict[str, Any] = {"from": int(start) * 1000, "to": int(end) * 1000,
                                "type": "annotation", "limit": int(limit)}
        if dashboard_uid:
            args["dashboardUid"] = str(dashboard_uid)
        if tags:
            args["tags"] = [str(t) for t in tags]
            args["matchAny"] = bool(match_any)
        return ANNOTATIONS_TOOL, args

    @staticmethod
    def annotations(response: Any) -> list[dict[str, Any]]:
        err = _error_of(response)
        if err:
            raise SourceBadQuery(f"{ANNOTATIONS_TOOL}: {err}")
        rows = response
        if isinstance(response, Mapping):
            rows = response.get("Payload", response.get("annotations", response.get("data")))
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise SourceBadQuery(f"{ANNOTATIONS_TOOL}: the answer has no list of annotations")
        return [dict(r) for r in rows if isinstance(r, Mapping)]

    # ── datasources (the source form's Detect) ────────────────────────────────────────────
    @staticmethod
    def datasources_request() -> tuple[str, dict[str, Any]]:
        return DATASOURCES_TOOL, {"type": "prometheus", "limit": 100}

    @staticmethod
    def datasources(response: Any) -> list[dict[str, Any]]:
        """PromQL datasources, the Grafana default first."""
        err = _error_of(response)
        if err:
            raise SourceBadQuery(f"{DATASOURCES_TOOL}: {err}")
        rows = response.get("datasources") if isinstance(response, Mapping) else response
        if not isinstance(rows, list):
            raise SourceBadQuery(f"{DATASOURCES_TOOL}: the answer has no datasources list")
        out = [{"uid": str(r.get("uid")), "name": str(r.get("name") or r.get("uid")),
                "type": str(r.get("type") or ""), "default": bool(r.get("isDefault"))}
               for r in rows if isinstance(r, Mapping) and r.get("uid")
               and str(r.get("type") or "") in PROMQL_TYPES
               and DATASOURCE_UID.fullmatch(str(r.get("uid")))]
        return sorted(out, key=lambda d: (not d["default"], d["name"].lower()))
