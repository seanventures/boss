"""Grafana dashboard JSON -> Vigil signal drafts, with no model (DESIGN §5.1).

Input: a dashboard JSON from Grafana's API (``GrafanaMetricSource.fetch_dashboard``), from an
MCP tool (``dashboard_from_mcp``) or an upload (``load_dashboard_bytes``). Both the API envelope
(``{"dashboard": {...}, "meta": {...}}``) and an exported file (``__inputs``) are accepted.

Parsed: panels (rows, collapsed rows' nested panels, the pre-v5 ``rows`` layout, library panels
when a resolver can fetch them), every visible target with its datasource type and uid
(inherited from the panel, ``${DS_X}`` variables and ``__inputs`` resolved, Mixed handled),
units (``fieldConfig.defaults.unit``), thresholds and template variables. A variable named like
a region (``REGION_VARIABLES``) maps onto the region dimension and its values become regions to
discover.

Each target becomes a :class:`SignalDraft`: id, title, query, datasource, kind, direction, unit,
plane, quantile and a confidence score from transparent rules (``classify``). A panel the rules
cannot read is flagged ``needs_review`` with the reason.

Re-import: :func:`diff` compares saved signals with a new dashboard version (added, changed,
removed).
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Iterable, Optional, Sequence

from .series import SignalMeta

REGION_VARIABLES = ("region", "cluster", "datacenter", "dc", "zone", "stamp")
SERVICE_VARIABLES = ("service", "app", "application", "job", "component")
NO_QUERY_PANELS = {"row", "text", "news", "dashlist", "alertlist", "annolist", "welcome",
                   "gettingstarted", "nodeGraph", "traces", "logs"}
MIXED = "-- Mixed --"
#: A hostile or broken dashboard must not cost minutes: refuse past these, naming the cap.
MAX_PANELS = 2000
MAX_LIBRARY_LOOKUPS = 200

TIME_UNITS = {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0,
              "dtdurationms": 1e-3, "dtdurations": 1.0, "clockms": 1e-3, "clocks": 1.0}
SATURATION_UNITS = {"percent", "percentunit", "bytes", "decbytes", "bits", "decbits", "kbytes",
                    "mbytes", "gbytes", "deckbytes", "decmbytes", "decgbytes"}
RATE_UNITS = {"reqps", "rps", "ops", "opm", "rpm", "reqpm", "wps", "rps", "Bps", "binBps",
              "bps", "pps", "cps", "short_rate"}


# --------------------------------------------------------------------------- #
# Data shapes
# --------------------------------------------------------------------------- #


@dataclass
class SignalDraft:
    id: str
    title: str
    query: str
    datasource: dict[str, str]
    kind: str = "other"
    direction: str = "both"
    unit: Optional[str] = None
    plane: Optional[str] = None
    quantile: Optional[float] = None
    confidence: float = 0.0
    counter: bool = False
    needs_review: bool = False
    reasons: list[str] = field(default_factory=list)
    panel_id: Optional[int] = None
    panel_title: str = ""
    ref_id: str = "A"
    thresholds: list[dict[str, Any]] = field(default_factory=list)
    target: dict[str, Any] = field(default_factory=dict)
    variables: list[str] = field(default_factory=list)

    def to_meta(self) -> SignalMeta:
        return SignalMeta(kind=self.kind, direction=self.direction, unit=self.unit,  # type: ignore[arg-type]
                          counter=self.counter, plane=self.plane, quantile=self.quantile)  # type: ignore[arg-type]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SignalDraft":
        names = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in names})


@dataclass
class TemplateVariable:
    name: str
    type: str
    label: str = ""
    query: str = ""
    datasource: dict[str, str] = field(default_factory=dict)
    values: list[str] = field(default_factory=list)
    multi: bool = False
    include_all: bool = False
    dimension: Optional[str] = None          # "region" / "service" when it maps onto one
    label_name: Optional[str] = None         # label_values(metric, <label>) -> label
    match: Optional[str] = None              # label_values(<metric>, label) -> metric selector


@dataclass
class ImportResult:
    uid: Optional[str]
    title: str
    signals: list[SignalDraft]
    variables: list[TemplateVariable]
    region_variable: Optional[str] = None
    region_label: Optional[str] = None
    region_values: list[str] = field(default_factory=list)
    region_match: Optional[str] = None
    unresolved_library_panels: list[str] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)

    @property
    def needs_review(self) -> list[SignalDraft]:
        return [s for s in self.signals if s.needs_review]

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["needs_review"] = [s.id for s in self.needs_review]
        return d


@dataclass
class DiffResult:
    added: list[SignalDraft]
    changed: list[dict[str, Any]]          # {"id", "old", "new", "fields": [...]}
    removed: list[SignalDraft]
    unchanged: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.added or self.changed or self.removed)


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def unwrap(doc: Any) -> dict[str, Any]:
    """API envelope / MCP answer / bare dashboard -> the dashboard dict."""
    if isinstance(doc, (bytes, bytearray)):
        doc = doc.decode("utf-8-sig")
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except json.JSONDecodeError as exc:
            raise ValueError(f"not dashboard JSON: {exc}") from None
        except RecursionError:
            raise ValueError("the dashboard JSON is nested too deeply to read") from None
    if not isinstance(doc, dict):
        raise ValueError("a dashboard must be a JSON object")
    if isinstance(doc.get("dashboard"), dict):
        inputs = doc.get("__inputs")
        doc = dict(doc["dashboard"])
        if inputs and "__inputs" not in doc:
            doc["__inputs"] = inputs
    if not any(k in doc for k in ("panels", "rows", "title")):
        raise ValueError("this JSON has no panels: it is not a Grafana dashboard")
    return doc


def load_dashboard_bytes(data: bytes) -> dict[str, Any]:
    return unwrap(data)


def dashboard_from_mcp(delivered: Any) -> dict[str, Any]:
    """A Grafana MCP tool's answer (e.g. get_dashboard_by_uid) through call_tool_with_receipt."""
    from .sources.mcp import unwrap_tool_output

    return unwrap(unwrap_tool_output(delivered))


# --------------------------------------------------------------------------- #
# Datasources and variables
# --------------------------------------------------------------------------- #


def _ds_from_inputs(dash: dict[str, Any]) -> dict[str, str]:
    """``${DS_PROMETHEUS}`` -> plugin type, from an exported dashboard's ``__inputs``."""
    out = {}
    for i in dash.get("__inputs") or []:
        if isinstance(i, dict) and i.get("type") == "datasource" and i.get("name"):
            out[str(i["name"])] = str(i.get("pluginId") or "")
    return out


def _ds_vars(dash: dict[str, Any]) -> dict[str, str]:
    """Datasource-type template variables: name -> plugin type."""
    out = {}
    for v in (dash.get("templating") or {}).get("list") or []:
        if isinstance(v, dict) and v.get("type") == "datasource":
            out[str(v.get("name"))] = str(v.get("query") or "")
    return out


def _guess_type_from_name(name: str) -> str:
    n = name.lower()
    for t in ("prometheus", "loki", "cloudwatch", "elasticsearch", "influxdb", "mysql", "postgres",
              "mssql", "azuremonitor", "graphite", "tempo", "mimir", "victoriametrics"):
        if t in n:
            return "prometheus" if t in ("mimir", "victoriametrics") else t
    return ""


def resolve_datasource(raw: Any, dash: dict[str, Any], default: Optional[dict[str, str]] = None
                       ) -> dict[str, str]:
    """Any datasource reference Grafana writes -> {"type", "uid"} (type may be "" when unknown)."""
    inputs, dvars = _ds_from_inputs(dash), _ds_vars(dash)
    if raw is None or raw == "" or raw == "default":
        return dict(default or {"type": "", "uid": ""})
    if isinstance(raw, str):
        if raw == MIXED:
            return {"type": "mixed", "uid": MIXED}
        m = re.fullmatch(r"\$\{?(\w+)\}?", raw)
        if m:
            name = m.group(1)
            t = inputs.get(name) or dvars.get(name) or _guess_type_from_name(name)
            return {"type": t, "uid": raw}
        return {"type": _guess_type_from_name(raw), "uid": raw}
    if isinstance(raw, dict):
        uid = str(raw.get("uid") or "")
        t = str(raw.get("type") or "")
        m = re.fullmatch(r"\$\{?(\w+)\}?", uid)
        if m and not t:
            name = m.group(1)
            t = inputs.get(name) or dvars.get(name) or _guess_type_from_name(name)
        if uid == MIXED or t == "datasource" and uid in (MIXED, "-- Mixed --"):
            return {"type": "mixed", "uid": MIXED}
        if t == "datasource" and uid == "grafana":
            return {"type": "grafana", "uid": "grafana"}
        return {"type": t, "uid": uid}
    return {"type": "", "uid": ""}


_LABEL_VALUES = re.compile(r"label_values\(\s*(?:(?P<metric>[^,]+?)\s*,\s*)?(?P<label>[A-Za-z_][\w]*)\s*\)")


def parse_variables(dash: dict[str, Any], region_names: Sequence[str] = REGION_VARIABLES,
                    service_names: Sequence[str] = SERVICE_VARIABLES) -> list[TemplateVariable]:
    out = []
    rnames = {n.lower() for n in region_names}
    snames = {n.lower() for n in service_names}
    for v in (dash.get("templating") or {}).get("list") or []:
        if not isinstance(v, dict) or not v.get("name"):
            continue
        q = v.get("query")
        qtext = q.get("query", "") if isinstance(q, dict) else str(q or "")
        values = []
        for o in v.get("options") or []:
            if isinstance(o, dict) and o.get("value") not in (None, "$__all"):
                values.append(str(o["value"]))
        cur = (v.get("current") or {}).get("value")
        if not values and cur not in (None, "", "$__all"):
            values = [str(x) for x in (cur if isinstance(cur, list) else [cur]) if x != "$__all"]
        if v.get("type") == "custom" and not values and qtext:
            values = [x.strip() for x in re.split(r"(?<!\\),", qtext) if x.strip()]
        tv = TemplateVariable(name=str(v["name"]), type=str(v.get("type") or ""),
                              label=str(v.get("label") or ""), query=qtext,
                              datasource=resolve_datasource(v.get("datasource"), dash),
                              values=values, multi=bool(v.get("multi")),
                              include_all=bool(v.get("includeAll")))
        m = _LABEL_VALUES.search(qtext)
        if m:
            tv.label_name = m.group("label")
            tv.match = (m.group("metric") or "").strip() or None
        names = {tv.name.lower(), (tv.label_name or "").lower(), tv.label.lower()}
        if tv.type not in ("datasource", "interval", "adhoc", "textbox"):
            if names & rnames:
                tv.dimension = "region"
            elif names & snames:
                tv.dimension = "service"
        out.append(tv)
    return out


# --------------------------------------------------------------------------- #
# Panels
# --------------------------------------------------------------------------- #


def iter_panels(dash: dict[str, Any], resolver: Optional[Callable[[str], Optional[dict]]] = None,
                unresolved: Optional[list[str]] = None, *, max_panels: int = MAX_PANELS,
                max_library_lookups: int = MAX_LIBRARY_LOOKUPS
                ) -> Iterable[tuple[dict[str, Any], str]]:
    """Every query-bearing panel with the title of the row it sits in. Refuses (ValueError) a
    dashboard with more than ``max_panels`` panels or needing more than ``max_library_lookups``
    library-panel fetches."""
    seen = [0, 0]   # panels, library lookups

    def walk(panels: list[Any], row: str):
        for p in panels or []:
            if not isinstance(p, dict):
                continue
            seen[0] += 1
            if seen[0] > max_panels:
                raise ValueError(f"the dashboard has more than {max_panels} panels (the import "
                                 "cap); split it or import the rows you need")
            if p.get("type") == "row":
                yield from walk(p.get("panels") or [], str(p.get("title") or ""))
                continue
            lib = p.get("libraryPanel")
            if isinstance(lib, dict) and not p.get("targets"):
                model = None
                if resolver and lib.get("uid"):
                    seen[1] += 1
                    if seen[1] > max_library_lookups:
                        raise ValueError(f"the dashboard needs more than {max_library_lookups} "
                                         "library-panel lookups (the import cap)")
                    try:
                        model = resolver(str(lib["uid"]))
                    except Exception:  # noqa: BLE001 — an unreachable library panel is flagged
                        model = None
                if model:
                    merged = {**copy.deepcopy(model), **{k: v for k, v in p.items()
                                                         if k in ("id", "gridPos")}}
                    merged.setdefault("title", lib.get("name") or p.get("title"))
                    p = merged
                elif unresolved is not None:
                    unresolved.append(str(lib.get("uid") or lib.get("name") or "?"))
                    p = {**p, "_unresolved_library": True}
            yield p, row
            if p.get("panels") and p.get("type") != "row":   # nested (e.g. a repeated group)
                yield from walk(p.get("panels") or [], row)

    panels = list(dash.get("panels") or [])
    for r in dash.get("rows") or []:                       # pre-v5 layout
        if isinstance(r, dict):
            panels.append({"type": "row", "title": r.get("title", ""), "panels": r.get("panels") or []})
    yield from walk(panels, "")


def target_query(target: dict[str, Any], ds_type: str) -> str:
    """The text a target queries with; CloudWatch's structured target is rendered as text."""
    for k in ("expr", "rawSql", "query", "expression", "rawQuery", "target"):
        v = target.get(k)
        if isinstance(v, str) and v.strip():
            if ds_type == "cloudwatch" and k == "expression":
                return v.strip()
            return v.strip()
    if ds_type == "cloudwatch" or "metricName" in target:
        stat = target.get("statistic") or (target.get("statistics") or ["Average"])[0]
        dims = target.get("dimensions") or {}
        dim_s = ",".join(f"{k}={v if isinstance(v, str) else '|'.join(map(str, v))}"
                         for k, v in sorted(dims.items()))
        return f"{target.get('namespace', '')}/{target.get('metricName', '')} {stat}" + (
            f" {{{dim_s}}}" if dim_s else "")
    if ds_type == "azuremonitor":
        am = target.get("azureMonitor") or {}
        return f"{am.get('metricNamespace', '')}/{am.get('metricName', '')} {am.get('aggregation', '')}".strip()
    return ""


# --------------------------------------------------------------------------- #
# Classification (rules only)
# --------------------------------------------------------------------------- #

_Q = re.compile(r"histogram_quantile\(\s*([0-9.]+)")
_P = re.compile(r"\bp(50|75|90|95|99|999)\b", re.I)
_5XX = re.compile(r"""(code|status(_code)?|response_code|http_status)\s*=~?\s*["'](5|\^?5)""", re.I)
_CW_STAT_P = re.compile(r"^p(\d+(?:\.\d+)?)$", re.I)


@dataclass
class _Class:
    kind: str
    direction: str
    confidence: float
    quantile: Optional[float] = None
    counter: bool = False
    reason: str = ""


def classify(title: str, query: str, unit: Optional[str], ds_type: str,
             target: Optional[dict[str, Any]] = None) -> _Class:
    """Kind, direction, quantile and confidence from the query shape, the unit and the title.
    The order matters: the most specific evidence wins."""
    t = (title or "").lower()
    q = (query or "")
    ql = q.lower()
    u = (unit or "").strip()
    target = target or {}
    counter = bool(re.search(r"\b(rate|irate|increase)\s*\(", ql)) or ds_type == "cloudwatch" and \
        str(target.get("statistic") or "").lower() == "sum"
    text = f"{t} {ql}"

    # Latency: histogram_quantile, a quantile stat, or a time unit.
    m = _Q.search(ql)
    if m:
        return _Class("latency", "up_bad", 0.95, quantile=float(m.group(1)), counter=False,
                      reason="histogram_quantile")
    stat = str(target.get("statistic") or "")
    if _CW_STAT_P.match(stat):
        return _Class("latency", "up_bad", 0.85, quantile=float(_CW_STAT_P.match(stat).group(1)) / 100,
                      reason=f"CloudWatch statistic {stat}")
    latency_name = bool(re.search(r"latency|duration|response.?time|responsetime|_seconds(_sum|_bucket)?\b",
                                  text)) and not re.search(r"_count\b|requests?_total", ql)
    lag_like = bool(re.search(r"uptime|\bage\b|\blag\b|delay|oldest", text))
    if (latency_name or u in TIME_UNITS) and not lag_like:
        pm = _P.search(text)
        quant = None
        if pm:
            quant = float("0." + pm.group(1))
        else:
            mq = re.search(r'quantile\s*=\s*"([0-9.]+)"', ql)
            quant = float(mq.group(1)) if mq else None
        conf = 0.65
        if u in TIME_UNITS:
            conf = 0.9 if latency_name else 0.8
        return _Class("latency", "up_bad", conf, quantile=quant, reason="time unit / latency name")

    # Errors: 5xx selector, error ratio, failures.
    if _5XX.search(q) or re.search(r"5xx|5\.\.|error|fail|exception|fault|rejected|denied|timeout|"
                                   r"deadline exceeded|restart|crash|oom", text):
        if re.search(r"success|availability|uptime|\bslo\b", t) and not re.search(r"error|5xx|fail", t):
            return _Class("availability", "down_bad", 0.75, counter=counter, reason="success ratio")
        conf = 0.9 if (_5XX.search(q) or "5xx" in text) else 0.75
        if ds_type == "loki":
            conf = 0.7
        return _Class("errors", "up_bad", conf, counter=counter, reason="5xx / errors / failures")

    # Availability: up, probe success, availability/uptime/SLO.
    if re.search(r"\bup\b\s*(\{|$|==|\))|probe_success|availability|uptime|\bslo\b|healthy.?host|health",
                 text):
        return _Class("availability", "down_bad", 0.85, counter=counter, reason="up / probe / availability")

    # Queue / backlog / lag.
    if re.search(r"queue|backlog|lag\b|consumer.?lag|pending|depth|messagesvisible|oldestmessage|inflight", text):
        return _Class("queue", "up_bad", 0.8, counter=counter, reason="queue / lag / backlog")

    # Saturation: cpu, memory, bytes, percent.
    if re.search(r"cpu|memory|mem_|heap|bytes|disk|fs_|filesystem|saturation|utili[sz]ation|throttl|load\d*\b|"
                 r"connections?.?(used|active)|pool", text) or u in SATURATION_UNITS:
        if not re.search(r"request|throughput", t):
            conf = 0.85 if re.search(r"cpu|memory|heap|disk|utili", text) else 0.7
            return _Class("saturation", "up_bad", conf, counter=counter,
                          reason="cpu / memory / bytes / percent")

    # Business: orders, revenue, sign-ups (a drop is the usual problem).
    if re.search(r"orders?\b|revenue|sign.?ups?|purchases|bookings|checkouts|payments per|gmv", text):
        return _Class("business", "down_bad", 0.65, counter=counter, reason="business metric name")

    # Traffic: request rate / throughput.
    if re.search(r"request|throughput|traffic|\brps\b|\bqps\b|calls|hits|invocations|count_over_time|"
                 r"_total\b|requestcount|transactions", text) or u in RATE_UNITS:
        conf = 0.85 if counter or u in RATE_UNITS else 0.7
        return _Class("traffic", "down_bad", conf, counter=counter, reason="request rate / throughput")

    return _Class("other", "both", 0.3, counter=counter, reason="no rule matched")


def plane_of(title: str, row: str, query: str) -> Optional[str]:
    text = f"{title} {row} {query}".lower()
    m = re.search(r"""plane\s*=~?\s*["'](control|data)""", text)
    if m:
        return m.group(1)
    if re.search(r"control[ -_]?plane|management (api|plane)|kube-apiserver|apiserver|provisioning", text):
        return "control"
    if re.search(r"data[ -_]?plane", text):
        return "data"
    return None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:60] or "panel"


def _unit_of(panel: dict[str, Any]) -> Optional[str]:
    fc = panel.get("fieldConfig") or {}
    u = (fc.get("defaults") or {}).get("unit")
    if not u:
        for y in panel.get("yaxes") or []:      # graph panel (pre-v7)
            if isinstance(y, dict) and y.get("format") and y.get("format") != "short":
                u = y["format"]
                break
    return str(u) if u else None


def _thresholds(panel: dict[str, Any]) -> list[dict[str, Any]]:
    th = ((panel.get("fieldConfig") or {}).get("defaults") or {}).get("thresholds") or {}
    out = []
    for s in th.get("steps") or []:
        if isinstance(s, dict) and s.get("value") is not None:
            out.append({"value": s.get("value"), "color": s.get("color"), "mode": th.get("mode", "absolute")})
    for t in panel.get("thresholds") or []:  # graph panel
        if isinstance(t, dict) and t.get("value") is not None:
            out.append({"value": t.get("value"), "color": t.get("colorMode"), "op": t.get("op")})
    return out


_VARREF = re.compile(r"\$\{(\w+)(?::\w+)?\}|\[\[(\w+)\]\]|\$(\w+)")


#: Grafana's own macros and legacy built-ins (never dashboard variables).
BUILTIN_VARS = {"timeFilter", "interval", "timeFrom", "timeTo", "__interval", "__range"}


def _var_refs(text: str) -> list[str]:
    names = {(m.group(1) or m.group(2) or m.group(3)) for m in _VARREF.finditer(text or "")}
    return sorted(n for n in names if not n.startswith("__") and n not in BUILTIN_VARS)


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #

SUPPORTED_TYPES = {"prometheus", "loki", "cloudwatch", "mimir", "victoriametrics", "elasticsearch",
                   "influxdb", "mysql", "postgres", "mssql", "azuremonitor", "graphite",
                   "grafana-azure-monitor-datasource", "stackdriver", "datadog"}


def import_dashboard(doc: Any, **kw: Any) -> ImportResult:
    """Import a dashboard (see :func:`_import`). A dashboard nested deeper than Python can walk
    is refused as a ValueError, like any other unreadable dashboard."""
    try:
        return _import(doc, **kw)
    except RecursionError:
        raise ValueError("the dashboard is nested too deeply to read") from None


def _import(doc: Any, *, region_variables: Sequence[str] = REGION_VARIABLES,
                     service_variables: Sequence[str] = SERVICE_VARIABLES,
                     library_resolver: Optional[Callable[[str], Optional[dict]]] = None,
                     review_below: float = 0.6, max_panels: int = MAX_PANELS,
                     max_library_lookups: int = MAX_LIBRARY_LOOKUPS) -> ImportResult:
    dash = unwrap(doc)
    variables = parse_variables(dash, region_variables, service_variables)
    known_vars = {v.name for v in variables}
    region_var = next((v for v in variables if v.dimension == "region"), None)
    unresolved: list[str] = []
    signals: list[SignalDraft] = []
    skipped: list[dict[str, Any]] = []
    ids = _Ids()
    default_ds = None
    for v in variables:
        if v.type == "datasource":
            default_ds = {"type": v.query, "uid": "${" + v.name + "}"}
            break

    for panel, row in iter_panels(dash, library_resolver, unresolved, max_panels=max_panels,
                                  max_library_lookups=max_library_lookups):
        ptype = str(panel.get("type") or "")
        title = str(panel.get("title") or "").strip()
        if ptype in NO_QUERY_PANELS:
            continue
        panel_ds = resolve_datasource(panel.get("datasource"), dash, default_ds)
        unit = _unit_of(panel)
        thresholds = _thresholds(panel)
        if panel.get("_unresolved_library"):
            lib = panel.get("libraryPanel") or {}
            sid = ids.take(_slug(title or lib.get("name") or "library-panel"))
            signals.append(SignalDraft(
                id=sid, title=title or str(lib.get("name") or "Library panel"), query="",
                datasource={"type": "", "uid": ""}, needs_review=True, confidence=0.0,
                reasons=[f"library panel {lib.get('uid') or lib.get('name')} could not be resolved"],
                panel_id=panel.get("id"), panel_title=title))
            continue
        targets = [t for t in (panel.get("targets") or []) if isinstance(t, dict) and not t.get("hide")]
        if not targets:
            skipped.append({"panel_id": panel.get("id"), "title": title, "reason": "no queries"})
            continue
        multi = len(targets) > 1
        for tgt in targets:
            ds = resolve_datasource(tgt.get("datasource"), dash, panel_ds)
            if ds.get("type") == "mixed":
                ds = dict(panel_ds) if panel_ds.get("type") != "mixed" else {"type": "", "uid": ""}
            ds_type = (ds.get("type") or "").lower()
            if ds_type in ("__expr__", "grafana", "-- dashboard --", "datasource"):
                skipped.append({"panel_id": panel.get("id"), "title": title,
                                "ref_id": tgt.get("refId"), "reason": f"{ds_type} expression target"})
                continue
            query = target_query(tgt, ds_type)
            legend = str(tgt.get("legendFormat") or "")
            ref = str(tgt.get("refId") or "A")
            name = title + (f" {legend}" if multi and legend and "{{" not in legend else "")
            base_id = _slug(title) + (f"-{ref.lower()}" if multi else "")
            sid = ids.take(base_id)
            reasons: list[str] = []
            clean_legend = legend if legend and "{{" not in legend else ""
            cls = classify(clean_legend, query, unit, ds_type, tgt) if multi and clean_legend else None
            if cls is None or cls.kind == "other":
                cls = classify(f"{title} {clean_legend}", query, unit, ds_type, tgt)
            reasons.append(f"kind={cls.kind}: {cls.reason}")
            conf = cls.confidence
            review = False
            if not query:
                review, conf = True, 0.0
                reasons.append("no query text could be read from the target")
            if ds_type and ds_type not in SUPPORTED_TYPES:
                review = True
                conf = min(conf, 0.4)
                reasons.append(f"datasource type {ds_type} is not one Vigil reads directly")
            if not ds_type:
                review = True
                conf = min(conf, 0.5)
                reasons.append("datasource type unknown")
            refs = _var_refs(query)
            missing = [r for r in refs if r not in known_vars]
            if missing:
                review = True
                conf = min(conf, 0.5)
                reasons.append(f"variables not defined in the dashboard: {', '.join(missing)}")
            if cls.kind == "other":
                review = True
            if conf < review_below:
                review = True
            signals.append(SignalDraft(
                id=sid, title=name.strip() or sid, query=query, datasource=ds, kind=cls.kind,
                direction=cls.direction, unit=unit, plane=plane_of(title, row, query),
                quantile=cls.quantile, confidence=round(conf, 2), counter=cls.counter,
                needs_review=review, reasons=reasons, panel_id=panel.get("id"),
                panel_title=title, ref_id=ref, thresholds=thresholds,
                target={k: v for k, v in tgt.items() if k not in ("datasource",)},
                variables=refs))

    return ImportResult(
        uid=dash.get("uid"), title=str(dash.get("title") or ""), signals=signals,
        variables=variables, region_variable=region_var.name if region_var else None,
        region_label=(region_var.label_name or region_var.name) if region_var else None,
        region_values=list(region_var.values) if region_var else [],
        region_match=region_var.match if region_var else None,
        unresolved_library_panels=unresolved, skipped=skipped)


class _Ids:
    """Unique ids in O(1) each: a counter per base name (a dashboard of thousands of panels
    with one title must not cost a quadratic scan)."""

    def __init__(self) -> None:
        self.used: set[str] = set()
        self.next: dict[str, int] = {}

    def take(self, base: str) -> str:
        sid = base
        if sid in self.used:
            n = self.next.get(base, 2)
            while f"{base}-{n}" in self.used:
                n += 1
            sid = f"{base}-{n}"
            self.next[base] = n + 1
        self.used.add(sid)
        return sid


# --------------------------------------------------------------------------- #
# Re-import diff
# --------------------------------------------------------------------------- #

DIFF_FIELDS = ("title", "query", "datasource", "kind", "direction", "unit", "plane", "quantile")


def _norm_q(q: str) -> str:
    return re.sub(r"\s+", "", q or "")


def diff(old_signals: Sequence[Any], new_dashboard: Any, **import_kw: Any) -> DiffResult:
    """Saved signals vs a new version of the dashboard. A signal is the same signal when its id
    matches, or (renamed panel) when its datasource uid and query match; then the fields that
    differ are listed. Old signals can be SignalDrafts or their dicts."""
    old = [s if isinstance(s, SignalDraft) else SignalDraft.from_dict(s) for s in old_signals]
    new = import_dashboard(new_dashboard, **import_kw).signals
    by_id = {s.id: s for s in old}
    by_q = {((s.datasource or {}).get("uid"), _norm_q(s.query)): s for s in old if s.query}
    matched_old: set[str] = set()
    added, changed, unchanged = [], [], []
    for n in new:
        o = by_id.get(n.id)
        if o is None or o.id in matched_old:
            cand = by_q.get(((n.datasource or {}).get("uid"), _norm_q(n.query)))
            o = cand if cand is not None and cand.id not in matched_old else None
        if o is None:
            added.append(n)
            continue
        matched_old.add(o.id)
        fields = [f for f in DIFF_FIELDS
                  if (_norm_q(getattr(o, f)) if f == "query" else getattr(o, f))
                  != (_norm_q(getattr(n, f)) if f == "query" else getattr(n, f))]
        if o.id != n.id:
            fields.insert(0, "id")
        if fields:
            changed.append({"id": o.id, "new_id": n.id, "old": o, "new": n, "fields": fields})
        else:
            unchanged.append(o.id)
    removed = [o for o in old if o.id not in matched_old]
    return DiffResult(added=added, changed=changed, removed=removed, unchanged=unchanged)


__all__ = ["DiffResult", "ImportResult", "REGION_VARIABLES", "SignalDraft", "TemplateVariable",
           "classify", "dashboard_from_mcp", "diff", "import_dashboard", "iter_panels",
           "load_dashboard_bytes", "parse_variables", "plane_of", "resolve_datasource", "unwrap"]
