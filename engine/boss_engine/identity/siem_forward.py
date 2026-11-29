"""Stream new security-audit rows to one customer SIEM URL (BOSSAPP-1249, BOSSAPP-1531).

The hash chain stays where ``audit.record`` left it. This module only reads
``identity_security_events`` and writes delivery state beside it. No saved
destination means no outbound call. A failed POST leaves the audit row and
records a retry, then a dead letter after three tries.

Security controls (BOSSAPP-1531):
  * ``https://`` is required by default at both save time and forwarding time. Plain
    ``http://`` is refused unless ``allow_insecure_http=True`` is explicitly set (and
    surfaced in Govern responses with an explicit warning).
  * Private, loopback, link-local, reserved, multicast, unspecified and CGNAT IP ranges
    (after unwrapping IPv4-mapped/NAT64/6to4/shorthand literals and resolving DNS) are
    refused unless the collector host or CIDR is explicitly listed in
    ``allowed_internal_collectors`` (or ``BOSS_SIEM_ALLOWED_INTERNAL_COLLECTORS``).
  * Cloud metadata addresses (169.254.169.254, 169.254.170.2, fd00:ec2::254,
    100.100.100.200, metadata.google.internal, etc.) are ALWAYS refused.
  * Connections are pinned to the validated resolved IP address, and cross-host or
    scheme-downgrading redirects are never followed.
"""
from __future__ import annotations

import functools
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional, Sequence

from . import audit

MAX_ATTEMPTS = 3
_TIMEOUT_S = 5.0
ALLOWED_INTERNAL_COLLECTORS_ENV = "BOSS_SIEM_ALLOWED_INTERNAL_COLLECTORS"
INSECURE_HTTP_WARNING = (
    "Plain HTTP SIEM forwarding is enabled (allow_insecure_http=true); security audit "
    "events are transmitted without TLS encryption."
)

_METADATA_NAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
})
_METADATA_SUFFIXES = (".metadata.google.internal", ".instance-data")
_METADATA_IPS = frozenset(
    ipaddress.ip_address(item)
    for item in (
        "169.254.169.254",
        "169.254.170.2",
        "fd00:ec2::254",
        "100.100.100.200",
    )
)
_NON_PUBLIC_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)
_NON_PUBLIC_SUFFIXES = (".local", ".internal", ".lan", ".localhost")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class DestinationRefused(ValueError):
    """The SIEM URL violates scheme, syntax, or private-address egress policy."""


def _sql(statement: str):
    from sqlalchemy import text
    return text(statement)


def _lock_key(org_id: str) -> int:
    raw = hashlib.sha256(f"identity_siem_forward:{org_id}".encode()).digest()[:8]
    return int.from_bytes(raw, "big", signed=True)


def _ipv4_part(text_val: str) -> Optional[int]:
    try:
        if text_val[:2].lower() == "0x":
            return int(text_val[2:] or "0", 16)
        if len(text_val) > 1 and text_val.startswith("0"):
            return int(text_val[1:], 8)
        return int(text_val, 10) if text_val.isdigit() else None
    except ValueError:
        return None


def _unwrap_ip(address: ipaddress._BaseAddress) -> ipaddress._BaseAddress:  # noqa: SLF001
    if not isinstance(address, ipaddress.IPv6Address):
        return address
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if address.sixtofour is not None:
        return address.sixtofour
    number = int(address)
    if number >> 32 == 0 and number > 1:
        return ipaddress.IPv4Address(number)
    return address


def _ip_literal(host: str) -> Optional[ipaddress._BaseAddress]:  # noqa: SLF001
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0]
    if not host:
        return None
    try:
        address: Optional[ipaddress._BaseAddress] = ipaddress.ip_address(host)  # noqa: SLF001
    except ValueError:
        address = None
        parts = host.split(".")
        if 1 <= len(parts) <= 4 and all(parts):
            values = [_ipv4_part(part) for part in parts]
            if all(v is not None for v in values):
                *head, last = values
                if all(v is not None and v <= 255 for v in head) and last is not None \
                        and last < 256 ** (4 - len(head)):
                    number = 0
                    for v in head:
                        assert v is not None
                        number = number * 256 + v
                    number = number * 256 ** (4 - len(head)) + last
                    address = ipaddress.IPv4Address(number)
    return _unwrap_ip(address) if address is not None else None


def _is_metadata_host(host: str) -> bool:
    clean = (host or "").strip().lower().rstrip(".")
    if clean in _METADATA_NAMES or clean.startswith("instance-data.") \
            or clean.endswith(_METADATA_SUFFIXES):
        return True
    ip = _ip_literal(clean)
    return ip is not None and ip in _METADATA_IPS


def _is_metadata_ip(address: ipaddress._BaseAddress) -> bool:  # noqa: SLF001
    return _unwrap_ip(address) in _METADATA_IPS


def _is_non_public_ip(address: ipaddress._BaseAddress) -> bool:  # noqa: SLF001
    addr = _unwrap_ip(address)
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or any(addr in net for net in _NON_PUBLIC_NETWORKS)
    )


def _is_non_public_name(host: str) -> bool:
    clean = (host or "").strip().lower().rstrip(".")
    return clean == "localhost" or "." not in clean or clean.endswith(_NON_PUBLIC_SUFFIXES)


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]).split("%", 1)[0] for info in infos))


#: Seam for tests: (host, port) -> resolved IP address strings.
RESOLVE: Callable[[str, int], list[str]] = _resolve
#: Seam for tests: ((host, port), timeout, source_address) -> socket.
CONNECT: Callable[..., socket.socket] = socket.create_connection


def _normalize_collectors(entries: Optional[Sequence[str]]) -> list[str]:
    """Validate and canonicalise ``allowed_internal_collectors`` entries (hosts, IPs, CIDRs)."""
    if entries is None:
        return []
    if isinstance(entries, str):
        raw_items: Sequence[Any] = [item.strip() for item in entries.split(",") if item.strip()]
    elif isinstance(entries, (list, tuple, set, frozenset)):
        raw_items = list(entries)
    else:
        raise DestinationRefused("allowed_internal_collectors must be a list of hosts or CIDRs.")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            raise DestinationRefused("Each allowed internal collector must be a string.")
        clean = item.strip().lower().rstrip(".")
        if not clean or any(ch in clean for ch in (" ", "\t", "\r", "\n", "@")):
            raise DestinationRefused(f"Invalid allowed internal collector entry: {item!r}.")
        if "://" in clean:
            parsed = urllib.parse.urlparse(clean)
            host_only = (parsed.hostname or "").lower().rstrip(".")
            if not host_only:
                raise DestinationRefused(f"Invalid allowed internal collector entry: {item!r}.")
            clean = f"{host_only}:{parsed.port}" if parsed.port else host_only
        # Never allow cloud metadata hosts/IPs/CIDRs into the allowlist.
        if _is_metadata_host(clean):
            raise DestinationRefused(
                f"Cloud metadata destination {item!r} can never be allowlisted."
            )
        if "/" in clean:
            try:
                net = ipaddress.ip_network(clean, strict=False)
            except ValueError as exc:
                raise DestinationRefused(
                    f"Invalid CIDR in allowed_internal_collectors: {item!r}."
                ) from exc
            if any(meta in net for meta in _METADATA_IPS):
                raise DestinationRefused(
                    f"CIDR {item!r} overlaps a cloud metadata address and cannot be allowlisted."
                )
            clean = str(net)
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _env_collectors() -> list[str]:
    raw = (os.environ.get(ALLOWED_INTERNAL_COLLECTORS_ENV) or "").strip()
    if not raw:
        return []
    try:
        return _normalize_collectors(raw)
    except DestinationRefused:
        return []


def _collector_entry_matches(
    entry: str,
    *,
    host: str,
    port: int,
    addresses: Sequence[ipaddress._BaseAddress],  # noqa: SLF001
) -> bool:
    clean = entry.strip().lower().rstrip(".")
    if not clean:
        return False
    # CIDR match against resolved IP addresses
    if "/" in clean:
        try:
            net = ipaddress.ip_network(clean, strict=False)
        except ValueError:
            return False
        return bool(addresses) and all(addr.version == net.version and addr in net for addr in addresses)
    # Optional host:port entry (skip raw IPv6 without brackets)
    entry_host = clean
    entry_port: Optional[int] = None
    if clean.startswith("[") and "]" in clean:
        bracket_host, _, rest = clean[1:].partition("]")
        entry_host = bracket_host
        if rest.startswith(":") and rest[1:].isdigit():
            entry_port = int(rest[1:])
    elif clean.count(":") == 1:
        h_part, _, p_part = clean.partition(":")
        if p_part.isdigit():
            entry_host = h_part
            entry_port = int(p_part)
    if entry_port is not None and entry_port != port:
        return False
    if entry_host.startswith("*."):
        suffix = entry_host[1:]
        return host.endswith(suffix) and host != entry_host[2:]
    entry_ip = _ip_literal(entry_host)
    if entry_ip is not None:
        return (host == str(entry_ip)) or (
            bool(addresses) and all(addr == entry_ip for addr in addresses)
        )
    return host == entry_host


def _is_allowlisted_internal(
    host: str,
    port: int,
    addresses: Sequence[ipaddress._BaseAddress],  # noqa: SLF001
    allowed: Sequence[str],
) -> bool:
    return any(
        _collector_entry_matches(entry, host=host, port=port, addresses=addresses)
        for entry in allowed
    )


def validate_destination_url(
    url: str,
    *,
    allow_insecure_http: bool = False,
    allowed_internal_collectors: Optional[Sequence[str]] = None,
    require_resolution: bool = False,
) -> tuple[str, Optional[str]]:
    """Validate a SIEM destination URL against TLS and private-address rules (BOSSAPP-1531).

    Returns ``(clean_url, pinned_ip_or_none)``. Raises ``DestinationRefused`` if:
      * the URL is malformed or not http(s);
      * the scheme is ``http://`` and ``allow_insecure_http`` is False;
      * the host or any resolved IP is a cloud metadata address;
      * the host or any resolved IP is private/loopback/link-local/reserved/multicast and
        not explicitly matched by ``allowed_internal_collectors``.
    """
    if not isinstance(url, str):
        raise DestinationRefused("Use an https URL.")
    raw = url.strip()
    if not raw or any(char in raw for char in ("\n", "\r", "\t", " ")):
        raise DestinationRefused("Use an https URL.")
    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise DestinationRefused("Use an https URL.")
    if scheme == "http" and not allow_insecure_http:
        raise DestinationRefused(
            "SIEM forwarding requires https:// by default. Enable allow_insecure_http "
            "explicitly to forward over plain http://."
        )

    host = parsed.hostname.strip().lower().rstrip(".")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise DestinationRefused("SIEM destination URL has an invalid port.") from exc

    if _is_metadata_host(host):
        raise DestinationRefused(
            f"SIEM destination {host!r} is a cloud metadata address and is always refused."
        )

    merged_allowlist = _normalize_collectors(allowed_internal_collectors)
    for env_entry in _env_collectors():
        if env_entry not in merged_allowlist:
            merged_allowlist.append(env_entry)

    literal = _ip_literal(host)
    addresses: list[ipaddress._BaseAddress] = []  # noqa: SLF001
    if literal is not None:
        addresses = [literal]
    else:
        try:
            resolved = RESOLVE(host, port)
        except OSError as exc:
            if require_resolution:
                raise DestinationRefused(
                    f"Could not resolve SIEM host {host!r}: {exc}"
                ) from exc
            resolved = []
        for addr_text in resolved:
            try:
                addresses.append(_unwrap_ip(ipaddress.ip_address(addr_text)))
            except ValueError:
                continue
        if require_resolution and not addresses:
            raise DestinationRefused(f"SIEM host {host!r} resolved to no IP addresses.")

    if any(_is_metadata_ip(addr) for addr in addresses):
        raise DestinationRefused(
            f"SIEM destination {host!r} resolves to a cloud metadata address and is always refused."
        )

    non_public_addrs = [addr for addr in addresses if _is_non_public_ip(addr)]
    if non_public_addrs:
        if not _is_allowlisted_internal(host, port, addresses, merged_allowlist):
            raise DestinationRefused(
                f"SIEM destination {host!r} resolves to a private or non-public address "
                f"({non_public_addrs[0]}); add it to allowed_internal_collectors to allow it."
            )
    elif literal is None and _is_non_public_name(host):
        if not _is_allowlisted_internal(host, port, addresses, merged_allowlist):
            raise DestinationRefused(
                f"SIEM destination {host!r} is a private/internal hostname; add it to "
                "allowed_internal_collectors to allow it."
            )

    pinned = str(addresses[0]) if addresses else None
    return raw, pinned


def _validate_url(
    url: str,
    *,
    allow_insecure_http: bool = False,
    allowed_internal_collectors: Optional[Sequence[str]] = None,
) -> str:
    clean, _pinned = validate_destination_url(
        url,
        allow_insecure_http=allow_insecure_http,
        allowed_internal_collectors=allowed_internal_collectors,
        require_resolution=False,
    )
    return clean


def _parse_collectors_column(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return [str(x) for x in parsed if isinstance(x, str)] if isinstance(parsed, list) else []
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value if isinstance(x, str)]
    return []


def _format_destination(
    org_id: str,
    url: str,
    *,
    allow_insecure_http: bool,
    allowed_internal_collectors: list[str],
) -> dict[str, Any]:
    insecure_active = bool(allow_insecure_http) and url.lower().startswith("http://")
    return {
        "org_id": org_id,
        "url": url,
        "allow_insecure_http": bool(allow_insecure_http),
        "insecure_http_warning": INSECURE_HTTP_WARNING if insecure_active else None,
        "allowed_internal_collectors": list(allowed_internal_collectors),
    }


def save_destination(
    org_id: str,
    url: str,
    *,
    db: Any,
    allow_insecure_http: bool = False,
    allowed_internal_collectors: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """Store the org's one SIEM URL and transport/egress policy. A later save replaces it."""
    if not org_id or not isinstance(org_id, str):
        raise DestinationRefused("A destination needs an org.")
    collectors = _normalize_collectors(allowed_internal_collectors)
    clean = _validate_url(
        url,
        allow_insecure_http=bool(allow_insecure_http),
        allowed_internal_collectors=collectors,
    )
    db.execute(
        _sql(
            "INSERT INTO identity_siem_destinations "
            "(org_id, url, allow_insecure_http, allowed_internal_collectors) "
            "VALUES (:o, :u, :h, :c) "
            "ON CONFLICT (org_id) DO UPDATE SET "
            "url = EXCLUDED.url, "
            "allow_insecure_http = EXCLUDED.allow_insecure_http, "
            "allowed_internal_collectors = EXCLUDED.allowed_internal_collectors, "
            "updated_at = CURRENT_TIMESTAMP"
        ),
        {
            "o": org_id,
            "u": clean,
            "h": bool(allow_insecure_http),
            "c": json.dumps(collectors),
        },
    )
    return _format_destination(
        org_id,
        clean,
        allow_insecure_http=bool(allow_insecure_http),
        allowed_internal_collectors=collectors,
    )


def get_destination(org_id: str, *, db: Any) -> Optional[dict[str, Any]]:
    row = db.execute(
        _sql(
            "SELECT org_id, url, allow_insecure_http, allowed_internal_collectors "
            "FROM identity_siem_destinations WHERE org_id = :o"
        ),
        {"o": org_id},
    ).mappings().first()
    if row is None:
        return None
    return _format_destination(
        row["org_id"],
        row["url"],
        allow_insecure_http=bool(row.get("allow_insecure_http", False)),
        allowed_internal_collectors=_parse_collectors_column(
            row.get("allowed_internal_collectors")
        ),
    )


def clear_destination(org_id: str, *, db: Any) -> None:
    db.execute(_sql("DELETE FROM identity_siem_destinations WHERE org_id = :o"), {"o": org_id})


def failures(org_id: str, *, db: Any) -> list[dict[str, Any]]:
    """Retry and dead-letter rows. A sent row is not a failure."""
    rows = db.execute(_sql(
        "SELECT event_id, seq, status, attempts, last_error "
        "FROM identity_siem_deliveries "
        "WHERE org_id = :o AND status IN ('retry', 'dead') ORDER BY seq"),
        {"o": org_id}).mappings().all()
    return [{
        "event_id": int(row["event_id"]),
        "seq": int(row["seq"]),
        "status": row["status"],
        "attempts": int(row["attempts"]),
        "error": row["last_error"] or "",
    } for row in rows]


def _pending(org_id: str, *, db: Any) -> list[Any]:
    columns = ", ".join(audit.HASHED_FIELDS)
    return db.execute(_sql(
        f"SELECT e.id, {columns}, e.prev_hash, e.hash, e.hash_alg "
        "FROM identity_security_events e "
        "WHERE e.org_id = :o AND NOT EXISTS ("
        "  SELECT 1 FROM identity_siem_deliveries d "
        "  WHERE d.org_id = e.org_id AND d.event_id = e.id "
        "    AND d.status IN ('sent', 'dead')) "
        "ORDER BY e.seq"), {"o": org_id}).mappings().all()


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a cross-host or scheme-downgrading redirect on SIEM delivery."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (
            (new.hostname or "").lower() != (old.hostname or "").lower()
            or new.scheme.lower() != old.scheme.lower()
            or new.port != old.port
        ):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, *args, pinned: str, **kwargs):  # noqa: ANN001
        super().__init__(host, *args, **kwargs)
        self._pinned = pinned

    def connect(self) -> None:
        self.sock = CONNECT((self._pinned, self.port), self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, *args, pinned: str, **kwargs):  # noqa: ANN001
        super().__init__(host, *args, **kwargs)
        self._pinned = pinned

    def connect(self) -> None:
        sock = CONNECT((self._pinned, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned: str):
        super().__init__()
        self._pinned = pinned

    def http_open(self, req):  # noqa: ANN001
        return self.do_open(functools.partial(_PinnedHTTPConnection, pinned=self._pinned), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned: str, context: ssl.SSLContext):
        super().__init__(context=context)
        self._pinned = pinned
        self._ctx = context

    def https_open(self, req):  # noqa: ANN001
        return self.do_open(
            functools.partial(_PinnedHTTPSConnection, pinned=self._pinned, context=self._ctx),
            req,
        )


def _http_post(
    url: str,
    payload: bytes,
    *,
    allow_insecure_http: bool = False,
    allowed_internal_collectors: Optional[Sequence[str]] = None,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> tuple[int, str]:
    """POST one event after validating TLS + private-address policy and pinning the IP."""
    try:
        clean_url, pinned_ip = validate_destination_url(
            url,
            allow_insecure_http=allow_insecure_http,
            allowed_internal_collectors=allowed_internal_collectors,
            require_resolution=True,
        )
    except DestinationRefused as exc:
        return 0, f"DestinationRefused: {exc}"
    request = urllib.request.Request(
        clean_url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    assert pinned_ip is not None
    is_https = clean_url.lower().startswith("https://")
    if is_https:
        ctx = ssl_context or ssl.create_default_context()
        handlers: list[Any] = [_SameHostRedirects(), _PinnedHTTPSHandler(pinned_ip, ctx)]
    else:
        handlers = [_SameHostRedirects(), _PinnedHTTPHandler(pinned_ip)]
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=_TIMEOUT_S) as response:  # noqa: S310 — validated+pinned
            return int(response.status), response.read(2048).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read(2048).decode("utf-8", "replace")
        return int(exc.code), body or str(exc.reason or "")
    except Exception as exc:  # noqa: BLE001 — the audit row must survive a dead endpoint
        return 0, f"{type(exc).__name__}: {exc}"


def _record_delivery(org_id: str, event_id: int, seq: int, *, db: Any, ok: bool,
                     http_status: int, detail: str) -> str:
    current = db.execute(_sql(
        "SELECT attempts FROM identity_siem_deliveries WHERE org_id = :o AND event_id = :e"),
        {"o": org_id, "e": event_id}).scalar()
    attempts = int(current or 0) + 1
    if ok:
        status, error = "sent", ""
    else:
        status = "dead" if attempts >= MAX_ATTEMPTS else "retry"
        snippet = " ".join((detail or "").split())[:400]
        if http_status:
            error = f"HTTP {http_status}" + (f": {snippet}" if snippet else "")
        else:
            error = snippet or "connection failed"
    db.execute(_sql(
        "INSERT INTO identity_siem_deliveries "
        "(org_id, event_id, seq, status, attempts, last_error) "
        "VALUES (:o, :e, :seq, :status, :attempts, :error) "
        "ON CONFLICT (org_id, event_id) DO UPDATE SET "
        "status = EXCLUDED.status, attempts = EXCLUDED.attempts, "
        "last_error = EXCLUDED.last_error, seq = EXCLUDED.seq, updated_at = CURRENT_TIMESTAMP"),
        {"o": org_id, "e": event_id, "seq": seq, "status": status, "attempts": attempts,
         "error": error})
    return status


def _advisory_lock(db: Any, org_id: str) -> None:
    """Acquire a Postgres advisory lock when running against Postgres (no-op on SQLite stubs)."""
    dialect = getattr(getattr(db, "dialect", None), "name", "postgresql")
    if dialect == "sqlite":
        return
    db.execute(_sql("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(org_id)})


def forward_new(
    org_id: str,
    *,
    db: Any,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> dict[str, Any]:
    """POST each audit row that is not yet sent or dead-lettered.

    Returns immediately when the org has no destination, without opening a socket.
    Re-validates TLS and private-address rules at forwarding time before any socket opens.
    A failed POST is recorded. The audit row is never updated or deleted.
    """
    if get_destination(org_id, db=db) is None:
        return {"posted": 0, "failed": 0}
    _advisory_lock(db, org_id)
    destination = get_destination(org_id, db=db)
    if destination is None:
        return {"posted": 0, "failed": 0}
    posted = 0
    failed = 0
    allow_http = bool(destination.get("allow_insecure_http", False))
    allowlist = list(destination.get("allowed_internal_collectors") or [])
    for raw in _pending(org_id, db=db):
        public = audit.to_public(audit.row_from_db(dict(raw)))
        payload = json.dumps(public, ensure_ascii=False, separators=(",", ":"),
                             default=str).encode("utf-8")
        http_status, detail = _http_post(
            destination["url"],
            payload,
            allow_insecure_http=allow_http,
            allowed_internal_collectors=allowlist,
            ssl_context=ssl_context,
        )
        ok = 200 <= http_status < 300
        _record_delivery(org_id, int(raw["id"]), int(raw["seq"]), db=db, ok=ok,
                         http_status=http_status, detail=detail)
        if ok:
            posted += 1
        else:
            failed += 1
    return {"posted": posted, "failed": failed}
