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


class SourceReconnectRequired(SourceAuthError):
    """The shared connector credential for these reads needs a new sign-in."""


class SourceTimeout(SourceError):
    reason = "timeout"


class SourceBadQuery(SourceError):
    reason = "bad_query"


class SourceBusy(SourceError):
    """Refused for now, and it clears by itself (a budget admission held by another
    transaction, a per-minute cap): retried with backoff, never reported as a bad query."""
    reason = "busy"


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


class BlockedAddress(OSError):
    """A source request would reach a metadata, link-local or unspecified address."""


#: Resolution (tests stub it). Every address a name resolves to is checked, and the connection
#: is made to the checked address itself, so a second lookup cannot rebind it.
_resolve = socket.getaddrinfo
_EXTRA_BLOCKED = {"100.100.100.200", "fd00:ec2::254"}   # Alibaba / AWS IPv6 metadata


def _ip_blocked(ip: str) -> bool:
    import ipaddress

    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True                      # not an address we can judge: refuse
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return (str(addr) in _EXTRA_BLOCKED or addr.is_link_local or addr.is_multicast
            or addr.is_unspecified)


def _numeric_ipv4(host: str) -> Optional[str]:
    """inet_aton's reading of a numeric host (2852039166, 0xA9FEA9FE, 0251.0376.0251.0376,
    169.254.43518): what a resolver would connect to, without asking DNS."""
    if not re.fullmatch(r"[0-9a-fA-Fx.]+", host or "") or not re.search(r"\d", host):
        return None
    try:
        return socket.inet_ntoa(socket.inet_aton(host))
    except OSError:
        return None


def _static_check(host: str) -> str:
    """The checks that need no DNS: a metadata name, or an address literal in any form."""
    import ipaddress

    from ...services.env_refs import _BLOCKED_HTTP_HOSTS

    h = (host or "").strip("[]").lower().rstrip(".")
    if h in _BLOCKED_HTTP_HOSTS:
        raise BlockedAddress(f"{h}: a metadata address is never a metric source")
    literal = _numeric_ipv4(h)
    if literal is None:
        try:
            literal = str(ipaddress.ip_address(h.split("%", 1)[0]))
        except ValueError:
            literal = None
    if literal is not None and _ip_blocked(literal):
        raise BlockedAddress(f"{h} ({literal}): a metadata or link-local address is never a "
                             "metric source")
    return h


def checked_addresses(host: str, port: int) -> list[tuple]:
    """The (family, type, proto, sockaddr) a request to host:port may connect to; raises
    BlockedAddress when the name, or ANY address it resolves to, is a metadata, link-local or
    unspecified address (IPv4, IPv6 and IPv4-mapped IPv6)."""
    h = _static_check(host)
    infos = _resolve(h, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise BlockedAddress(f"{h}: resolves to no address")
    policy = _POLICY.get()
    for family, _type, _proto, _canon, sockaddr in infos:
        if _ip_blocked(str(sockaddr[0])):
            raise BlockedAddress(f"{h} resolves to {sockaddr[0]}: a metadata or link-local "
                                 "address is never a metric source")
        if policy is not None:
            # THE ALLOWLIST AT CONNECT TIME: the address actually connected to is the one
            # checked (a DNS answer that changed since the request was checked is refused).
            why = policy.refuses(h, str(sockaddr[0]))
            if why:
                raise BlockedAddress(why)
    return [(f, t, p, sa) for f, t, p, _c, sa in infos]


def _guarded_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                               source_address=None, *args, **kwargs):
    host, port = address[0], address[1]
    err: Optional[OSError] = None
    for family, type_, proto, sockaddr in checked_addresses(host, port):
        sock = socket.socket(family, type_, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)       # the checked address itself: no second lookup
            return sock
        except OSError as exc:
            err = exc
            sock.close()
    raise err or OSError(f"cannot connect to {host}")


def _opener():
    """The telemetry adapters' no-redirect rule, with connections that check every resolved
    address (BlockedAddress) and connect only to the checked one."""
    global _OPENER_CACHE
    if _OPENER_CACHE is None:
        import http.client

        from ...identity.key_providers import _NoRedirect

        class _HTTPConn(http.client.HTTPConnection):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._create_connection = _guarded_create_connection

        class _HTTPSConn(http.client.HTTPSConnection):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._create_connection = _guarded_create_connection

        class _HTTP(urllib.request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(_HTTPConn, req)

        class _HTTPS(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(_HTTPSConn, req, context=self._context)

        # An empty ProxyHandler: HTTP(S)_PROXY in the environment must never route a source
        # request through a proxy, or the address guard would check the proxy, not the target.
        _OPENER_CACHE = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect,
                                                    _HTTP, _HTTPS)
    return _OPENER_CACHE


_OPENER_CACHE = None


def http_json(url: str, *, method: str = "GET", body: Optional[dict[str, Any]] = None,
              headers: Optional[dict[str, str]] = None, timeout_s: float = 20.0,
              source: str = "", allowed_hosts: Optional[Sequence[str]] = None,
              max_bytes: Optional[int] = None) -> Any:
    """One JSON request; see :func:`_http_json`. The allowlist policy a request sets for its own
    connection never outlives it. ``max_bytes`` refuses a larger response before parsing it."""
    before = _POLICY.get()
    extra = {"max_bytes": int(max_bytes)} if max_bytes else {}
    try:
        return _http_json(url, method=method, body=body, headers=headers, timeout_s=timeout_s,
                          source=source, allowed_hosts=allowed_hosts, **extra)
    finally:
        _POLICY.set(before)


def _http_json(url: str, *, method: str = "GET", body: Optional[dict[str, Any]] = None,
               headers: Optional[dict[str, str]] = None, timeout_s: float = 20.0,
               source: str = "", allowed_hosts: Optional[Sequence[str]] = None,
               max_bytes: Optional[int] = None) -> Any:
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
        # the connection is checked against the same allowlist (SourcePolicy, connect time).
        policy = SourcePolicy.of(allowed_hosts)
        check_source_url(url, allowed_hosts, source=source)
        _POLICY.set(policy)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _opener().open(req, timeout=timeout_s) as r:  # noqa: S310 — operator-configured URL
            if max_bytes:
                blob = r.read(max_bytes + 1)
                if len(blob) > max_bytes:
                    raise SourceBadQuery(f"{where}: the response is larger than {max_bytes} "
                                         "bytes; refused before parsing", source=source)
                raw = blob.decode()
            else:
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
        if isinstance(exc.reason, BlockedAddress):
            raise SourceUnreachable(f"{where}: {exc.reason}", source=source) from None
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
    """Refuse a metadata name or address literal (any numeric form) before building the
    request; the connection itself checks every RESOLVED address (checked_addresses)."""
    from urllib.parse import urlsplit

    try:
        _static_check(urlsplit(url).hostname or "")
    except BlockedAddress as exc:
        raise SourceUnreachable(str(exc), source=source) from None


def _resolved_ips(host: str, resolve: Optional[Callable] = None) -> list[Any]:
    import ipaddress

    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = (resolve or _resolve)(host, None)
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


#: Operator-only: the networks (CIDRs) a Vigil source may reach that are NOT public addresses
#: (loopback, RFC 1918, ULA, CGNAT, the install's own). Never an org setting.
PRIVATE_SOURCES_VAR = "BOSS_VIGIL_PRIVATE_SOURCES"


def _addr(ip: Any) -> Any:
    import ipaddress

    a = ipaddress.ip_address(str(ip).split("%", 1)[0])
    mapped = getattr(a, "ipv4_mapped", None)
    return mapped if mapped is not None else a


def is_public(ip: Any) -> bool:
    """A globally routable address: not loopback, private (RFC 1918, ULA), CGNAT, link-local,
    reserved, multicast or unspecified."""
    try:
        return bool(_addr(ip).is_global) and not _ip_blocked(str(ip))
    except ValueError:
        return False


def operator_private_networks() -> list[Any]:
    import ipaddress
    import os

    out = []
    for raw in (os.environ.get(PRIVATE_SOURCES_VAR) or "").replace(";", ",").split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            continue                      # a name here would unlock nothing: networks only
    return out


@dataclass(frozen=True)
class SourcePolicy:
    """Where a user-configured source may connect.

    - A PUBLIC address is allowed when the host matches an allowed name (the org's
      ``sources.allowed_hosts`` or the operator's BOSS_CREDENTIAL_HOSTS) or the address lies in
      an allowed public network.
    - A NON-PUBLIC address (loopback, private, ULA, CGNAT, the install's own) is allowed ONLY
      inside a network the operator lists in BOSS_VIGIL_PRIVATE_SOURCES. A name match never
      unlocks it, and no org setting can.
    - Metadata and link-local addresses are never allowed.
    """
    names: tuple[str, ...]
    nets: tuple[Any, ...]
    private_nets: tuple[Any, ...]

    @classmethod
    def of(cls, allowed: Sequence[str]) -> "SourcePolicy":
        import ipaddress

        names, nets = [], []
        for e in [*allowed, *operator_source_hosts()]:
            e = str(e).strip().lower().rstrip(".")
            if not e:
                continue
            try:
                net = ipaddress.ip_network(e, strict=False)
            except ValueError:
                names.append(e)
                continue
            from ..settings import _NON_PUBLIC

            # A network that is or overlaps non-public space unlocks nothing here.
            if net.is_global and not any(net.overlaps(x) for x in _NON_PUBLIC
                                         if x.version == net.version):
                nets.append(net)
        return cls(tuple(names), tuple(nets), tuple(operator_private_networks()))

    def refuses(self, host: str, ip: str) -> Optional[str]:
        """Why connecting to ``ip`` for ``host`` is refused, or None."""
        from ...services import env_refs

        try:
            a = _addr(ip)
        except ValueError:
            return f"{host}: {ip!r} is not an address"
        if _ip_blocked(str(a)) or str(a) in env_refs._BLOCKED_HTTP_HOSTS:
            return (f"{host} resolves to {a}, a metadata or link-local address, which is never "
                    "a metric source")
        if not is_public(a):
            if any(a in n for n in self.private_nets if n.version == a.version):
                return None
            return (f"{host} resolves to {a}, a private, loopback or internal address: only the "
                    f"operator can allow one, by listing its network in {PRIVATE_SOURCES_VAR}")
        if any(env_refs._host_matches(host, n) for n in self.names):
            return None
        if any(a in n for n in self.nets if n.version == a.version):
            return None
        return (f"{host} is not on the source allowlist: add it to Vigil settings "
                f"(sources.allowed_hosts) or the operator's {env_refs.HOSTS_VAR}")


import contextvars as _contextvars  # noqa: E402

#: The policy of the request being made on this thread (http_json sets it, checked_addresses
#: applies it to every address it is about to connect to).
_POLICY: "_contextvars.ContextVar[Optional[SourcePolicy]]" = _contextvars.ContextVar(
    "vigil_source_policy", default=None)


def check_source_url(url: str, allowed: Sequence[str], *, source: str = "",
                     resolve: Optional[Callable] = None) -> list[str]:
    """THE SOURCE ALLOWLIST (BOSSAPP-1676), checked when a source is saved, when a run builds
    it, and before every request; the same :class:`SourcePolicy` is applied again to the
    address actually connected to (checked_addresses). Returns the resolved addresses; raises
    SourceUnreachable naming why."""
    from urllib.parse import urlsplit

    refuse_metadata_host(url, source=source)
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise SourceUnreachable(f"{url[:80]!r} is not an http(s) URL with a host", source=source)
    policy = SourcePolicy.of(allowed)
    from ...services import env_refs

    if not policy.nets and not policy.private_nets and \
            not any(env_refs._host_matches(host, n) for n in policy.names):
        # Decided before any lookup: a host on no list is refused whatever it resolves to.
        raise SourceUnreachable(
            f"{host} is not on the source allowlist: add it to Vigil settings "
            f"(sources.allowed_hosts) or the operator's {env_refs.HOSTS_VAR}", source=source)
    ips = _resolved_ips(host, resolve)
    if not ips:
        raise SourceUnreachable(f"{host} does not resolve", source=source)
    for ip in ips:
        why = policy.refuses(host, str(ip))
        if why:
            raise SourceUnreachable(why, source=source)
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


def _origin(url: str) -> Optional[tuple[str, str, int]]:
    from ...services.contract_tests import origin_of

    return origin_of(url)


def operator_origin_allows(base_url: str, keys: Sequence[str]) -> bool:
    """Has the operator listed ``base_url``'s full origin in BOSS_CREDENTIAL_HOSTS under one of
    ``keys`` (a connector name or a secret reference id)? A bare host entry means
    ``https://host:443`` (or ``https://host:<port>`` when written ``host:port``); plain http is
    allowed only for an entry written ``http://...``."""
    from ...services import env_refs

    want = _origin(base_url)
    if want is None:
        return False
    listed = env_refs._operator_host_overrides()
    for key in keys:
        for entry in listed.get(str(key).lower(), ()):
            got = _origin(entry if "://" in entry else f"https://{entry}")
            if got is not None and got == want:
                return True
    return False


def secret_ref_destination_problem(connection: Any, secret_ref_id: str, base_url: str, *,
                                   project_id: str, connector: str) -> Optional[str]:
    """Why a stored secret_ref may not be sent to ``base_url``, or None.

    The reference must be marked for HTTP auth with its one server recorded WITH ITS VALUE
    (``metadata.http_auth`` / ``http_auth_origin``: reserved keys, never settable by a
    metadata edit; contract_tests.http_auth_problem), and ``base_url``'s full origin (scheme,
    host, port) must be that server. The operator may instead list the full origin in
    BOSS_CREDENTIAL_HOSTS under the connector or the reference id (https unless an http
    origin is written out). Nothing else in a reference's metadata binds it."""
    from ...services.contract_tests import http_auth_problem

    if _origin(base_url) is None:
        return f"{connector}: {base_url!r} is not an http(s) address"
    if operator_origin_allows(base_url, (connector, secret_ref_id)):
        return None
    return http_auth_problem(connection, secret_ref_id, project_id, [base_url])


def secret_ref_auth(connect: Callable[[], Any], settings: Any, project_id: str,
                    secret_ref_id: str, *, base_url: str, connector: str,
                    scheme: str = "Bearer") -> AuthProvider:
    """An auth-header provider for one source. Refuses at construction, and again before
    every resolution (a binding withdrawn takes effect at once), unless the reference is bound
    to ``base_url``'s origin (:func:`secret_ref_destination_problem`); then resolves it at the
    moment of each request (services.secret_backends.resolve_secret_ref: access-logged,
    scope-checked) and keeps nothing. ``connect`` opens a DB connection context."""
    from ...services.telemetry_connectors import ConnectorCredentialRefused

    def _bound(c) -> None:
        problem = secret_ref_destination_problem(c, secret_ref_id, base_url,
                                                 project_id=project_id, connector=connector)
        if problem:
            raise ConnectorCredentialRefused(problem)

    with connect() as c:
        _bound(c)

    def headers() -> dict[str, str]:
        from ...services.secret_backends import resolve_secret_ref

        with connect() as c:
            _bound(c)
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
        # lenient: topk(N, ...), quantile(...), label_replace(...), group_left... are rewritten
        # too; the source evaluates the query, this only pins its selectors.
        node = pq.parse(expr, lenient=True)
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
            if n.param is not None:
                walk(n.param)
        elif isinstance(n, pq.Bin):
            walk(n.lhs)
            walk(n.rhs)
        elif isinstance(n, pq.Neg):
            walk(n.expr)

    walk(node)
    return pq.format_expr(node)


def region_scopable(expr: str, region_label: str = "region") -> Optional[str]:
    """None when every selector of ``expr`` can be pinned to a region; otherwise why not, in
    words (an import marks such a signal instead of failing at run time)."""
    try:
        apply_dims_promql(expr, {region_label: "probe"})
    except SourceBadQuery as exc:
        return str(exc).split("}: ", 1)[-1]
    return None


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
    "apply_dims_promql", "region_scopable", "as_signal_query", "check_label_name", "check_source_url",
    "chunk_ranges", "dim_matchers", "expand_variables", "fmt_duration", "grid", "http_json",
    "matches_dims", "merge_chunks", "operator_origin_allows", "operator_source_hosts",
    "SourcePolicy", "is_public",
    "points_to_series", "rate_interval_s", "refuse_metadata_host", "secret_ref_auth",
    "secret_ref_destination_problem", "series_key", "to_float", "unresolved_variables",
]
