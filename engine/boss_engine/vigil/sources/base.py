"""The one surface every Vigil metric source implements, and what they share.

A source answers three questions and nothing else:

* ``query_range(signal_query, start, end, step_s, dims) -> list[Series]``: the signal's series
  on a regular grid (``vigil.series`` contract), one per region/service/extra-label set;
* ``label_values(label, match=None) -> list[str]``: the values a label takes (region discovery);
* ``capabilities()``: what it can do (PromQL push-down, coarsest step, points per query, the
  rate limit and timeout it runs under).

Credentials are never held here. HTTP sources are built on the read-only telemetry adapters
(``services.telemetry_connectors``): the credential is an env-var NAME (``bearer_env``) checked
against its destination at construction, or a stored ``secret_ref`` resolved at the moment of
each request (``services.secret_backends.resolve_secret_ref``) and never kept.

Every failure a caller can act on is typed: :class:`SourceUnreachable`, :class:`SourceAuthError`,
:class:`SourceTimeout`, :class:`SourceBadQuery`. Rate limiting and timeouts are per source.
"""
from __future__ import annotations

import json
import math
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence, Union, runtime_checkable

import numpy as np

from ..series import Series, SeriesKey, SignalMeta

# --------------------------------------------------------------------------- #
# Typed errors
# --------------------------------------------------------------------------- #


class SourceError(Exception):
    """A metric source could not answer. ``reason`` is one of unreachable, auth, timeout,
    bad_query; the message is safe to show (it never carries a credential)."""

    reason = "error"

    def __init__(self, message: str, *, source: str = ""):
        super().__init__(message)
        self.message = message
        self.source = source


class SourceUnreachable(SourceError):
    reason = "unreachable"


class SourceAuthError(SourceError):
    reason = "auth"


class SourceTimeout(SourceError):
    reason = "timeout"


class SourceBadQuery(SourceError):
    reason = "bad_query"


# --------------------------------------------------------------------------- #
# What a source can do, and what it is asked
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Capabilities:
    promql_pushdown: bool = False        # recording-rule push-down (sources.pushdown) works here
    promql: bool = False                 # accepts PromQL text at all
    max_step_s: int = 3600               # the coarsest step it serves
    min_step_s: int = 60                 # the finest step worth asking for
    max_points_per_query: int = 11_000   # Prometheus' own cap; longer ranges are chunked
    rate_limit_per_s: float = 5.0        # requests per second this source is allowed
    timeout_s: float = 20.0              # per request
    scrape_interval_s: int = 60          # what $__rate_interval is derived from
    label_values: bool = True

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class SignalQuery:
    """One signal as a source is asked for it.

    ``query`` is the source's own language (PromQL, LogQL, a table's signal name, an MCP tool's
    signal argument). ``target`` is the raw Grafana target when the signal came from a dashboard
    (CloudWatch and other non-text datasources need it). ``variables`` fill dashboard template
    variables; ``region_label`` / ``service_label`` name the labels that become the series key.
    """

    id: str
    query: str = ""
    meta: SignalMeta = field(default_factory=SignalMeta)
    datasource: Optional[dict[str, str]] = None
    target: Optional[dict[str, Any]] = None
    variables: dict[str, Union[str, list[str]]] = field(default_factory=dict)
    region_label: str = "region"
    service_label: str = "service"
    drop_labels: tuple[str, ...] = ()    # labels that never identify a series (e.g. project)


Dims = Optional[Mapping[str, Union[str, Sequence[str]]]]


@runtime_checkable
class MetricSource(Protocol):
    """The Vigil metric-source protocol (BUILD.md, S3)."""

    name: str

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]: ...

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]: ...

    def capabilities(self) -> Capabilities: ...


def as_signal_query(q: Union[SignalQuery, str], *, meta: Optional[SignalMeta] = None) -> SignalQuery:
    if isinstance(q, SignalQuery):
        return q
    text = str(q or "")
    return SignalQuery(id=_slug(text) or "signal", query=text, meta=meta or SignalMeta())


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


# --------------------------------------------------------------------------- #
# Rate limit (per source instance)
# --------------------------------------------------------------------------- #


class RateLimiter:
    """A token bucket: ``rate`` requests a second, bursts up to ``burst``. ``acquire`` waits
    (never longer than ``max_wait_s``; past that the request is refused as a timeout, so a
    throttled source cannot hang a run)."""

    def __init__(self, rate_per_s: float, *, burst: Optional[int] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, max_wait_s: float = 60.0):
        self.rate = max(float(rate_per_s), 0.001)
        self.burst = float(burst if burst is not None else max(1, int(math.ceil(self.rate))))
        self._tokens = self.burst
        self._clock, self._sleep, self.max_wait_s = clock, sleep, max_wait_s
        self._last = clock()
        self._lock = threading.Lock()

    def acquire(self, source: str = "") -> None:
        with self._lock:
            now = self._clock()
            self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            wait = (1.0 - self._tokens) / self.rate
            if wait > self.max_wait_s:
                raise SourceTimeout(f"rate limit: the next request would wait {wait:.0f}s",
                                    source=source)
            self._sleep(wait)
            self._last = self._clock()
            self._tokens = 0.0


# --------------------------------------------------------------------------- #
# The wire: the telemetry adapters' no-redirect opener, a per-source timeout, typed errors
# --------------------------------------------------------------------------- #


def _opener():
    from ...services.telemetry_connectors import _OPENER

    return _OPENER


def http_json(url: str, *, method: str = "GET", body: Optional[dict[str, Any]] = None,
              headers: Optional[dict[str, str]] = None, timeout_s: float = 20.0,
              source: str = "", allowed_hosts: Optional[Sequence[str]] = None) -> Any:
    """One JSON request (tests monkeypatch this). Never follows a redirect (the request may
    carry a credential). Maps every failure to a typed SourceError; the message names the
    status and the host path, never a header."""
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    where = url.split("?", 1)[0]
    refuse_metadata_host(url, source=source)
    if allowed_hosts is not None:
        # A user-configured source (vigil.sources_config): its host must still be allowed, and
        # still resolve to allowed addresses, at the moment of every request.
        check_source_url(url, allowed_hosts, source=source)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _opener().open(req, timeout=timeout_s) as r:  # noqa: S310 — operator-configured URL
            raw = r.read().decode()
    except urllib.error.HTTPError as exc:
        detail = _error_detail(exc)
        if exc.code in (401, 403):
            raise SourceAuthError(f"{where}: HTTP {exc.code} (credential refused)", source=source) from None
        if exc.code in (400, 404, 405, 422):
            raise SourceBadQuery(f"{where}: HTTP {exc.code} {detail}".strip(), source=source) from None
        if exc.code in (408, 504):
            raise SourceTimeout(f"{where}: HTTP {exc.code}", source=source) from None
        if 300 <= exc.code < 400:
            raise SourceUnreachable(f"{where}: HTTP {exc.code} redirect refused", source=source) from None
        raise SourceUnreachable(f"{where}: HTTP {exc.code} {detail}".strip(), source=source) from None
    except (socket.timeout, TimeoutError):
        raise SourceTimeout(f"{where}: no answer in {timeout_s:.0f}s", source=source) from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise SourceTimeout(f"{where}: no answer in {timeout_s:.0f}s", source=source) from None
        raise SourceUnreachable(f"{where}: {exc.reason}", source=source) from None
    except OSError as exc:
        raise SourceUnreachable(f"{where}: {exc}", source=source) from None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise SourceBadQuery(f"{where}: the answer was not JSON", source=source) from None


def refuse_metadata_host(url: str, *, source: str = "") -> None:
    """Never send a source request to a cloud metadata or link-local address."""
    import ipaddress
    from urllib.parse import urlsplit

    from ...services.env_refs import _BLOCKED_HTTP_HOSTS

    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    bad = host in _BLOCKED_HTTP_HOSTS
    try:
        addr = ipaddress.ip_address(host)
        bad = bad or addr.is_link_local or addr.is_multicast or addr.is_unspecified
    except ValueError:
        pass
    if bad:
        raise SourceUnreachable(f"{host}: a metadata or link-local address is never a metric "
                                "source", source=source)


def _resolved_ips(host: str, resolve: Optional[Callable] = None) -> list[Any]:
    import ipaddress

    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = (resolve or socket.getaddrinfo)(host, None)
    except (socket.gaierror, OSError, UnicodeError):
        return []
    out = []
    for info in infos:
        try:
            out.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except (ValueError, IndexError, TypeError):
            continue
    return sorted(set(out), key=str)


def operator_source_hosts() -> list[str]:
    """Every host the operator lists in BOSS_CREDENTIAL_HOSTS (any connector)."""
    from ...services import env_refs

    return sorted({h for hosts in env_refs._operator_host_overrides().values() for h in hosts})


def check_source_url(url: str, allowed: Sequence[str], *, source: str = "",
                     resolve: Optional[Callable] = None) -> list[str]:
    """THE SOURCE ALLOWLIST (BOSSAPP-1676). A user-configured source URL is allowed when its host
    matches an allowed host name (``prom.example.com`` or ``*.example.com``) or every address it
    resolves to lies in an allowed network (``10.20.0.0/16``). ``allowed`` is the org's list;
    the operator's BOSS_CREDENTIAL_HOSTS are always added. No resolved address may be a
    metadata, link-local, multicast or unspecified one, whatever the list says. Returns the
    resolved addresses; raises SourceUnreachable naming why."""
    import ipaddress
    from urllib.parse import urlsplit

    from ...services import env_refs

    refuse_metadata_host(url, source=source)
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise SourceUnreachable(f"{url[:80]!r} is not an http(s) URL with a host", source=source)
    entries = [str(h).strip().lower().rstrip(".") for h in [*allowed, *operator_source_hosts()]
               if str(h).strip()]
    nets, names = [], []
    for e in entries:
        try:
            nets.append(ipaddress.ip_network(e, strict=False))
        except ValueError:
            names.append(e)
    ips = _resolved_ips(host, resolve)
    for ip in ips:
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or \
                str(ip) in env_refs._BLOCKED_HTTP_HOSTS:
            raise SourceUnreachable(f"{host} resolves to {ip}, a metadata or link-local "
                                    "address, which is never a metric source", source=source)
    by_name = any(env_refs._host_matches(host, n) for n in names)
    by_net = bool(ips) and all(any(ip in n for n in nets) for ip in ips)
    if not (by_name or by_net):
        raise SourceUnreachable(
            f"{host} is not on the source allowlist: add it to Vigil settings "
            f"(sources.allowed_hosts) or the operator's {env_refs.HOSTS_VAR}", source=source)
    if not ips:
        raise SourceUnreachable(f"{host} does not resolve", source=source)
    return [str(ip) for ip in ips]


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(exc.read().decode() or "{}")
    except Exception:  # noqa: BLE001 — a body we cannot read adds nothing
        return ""
    if isinstance(body, dict):
        return str(body.get("error") or body.get("message") or "")[:300]
    return ""


AuthProvider = Callable[[], dict[str, str]]


def secret_ref_destination_problem(secret_ref_id: str, base_url: str, *, connector: str,
                                   allowed_hosts: Sequence[str] = ()) -> Optional[str]:
    """Why a stored secret_ref may not be sent to ``base_url``, or None. The same rule as a
    ``bearer_env`` (telemetry_connectors._require_destination): the operator lists the host in
    BOSS_CREDENTIAL_HOSTS, under the connector (``grafana=host``) or the reference id
    (``sr_123=host``), or the reference's own metadata names it (``allowed_hosts``). A
    reference is never sendable to an arbitrary base_url."""
    from urllib.parse import urlsplit

    from ...services import env_refs

    host = (urlsplit(base_url or "").hostname or "").lower().rstrip(".")
    if not host:
        return f"{connector}: {base_url!r} names no host"
    listed = env_refs._operator_host_overrides()
    hosts = [*listed.get(connector.lower(), ()), *listed.get(secret_ref_id.lower(), ()),
             *[str(h).lower() for h in allowed_hosts]]
    if any(env_refs._host_matches(host, h) for h in hosts):
        return None
    return (f"{connector}: secret {secret_ref_id} is not bound to {host}; the operator lists it "
            f"in {env_refs.HOSTS_VAR} ({connector}=<host> or {secret_ref_id}=<host>) or in the "
            "secret's allowed_hosts")


def secret_ref_auth(connect: Callable[[], Any], settings: Any, project_id: str,
                    secret_ref_id: str, *, base_url: str, connector: str,
                    scheme: str = "Bearer") -> AuthProvider:
    """An auth-header provider for one source: refuses at construction (and again before every
    resolution, against the reference's current ``allowed_hosts``) unless the reference is bound
    to ``base_url``'s host; then resolves it at the moment of each request
    (services.secret_backends.resolve_secret_ref: access-logged, scope-checked) and keeps
    nothing. ``connect`` opens a DB connection context (``engine.begin``)."""
    from ...services.telemetry_connectors import ConnectorCredentialRefused

    def _bound(allowed: Sequence[str] = ()) -> None:
        problem = secret_ref_destination_problem(secret_ref_id, base_url, connector=connector,
                                                 allowed_hosts=allowed)
        if problem:
            raise ConnectorCredentialRefused(problem)

    def _allowed(c) -> list[str]:
        from sqlalchemy import text as sql

        meta = c.execute(sql("SELECT metadata FROM secret_refs WHERE id = :i"),
                         {"i": secret_ref_id}).scalar()
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        hosts = (meta or {}).get("allowed_hosts") if isinstance(meta, dict) else None
        return [str(h) for h in hosts] if isinstance(hosts, (list, tuple)) else []

    with connect() as c:
        _bound(_allowed(c))

    def headers() -> dict[str, str]:
        from ...services.secret_backends import resolve_secret_ref

        with connect() as c:
            _bound(_allowed(c))
            value = resolve_secret_ref(c, secret_ref_id, settings, project_id)
        return {"Authorization": f"{scheme} {value}"} if value else {}

    return headers


# --------------------------------------------------------------------------- #
# Dashboard variables and dimension filters
# --------------------------------------------------------------------------- #

_VAR = re.compile(r"\$\{(\w+)(?::(\w+))?\}|\[\[(\w+)(?::(\w+))?\]\]|\$(\w+)")


def rate_interval_s(step_s: int, scrape_interval_s: int) -> int:
    """Grafana's $__rate_interval: max(4 x scrape interval, step + scrape interval). A rate
    window shorter than two scrapes returns nothing; this is never shorter."""
    return int(max(4 * scrape_interval_s, step_s + scrape_interval_s))


def fmt_duration(seconds: int) -> str:
    s = int(seconds)
    for unit, n in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        if s % n == 0 and s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


_SAFE_BARE = re.compile(r"[A-Za-z0-9_.:/\-]*")


def _string_escape(v: str) -> str:
    """A value inside a PromQL/LogQL double- or single-quoted string."""
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("'", "\\'").replace("\n", "\\n")


def _context(text: str, pos: int) -> str:
    """Where a variable at ``pos`` sits: "regex" (right after ``=~"`` / ``!~"``), "string"
    (inside quotes) or "bare" (query syntax)."""
    before = text[:pos]
    if re.search(r"[=!]~\s*[\"']$", before):
        return "regex"
    quotes = len(re.findall(r'(?<!\\)"', before))
    if quotes % 2 == 1 or re.search(r"[=!]=?\s*'$", before):
        return "string"
    return "bare"


def expand_variables(expr: str, variables: Mapping[str, Union[str, Sequence[str]]], *,
                     step_s: int = 300, scrape_interval_s: int = 60, range_s: int = 0,
                     raw: bool = False) -> str:
    """Fill Grafana template variables: ``$x``, ``${x}``, ``${x:regex}``, ``[[x]]`` and the
    built-ins ``$__rate_interval``, ``$__interval``, ``$__range``.

    Values are ESCAPED for where they land, so a value can never change the query's shape:
    after ``=~"`` a value is regex-escaped (several become an alternation; "All" ``.*``) and
    then string-escaped; inside quotes it is string-escaped; in bare query syntax only a plain
    token (letters, digits, ``_.:/-``) is accepted, anything else is a SourceBadQuery.
    ``raw=True`` (a structured target's JSON fields, never parsed as a query) inserts values
    as they are. Unknown variables are left as written (the import marks them for review)."""
    builtins = {
        "__rate_interval": fmt_duration(rate_interval_s(step_s, scrape_interval_s)),
        "__interval": fmt_duration(step_s),
        "__interval_ms": str(step_s * 1000),
        "__range": fmt_duration(range_s or step_s),
        "__range_s": str(range_s or step_s),
    }
    text = expr or ""

    def value_of(name: str, fmt: Optional[str], where: str) -> Optional[str]:
        if name in builtins:
            return builtins[name]
        if name not in variables:
            return None
        v = variables[name]
        vals = [str(v)] if isinstance(v, str) else [str(x) for x in v]
        is_all = not vals or any(x in ("$__all", "All", "*") for x in vals)
        if raw:
            return ",".join(vals)
        if where == "regex" or fmt == "regex" or (len(vals) > 1 and where != "bare"):
            pattern = ".*" if is_all else "|".join(re.escape(x) for x in vals)
            return _string_escape(pattern) if where != "bare" else pattern
        if is_all:
            return ".*"
        if len(vals) > 1:
            raise SourceBadQuery(f"${name} has several values but is not inside a regex matcher")
        if where == "string":
            return _string_escape(vals[0])
        if not _SAFE_BARE.fullmatch(vals[0]):
            raise SourceBadQuery(f"${name}: the value {vals[0][:40]!r} cannot be placed in the "
                                 "query outside quotes")
        return vals[0]

    out, last = [], 0
    for m in _VAR.finditer(text):
        name = m.group(1) or m.group(3) or m.group(5)
        fmt = m.group(2) or m.group(4)
        got = value_of(name, fmt, _context(text, m.start()))
        out.append(text[last:m.start()])
        out.append(m.group(0) if got is None else got)
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def unresolved_variables(expr: str) -> list[str]:
    out = []
    for m in _VAR.finditer(expr or ""):
        name = m.group(1) or m.group(3) or m.group(5)
        if not name.startswith("__"):
            out.append(name)
    return sorted(set(out))


LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


def check_label_name(name: str) -> str:
    """A Prometheus label name, or SourceBadQuery: label names reach query text and URLs."""
    if not isinstance(name, str) or not LABEL_NAME.fullmatch(name):
        raise SourceBadQuery(f"not a label name: {name!r}")
    return name


def dim_matchers(dims: Dims) -> list[tuple[str, str, str]]:
    """{"region": "eu-west-1"} -> [("region", "=", "eu-west-1")]; a list -> a ``=~`` alternation."""
    out: list[tuple[str, str, str]] = []
    for k, v in sorted((dims or {}).items()):
        check_label_name(k)
        if v is None:
            continue
        if isinstance(v, str):
            out.append((k, "=", v))
        else:
            vals = [str(x) for x in v]
            if not vals:
                continue
            out.append((k, "=", vals[0]) if len(vals) == 1 else
                       (k, "=~", "|".join(re.escape(x) for x in vals)))
    return out


def apply_dims_promql(expr: str, dims: Dims) -> str:
    """Pin every selector of a PromQL expression to the dims (parsed, never string-spliced:
    promql_lite.parse/format_expr). Raises SourceBadQuery when the expression cannot be
    parsed; a dims-free expression is returned unchanged."""
    ms = dim_matchers(dims)
    if not ms:
        return expr
    from ...services import promql_lite as pq

    try:
        node = pq.parse(expr)
    except pq.PromQLError as exc:
        raise SourceBadQuery(f"cannot scope the query to {dict(dims or {})}: {exc}") from None
    names = {m[0] for m in ms}

    def walk(n):
        if isinstance(n, pq.Selector):
            n.matchers = [m for m in n.matchers if m[0] not in names] + list(ms)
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
    return pq.format_expr(node)


def matches_dims(labels: Mapping[str, str], dims: Dims) -> bool:
    for k, op, v in dim_matchers(dims):
        have = labels.get(k, "")
        if op == "=" and have != v:
            return False
        if op == "=~" and re.fullmatch(v, have) is None:
            return False
    return True


# --------------------------------------------------------------------------- #
# Points -> contract Series on a regular grid
# --------------------------------------------------------------------------- #


def grid(start: int, end: int, step_s: int) -> np.ndarray:
    """The regular grid a run asks for: step-aligned, start..end inclusive."""
    step = int(step_s)
    lo = int(math.ceil(int(start) / step) * step)
    hi = int(math.floor(int(end) / step) * step)
    if hi < lo:
        return np.array([], dtype=np.int64)
    return np.arange(lo, hi + step, step, dtype=np.int64)


def to_float(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return math.nan
    return x if math.isfinite(x) else math.nan


def series_key(sq: SignalQuery, labels: Mapping[str, str]) -> SeriesKey:
    skip = {"__name__", sq.region_label, sq.service_label, *sq.drop_labels}
    extra = tuple(sorted((str(k), str(v)) for k, v in labels.items() if k not in skip))
    return SeriesKey(signal=sq.id, region=labels.get(sq.region_label) or None,
                     service=labels.get(sq.service_label) or None, labels=extra)


def points_to_series(sq: SignalQuery, labels: Mapping[str, str],
                     points: Iterable[tuple[float, Any]], start: int, end: int, step_s: int,
                     *, volume: Optional[Iterable[tuple[float, Any]]] = None) -> Series:
    """Snap (ts, value) points onto the grid: a point lands on the grid slot at or before it
    within one step (5-min aggregates arrive on the step); slots without a point are NaN."""
    t = grid(start, end, step_s)
    v = np.full(t.shape, np.nan, dtype=np.float64)
    if len(t):
        for ts, val in points:
            i = int((float(ts) - t[0]) // step_s)
            if 0 <= i < len(t):
                v[i] = to_float(val)
    vol = None
    if volume is not None and len(t):
        vol = np.full(t.shape, np.nan, dtype=np.float64)
        for ts, val in volume:
            i = int((float(ts) - t[0]) // step_s)
            if 0 <= i < len(t):
                vol[i] = to_float(val)
    return Series(key=series_key(sq, labels), meta=sq.meta, step_s=int(step_s), t=t, v=v,
                  volume=vol)


def merge_chunks(parts: list[list[Series]], start: int, end: int, step_s: int) -> list[Series]:
    """Join per-chunk results of one long range into one Series per key."""
    by: dict[SeriesKey, Series] = {}
    t = grid(start, end, step_s)
    for chunk in parts:
        for s in chunk:
            cur = by.get(s.key)
            if cur is None:
                cur = Series(key=s.key, meta=s.meta, step_s=int(step_s), t=t.copy(),
                             v=np.full(t.shape, np.nan), volume=None)
                by[s.key] = cur
            if not len(s.t) or not len(t):
                continue
            idx = ((s.t - t[0]) // step_s).astype(np.int64)
            ok = (idx >= 0) & (idx < len(t)) & ~np.isnan(s.v)
            cur.v[idx[ok]] = s.v[ok]
            if s.volume is not None:
                if cur.volume is None:
                    cur.volume = np.full(t.shape, np.nan)
                okv = (idx >= 0) & (idx < len(t)) & ~np.isnan(s.volume)
                cur.volume[idx[okv]] = s.volume[okv]
    return sorted(by.values(), key=lambda s: (s.key.region or "", s.key.service or "", s.key.labels))


def chunk_ranges(start: int, end: int, step_s: int, max_points: int) -> list[tuple[int, int]]:
    """Split a range so no request asks for more than ``max_points`` points."""
    span = max(int(max_points) - 1, 1) * int(step_s)
    out = []
    lo = int(start)
    while lo <= end:
        hi = min(int(end), lo + span)
        out.append((lo, hi))
        lo = hi + int(step_s)
    return out


__all__ = [
    "AuthProvider", "Capabilities", "Dims", "MetricSource", "RateLimiter", "SignalQuery",
    "SourceAuthError", "SourceBadQuery", "SourceError", "SourceTimeout", "SourceUnreachable",
    "apply_dims_promql", "as_signal_query", "check_label_name", "check_source_url",
    "operator_source_hosts", "refuse_metadata_host",
    "secret_ref_destination_problem", "chunk_ranges", "dim_matchers", "expand_variables",
    "fmt_duration", "grid", "http_json", "matches_dims", "merge_chunks", "points_to_series",
    "rate_interval_s", "secret_ref_auth", "series_key", "to_float", "unresolved_variables",
]
