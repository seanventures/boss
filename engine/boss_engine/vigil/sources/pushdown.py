"""PromQL push-down: recording rules a customer installs so a run pulls level, band and breach
series instead of raw samples.

Credit: the adaptive and robust band rules are ADAPTED from grafana/promql-anomaly-detection
(https://github.com/grafana/promql-anomaly-detection, Apache License 2.0, Copyright Grafana
Labs). We keep its label contract (an input recorded as ``anomaly:select`` carrying
``anomaly_name`` and ``anomaly_type``) and its output names (``anomaly:level``,
``anomaly:upper_band``, ``anomaly:lower_band``); the expressions are re-written here, not copied,
and the per-type multipliers are Vigil's. Added on top: the hour-of-week median band
(``anomaly:wk:*``): the same 5-minute-of-week median across the prior N weeks, a
floor-protected spread, a z-score and a breach series (DESIGN research §6.4).

Two entry points:

* :func:`render_rules_yaml` - the rules file for the customer's Prometheus/Mimir ruler;
* :func:`query_pushdown` - read the recorded series when they exist, otherwise fall back to the
  plain 5-minute aggregate (the band is then computed in Python by the detectors).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

import yaml

from ..series import Series, SignalMeta
from .base import Dims, SignalQuery, SourceError, dim_matchers, expand_variables, points_to_series

#: How wide the adaptive band is, by anomaly_type (std-devs). Vigil's values, not upstream's.
TYPE_MULTIPLIER = {"requests": 2.0, "latency": 2.0, "errors": 2.0, "resource": 2.0, "other": 3.0}
#: Vigil signal kind -> the upstream anomaly_type label.
KIND_TO_TYPE = {"traffic": "requests", "latency": "latency", "errors": "errors",
                "availability": "errors", "saturation": "resource", "queue": "resource"}

RECORDED = ("anomaly:level", "anomaly:upper_band", "anomaly:lower_band")
RECORDED_WEEKLY = ("anomaly:wk:median4w", "anomaly:wk:spread", "anomaly:wk:z",
                   "anomaly:wk:breach")


def anomaly_type(meta: SignalMeta) -> str:
    return KIND_TO_TYPE.get(meta.kind, "other")


def _safe_name(signal_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.:\-]+", signal_id or ""):
        raise ValueError(f"signal id {signal_id!r} cannot be a label value here")
    return signal_id


def _offsets(expr: str, weeks: int, window: str) -> str:
    return "\n  or ".join(
        f'label_replace(avg_over_time({expr}[{window}] offset {w}w), "lb", "{w}", "", "")'
        for w in range(1, weeks + 1))


def _band_rules(weeks: int, z_open: float, floor_rel: float) -> list[dict[str, Any]]:
    sel = "anomaly:select"
    off = _offsets(sel, weeks, "15m")
    adaptive = [
        # --- adapted from grafana/promql-anomaly-detection adaptive.yml (Apache-2.0) ---
        {"record": "anomaly:level", "expr": f"avg_over_time({sel}[10m])"},
        {"record": "anomaly:avg_1d", "expr": f"avg_over_time({sel}[1d])"},
        {"record": "anomaly:stddev_1d", "expr": f"stddev_over_time({sel}[1d])"},
        {"record": "anomaly:stddev_st", "expr": f"stddev_over_time({sel}[30m])"},
        {"record": "anomaly:multiplier",
         "expr": " or ".join(
             f'label_replace(vector({m:g}), "anomaly_type", "{t}", "", "")'
             for t, m in sorted(TYPE_MULTIPLIER.items()))},
        {"record": "anomaly:upper_band",
         "expr": ("anomaly:avg_1d + (anomaly:stddev_1d + anomaly:stddev_st) / 2 "
                  "* on(anomaly_type) group_left anomaly:multiplier")},
        {"record": "anomaly:lower_band",
         "expr": ("clamp_min(anomaly:avg_1d - (anomaly:stddev_1d + anomaly:stddev_st) / 2 "
                  "* on(anomaly_type) group_left anomaly:multiplier, 0)")},
        # --- adapted from robust.yml: median / MAD, for heavy-tailed inputs ---
        {"record": "anomaly:robust:median_1d", "expr": f"quantile_over_time(0.5, {sel}[1d])"},
        {"record": "anomaly:robust:mad_lt",
         "expr": f"quantile_over_time(0.5, abs({sel} - anomaly:robust:median_1d)[1d:5m])"},
    ]
    weekly = [
        # --- Vigil: hour-of-week median band ---
        {"record": "anomaly:wk:median4w",
         "expr": f"quantile without(lb) (0.5,\n    {off})"},
        {"record": "anomaly:wk:spread",
         "expr": ("max without(kind) (\n"
                  f"    label_replace((max without(lb) ({off}) - min without(lb) ({off})) / 2,"
                  ' "kind", "range", "", "")\n'
                  '  or label_replace(anomaly:robust:mad_lt * 1.4826, "kind", "mad", "", "")\n'
                  f'  or label_replace(abs(anomaly:wk:median4w) * {floor_rel:g}, "kind", "floor", "", ""))')},
        {"record": "anomaly:wk:z",
         "expr": f"(avg_over_time({sel}[15m]) - anomaly:wk:median4w) / anomaly:wk:spread"},
        {"record": "anomaly:wk:breach", "expr": f"abs(anomaly:wk:z) > bool {z_open:g}"},
    ]
    return adaptive + weekly


@dataclass
class PushdownSignal:
    """One signal to record: its id, its 5-minute aggregate PromQL and its meta."""
    id: str
    expr: str
    meta: SignalMeta = field(default_factory=SignalMeta)


def render_rules(signals: Iterable[PushdownSignal], *, weeks: int = 4, z_open: float = 4.0,
                 spread_floor_rel: float = 0.05, interval: str = "5m",
                 group: str = "vigil") -> dict[str, Any]:
    """The rules document (as a dict). One ``anomaly:select`` rule per signal, labelled so the
    shared band rules compute every signal's band at once."""
    selects = []
    for s in signals:
        name = _safe_name(s.id)
        # Template variables mean nothing to a ruler: the input covers every region.
        expr = expand_variables(s.expr, {}, step_s=300)
        expr = re.sub(r'(\w+)=~"\$\w+"', r'\1=~".+"', expr)
        if "$" in expr:
            raise ValueError(f"{name}: the query still holds a template variable: {expr}")
        selects.append({"record": "anomaly:select", "expr": expr,
                        "labels": {"anomaly_name": name, "anomaly_type": anomaly_type(s.meta),
                                   "anomaly_strategy": "vigil"}})
    return {"groups": [
        {"name": f"{group}-select", "interval": interval, "rules": selects},
        {"name": f"{group}-bands", "interval": interval,
         "rules": _band_rules(int(weeks), float(z_open), float(spread_floor_rel))},
    ]}


def render_rules_yaml(signals: Iterable[PushdownSignal], **kw: Any) -> str:
    """The rules file to install (``promtool check rules`` clean)."""
    head = ("# Operation Vigil push-down rules. Band rules adapted from\n"
            "# grafana/promql-anomaly-detection (Apache-2.0); hour-of-week band by Vigil.\n")
    return head + yaml.safe_dump(render_rules(signals, **kw), sort_keys=False, width=120)


@dataclass
class PushdownResult:
    """What a run gets back. ``pushed_down`` says whether the recorded series were used; when
    False only ``level`` is filled (the plain aggregate) and the detectors build the band."""
    level: list[Series]
    upper: list[Series] = field(default_factory=list)
    lower: list[Series] = field(default_factory=list)
    z: list[Series] = field(default_factory=list)
    breach: list[Series] = field(default_factory=list)
    pushed_down: bool = False
    fallback_reason: str = ""


def recorded_selector(record: str, signal_id: str, dims: Dims) -> str:
    ms = [f'anomaly_name="{_safe_name(signal_id)}"']
    for k, op, v in dim_matchers(dims):
        ms.append(f'{k}{op}"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"')
    return f"{record}{{{','.join(ms)}}}"


def query_pushdown(source: Any, sq: SignalQuery, start: int, end: int, step_s: int = 300,
                   dims: Dims = None, *, weekly: bool = True) -> PushdownResult:
    """Read the recorded level/band/breach series for one signal; when the source cannot push
    down or nothing is recorded, return the plain aggregate as the level."""
    caps = source.capabilities()
    reason = ""
    if caps.promql_pushdown and hasattr(source, "query_raw"):
        try:
            got: dict[str, list[Series]] = {}
            names = RECORDED + (("anomaly:wk:z", "anomaly:wk:breach") if weekly else ())
            for rec in names:
                rows = source.query_raw(recorded_selector(rec, sq.id, dims), start, end, step_s)
                got[rec] = [points_to_series(sq, _strip(r.get("metric") or {}),
                                             r.get("values") or [], start, end, step_s)
                            for r in rows]
            if got["anomaly:level"]:
                return PushdownResult(level=got["anomaly:level"], upper=got["anomaly:upper_band"],
                                      lower=got["anomaly:lower_band"],
                                      z=got.get("anomaly:wk:z", []),
                                      breach=got.get("anomaly:wk:breach", []), pushed_down=True)
            reason = "no recorded series for this signal (rules not installed?)"
        except SourceError as exc:
            if exc.reason in ("auth", "unreachable"):
                raise
            reason = f"recorded series unreadable: {exc.message}"
    else:
        reason = "the source does not support push-down"
    return PushdownResult(level=source.query_range(sq, start, end, step_s, dims),
                          pushed_down=False, fallback_reason=reason)


def _strip(labels: dict[str, Any]) -> dict[str, str]:
    drop = {"__name__", "anomaly_name", "anomaly_type", "anomaly_strategy", "lb", "kind"}
    return {str(k): str(v) for k, v in labels.items() if k not in drop}


def signals_from_drafts(drafts: Sequence[Any]) -> list[PushdownSignal]:
    """Grafana-import drafts (PromQL ones) -> push-down signals."""
    out = []
    for d in drafts:
        if (getattr(d, "datasource", None) or {}).get("type") in ("prometheus", None) and d.query:
            out.append(PushdownSignal(id=d.id, expr=d.query, meta=d.to_meta()))
    return out
