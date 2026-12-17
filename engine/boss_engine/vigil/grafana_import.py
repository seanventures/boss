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
    #: The Sev2/Sev3 lines Vigil watches (see :func:`threshold_of_panel`): ``{"sev2", "sev3",
    #: "direction": "up"|"down", "persistence_s", "source": "steps"|"legacy"|"alert"|"manual",
    #: "why"}``, or None when the panel draws none Vigil can read.
    threshold: Optional[dict[str, Any]] = None
    #: 4xx: client errors, weighed below server errors in severity and never availability.
    client_errors: bool = False
    #: Context (top-N, inventory counts), not a line to defend.
    informational: bool = False
    #: Why the query cannot be pinned to one region (a run skips the signal and says so),
    #: or None when it can.
    not_region_scopable: Optional[str] = None

    def to_meta(self) -> SignalMeta:
        th = self.threshold or {}
        if th.get("conflict"):          # drawn the wrong way round for the signal: not used
            th = {}
        return SignalMeta(kind=self.kind, direction=self.direction, unit=self.unit,  # type: ignore[arg-type]
                          counter=self.counter, plane=self.plane, quantile=self.quantile,  # type: ignore[arg-type]
                          client_errors=self.client_errors,
                          informational=self.informational,
                          sev2=_num(th.get("sev2")), sev3=_num(th.get("sev3")),
                          threshold_direction=th.get("direction") if th.get("direction")
                          in ("up", "down") else None,
                          threshold_persistence_s=(int(th["persistence_s"])
                                                   if th.get("persistence_s") is not None
                                                   else None))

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
    alert_rules: dict[str, list] = field(default_factory=dict)
    #: The dashboard's annotation queries (vigil/annotations.queries_of): what a run reads for
    #: planned maintenance and deploys.
    annotations: list[dict[str, Any]] = field(default_factory=list)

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
_4XX = re.compile(r"""(code|status(_code)?|response_code|http_status|code_class)"""
                  r"""\s*=~?\s*["'](4|\^?4)|\b4xx\b|\b4\.\.|rq_4xx|client.?errors?""", re.I)
#: The status values a query selects: ``code=~"4..|5.."`` -> "4..|5..".
_CODE_MATCH = re.compile(r"""(?:code|status(?:_code)?|response_code|http_status|code_class)"""
                         r"""\s*=~?\s*["']([^"']*)["']""", re.I)
#: A server-error class written anywhere (5.., 5xx); numeric codes (503) count only inside a
#: status matcher, so a "Sev2 > 500" title is not a 5xx panel.
_ANY_5XX = re.compile(r"\b5\.\.|\b5\.\*|\b5xx\b|_5xx|rq_5xx|code_class=~?\"5", re.I)


def status_codes(query: str) -> list[str]:
    """Every alternative the query's status matchers select, e.g. ["4..", "5.."]."""
    out: list[str] = []
    for m in _CODE_MATCH.finditer(query or ""):
        out += [a.strip("^$()") for a in m.group(1).split("|") if a.strip("^$()")]
    return out


def selects_5xx(text: str, query: str) -> bool:
    """Does the panel count server errors anywhere (a combined ``4..|5..`` included)?"""
    return bool(_ANY_5XX.search(text) or any(a.startswith("5") for a in status_codes(query)))


#: Counters of bad events: higher is always bad, whatever they count. Ones that mean failed
#: work are errors; ones that mean a full pipe (packets or work dropped for lack of room) are
#: saturation.
BAD_EVENT_ERRORS = re.compile(
    r"retrans|\bretr(y|ies)\b|_retry|eject|\bresets?\b|_reset|timeouts?\b|time.?outs?|_timeout|"
    r"errors?\b|_errs?\b|_error|fail|reject|\boom\b|oom.?kill|restart|crash", re.I)
BAD_EVENT_SATURATION = re.compile(
    r"drops?\b|dropped|_drop|discard|overlimit|overflow|unhealthy|throttled", re.I)


def bad_event(text: str) -> Optional[str]:
    """``errors`` or ``saturation`` when ``text`` (title + query) counts bad events."""
    if BAD_EVENT_ERRORS.search(text):
        return "errors"
    if BAD_EVENT_SATURATION.search(text):
        return "saturation"
    return None


@dataclass
class _Class:
    kind: str
    direction: str
    confidence: float
    quantile: Optional[float] = None
    counter: bool = False
    reason: str = ""
    client_errors: bool = False     # 4xx: the caller's mistake, weighed below 5xx
    informational: bool = False     # top-N style panels: context, not a line to defend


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

    # Client errors (4xx): errors, higher is bad, weighed below server errors. Only when no
    # server-error class appears anywhere: a combined "4..|5.." panel carries 5xx outages.
    codes = status_codes(q)
    mixed = selects_5xx(text, q) or bool(re.search(r"\b4xx\b|4\.\.", text))
    if (codes and all(c == "429" for c in codes)) or \
            (re.search(r"\b429\b|throttl|rate.?limit", t) and not mixed):
        # Too many requests: the service is shedding load, a saturation signal.
        return _Class("saturation", "up_bad", 0.85, counter=counter,
                      reason="429 throttling (saturation)")
    if (codes and all(c in ("401", "403") for c in codes)) or \
            (re.search(r"\b40[13]\b|unauthori[sz]ed|forbidden", t) and not mixed):
        # Auth failures can be an identity backend outage: errors at full weight.
        return _Class("errors", "up_bad", 0.85, counter=counter,
                      reason="401/403 auth failures (full weight: an auth backend can fail)")
    if _4XX.search(text) and not selects_5xx(text, q):
        return _Class("errors", "up_bad", 0.85, counter=counter, client_errors=True,
                      reason="4xx client errors (weighed below 5xx)")

    # Errors: 5xx selector, error ratio, failures.
    if _5XX.search(q) or selects_5xx(text, q) or re.search(r"5xx|5\.\.|error|fail|exception|fault|rejected|denied|timeout|"
                                   r"deadline exceeded|restart|crash|oom", text):
        if re.search(r"success|availability|uptime|\bslo\b", t) and not re.search(r"error|5xx|fail", t):
            return _Class("availability", "down_bad", 0.75, counter=counter, reason="success ratio")
        conf = 0.9 if (_5XX.search(q) or selects_5xx(text, q)) else 0.75
        if ds_type == "loki":
            conf = 0.7
        return _Class("errors", "up_bad", conf, counter=counter, reason="5xx / errors / failures")

    # Counters of bad events (drops, retries, ejections, overflows...): higher is bad.
    ev = bad_event(text)
    if ev == "errors" and (u in ("percent", "percentunit") or re.search(r"\b100\s*\*", ql)):
        # A percentage of bad events (retransmits per segment, ...) is not a share of failed
        # requests: no error budget. Read it as how full the pipe is.
        ev = "saturation"
    if ev and not re.search(r"success|availability|uptime|\bslo\b", t):
        conf = 0.85 if counter or u in RATE_UNITS or u in ("pps", "ops", "short") else 0.75
        return _Class(ev, "up_bad", conf, counter=counter,
                      reason=f"counts bad events ({'failed work' if ev == 'errors' else 'no room'})"
                             ": higher is bad")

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

    # Running containers / pods / replicas: capacity, bad when it falls.
    if re.search(r"running.?containers|containers?.?running|container_states|pods?.?running|"
                 r"replicas?.?(available|ready)|ready.?replicas", text):
        return _Class("saturation", "down_bad", 0.75, counter=counter,
                      reason="running containers: capacity, bad when it falls")

    # Top-N panels: context about the biggest consumers, not a line to defend.
    if re.search(r"^\s*top\s*\d+|\btopk\s*\(", text):
        return _Class("saturation", "up_bad", 0.7, counter=counter, informational=True,
                      reason="top-N panel (informational)")

    # Connections: how much is being served.
    if re.search(r"connections?\b|_cx_active|_cx_total|\bsessions?\b", text):
        return _Class("traffic", "down_bad", 0.75, counter=counter,
                      reason="connections: how much is served")

    # Inventory: a count of managed things (resources, objects, nodes); informational.
    if re.search(r"managed|resources?\b|inventory|\bobjects?\b|_resources", text) and not counter:
        return _Class("other", "both", 0.75, counter=False, informational=True,
                      reason="resource count (inventory)")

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


_SHARE_WORDS = re.compile(r"%|\bpercent|\bratio\b|\bshare\b|\b100\s*\*", re.I)


def share_hint(title: str, query: str) -> Optional[str]:
    """A panel with no unit whose title or query says it is a share ("%", "ratio",
    "100 * ...") gets the ``share`` unit: 0-1 or 0-100 is then read from the values
    (series.resolve_units)."""
    return "share" if _SHARE_WORDS.search(f"{title} {query}") else None


def _thresholds(panel: dict[str, Any]) -> list[dict[str, Any]]:
    th = ((panel.get("fieldConfig") or {}).get("defaults") or {}).get("thresholds") or {}
    out = []
    for s in th.get("steps") or []:
        if isinstance(s, dict) and s.get("value") is not None:
            out.append({"value": s.get("value"), "color": s.get("color"),
                        "mode": th.get("mode", "absolute")})
    for t in panel.get("thresholds") or []:  # graph panel
        if isinstance(t, dict) and t.get("value") is not None:
            out.append({"value": t.get("value"), "color": t.get("colorMode"), "op": t.get("op"),
                        "fill": t.get("fillColor"), "line": t.get("lineColor")})
    return out


# --------------------------------------------------------------------------- #
# Thresholds -> Sev2 / Sev3 lines (DESIGN-team-packs §6)
# --------------------------------------------------------------------------- #

#: Colour band -> severity. Red is Sev2, orange or yellow Sev3; editable per pack.
DEFAULT_COLOUR_SEV: dict[str, str] = {"red": "sev2", "orange": "sev3", "yellow": "sev3"}
_SEV_RANK = {"sev2": 2, "sev3": 1}
_LEGACY_MODES = {"critical": "red", "warning": "orange", "ok": "green"}


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def colour_class(colour: Any) -> str:
    """A Grafana colour (named like ``semi-dark-red``, or ``#F2495C``/``rgb(...)``) -> red,
    orange, yellow, green or other."""
    c = str(colour or "").strip().lower()
    for name in ("red", "orange", "yellow", "green"):
        if name in c:
            return name
    if c in _LEGACY_MODES:
        return _LEGACY_MODES[c]
    rgb = None
    m = re.fullmatch(r"#?([0-9a-f]{6})([0-9a-f]{2})?", c)
    if m:
        h = m.group(1)
        rgb = tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    m = re.fullmatch(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+).*\)", c)
    if m:
        rgb = tuple(int(x) / 255 for x in m.groups())
    if rgb is None:
        return "other"
    import colorsys
    hue, light, sat = colorsys.rgb_to_hls(*rgb)
    if sat < 0.25 or light < 0.12 or light > 0.92:
        return "other"
    deg = hue * 360
    if deg < 18 or deg >= 330:
        return "red"
    if deg < 42:
        return "orange"
    if deg < 70:
        return "yellow"
    if deg < 170:
        return "green"
    return "other"


_SEV_VALUE = re.compile(r"\bsev\s*([23])\b\s*(?:>=|<=|>|<|=|:|at|above|below|over|under)?\s*"
                        r"(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*"
                        r"(ms\b|µs|us\b|ns\b|sec\b|secs\b|seconds?\b|s\b|min\b|mins\b|minutes?\b|"
                        r"h\b|hrs?\b|hours?\b|d\b|days?\b|%|[kmgt]?bps\b|[kmgt]?bits?\b|"
                        r"[kmgt]i?b\b|bytes?\b|b\b|pps\b|ops\b|rps\b|/s|/min|[km]\b)?"
                        r"(\s*(?:req|requests?|ops|events?|msgs?|messages?|calls?|conn|"
                        r"connections?|packets?|pkts?|rows?|items?|jobs?|users?)\b)?", re.I)
#: Seconds per unit written in panel text.
_TEXT_TIME = {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 1e-3, "s": 1.0, "sec": 1.0,
              "secs": 1.0, "second": 1.0, "seconds": 1.0, "m": 60.0, "min": 60.0, "mins": 60.0,
              "minute": 60.0, "minutes": 60.0, "h": 3600.0, "hr": 3600.0, "hrs": 3600.0,
              "hour": 3600.0, "hours": 3600.0, "d": 86400.0, "day": 86400.0, "days": 86400.0}
#: Bits per unit of each Grafana data and data-rate unit.
_PANEL_BITS = {"bits": 1, "decbits": 1, "bps": 1, "Kbits": 1e3, "Mbits": 1e6, "Gbits": 1e9,
               "Tbits": 1e12, "bytes": 8, "decbytes": 8, "Bps": 8, "binBps": 8,
               "kbytes": 8 * 1024, "mbytes": 8 * 1024 ** 2, "gbytes": 8 * 1024 ** 3,
               "deckbytes": 8e3, "decmbytes": 8e6, "decgbytes": 8e9,
               "KBs": 8e3, "MBs": 8e6, "GBs": 8e9, "KiBs": 8 * 1024, "MiBs": 8 * 1024 ** 2,
               "GiBs": 8 * 1024 ** 3}
_DEC = {"": 1.0, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}
_BIN = {"k": 1024.0, "m": 1024.0 ** 2, "g": 1024.0 ** 3, "t": 1024.0 ** 4}


def _text_bits(token: str) -> Optional[float]:
    """Bits in one ``token`` of data written in panel text, by its case: "Mb", "Mbps" and
    "bits" are bits, "MB", "MiB" and "bytes" are bytes (a lowercase "mb" reads as bytes, as
    people write it)."""
    t = token.strip()
    tl = t.lower()
    if tl in ("bit", "bits"):
        return 1.0
    if tl in ("byte", "bytes"):
        return 8.0
    m = re.fullmatch(r"([kmgt]?)bps", tl)
    if m:
        return _DEC[m.group(1)]
    m = re.fullmatch(r"([kmgt]?)bits?", tl)
    if m:
        return _DEC[m.group(1)]
    m = re.fullmatch(r"([kmgtKMGT])(i?)([bB])", t)
    if m:
        p = m.group(1).lower()
        scale = _BIN[p] if m.group(2) else _DEC[p]
        # "Mb" (capital prefix, small b) is megabits; "MB", "mb" and "MiB" are bytes.
        bits = m.group(3) == "b" and m.group(1).isupper() and not m.group(2)
        return scale * (1.0 if bits else 8.0)
    if t in ("b",):
        return 1.0
    if t in ("B",):
        return 8.0
    return None


def to_panel_unit(value: float, text_unit: Optional[str], panel_unit: Optional[str],
                  counted: bool = False) -> float:
    """A threshold written in the panel's text ("3 min", "5%", "4 MB", "2 Gbps", "1.5m") in the
    panel's own unit (the unit its series come in): "Sev2 > 3 min" on a panel in seconds is
    180; "1.5m" is 1.5 million on a panel in a unit that is not a time, or with a count word
    after it ("1.5m req") on a panel with no unit. A bare "m" on a panel with no unit is
    left as written."""
    tok = (text_unit or "").strip()
    tu = tok.lower()
    pu = (panel_unit or "").strip()
    if not tu:
        return value
    if tu in _TEXT_TIME and pu in TIME_UNITS:
        return value * _TEXT_TIME[tu] / TIME_UNITS[pu]
    if tu == "%":
        return value / 100.0 if pu == "percentunit" else value
    if tu in ("k", "m") and pu not in TIME_UNITS and (pu or counted or tu == "k"):
        return value * (1e3 if tu == "k" else 1e6)       # "1.5m req", "20k"
    bits = _text_bits(tok)
    if bits is not None and pu in _PANEL_BITS:
        return value * bits / _PANEL_BITS[pu]
    return value
_SEV_COLOUR = re.compile(r"\b(red|orange|yellow)\b\s*(?:=|is|->|means|:)\s*sev\s*([23])\b", re.I)


def text_overrides(*texts: str, unit: Optional[str] = None
                   ) -> tuple[dict[str, float], dict[str, str]]:
    """Severity named in a panel's title or description: ``"Sev2 > 500"`` gives the line's
    value (a unit written beside it, "3 min", "5%", "4 MB", is converted into the panel's
    ``unit``), ``"orange = Sev2"`` remaps a colour for this panel."""
    values: dict[str, float] = {}
    colours: dict[str, str] = {}
    for t in texts:
        for m in _SEV_VALUE.finditer(t or ""):
            values.setdefault(f"sev{m.group(1)}",
                              to_panel_unit(float(m.group(2)), m.group(3), unit,
                                            counted=bool(m.group(4))))
        for m in _SEV_COLOUR.finditer(t or ""):
            colours[m.group(1).lower()] = f"sev{m.group(2)}"
    return values, colours


def threshold_from_steps(steps: Sequence[dict[str, Any]],
                         colour_sev: Optional[dict[str, str]] = None) -> Optional[dict[str, Any]]:
    """Grafana threshold steps (``fieldConfig.defaults.thresholds``) -> Sev2/Sev3 lines.

    Each step colours the band from its value up to the next step's. Bands that get worse as
    the value rises mean higher is bad (``up``): the Sev3 line is where the first Sev3 band
    starts, the Sev2 line where the first Sev2 band starts. Bands that get worse as it falls
    mean lower is bad (``down``): the lines are the upper edges of the bad bands.
    """
    cmap = dict(DEFAULT_COLOUR_SEV if colour_sev is None else colour_sev)
    if any(str(s.get("mode") or "absolute") == "percentage" for s in steps):
        return None
    base = [s for s in steps if s.get("value") is None]
    vals = sorted([s for s in steps if _num(s.get("value")) is not None],
                  key=lambda s: _num(s["value"]))
    bands = [(None, base[0].get("color") if base else None)] + \
        [(_num(s["value"]), s.get("color")) for s in vals]
    ranks = [_SEV_RANK.get(cmap.get(colour_class(c), ""), 0) for _, c in bands]
    if len(bands) < 2 or max(ranks) == 0:
        return None
    rising = all(a <= b for a, b in zip(ranks, ranks[1:]))
    falling = all(a >= b for a, b in zip(ranks, ranks[1:]))
    out: dict[str, Any] = {"sev2": None, "sev3": None, "persistence_s": None, "source": "steps"}
    if rising and ranks[-1] > 0:
        out["direction"] = "up"
        for (edge, _), r in zip(bands, ranks):
            if r == 1 and out["sev3"] is None:
                out["sev3"] = edge
            if r == 2 and out["sev2"] is None:
                out["sev2"] = edge
    elif falling and ranks[0] > 0:
        out["direction"] = "down"
        for i in range(len(bands) - 1):
            upper = bands[i + 1][0]
            if ranks[i] == 2:
                out["sev2"] = upper
            if ranks[i] >= 1:
                out["sev3"] = upper if ranks[i] == 1 or out["sev3"] is None else out["sev3"]
        if out["sev3"] == out["sev2"]:
            out["sev3"] = None
    else:
        return None
    if out["sev2"] is None and out["sev3"] is None:
        return None
    out["why"] = (f"dashboard colours: {'higher' if out['direction'] == 'up' else 'lower'} is "
                  "bad")
    return out


def threshold_from_legacy(items: Sequence[dict[str, Any]],
                          colour_sev: Optional[dict[str, str]] = None) -> Optional[dict[str, Any]]:
    """Legacy graph-panel thresholds (``{"value", "op": "gt"|"lt", "colorMode"}``)."""
    cmap = dict(DEFAULT_COLOUR_SEV if colour_sev is None else colour_sev)
    out: dict[str, Any] = {"sev2": None, "sev3": None, "persistence_s": None, "source": "legacy"}
    dirs = set()
    for t in items:
        v = _num(t.get("value"))
        op = str(t.get("op") or "gt").lower()
        if v is None or op not in ("gt", "lt"):
            continue
        cls = colour_class(t.get("color"))
        if cls == "other":
            cls = colour_class(t.get("line") or t.get("fill"))
        sev = cmap.get(cls)
        if sev is None:
            continue
        dirs.add("up" if op == "gt" else "down")
        cur = out[sev]
        if cur is None or (op == "gt" and v < cur) or (op == "lt" and v > cur):
            out[sev] = v
    if len(dirs) != 1 or (out["sev2"] is None and out["sev3"] is None):
        return None
    out["direction"] = dirs.pop()
    out["why"] = "legacy graph thresholds (" + ("gt" if out["direction"] == "up" else "lt") + ")"
    return out


def threshold_of_panel(panel: dict[str, Any],
                       colour_sev: Optional[dict[str, str]] = None) -> Optional[dict[str, Any]]:
    """The panel's Sev2/Sev3 lines: from its threshold steps or legacy thresholds (the values
    the series are drawn against, so in the series' own unit), with a line only named in the
    title or description ("Sev2 > 3 min", converted into the panel's unit) filling a line the
    colours do not draw. When both give a line and they disagree, the colours win and the
    reason says so."""
    values, colours = text_overrides(str(panel.get("title") or ""),
                                     str(panel.get("description") or ""),
                                     unit=_unit_of(panel))
    cmap = dict(DEFAULT_COLOUR_SEV if colour_sev is None else colour_sev)
    cmap.update(colours)
    th = ((panel.get("fieldConfig") or {}).get("defaults") or {}).get("thresholds") or {}
    steps = [dict(s, mode=th.get("mode", "absolute")) for s in th.get("steps") or []
             if isinstance(s, dict)]
    out = threshold_from_steps(steps, cmap) if steps else None
    if out is None and panel.get("thresholds"):
        legacy = [{"value": t.get("value"), "op": t.get("op"), "color": t.get("colorMode"),
                   "line": t.get("lineColor"), "fill": t.get("fillColor")}
                  for t in panel["thresholds"] if isinstance(t, dict)]
        out = threshold_from_legacy(legacy, cmap)
    if values:
        if out is None:
            # Sev2 below Sev3 means the value falls into trouble (lower is bad)
            direction = "down" if ("sev2" in values and "sev3" in values
                                   and values["sev2"] < values["sev3"]) else "up"
            out = {"sev2": None, "sev3": None, "persistence_s": None, "direction": direction,
                   "source": "title", "why": "severity named in the panel text"}
        said = []
        for k, v in sorted(values.items()):
            if out.get(k) is None:
                out[k] = v
                said.append(f"{k} {v:g} from the panel text")
            elif abs(out[k] - v) > 1e-9 * max(1.0, abs(v)):
                said.append(f"panel text says {k} {v:g}, the colours {out[k]:g}: colours used")
        if said:
            out["why"] = (out.get("why") or "") + "; " + "; ".join(said)
    return out


# --------------------------------------------------------------------------- #
# Grafana unified alert rules
# --------------------------------------------------------------------------- #

#: Alert rules are context, not data: refuse a response or payload past these before parsing.
ALERT_RULES_MAX_BYTES = 5 * 1024 * 1024
ALERT_RULES_MAX = 5000

_SEV2_LABELS = {"critical", "sev1", "sev2", "page", "p1", "p2", "high", "error"}
_SEV3_LABELS = {"warning", "warn", "sev3", "ticket", "p3", "p4", "minor", "medium", "low", "info"}


def _duration_s(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v) if v < 10 ** 6 else int(v // 10 ** 9)     # seconds, or nanoseconds
    total, found = 0, False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", str(v)):
        found = True
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return int(total) if found else None


def alert_rules_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Grafana unified alert rules in any of the shapes its APIs and MCP tools return: the
    provisioning list, the ruler map (folder -> groups -> rules with ``grafana_alert``), or
    ``{"rules": [...]}``. Each comes back flat: uid, title, condition, data, for, labels,
    annotations."""
    out: list[dict[str, Any]] = []

    def add(r: Any) -> None:
        if not isinstance(r, dict):
            return
        if isinstance(r.get("grafana_alert"), dict):
            g = r["grafana_alert"]
            out.append({**g, "for": r.get("for", g.get("for")),
                        "labels": r.get("labels") or g.get("labels") or {},
                        "annotations": r.get("annotations") or g.get("annotations") or {}})
        elif "data" in r or "condition" in r:
            out.append(r)
        elif isinstance(r.get("rules"), list):
            for x in r["rules"]:
                add(x)

    if isinstance(payload, (bytes, str)):
        if len(payload) > ALERT_RULES_MAX_BYTES:
            raise ValueError(f"alert rules larger than {ALERT_RULES_MAX_BYTES} bytes; refused")
        payload = json.loads(payload)
    if isinstance(payload, list):
        for r in payload:
            add(r)
    elif isinstance(payload, dict):
        if isinstance(payload.get("rules"), list) or "data" in payload \
                or "grafana_alert" in payload:
            add(payload)
        else:                                   # ruler: {folder: [{name, rules: [...]}]}
            for groups in payload.values():
                for g in groups if isinstance(groups, list) else []:
                    add(g)
    if len(out) > ALERT_RULES_MAX:
        raise ValueError(f"more than {ALERT_RULES_MAX} alert rules; refused (import one folder "
                         "or dashboard's rules at a time)")
    return out


def parse_alert_rule(rule: dict[str, Any]) -> Optional[dict[str, Any]]:
    """One alert rule -> its threshold, direction, ``for:`` persistence, severity and what it
    watches (panel annotations, the query). None when it has no simple threshold."""
    data = [d for d in rule.get("data") or [] if isinstance(d, dict)]
    value = direction = None
    for d in data:
        model = d.get("model") or {}
        if model.get("type") == "threshold" or model.get("type") == "classic_conditions":
            for cond in model.get("conditions") or []:
                ev = (cond or {}).get("evaluator") or {}
                typ = str(ev.get("type") or "").lower()
                params = ev.get("params") or []
                if typ in ("gt", "gte") and params:
                    value, direction = _num(params[0]), "up"
                elif typ in ("lt", "lte") and params:
                    value, direction = _num(params[0]), "down"
                if value is not None:
                    break
        if value is not None:
            break
    if value is None:
        return None
    queries = [str((d.get("model") or {}).get("expr") or "") for d in data
               if str(d.get("datasourceUid") or "") not in ("__expr__", "-100")]
    labels = {str(k).lower(): str(v).lower() for k, v in (rule.get("labels") or {}).items()}
    sev_label = labels.get("severity") or labels.get("sev") or labels.get("priority") or ""
    sev = "sev3" if sev_label in _SEV3_LABELS else "sev2"
    ann = rule.get("annotations") or {}
    panel = ann.get("__panelId__") or rule.get("panelId")
    return {"uid": rule.get("uid"), "title": rule.get("title"), "value": value,
            "direction": direction, "sev": sev,
            "persistence_s": _duration_s(rule.get("for")),
            "dashboard_uid": ann.get("__dashboardUid__") or rule.get("dashboardUid"),
            "panel_id": int(panel) if str(panel or "").isdigit() else None,
            "queries": [q for q in queries if q]}


def apply_alert_rules(signals: Sequence[SignalDraft], rules: Any,
                      dashboard_uid: Optional[str] = None) -> dict[str, list]:
    """Alert rules -> the signals they watch: an alert's threshold and ``for:`` become that
    signal's line and persistence (they win over the panel's colours). A rule matches by the
    same query text, else by the dashboard and panel its annotations name. Returns which rules
    matched which signals, and which matched none."""
    parsed = [p for p in (parse_alert_rule(r) for r in alert_rules_from_payload(rules)) if p]
    matched: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    for p in parsed:
        qs = {_norm_q(q) for q in p["queries"]}
        hits = [s for s in signals if s.query and _norm_q(s.query) in qs]
        if not hits and p["panel_id"] is not None and (
                p["dashboard_uid"] in (None, dashboard_uid)):
            hits = [s for s in signals if s.panel_id == p["panel_id"]]
        if not hits:
            unmatched.append({"uid": p["uid"], "title": p["title"]})
            continue
        for s in hits:
            th = dict(s.threshold or {"sev2": None, "sev3": None})
            if th.get("direction") not in (None, p["direction"]):
                th = {"sev2": None, "sev3": None}           # the alert's direction wins
            th.pop("conflict", None)               # an alert rule is explicit
            per = dict(th.get("persistence_by_sev") or {})
            if p["persistence_s"] is not None:
                per[p["sev"]] = p["persistence_s"]
            th.update({p["sev"]: p["value"], "direction": p["direction"], "source": "alert",
                       # one breach line opens the window: the sooner rule's for: holds it
                       "persistence_s": min(per.values()) if per else None,
                       "persistence_by_sev": per,
                       "why": f"Grafana alert rule {p['title'] or p['uid']}"})
            s.threshold = th
            matched.append({"uid": p["uid"], "signal": s.id, "sev": p["sev"]})
    return {"matched": matched, "unmatched": unmatched}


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
                     colour_sev: Optional[dict[str, str]] = None,
                     alert_rules: Any = None,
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
        threshold = threshold_of_panel(panel, colour_sev)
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
            if cls.kind == "other" and not cls.informational:
                review = True
            if conf < review_below:
                review = True
            sig_th = copy.deepcopy(threshold)
            bad = {"up_bad": "up", "down_bad": "down"}.get(cls.direction)
            ev = bad_event(f"{title} {legend} {query}")
            if sig_th and bad and sig_th.get("direction") == "up" and bad == "down" and ev:
                # The colours say higher is bad and the panel counts bad events: believe the
                # colours rather than the kind's default (a drop counter is not traffic).
                cls = _Class(ev, "up_bad", max(conf, 0.75), quantile=cls.quantile,
                             counter=cls.counter, reason=f"colours say higher is bad and it "
                                                         f"counts bad events: {ev}")
                reasons.append(f"kind={cls.kind}: {cls.reason}")
                bad = "up"
            if sig_th and bad and sig_th.get("direction") != bad:
                sig_th["conflict"] = True
                review = True
                drawn = "higher" if sig_th["direction"] == "up" else "lower"
                reasons.append(
                    f"the panel's colours say {drawn}"
                    f" is bad, but this {cls.kind} signal is bad when it goes "
                    f"{'up' if bad == 'up' else 'down'}: the threshold is kept but not used "
                    "until a person confirms it")
            signals.append(SignalDraft(
                id=sid, title=name.strip() or sid, query=query, datasource=ds, kind=cls.kind,
                direction=cls.direction, unit=unit or share_hint(title, query),
                plane=plane_of(title, row, query),
                quantile=cls.quantile, confidence=round(conf, 2), counter=cls.counter,
                needs_review=review, reasons=reasons, panel_id=panel.get("id"),
                panel_title=title, ref_id=ref, thresholds=thresholds,
                threshold=sig_th, client_errors=cls.client_errors,
                informational=cls.informational,
                target={k: v for k, v in tgt.items() if k not in ("datasource",)},
                variables=refs))

    if region_var:
        _mark_unscopable(signals, region_var.label_name or region_var.name, variables)
    alerts = apply_alert_rules(signals, alert_rules, dash.get("uid")) if alert_rules else \
        {"matched": [], "unmatched": []}
    return ImportResult(
        uid=dash.get("uid"), title=str(dash.get("title") or ""), signals=signals,
        alert_rules=alerts,
        variables=variables, region_variable=region_var.name if region_var else None,
        region_label=(region_var.label_name or region_var.name) if region_var else None,
        region_values=list(region_var.values) if region_var else [],
        region_match=region_var.match if region_var else None,
        unresolved_library_panels=unresolved, skipped=skipped,
        annotations=_annotation_queries(dash))


def _annotation_queries(dash: dict[str, Any]) -> list[dict[str, Any]]:
    from .annotations import queries_of

    return queries_of(dash)


PROMQL_DS = frozenset({"prometheus", "mimir", "victoriametrics", "thanos", "cortex"})


def _mark_unscopable(signals: list[SignalDraft], region_label: str,
                     variables: Sequence[Any]) -> None:
    """Mark the PromQL signals whose query cannot be pinned to one region, with why: a run
    skips them and says so instead of failing (an unscoped query would mix every region)."""
    from .sources.base import SourceBadQuery, expand_variables, region_scopable

    names = {getattr(v, "name", None) for v in variables} - {None}
    for sig in signals:
        if not sig.query or str((sig.datasource or {}).get("type") or "") not in PROMQL_DS:
            continue
        try:
            expr = expand_variables(sig.query, {n: "$__all" for n in names})
        except SourceBadQuery:
            continue
        why = region_scopable(expr, region_label)
        if why:
            sig.not_region_scopable = why
            sig.reasons.append(f"not region-scopable: {why}; runs skip it")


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

DIFF_FIELDS = ("title", "query", "datasource", "kind", "direction", "unit", "plane", "quantile",
               "threshold")


def _norm_q(q: str) -> str:
    return re.sub(r"\s+", "", q or "")


def _diff_value(s: SignalDraft, f: str) -> Any:
    v = getattr(s, f)
    if f == "query":
        return _norm_q(v)
    if f == "threshold":     # the lines, direction and persistence; not the explanation
        v = v or {}
        return tuple(v.get(k) for k in ("sev2", "sev3", "direction", "persistence_s"))
    return v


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
        fields = [f for f in DIFF_FIELDS if _diff_value(o, f) != _diff_value(n, f)]
        if o.id != n.id:
            fields.insert(0, "id")
        if fields:
            changed.append({"id": o.id, "new_id": n.id, "old": o, "new": n, "fields": fields})
        else:
            unchanged.append(o.id)
    removed = [o for o in old if o.id not in matched_old]
    return DiffResult(added=added, changed=changed, removed=removed, unchanged=unchanged)


__all__ = ["DiffResult", "ImportResult", "REGION_VARIABLES", "SignalDraft", "TemplateVariable",
           "alert_rules_from_payload", "apply_alert_rules", "classify", "colour_class",
           "dashboard_from_mcp", "diff", "import_dashboard", "iter_panels", "parse_alert_rule",
           "threshold_from_legacy", "threshold_from_steps", "threshold_of_panel",
           "load_dashboard_bytes", "parse_variables", "plane_of", "resolve_datasource", "unwrap"]
