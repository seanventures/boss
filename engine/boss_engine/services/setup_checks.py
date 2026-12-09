"""Prove a connection with a real operation, and say what the answer means.

READS NEVER PROBE; CHECKS PROVE AND TIMESTAMP. `setup_view.build` renders what this module last
recorded and never calls out. Everything here calls out, on purpose, and writes down what it
found and when.

THE REPOSITORY. The old check read `GET /repos → permissions.push`. For a fine-grained token that
object is the account's ROLE on the repository, not what the token may do, so a green "Can push"
could still fail at push or PR time — and the pull-request permission was never asked at all.
Three probes, none with an effect anybody sees:

  1. Read — `GET /repos/{o}/{r}`: the default branch, privacy, and the token's expiry header.
  2. Write — `POST /repos/{o}/{r}/git/blobs`: needs Contents: write. A 201 makes an unreferenced
     blob GitHub garbage-collects; no ref moves, so no push event, webhook or CI fires (creating a
     branch would trigger `on: push`, which is why it is not the probe).
  3. Pull requests — `POST /repos/{o}/{r}/pulls` with a head branch that does not exist: needs
     Pull requests: write. 422 "Validation Failed" means the token was allowed to ask and
     nothing was created; 403 "Resource not accessible by personal access token" means it may
     not.

THE MODEL. One completion — "Reply with OK", at most 5 tokens — through `governed_proof`, in
every edition: reserved against the budget, receipted, settled at its real cost. A subscription
is proved with one read-only CLI turn, the same way.

`http` is injectable everywhere so the suite drives these against fakes (tests/e2e/stubs and
engine/tests/fixtures/github_probe_*.json); no test reaches GitHub or a provider.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlparse

#: Days before expiry a token reads amber.
EXPIRING_DAYS = 7
#: A recorded check older than this is stale: the console re-checks in the background.
STALE_AFTER = timedelta(hours=24)

#: GitHub's word for an organization that has not yet approved a fine-grained token.
_ORG_APPROVAL = re.compile(r"organization.*(approv|forbids access via a fine-grained)", re.I | re.S)


@dataclass
class HttpAnswer:
    status: int                      # 0: the host could not be reached
    headers: dict[str, str]          # lower-cased names
    body: Any
    error: str = ""
    #: WHY NOTHING WAS SENT, when that is PROVEN ("" otherwise): "boss_bug" — BOSS could not
    #: even build the request (a library/shim mismatch, e.g. a keyword httpx does not take);
    #: "unreachable" — no connection was made (DNS, refused, connect timeout); "blocked" — BOSS's
    #: own address rule refused the destination. A proof whose request never left the process
    #: was never billed, so its hold is released instead of "billing unknown".
    not_sent: str = ""


Http = Callable[..., HttpAnswer]

#: The transport every default_http request goes through. None: httpx's own. Tests set an
#: httpx.MockTransport here so the REAL client code (build_request, extensions, send) runs; a
#: stand-in for httpx itself hid that httpx.request() takes no `extensions` (laptop 2026-12-08).
TRANSPORT: Any = None


class RequestNotSent(RuntimeError):
    """A proof's own pre-send rule refused (setup_actions._key_proof): nothing left the process.
    `kind` is HttpAnswer's `not_sent` vocabulary, which complete_once reports in its result's
    `not_sent`. connection_spend releases the proof's hold on either: never billed."""

    def __init__(self, message: str, kind: str = "boss_bug"):
        super().__init__(message)
        self.kind = kind


def _github_addresses(host: str, port: int) -> list[str]:
    """GitHub's address rule: a GitHub Enterprise Server NAME, resolved and checked; [] for
    github.com's own hosts, the install's configured GitHub and address literals."""
    from ..identity import github_urls

    if not github_urls.needs_address_check(host):
        return []
    return github_urls.checked_addresses(host, port)


#: Private model servers (an "Other" OpenAI-compatible provider on your own network) a model
#: key may be sent to over https (`.env`, comma-separated host names or addresses, exact) — the
#: same shape as BOSS_GITHUB_PRIVATE_SERVERS. Empty: a custom host must resolve to public
#: addresses only. Loopback, link-local and cloud-metadata addresses are refused even when listed.
MODEL_PRIVATE_SERVERS_ENV = "BOSS_MODEL_PRIVATE_SERVERS"

#: Cloud instance-metadata / host-agent addresses a model key is never sent to, beyond the
#: link-local range (which every cloud's IPv4 metadata service sits in, and which is refused
#: whole): AWS's IPv6 one, and two that are not link-local (Alibaba's, Azure's host agent).
_METADATA_ADDRESSES = frozenset({"fd00:ec2::254", "100.100.100.200", "168.63.129.16"})


class UnsafeModelAddress(ValueError):
    """A custom model server's name resolved to an address a model key is never sent to."""


class ModelHostUnresolved(OSError):
    """A custom model server's name did not resolve: nothing is sent (the client must not
    resolve it again on its own, to a different answer)."""


def model_private_servers() -> frozenset[str]:
    import os

    return frozenset(h.strip().lower().rstrip(".") for h in
                     os.environ.get(MODEL_PRIVATE_SERVERS_ENV, "").split(",") if h.strip())


def model_address_problem(host: str, address: str) -> Optional[str]:
    """Why a model key may not go to ``address`` (what custom ``host`` resolved to), or None."""
    import ipaddress

    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return f"{host} resolved to {address!r}, which is not an address"
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (str(ip) in _METADATA_ADDRESSES or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_unspecified or ip.is_reserved):
        return (f"{host} resolves to {ip}, a loopback, link-local or cloud-metadata address; "
                "a model key is never sent there")
    listed = model_private_servers()
    if not ip.is_global and host.lower().rstrip(".") not in listed and str(ip) not in listed:
        return (f"{host} resolves to {ip}, a private address; the operator lists it in "
                f"{MODEL_PRIVATE_SERVERS_ENV} if it is your own model server")
    return None


def custom_model_addresses(host: str, port: int = 443) -> list[str]:
    """The addresses a custom model server's ``host`` resolves to NOW, each held to
    `model_address_problem` (raises UnsafeModelAddress). An address literal is checked and not
    pinned (nothing to rebind); a name that does not resolve raises ModelHostUnresolved."""
    import ipaddress
    import socket

    h = (host or "").lower().rstrip(".").strip("[]")
    try:
        ipaddress.ip_address(h.split("%", 1)[0])
        literal = True
    except ValueError:
        literal = False
    if literal:
        why = model_address_problem(h, h)
        if why:
            raise UnsafeModelAddress(why)
        return []
    try:
        infos = socket.getaddrinfo(h, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError) as exc:
        raise ModelHostUnresolved(f"{h} does not resolve") from exc
    out: list[str] = []
    for info in infos:
        address = str(info[4][0])
        why = model_address_problem(h, address)
        if why:
            import logging

            logging.getLogger("boss.models.credentials").warning(
                "model.unsafe_address_refused host=%s address=%s", h, address)
            raise UnsafeModelAddress(why)
        if address not in out:
            out.append(address)
    if not out:
        raise ModelHostUnresolved(f"{h} does not resolve")
    return out


def default_http(method: str, url: str, *, headers: dict[str, str],
                 json_body: Any = None, timeout: float = 15.0,
                 pin_address: bool = True,
                 address_rule: Optional[Callable[[str, int], list[str]]] = None) -> HttpAnswer:
    """One request, never raising, never following a redirect to another host.

    PINNED TO A CHECKED ADDRESS (DNS rebinding, review of #484): a GitHub Enterprise Server NAME
    is resolved here, every address held to github_urls.address_problem, and the request goes to
    that address with the name kept for TLS (SNI and certificate) and the Host header — so the
    name cannot point somewhere else between the check and the connect. That rule is GitHub's
    (a GitHub credential, GitHub's private-server list): model calls go through `model_http`,
    which does not apply it, and a custom model server's through `custom_model_http`, which pins
    with the model address rule (`custom_model_addresses`) instead.

    ONE CALL SHAPE: an httpx.Client builds the request (with its extensions — the module-level
    httpx.request() takes none) and sends it. A failure while building is BOSS's own bug and is
    reported as one, with `not_sent` set: nothing reached the host."""
    import httpx
    from urllib.parse import urlsplit, urlunsplit

    from ..identity import github_urls

    rule = address_rule or (_github_addresses if pin_address else None)
    extensions: dict[str, Any] = {}
    send_url = url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if rule is not None and parts.scheme == "https":
            addresses = rule(host, parts.port or 443)
            if addresses:
                pinned = f"[{addresses[0]}]" if ":" in addresses[0] else addresses[0]
                netloc = f"{pinned}:{parts.port}" if parts.port else pinned
                send_url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
                headers = {**headers, "Host": parts.netloc.rsplit("@", 1)[-1]}
                extensions = {"sni_hostname": host}
    except (github_urls.UnsafeServerAddress, UnsafeModelAddress) as exc:
        return HttpAnswer(0, {}, None, f"{type(exc).__name__}: {exc}", not_sent="blocked")
    except ModelHostUnresolved as exc:
        return HttpAnswer(0, {}, None, f"ModelHostUnresolved: {exc}", not_sent="unreachable")
    client = None
    try:
        client = httpx.Client(timeout=timeout, follow_redirects=False, transport=TRANSPORT)
        request = client.build_request(method, send_url, headers=headers, json=json_body,
                                       extensions=extensions)
    except Exception as exc:  # noqa: BLE001 — nothing was sent; say whose fault it is
        if client is not None:
            client.close()
        return HttpAnswer(0, {}, None, f"BOSS could not build the request "
                                       f"({type(exc).__name__}: {str(exc)[:200]})",
                          not_sent="boss_bug")
    try:
        with client:
            response = client.send(request)
            response.read()
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol) as exc:
        # No connection, so no request: provably never sent.
        return HttpAnswer(0, {}, None, type(exc).__name__, not_sent="unreachable")
    except httpx.HTTPError as exc:
        return HttpAnswer(0, {}, None, type(exc).__name__)
    try:
        body: Any = response.json()
    except ValueError:
        body = response.text[:2000]
    return HttpAnswer(response.status_code,
                      {k.lower(): v for k, v in response.headers.items()}, body)


def model_http(method: str, url: str, *, headers: dict[str, str],
               json_body: Any = None, timeout: float = 15.0) -> HttpAnswer:
    """default_http for a MODEL provider (OpenAI, Anthropic, OpenRouter, Gemini, xAI, a custom
    endpoint): the same one client and call shape, without the GitHub address pin — the model
    key's own destination rule (env_refs.destination_allowed) is applied before the call."""
    return default_http(method, url, headers=headers, json_body=json_body, timeout=timeout,
                        pin_address=False)


def custom_model_http(method: str, url: str, *, headers: dict[str, str],
                      json_body: Any = None, timeout: float = 15.0) -> HttpAnswer:
    """model_http for a CUSTOM ("Other") model server over https: its name is resolved, every
    address held to `model_address_problem`, and the request sent to that address with the name
    kept for TLS (SNI, certificate) and Host — so the name cannot be re-pointed at loopback,
    link-local or a metadata address between the check and the connect. Redirects are never
    followed (default_http)."""
    return default_http(method, url, headers=headers, json_body=json_body, timeout=timeout,
                        pin_address=False, address_rule=custom_model_addresses)


def model_http_for(provider: str) -> Http:
    """The transport a model key for ``provider`` goes through: pinned for a custom server;
    the known providers' (openrouter, openai, anthropic, gemini, xai, …) official hosts are
    not pinned."""
    return custom_model_http if (provider or "").strip().lower() == "custom" else model_http


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def parse_time(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_token_expiry(header: Optional[str], *, now: Optional[datetime] = None
                       ) -> Optional[datetime]:
    """`github-authentication-token-expiration`: `2027-01-02 10:00:00 UTC` per GitHub's docs,
    `2027-01-02 10:00:00 +0500` as observed. A value within two minutes of now is ignored: GitHub
    has been seen to send the current server time for fine-grained tokens (go-github#3708), and
    reading that as "expired" would turn every working token red."""
    raw = str(header or "").strip()
    if not raw:
        return None
    parsed: Optional[datetime] = None
    for fmt in ("%Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            parsed = datetime.strptime(raw.replace(" UTC", " +0000") if fmt.endswith("%z")
                                       else raw, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return None
    parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    if abs((parsed - (now or now_utc())).total_seconds()) < 120:
        return None
    return parsed


def _rate_reset(answer: HttpAnswer) -> Optional[datetime]:
    """When GitHub says it will answer again: `retry-after` first, then `x-ratelimit-reset`."""
    retry = answer.headers.get("retry-after")
    if retry and str(retry).isdigit():
        return now_utc() + timedelta(seconds=int(retry))
    reset = answer.headers.get("x-ratelimit-reset")
    if reset and str(reset).isdigit():
        return datetime.fromtimestamp(int(reset), tz=timezone.utc)
    return None


def _is_rate_limited(answer: HttpAnswer) -> bool:
    if answer.status == 429:
        return True
    return answer.status == 403 and (
        answer.headers.get("x-ratelimit-remaining") == "0"
        or "rate limit" in json.dumps(answer.body or "").lower())


def _message(answer: HttpAnswer) -> str:
    body = answer.body
    if isinstance(body, dict):
        return str(body.get("message") or "")
    return str(body or "")[:300]


def _base(api_base: str) -> str:
    """The REST base to probe: the one given, else the install's (never a relative URL)."""
    from ..identity import github_urls

    return github_urls.api_base(api_base)


def _send_check(token: str, base: str) -> None:
    """THE SEND POINT for every setup probe (BOSSAPP-1286): a token tagged for another GitHub
    host (or an untagged install token aimed at a GHES base) is refused before any request."""
    from ..identity import github_urls

    github_urls.check_send(token, base or github_urls.api_base(), where="setup_checks")


def _gh_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "boss-setup-check"}


#: Answers that say nothing about the token: GitHub was busy or could not be reached, so the
#: permission is UNKNOWN (`ok: None`, "–"), never a ✗ the operator would go and "fix".
UNANSWERED = frozenset({"rate_limited", "unreachable"})


def _check(state: str, at: str) -> dict[str, Any]:
    return {"ok": None if state in UNANSWERED else False, "state": state, "at": at}


def _failure_state(answer: HttpAnswer, *, refused: str) -> str:
    """What a non-success GitHub answer means, before the probe's own `refused` state."""
    if answer.status == 0:
        return "unreachable"
    if _is_rate_limited(answer):
        return "rate_limited"
    if answer.status == 401:
        return "token_rejected"
    if answer.status == 403 and _ORG_APPROVAL.search(_message(answer)):
        return "awaiting_org_approval"
    return refused


def inspect_token(token: str, *, api_base: str = "",
                  http: Optional[Http] = None) -> dict[str, Any]:
    """Who the token belongs to, when it expires, and the repositories it can see.

    Returns {ok, state, account_login, expires_at, repos, retry_at}. Never includes the token.
    """
    http = http or default_http
    base = _base(api_base)
    _send_check(token, base)
    who = http("GET", f"{base}/user", headers=_gh_headers(token))
    if who.status != 200:
        state = _failure_state(who, refused="token_rejected")
        reset = _rate_reset(who) if state == "rate_limited" else None
        return {"ok": False, "state": state, "account_login": None, "expires_at": None,
                "repos": [], "retry_at": iso(reset)}
    expires = parse_token_expiry(who.headers.get("github-authentication-token-expiration"))
    login = (who.body or {}).get("login") if isinstance(who.body, dict) else None
    repos: list[dict[str, Any]] = []
    for page in range(1, 4):
        listed = http("GET", f"{base}/user/repos?per_page=100&page={page}&sort=updated"
                             "&affiliation=owner,collaborator,organization_member",
                      headers=_gh_headers(token))
        if listed.status != 200 or not isinstance(listed.body, list):
            break
        for item in listed.body:
            if not isinstance(item, dict) or "/" not in str(item.get("full_name") or ""):
                continue
            owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
            repos.append({
                "full_name": str(item["full_name"]),
                "private": bool(item.get("private")),
                "default_branch": item.get("default_branch"),
                "owner_type": str(owner.get("type") or "User"),
            })
        if len(listed.body) < 100:
            break
    return {"ok": True, "state": "working", "account_login": login, "expires_at": iso(expires),
            "repos": repos, "retry_at": None}


def probe_repository(token: str, full_name: str, *, api_base: str = "",
                     http: Optional[Http] = None) -> dict[str, Any]:
    """Read, write and pull-request probes against one repository.

    Returns {state, checks: {read, write, pull_requests}, default_branch, private, expires_at,
    retry_at}. `state` is the one pill for the repository; each check is {ok, state, at}.
    """
    http = http or default_http
    base = _base(api_base)
    _send_check(token, base)
    at = iso(now_utc())
    headers = _gh_headers(token)
    out: dict[str, Any] = {"default_branch": None, "private": None, "expires_at": None,
                           "retry_at": None}
    unknown = {"ok": None, "state": "not_run", "at": None}

    read = http("GET", f"{base}/repos/{full_name}", headers=headers)
    if read.status != 200 or not isinstance(read.body, dict):
        state = _failure_state(read, refused="no_access")
        if state == "rate_limited":
            out["retry_at"] = iso(_rate_reset(read))
        out.update(state=state, checks={"read": _check(state, at),
                                        "write": dict(unknown), "pull_requests": dict(unknown)})
        return out
    out["expires_at"] = iso(parse_token_expiry(
        read.headers.get("github-authentication-token-expiration")))
    out["default_branch"] = read.body.get("default_branch") or "main"
    out["private"] = bool(read.body.get("private"))
    checks: dict[str, Any] = {"read": {"ok": True, "state": "working", "at": at}}

    blob = http("POST", f"{base}/repos/{full_name}/git/blobs", headers=headers,
                json_body={"content": "boss setup check", "encoding": "utf-8"})
    # 409 is an EMPTY repository ("Git Repository is empty"): GitHub only says so to a caller
    # it has already authorised to write, so the permission is there.
    if blob.status in (201, 409):
        checks["write"] = {"ok": True, "state": "working", "at": at}
    else:
        checks["write"] = _check(_failure_state(blob, refused="cant_write"), at)

    head = f"boss-setup-check-{uuid.uuid4().hex[:8]}"
    pulls = http("POST", f"{base}/repos/{full_name}/pulls", headers=headers,
                 json_body={"title": "boss setup check", "head": head,
                            "base": out["default_branch"]})
    if pulls.status in (422, 201):
        checks["pull_requests"] = {"ok": True, "state": "working", "at": at}
    else:
        checks["pull_requests"] = _check(_failure_state(pulls, refused="cant_open_prs"), at)
    out["checks"] = checks
    state = "working"
    for name in ("write", "pull_requests"):
        if not checks[name]["ok"]:
            state = checks[name]["state"]
            if state == "rate_limited":
                out["retry_at"] = iso(_rate_reset(blob if name == "write" else pulls))
            break
    out["state"] = state
    return out


def repository_state(checks: dict[str, Any], *, expires_at: Optional[datetime],
                     checked_at: Optional[datetime], now: Optional[datetime] = None) -> str:
    """The one pill state for a repository, from its recorded checks and token expiry."""
    now = now or now_utc()
    if expires_at is not None and expires_at <= now:
        return "expired"
    if not checks or checked_at is None:
        return "checking"
    recorded = str(checks.get("state") or "")
    if not recorded:
        for name in ("read", "write", "pull_requests"):
            part = checks.get(name) or {}
            if part.get("ok") is False or part.get("state") in UNANSWERED:
                recorded = str(part.get("state") or "")
                break
        else:
            recorded = "working"
    if recorded == "token_rejected" and expires_at is not None and expires_at <= now:
        return "expired"
    if recorded == "rate_limited":
        # A rate limit is over when its reset time is: the row is re-checked, not left saying
        # "GitHub busy" under a header that already says Ready.
        reset = parse_time(checks.get("retry_at"))
        if reset is None or reset <= now:
            return "checking"
    if recorded == "working" and expires_at is not None \
            and expires_at - now <= timedelta(days=EXPIRING_DAYS):
        return "expiring"
    return recorded


# ── Models ────────────────────────────────────────────────────────────────────────────────────

_NO_CREDIT = ("insufficient", "credit", "quota", "billing", "payment required", "balance")
_NOT_FOUND = ("model_not_found", "does not exist", "no such model", "unknown model",
              "not a valid model", "model not found")


def classify_model_failure(status: int, detail: str, *, subscription: bool = False) -> str:
    """The model pill state for a failed check."""
    lowered = (detail or "").lower()
    # Nothing answered — no route, a refused connection, or a gateway in the way (502/503/504):
    # the key may be right, so it is kept as "Can't reach", never "Check failed".
    if status == 0 or status in (502, 503, 504):
        return "unreachable"
    # ONE LIMIT DETECTOR (model_router.headroom): "You've hit your weekly limit · resets …",
    # "5-hour limit reached", "usage limit reached|<epoch>", a monthly spend limit, a 429. Its own
    # narrower copy here ("rate limit" / "usage limit" only) read Claude's weekly limit as a bare
    # "Check failed" (laptop, 2026-11-26).
    from .model_router.headroom import limit_verdict

    verdict = limit_verdict(detail)
    # A refusal that names its own cause (401 key, 403 permission, 404 model) is that cause,
    # unless the provider's words are a plan or credit sentence: a bare "429" inside the body
    # ("model gpt-4-429 not found") is not a rate limit.
    if verdict is not None and (verdict.plan or status not in (401, 403, 404)):
        return verdict.state
    if status == 429:
        return "rate_limited"
    if status == 402 or any(word in lowered for word in _NO_CREDIT):
        return "no_credit"
    if status == 404 or any(word in lowered for word in _NOT_FOUND):
        return "model_not_found"
    if status in (401, 403):
        return "login_expired" if subscription else "key_rejected"
    if subscription:
        from .model_failures import is_login_rejected

        if is_login_rejected(lowered):
            return "login_expired"
    return "failed"


def _retry_after(headers: dict[str, str], detail: str) -> Optional[str]:
    retry = headers.get("retry-after") if headers else None
    if retry and str(retry).isdigit():
        return iso(now_utc() + timedelta(seconds=int(retry)))
    try:
        from .model_router.headroom import limit_verdict

        verdict = limit_verdict(detail or "")
        return iso(verdict.retry_at) if verdict and verdict.retry_at else None
    except Exception:  # noqa: BLE001
        return None


def provider_error(answer: HttpAnswer) -> tuple[str, str]:
    """(error type, message) a model provider put in its refusal body.

    Anthropic and OpenAI nest it: {"type": "error", "error": {"type": "not_found_error",
    "message": "model: claude-x"}}; others answer {"message": ...}. Reading only the top-level
    "message" saw nothing in an Anthropic refusal, so its reason was lost.
    """
    body = answer.body
    if isinstance(body, dict):
        nested = body.get("error")
        if isinstance(nested, dict):
            return (str(nested.get("type") or nested.get("code") or ""),
                    str(nested.get("message") or ""))
        return (str(body.get("type") or "") if body.get("type") != "error" else "",
                str(body.get("message") or (nested if isinstance(nested, str) else "") or ""))
    return "", str(body or answer.error or "")[:300]


#: OpenAI's reasoning models (o1, o3, o4-mini, …) and the gpt-5 family refuse `max_tokens`
#: with a 400 that names `max_completion_tokens`; an OpenAI-compatible server may name either.
_COMPLETION_TOKENS_MODEL = re.compile(r"^(?:[\w.-]+/)?(?:o\d|gpt-5)", re.I)
_TOKEN_FIELDS = ("max_tokens", "max_completion_tokens")


def output_cap_field(api: str, model: str) -> str:
    """Which output-cap field a one-turn proof sends: Anthropic always `max_tokens`; an
    OpenAI-style API `max_completion_tokens` for the models that only accept it."""
    wants_completion = api != "anthropic" and bool(
        _COMPLETION_TOKENS_MODEL.match((model or "").strip()))
    return _TOKEN_FIELDS[1] if wants_completion else _TOKEN_FIELDS[0]


def _names_other_cap_field(answer: HttpAnswer, sent: str) -> Optional[str]:
    """The other cap field, when a 400 is about the cap field: OpenAI's reasoning models say
    "'max_tokens' is not supported … Use 'max_completion_tokens'", an older compatible server
    "Unrecognized request argument supplied: max_completion_tokens"."""
    if answer.status != 400:
        return None
    other = _TOKEN_FIELDS[1] if sent == _TOKEN_FIELDS[0] else _TOKEN_FIELDS[0]
    error_type, message = provider_error(answer)
    said = f"{error_type} {message}"
    named = any(re.search(rf"(?<!\w){field}(?!\w)", said) for field in _TOKEN_FIELDS)
    return other if named else None


def complete_once(*, api: str, endpoint: str, api_key: str, model: str,
                  http: Optional[Http] = None, timeout: float = 30.0) -> dict[str, Any]:
    """One tiny completion. {ok, state, status, latency_ms, usage, retry_at, host}."""
    http = http or model_http
    if api == "anthropic":
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
    else:
        headers = {"content-type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    cap = output_cap_field(api, model)
    body = {"model": model, cap: 5,
            "messages": [{"role": "user", "content": "Reply with OK"}]}
    started = time.monotonic()
    answer = http("POST", endpoint, headers=headers, json_body=body, timeout=timeout)
    other = _names_other_cap_field(answer, cap) if api != "anthropic" else None
    if other:
        # ONE RETRY, WITH THE FIELD THE PROVIDER NAMED: a 400 that rejects the cap field is not
        # a bad key or model (and costs nothing), so a new model family never reads "Check
        # failed" only because of which output-cap field it accepts.
        body = {"model": model, other: 5, "messages": body["messages"]}
        answer = http("POST", endpoint, headers=headers, json_body=body, timeout=timeout)
    latency = int((time.monotonic() - started) * 1000)
    host = urlparse(endpoint).hostname or endpoint
    if answer.status in (200, 201):
        usage_raw = (answer.body or {}).get("usage") if isinstance(answer.body, dict) else {}
        usage_raw = usage_raw if isinstance(usage_raw, dict) else {}
        # Preserve typed usage evidence. Missing/boolean/string counts cannot
        # silently become a zero-dollar paid success at the authority boundary.
        usage = {"model": model, "base_url": endpoint}
        for key, alias in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
            value = usage_raw.get(key, usage_raw.get(alias))
            if value is not None:
                usage[key] = value
        for key in ("cost_usd_micros", "cache_read_tokens", "cache_write_tokens"):
            if key in usage_raw:
                usage[key] = usage_raw[key]
        return {"ok": True, "state": "working", "status": answer.status,
                "latency_ms": latency, "usage": usage, "host": host, "retry_at": None,
                "model": model, "usage_present": bool(usage_raw)}
    not_sent = getattr(answer, "not_sent", "")
    if not_sent:
        # PROVEN NOT SENT (HttpAnswer.not_sent): reported, never raised, and named — the proof
        # releases its hold (connection_spend), since a request that never left BOSS was never
        # billed; it is never "no reply, billing unknown".
        return {"ok": False, "state": "unreachable" if not_sent == "unreachable" else "failed",
                "status": None, "latency_ms": latency, "host": host, "model": model,
                "error": (answer.error or "the request was not sent")[:300],
                "not_sent": not_sent, "retry_at": None}
    error_type, message = provider_error(answer)
    detail = " ".join(part for part in (error_type, message) if part) or answer.error or ""
    state = classify_model_failure(answer.status, detail)
    # WHY IT FAILED, KEPT: the provider's own error type and message travel with the proof (the
    # proof redacts them and never keeps the body), so a refusal reads "model not found" or
    # "credit balance too low" instead of a bare status.
    return {"ok": False, "state": state, "status": answer.status, "latency_ms": latency,
            "host": host, "error": f"HTTP {answer.status}" if answer.status else "unreachable",
            "model": model, "provider_error_type": error_type,
            "provider_error": (message or (answer.error or ""))[:300],
            "retry_at": _retry_after(answer.headers, detail) if state == "rate_limited" else None}


def list_models_with_prices(*, api: str, base_url: str, api_key: str = "", local_ollama: bool = False,
                            http: Optional[Http] = None) -> tuple[list[str], dict[str, dict[str, float]]]:
    """The provider's own model list (and per-1M pricing when listed, e.g. OpenRouter)."""
    http = http or model_http
    base = base_url.rstrip("/")
    if local_ollama:
        root = re.sub(r"/v1/?$", "", base)
        answer = http("GET", f"{root}/api/tags", headers={}, timeout=5)
        models = (answer.body or {}).get("models") if isinstance(answer.body, dict) else None
        return sorted(str(m.get("name")) for m in models or [] if isinstance(m, dict)
                      and m.get("name")), {}
    headers = ({"x-api-key": api_key, "anthropic-version": "2023-06-01"} if api == "anthropic"
               else ({"Authorization": f"Bearer {api_key}"} if api_key else {}))
    answer = http("GET", f"{base}/models", headers=headers, timeout=10)
    data = (answer.body or {}).get("data") if isinstance(answer.body, dict) else None
    if answer.status != 200 or not isinstance(data, list):
        return [], {}
    from .openrouter_catalog import _per_mtok

    ids: set[str] = set()
    raw_prices: dict[str, dict[str, float]] = {}
    for item in data:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        mid = str(item["id"])
        ids.add(mid)
        pricing = item.get("pricing")
        if isinstance(pricing, dict):
            pi = _per_mtok(pricing.get("prompt"))
            po = _per_mtok(pricing.get("completion"))
            if pi is not None:
                raw_prices[mid] = {
                    "prompt_usd_per_mtok": pi,
                    "completion_usd_per_mtok": po if po is not None else 0.0,
                }
    names = sorted(ids)[:500]
    prices = {mid: raw_prices[mid] for mid in names if mid in raw_prices}
    return names, prices


def list_models(*, api: str, base_url: str, api_key: str = "", local_ollama: bool = False,
                http: Optional[Http] = None) -> list[str]:
    """The provider's own model list, for the Model picker. Empty when it will not say."""
    names, _ = list_models_with_prices(api=api, base_url=base_url, api_key=api_key,
                                       local_ollama=local_ollama, http=http)
    return names


_DEFAULT_LIST_MODELS = list_models
