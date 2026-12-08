"""WHY BOSS GOT NO ANSWER FROM A RUN'S TARGET, AND WHAT TO DO (BOSSAPP-1593, gap 7).

A design partner's staging target had a health URL on `localhost`. The contract tests and the
Acceptance Agent then said only "no response": the Acceptance Agent's sealed sandbox may reach
the run's target but NEVER loopback (its network fence admits only its own listeners there),
and on an install `localhost` is BOSS's own container, not the machine the gateway runs on.

So a loopback target is detected up front (the Acceptance step does not open its sandbox for a
check it cannot make; the console says it under the Health URL field), and a target that does
not answer is said in words — refused, unresolvable, timed out, TLS — each with its fix.
"""
from __future__ import annotations

import ipaddress
import re
import urllib.parse
from typing import Any, Optional

_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost",
                             "ip6-loopback", "0.0.0.0"})

#: Where a target is fixed, said the same way everywhere.
WHERE = "Infra › Fleet › the target"
_REACHABLE = ("the gateway machine's own address, or host.docker.internal for a gateway on the "
              "install machine")


class TargetUnreachable(Exception):
    """The run's target cannot be reached from where the check runs; the message says why and
    how to fix it."""


def _host(url: Any) -> str:
    try:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def safe_url(url: Any) -> str:
    """The URL as it may be said anywhere (records, cards, reports): scheme, host, port and path
    only — never a user:password, a query or a fragment (either may carry a credential)."""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "(a URL that cannot be read)"
    if not parts.scheme or not host:
        return "(a URL that cannot be read)" if "@" in str(url or "") else str(url or "")[:200]
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}{parts.path}"[:300]


def _origin(url: Any) -> str:
    """scheme://host[:port], never a user:password."""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "the target"
    if not host:
        return "the target"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}" if parts.scheme else host


def loopback_host(url: Any) -> Optional[str]:
    """The URL's host when it is a loopback address, else None."""
    host = _host(url).strip("[]")
    if not host:
        return None
    if host in _LOOPBACK_NAMES or host.endswith(".localhost"):
        return host
    try:
        return host if ipaddress.ip_address(host).is_loopback else None
    except ValueError:
        return None


#: The fix a run's recovery says: the target already exists, and the step is retried.
RUN_FIX = (f"in {WHERE}, set the health URL to an address BOSS can reach ({_REACHABLE}), then "
           "retry the step.")
#: The fix where a gateway is being GIVEN (sample setup's Connect yours): no target or step
#: exists yet, so the advice is the form's own field (UI re-walk 2 M-7).
GATEWAY_FIX = (f"give your gateway's Base URL as an address BOSS can reach ({_REACHABLE}), "
               "and check it again.")


def loopback_problem(url: Any, *, what: str = "The run's staging target",
                     fix: str = RUN_FIX) -> Optional[str]:
    """Why a loopback target cannot be checked, and the fix (the caller's: where the person
    is, a run's recovery by default); None for any other URL."""
    host = loopback_host(url)
    if not host:
        return None
    return (f"{what} is {safe_url(url)}, a loopback address ({host}). The Acceptance Agent's sealed "
            f"sandbox may reach the run's target but never loopback, and on an install {host} "
            f"is BOSS's own container, not the machine your gateway runs on. Fix: {fix}")


_KINDS = (
    (re.compile(r"(?i)refused|ECONNREFUSED|errno 61|errno 111"),
     "nothing answers at {origin}: is the gateway running and listening on that port, on an "
     "address BOSS can reach?"),
    (re.compile(r"(?i)gaierror|name or service not known|nodename nor servname|name resolution|"
                r"getaddrinfo|no such host|could not resolve"),
     "BOSS cannot resolve {host}: use an address, or a name BOSS's machine can resolve."),
    (re.compile(r"(?i)timed? ?out|timeout"),
     "{origin} did not answer in time: a firewall or a route between BOSS and {host}?"),
    (re.compile(r"(?i)ssl|tls|certificate"),
     "the TLS handshake with {origin} failed: a certificate BOSS does not trust? Give BOSS your "
     "company CA (BOSS_EXTRA_CA_FILE), or use the gateway's trusted name."),
    (re.compile(r"(?i)unreachable|no route"),
     "BOSS has no route to {host}: is it on a network BOSS's machine can reach?"),
)


def no_response_words(url: Any, error: Any) -> str:
    """"No response" in words: why, for this URL, and what to do."""
    problem = loopback_problem(url, what="The target")
    if problem:
        return problem
    host = _host(url) or "the target"
    origin = _origin(url)
    # The error's own words, with any URL in them said safely (a user:password never leaves).
    said = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+", lambda m: safe_url(m.group(0)),
                  str(error or ""))
    for pattern, words in _KINDS:
        if pattern.search(said):
            return words.format(origin=origin, host=host) + (f" ({said[:120]})" if said else "")
    return (f"BOSS could not reach {origin}" + (f" ({said[:120]})" if said else "")
            + f". Check the target's health URL in {WHERE}.")
