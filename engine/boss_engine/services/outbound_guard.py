"""THE ONE SSRF GUARD for outbound HTTP to a URL a person or an admin configured (audit C-03).

BOSS calls out to addresses people type in: MCP servers, ticket systems, webhooks, identity
providers, secret stores. A URL that points inside the network (the cloud metadata service, the
database, BOSS's own API on loopback) turns "test this connection" into a request from BOSS's
own network position. Several connectors already guarded themselves (tickets/http.py,
identity/http.py, itsm_enterprise.py, vigil/sources/base.py, github_urls.check_send,
external_agents' pinned address); the MCP client did not. This module is the shared rule, so a
new connector asks it instead of writing a fifth copy.

THE RULE, for every address the host resolves to (all of them: a resolver that mixes a public
and a private answer gets nothing):

* cloud metadata (169.254.169.254, 169.254.170.2, fd00:ec2::254, 100.100.100.200,
  168.63.129.16, metadata.google.internal …) is ALWAYS refused — no allowlist reaches it;
* loopback, link-local (169.254/16, fe80::/10), RFC 1918, CGNAT, ULA, multicast, unspecified,
  and the IPv4-mapped / 6to4 / NAT64 spellings of those, are refused UNLESS the operator allowed
  that destination:
    - ``BOSS_OUTBOUND_ALLOW_PRIVATE`` (install-wide; NO_PROXY grammar: ``host``, ``.suffix``,
      ``*.suffix``, ``10.0.0.0/8``, ``127.0.0.1``, any of them with ``:port``), or
    - the caller's own explicit allowlist (for MCP: the org's MCP URL allowlist and
      ``BOSS_MCP_URL_ALLOWLIST`` — see ``mcp_destination_allowed``);
* a name that does not resolve here is let through (the connection fails on its own) unless it
  is an internal-looking name (single label, ``.internal``, ``.local`` …) AND the request would
  go through the company proxy, which could resolve it inside the network;
* only http and https; no credentials in the URL.

REDIRECTS are re-checked hop by hop: ``httpx_hooks()`` checks every request httpx sends
(including each redirect it follows), and ``GuardedRedirectHandler`` does the same for urllib.

What this does NOT do is pin the connection to the address it checked (DNS rebinding between the
check and the connect). The connectors that hold a credential worth stealing pin already
(identity/http.fetch, external_agents); this guard closes the plain SSRF.
"""
from __future__ import annotations

import ipaddress
import os
import urllib.request
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from ..identity.http import OutboundRefused, internal_looking

__all__ = ["OutboundBlocked", "check_url", "allowed_by_operator", "httpx_hooks",
           "GuardedRedirectHandler", "guarded_urlopen", "ALLOW_PRIVATE_ENV"]

ALLOW_PRIVATE_ENV = "BOSS_OUTBOUND_ALLOW_PRIVATE"


class OutboundBlocked(OutboundRefused):
    """A destination the guard refused. Never retried; the message says how to allow it."""


#: Cloud metadata endpoints. Never reachable, whatever any allowlist says.
METADATA_ADDRESSES = frozenset(ipaddress.ip_address(a) for a in (
    "169.254.169.254",      # AWS, GCP, Azure IMDS, OpenStack, DigitalOcean, Oracle …
    "169.254.170.2",        # AWS ECS task metadata
    "169.254.169.253",      # AWS VPC DNS (link-local)
    "fd00:ec2::254",        # AWS IMDS over IPv6
    "100.100.100.200",      # Alibaba Cloud
    "168.63.129.16",        # Azure WireServer (a public-range address)
))
METADATA_NAMES = frozenset({
    "metadata.google.internal", "metadata.goog", "metadata", "instance-data",
    "instance-data.ec2.internal", "metadata.azure.internal",
})

#: Test suites run their fake servers on 127.0.0.1. They flip this, in conftest, never in code
#: an install runs; the guard's own tests turn it back off.
TEST_LOOPBACK_ALLOWED = False


def _ip(value: str) -> Optional[Any]:
    try:
        return ipaddress.ip_address(str(value).strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def _effective(ip: Any) -> Any:
    """The IPv4 address actually reached by an IPv4-mapped, 6to4 or NAT64 IPv6 address."""
    from ..identity.http import _NAT64

    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.version == 6 and ip.sixtofour is not None:
        return ip.sixtofour
    if ip.version == 6 and any(ip in net for net in _NAT64):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_metadata(address: str) -> bool:
    ip = _ip(address)
    return ip is not None and (ip in METADATA_ADDRESSES or _effective(ip) in METADATA_ADDRESSES)


def is_public(address: str) -> bool:
    from ..identity.http import _is_public

    return _is_public(address) and not is_metadata(address)


def _allow_entries() -> list[str]:
    try:
        from ..config import get_settings

        raw = get_settings().outbound_allow_private or ""
    except Exception:  # noqa: BLE001 — settings unreadable: the environment, as an install sets it
        raw = os.environ.get(ALLOW_PRIVATE_ENV) or ""
    return [e.strip() for e in str(raw).split(",") if e.strip()]


def allowed_by_operator(host: str, port: Optional[int], addresses: Iterable[str] = ()) -> bool:
    """``BOSS_OUTBOUND_ALLOW_PRIVATE`` names this host (or one of its addresses, or a CIDR
    holding it). Same grammar as NO_PROXY (outbound_proxy._entry_matches)."""
    from .outbound_proxy import _entry_matches

    entries = _allow_entries()
    if not entries:
        return False
    host = str(host or "").strip("[]").lower().rstrip(".")
    candidates = [host, *[str(a) for a in addresses]]
    return any(_entry_matches(e, c, port) for e in entries for c in candidates)


def _resolve(host: str, port: int) -> list[str]:
    from ..identity import http as identity_http

    return identity_http._resolve(host, port)


def _loopback_test_server(addresses: list[str]) -> bool:
    if not TEST_LOOPBACK_ALLOWED or not addresses:
        return False
    return all((_ip(a) is not None and _effective(_ip(a)).is_loopback) for a in addresses)


def check_url(url: str, *, allow: Optional[Callable[[str], bool]] = None,
              purpose: str = "this destination") -> list[str]:
    """Raise OutboundBlocked unless ``url`` may be fetched. Returns the addresses checked ([]
    when the name did not resolve here). ``allow(url)`` is the caller's explicit allowlist for
    private destinations (it never reaches cloud metadata)."""
    parts = urlsplit(str(url or "").strip())
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        raise OutboundBlocked(f"{purpose}: only absolute http(s) URLs are allowed")
    if parts.username or parts.password:
        raise OutboundBlocked(f"{purpose}: credentials in a URL are refused")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise OutboundBlocked(f"{purpose}: invalid port") from exc
    if host in METADATA_NAMES:
        raise OutboundBlocked(f"{purpose}: {host} is a cloud metadata service; BOSS never calls it")
    literal = _ip(host)
    if literal is not None:
        addresses = [str(literal)]
    else:
        try:
            addresses = _resolve(host, port)
        except (OSError, UnicodeError):
            addresses = []
        if not addresses:
            from .outbound_proxy import proxy_for

            if internal_looking(host) and proxy_for(url) is not None and not (
                    allowed_by_operator(host, port) or (allow is not None and allow(url))):
                raise OutboundBlocked(
                    f"{purpose}: {host} is an internal name the company proxy would resolve; "
                    f"allow it in {ALLOW_PRIVATE_ENV} if BOSS should reach it")
            return []
    for address in addresses:
        if is_metadata(address):
            raise OutboundBlocked(
                f"{purpose}: {host} resolves to {address}, a cloud metadata address; BOSS never "
                "calls it")
    private = [a for a in addresses if not is_public(a)]
    if not private:
        return addresses
    if _loopback_test_server(addresses):
        return addresses
    if allowed_by_operator(host, port, addresses) or (allow is not None and allow(url)):
        return addresses
    shown = host if literal is not None else f"{host} ({private[0]})"
    raise OutboundBlocked(
        f"{purpose}: {shown} is a loopback, private or link-local address. An operator can allow "
        f"it with {ALLOW_PRIVATE_ENV}" + (" or the MCP URL allowlist" if "MCP" in purpose else "")
        + ".")


# ── redirects ───────────────────────────────────────────────────────────────────────────────


def httpx_hooks(*, allow: Optional[Callable[[str], bool]] = None,
                purpose: str = "this destination") -> dict[str, list[Callable[..., Any]]]:
    """``event_hooks`` for an httpx Client: every request it sends — the first and each redirect
    it follows — is checked first."""
    def _before(request: Any) -> None:
        check_url(str(request.url), allow=allow, purpose=purpose)

    return {"request": [_before]}


class GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib follows redirects by default; this one checks each Location before following."""

    def __init__(self, *, allow: Optional[Callable[[str], bool]] = None,
                 purpose: str = "this destination") -> None:
        super().__init__()
        self._allow, self._purpose = allow, purpose

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        check_url(newurl, allow=self._allow, purpose=self._purpose)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(request: Any, timeout: float, handlers: list[Any]) -> Any:
    """The one place a guarded urllib request is sent. Tests replace this."""
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def guarded_urlopen(request: Any, *, timeout: float, allow: Optional[Callable[[str], bool]] = None,
                    purpose: str = "this destination", context: Any = None) -> Any:
    """``urllib.request.urlopen`` with the guard on the first URL and on every redirect."""
    url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
    check_url(url, allow=allow, purpose=purpose)
    handlers: list[Any] = [GuardedRedirectHandler(allow=allow, purpose=purpose)]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return _open_url(request, timeout, handlers)


# ── what kind of destination a URL is (for upgrades and the console; no allowlists) ─────────


def origin_of(url: str) -> str:
    """``scheme://host:port`` of ``url`` (the grain a private destination is allowed at)."""
    parts = urlsplit(str(url or "").strip())
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        port = 443 if scheme == "https" else 80
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}:{port}"


def destination_kind(url: str) -> str:
    """"metadata", "private" (loopback, private, link-local …), "public", or "unknown" (a name
    that does not resolve here). Judged on every address, with no allowlist applied. An
    unresolvable internal-looking name (``host.docker.internal`` outside Docker, ``*.local``)
    counts as private."""
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return "unknown"
    if host in METADATA_NAMES:
        return "metadata"
    literal = _ip(host)
    if literal is not None:
        addresses = [str(literal)]
    else:
        try:
            port = parts.port or (443 if (parts.scheme or "").lower() == "https" else 80)
        except ValueError:
            port = 80
        try:
            addresses = _resolve(host, port)
        except (OSError, UnicodeError):
            addresses = []
        if not addresses:
            return "private" if internal_looking(host) else "unknown"
    if any(is_metadata(a) for a in addresses):
        return "metadata"
    return "public" if all(is_public(a) for a in addresses) else "private"
