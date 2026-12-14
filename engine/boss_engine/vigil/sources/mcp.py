"""Any MCP tool that returns series, as a Vigil metric source.

The call goes through ``services.mcp_registry.call_tool_with_receipt``: the one governed door to
an MCP tool (review rule, URL allowlist, tool policy, receipt, audit row, injection screen). The
server's credential is the server's own (``mcp_servers.secret_ref_id``); this module never sees it.

Tool arguments sent (``query_tool``)::

    {"query": "<signal query>", "start": <epoch s>, "end": <epoch s>, "step_s": 300,
     "dims": {"region": "eu-west-1"}}          # plus any fixed ``extra_args``

EXPECTED RESULT SHAPE (in ``structuredContent``, or as JSON text in the first text content)::

    {"series": [
        {"labels": {"region": "eu-west-1", "service": "checkout-api", "plane": "data"},
         "points": [[1733900400, 12.5], [1733900700, 13.1], ...],   # [epoch s|ms, value]
         "volume": [[1733900400, 812], ...]},                      # optional
        {"labels": {...}, "t": [1733900400, ...], "v": [12.5, ...]} # columnar, also accepted
    ]}

A bare list of series objects is accepted too. Values may be numbers, numeric strings or null
(missing). Timestamps above 1e11 are read as milliseconds.

``label_values`` calls ``label_tool`` (optional) with ``{"label": ..., "match": ...}`` and expects
``{"values": [...]}`` (or a bare list).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Optional, Union

from ..series import Series
from .base import (
    Capabilities,
    Dims,
    RateLimiter,
    SignalQuery,
    SourceBadQuery,
    SourceError,
    SourceUnreachable,
    as_signal_query,
    points_to_series,
)


def _ts(x: Any) -> float:
    f = float(x)
    return f / 1000.0 if f > 1e11 else f


def unwrap_tool_output(delivered: Any) -> Any:
    """call_tool_with_receipt's answer -> the JSON the tool returned."""
    out = delivered.get("output", delivered) if isinstance(delivered, dict) else delivered
    if isinstance(out, dict):
        if out.get("isError"):
            raise SourceBadQuery("the MCP tool reported an error")
        if isinstance(out.get("structuredContent"), (dict, list)):
            return out["structuredContent"]
        if "content" in out and isinstance(out["content"], list):
            for c in out["content"]:
                if isinstance(c, dict) and c.get("type") == "text":
                    try:
                        return json.loads(c.get("text") or "")
                    except json.JSONDecodeError:
                        raise SourceBadQuery("the MCP tool answered text that is not JSON") from None
                    except RecursionError:
                        raise SourceBadQuery("the MCP tool answered JSON nested too deeply") from None
            raise SourceBadQuery("the MCP tool answered no JSON content")
    return out


def parse_series_payload(sq: SignalQuery, payload: Any, start: int, end: int,
                         step_s: int, *, preserve_native: bool = False) -> list[Series]:
    items = payload.get("series") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise SourceBadQuery(f"{sq.id}: the tool answer has no 'series' list")
    out = []
    for i, s in enumerate(items):
        if not isinstance(s, dict):
            raise SourceBadQuery(f"{sq.id}: series {i} is not an object")
        if "points" not in s and not (isinstance(s.get("t"), list) and isinstance(s.get("v"), list)
                                      and len(s["t"]) == len(s["v"])):
            raise SourceBadQuery(f"{sq.id}: series {i} has no valid points or timestamp/value arrays")
        labels = {str(k): str(v) for k, v in (s.get("labels") or {}).items()}
        try:
            if "points" in s:
                pts = [(_ts(p[0]), p[1]) for p in s["points"]]
            else:
                pts = [(_ts(t), v) for t, v in zip(s.get("t") or [], s.get("v") or [])]
            vol = [(_ts(p[0]), p[1]) for p in s["volume"]] if isinstance(s.get("volume"), list) \
                and s["volume"] and isinstance(s["volume"][0], (list, tuple)) else None
        except (TypeError, ValueError, IndexError):
            raise SourceBadQuery(f"{sq.id}: series {i} has unreadable points") from None
        native = s.get("native_step_s", step_s)
        if "native_step_s" in s and (type(native) is not int or not 1 <= native <= 86400):
            raise SourceBadQuery(f"{sq.id}: invalid source sampling interval")
        # Leave absent buckets missing. Repeating an hourly value thirty times
        # would invent evidence, while using a two-minute grid discards its coverage.
        grid_step = native if preserve_native else max(native, step_s)
        if grid_step > step_s and any(ts % grid_step for ts, _ in pts):
            raise SourceBadQuery(f"{sq.id}: points are off the declared native grid")
        out.append(points_to_series(sq, labels, pts, start, end, grid_step, volume=vol))
    return out


Caller = Callable[[str, dict[str, Any], str], Any]


class McpMetricSource:
    """``server`` is an ``mcp_servers`` row (dict) as mcp_registry loads it."""

    kind = "mcp"

    def __init__(self, connection: Any, settings: Any, project_id: str, server: dict[str, Any],
                 query_tool: str, *, tenant_scope: tuple[str, str], label_tool: str = "",
                 extra_args: Optional[dict[str, Any]] = None, name: str = "",
                 rate_limit_per_s: float = 2.0, timeout_s: float = 60.0,
                 approved_by: Optional[str] = None, approval_about: Optional[dict[str, Any]] = None,
                 policy_context: Optional[dict[str, Any]] = None, run_key: str = ""):
        self.connection, self.settings, self.project_id = connection, settings, project_id
        self.server, self.query_tool, self.label_tool = server, query_tool, label_tool
        self.tenant_scope, self.extra_args = tenant_scope, dict(extra_args or {})
        self.name = name or f"mcp:{server.get('name') or server.get('id')}"
        self.approved_by, self.approval_about = approved_by, approval_about
        self.policy_context = policy_context or {"role_key": "vigil"}
        self.run_key = run_key
        self._caps = Capabilities(promql_pushdown=False, promql=False, max_step_s=86400,
                                  min_step_s=1, max_points_per_query=100_000,
                                  rate_limit_per_s=float(rate_limit_per_s),
                                  timeout_s=float(timeout_s), scrape_interval_s=0,
                                  label_values=bool(label_tool))
        self._limiter = RateLimiter(rate_limit_per_s)

    def _call(self, tool: str, args: dict[str, Any]) -> Any:
        from ...services import mcp_registry

        self._limiter.acquire(self.name)
        digest = hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:20]
        try:
            delivered = mcp_registry.call_tool_with_receipt(
                self.connection, self.settings, self.project_id, self.server, tool, args,
                dedupe_key=f"vigil:{self.run_key}:{self.server.get('id')}:{tool}:{digest}",
                tenant_scope=self.tenant_scope, approved_by=self.approved_by,
                approval_about=self.approval_about, agent="vigil",
                policy_context=self.policy_context)
        except SourceError:
            raise
        except (ConnectionError, OSError) as exc:
            raise SourceUnreachable(f"{self.name}: {exc}", source=self.name) from None
        except Exception as exc:  # noqa: BLE001 — refusals and tool errors, in their own words
            raise SourceBadQuery(f"{self.name}: {str(exc)[:300]}", source=self.name) from None
        return unwrap_tool_output(delivered)

    def capabilities(self) -> Capabilities:
        return self._caps

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        sq = as_signal_query(signal_query)
        args = {**self.extra_args, "query": sq.query, "start": int(start), "end": int(end),
                "step_s": int(step_s),
                "dims": {k: (v if isinstance(v, str) else list(v)) for k, v in (dims or {}).items()}}
        return parse_series_payload(sq, self._call(self.query_tool, args), start, end, step_s)

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        if not self.label_tool:
            raise SourceBadQuery(f"{self.name}: no label tool configured", source=self.name)
        got = self._call(self.label_tool, {"label": label, "match": match})
        vals = got.get("values") if isinstance(got, dict) else got
        if not isinstance(vals, list):
            raise SourceBadQuery(f"{self.name}: the label tool answered no 'values' list",
                                 source=self.name)
        return sorted({str(v) for v in vals if str(v)})
