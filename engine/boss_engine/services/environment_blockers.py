"""THE ENVIRONMENT IS NOT THE WORK: PARK, SAY WHY, RESUME THE MOMENT IT IS FIXED (BOSSAPP-1561).

WHY. In two days on the laptop and boss-1:
  * a Claude CLI "Not logged in" went onto a PR, raw;
  * a Go module download failed with "write: operation not permitted" (no network) and was read
    as "the file is bad";
  * the lid closed and a build looked stalled for 20 minutes;
  * at 94 % disk the infra hold paused work and the step panel said nothing about why.

An internet drop, a usage limit, an expired login, a full disk, a sleeping host: these will keep
happening. None of them is the work failing, and none of them should cost an attempt, a budget
reservation or a review round. Each one has one plain reason and one fix, and the work should
go on by itself the moment the fix is in.

THIS MODULE IS THE ONE PATH for that:

  * `classify(error)`: THE ONE CLASSIFIER. Every failure that reaches a step, a job or a build
    (whichever engine, CLI, GitHub, MCP or egress call raised it) is read here, once, where it
    is recorded (`workflows.fail_step`, `jobs.fail`, the build's catch-all). Causes: CAUSES.
    Anything else stays a normal failure. A real code or test failure is NEVER an environment
    cause: text that carries a test runner's or compiler's words is refused before any pattern
    is read, the network causes are confirmed by a probe from this host before they are
    believed, and a login refusal counts only in the provider CLI's own words.
  * `park_step` / `park_job` / `park_build`: FAIL FAST, NOT FAILED. No retry storm, no long
    timeout: the step goes back to `ready` with its attempt handed back, the job is deferred
    with no attempt spent, the build hands its job back at the stage it reached. The run says
    "Waiting on <cause> · since <time> · <fix>". The raw provider text is kept, redacted, for a
    Details expander only.
  * the registry (system_state['environment_blockers']): ONE ENTRY PER BLOCKER, however many
    steps wait on it, and one `environment.blocker_raised` event (the notification) per blocker.
  * the watcher (`start` / `tick`): re-probes each active blocker with a short backoff (2 s
    doubling, capped at MAX_BACKOFF_SECONDS = 60 s): connectivity and DNS to the egress target,
    free disk and the infra hold, the provider's reset time for a rate limit, a cheap check of
    the engine's login (a model turn only once the CLI says it is signed in), a heartbeat for a
    host that slept. A cleared blocker is resolved: every step, job and build parked on it is
    woken at once (`resolve`).
  * `poke`: an event that should re-probe NOW, without waiting for the next tick: a credential
    stored or proven (`boss connect`, Setup's Sign in / Add model, a rotated secret), the
    infra hold released. A credential change resolves the login blockers of that source at once:
    the step's own next call is the probe, and a still-bad login parks it again (since kept).
  * `alternative_source`: where another connected model is healthy and the step is not pinned,
    the step retries at once so routing takes it there, and says so, instead of waiting.

What is NOT here: the GitHub outage path (github_outage: a build keeps working on its mirror and
pushes later) and the budget's own waits (model_failures.WAIT_KINDS) are kept as they are.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

from sqlalchemy import text

_log = logging.getLogger("boss.environment_blockers")

KEY = "environment_blockers"
#: A code-task build parked on a blocker (code_task_runs.status). Not terminal, never failed:
#: `resolve` puts it back to `running` and its job resumes from the last completed stage.
WAITING_STATUS = "waiting_on_environment"
#: The wait code every surface's "why" line reads (stuck_work.wait_reason): environment:<cause>.
WAIT_CODE_PREFIX = "environment"
#: last_error.code of a job (or a build's job) parked on a blocker.
JOB_CODE = "env_blocker"

NETWORK_DOWN = "network_down"
DNS = "dns"
MODEL_RATE_LIMITED = "model_rate_limited"
MODEL_QUOTA_EXHAUSTED = "model_quota_exhausted"
AUTH_EXPIRED = "auth_expired"
AUTH_INVALID = "auth_invalid"
NOT_LOGGED_IN = "not_logged_in"
HOST_ASLEEP = "host_asleep"
DISK_FULL = "disk_full"
PROVIDER_OUTAGE = "provider_outage"

CAUSES = (NETWORK_DOWN, DNS, MODEL_RATE_LIMITED, MODEL_QUOTA_EXHAUSTED, AUTH_EXPIRED,
          AUTH_INVALID, NOT_LOGGED_IN, HOST_ASLEEP, DISK_FULL, PROVIDER_OUTAGE)
AUTH_CAUSES = frozenset({AUTH_EXPIRED, AUTH_INVALID, NOT_LOGGED_IN})
#: Causes a credential or model change can lift.
CREDENTIAL_CAUSES = AUTH_CAUSES | {MODEL_QUOTA_EXHAUSTED, MODEL_RATE_LIMITED}
#: Causes that another configured model can route around.
ROUTABLE_CAUSES = AUTH_CAUSES | {MODEL_QUOTA_EXHAUSTED, MODEL_RATE_LIMITED, PROVIDER_OUTAGE}

#: The backoff while someone is waiting: 2 s, doubling, never longer than this.
FIRST_BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 60.0
#: A quota is lifted by a person, not a clock: between pokes it is tried this seldom.
QUOTA_RETRY_SECONDS = 900.0
#: The watcher's longest sleep between looks when nothing pokes it.
TICK_SECONDS = 2.0
#: A parked step / job is claimable again after this even if nobody wakes it (a dead watcher):
#: it then meets the blocker again and parks again, spending nothing.
SAFETY_NET_SECONDS = 900
#: A clock gap this much longer than the watcher's sleep is the host having been asleep.
ASLEEP_AFTER_SECONDS = 60.0
#: A blocker raised again this soon after it was resolved keeps its first `since`.
REOPEN_WITHIN_SECONDS = 300
#: How long a network probe may take.
PROBE_TIMEOUT_SECONDS = 3.0
#: Free disk below either floor is still full.
DISK_MIN_FREE_BYTES = 2 * 1024 ** 3
DISK_MIN_FREE_RATIO = 0.03
KEEP_RECENT = 20


# ── Who and where ────────────────────────────────────────────────────────────────────────────

#: source id or engine → (what a person calls it, the `boss connect` name).
_ENGINES: dict[str, tuple[str, Optional[str]]] = {
    "anthropic_claude_code": ("Claude Code", "claude"), "claude_code": ("Claude Code", "claude"),
    "claude": ("Claude Code", "claude"), "claude_agent_sdk": ("the Anthropic API key", None),
    "anthropic": ("the Anthropic API", None),
    "openai_codex_chatgpt": ("Codex", "codex"), "codex": ("Codex", "codex"),
    "openai": ("the OpenAI API", None), "native": ("the OpenAI-compatible API", None),
    "azure": ("Azure OpenAI", None), "bedrock": ("AWS Bedrock", None),
    "gemini_cli": ("Gemini CLI", None), "opencode": ("opencode", None),
    "grok": ("Grok", "grok"), "xai": ("Grok", "grok"), "ollama": ("Ollama", "ollama"),
    "typesafe_jev": ("TypeSafe Jev", None), "github": ("GitHub", None),
}
#: Words in an error that name the engine, for a caller that did not say.
_ENGINE_IN_TEXT = (("claude cli", "claude_code"), ("claude code", "claude_code"),
                   ("claude ", "claude_code"), ("anthropic", "anthropic"),
                   ("codex", "codex"), ("openai", "openai"), ("azure", "azure"),
                   ("bedrock", "bedrock"), ("gemini", "gemini_cli"), ("grok", "grok"),
                   ("github", "github"))
#: Where a provider is reached, for the probes when the error names no host.
_PROVIDER_HOSTS = {"claude_code": "api.anthropic.com", "anthropic_claude_code": "api.anthropic.com",
                   "claude_agent_sdk": "api.anthropic.com", "anthropic": "api.anthropic.com",
                   "codex": "chatgpt.com", "openai_codex_chatgpt": "chatgpt.com",
                   "openai": "api.openai.com", "native": "api.openai.com",
                   "gemini_cli": "generativelanguage.googleapis.com", "grok": "api.x.ai",
                   "github": "api.github.com"}
DEFAULT_EGRESS_HOST = "api.github.com"


def _engine_of(source_id: Optional[str], engine: Optional[str], said: str) -> Optional[str]:
    for name in (source_id, engine):
        if name and str(name) in _ENGINES:
            return str(name)
    lowered = said.lower()
    return next((eid for marker, eid in _ENGINE_IN_TEXT if marker in lowered),
                str(source_id or engine or "") or None)


def engine_label(name: Optional[str]) -> str:
    return _ENGINES.get(str(name or ""), (str(name or "the model"), None))[0]


def _connect_name(name: Optional[str]) -> Optional[str]:
    return _ENGINES.get(str(name or ""), ("", None))[1]


def egress_host(name: Optional[str] = None) -> str:
    return (_PROVIDER_HOSTS.get(str(name or ""))
            or os.environ.get("BOSS_EGRESS_PROBE_HOST") or DEFAULT_EGRESS_HOST)


_HOST = re.compile(r"(?<![\w@.-])(?:https?://)?((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                   r"(?:com|net|org|io|dev|ai|app|cloud|co|sh|xyz|googleapis\.com|[a-z]{2}))"
                   r"(?::\d+)?(?![\w-])", re.I)
_LOCAL = re.compile(r"^(?:localhost|127\.|0\.0\.0\.0|.*\.(?:local|internal|svc|lan)$)", re.I)


def _named_host(said: str) -> Optional[str]:
    for found in _HOST.finditer(said):
        host = found.group(1).lower().rstrip(".")
        if not _LOCAL.match(host) and not re.fullmatch(r"[\d.]+", host) \
                and not host.endswith((".py", ".go", ".ts", ".js", ".json", ".md", ".sh")):
            return host
    return None


# ── The verdict ──────────────────────────────────────────────────────────────────────────────

@dataclass
class Blocker:
    cause: str
    #: What it is about: an egress host, a model source / engine, or "host".
    scope: str
    #: The one plain line ("Claude Code isn't signed in.").
    headline: str
    #: The exact fix ("Run `boss connect claude` or Setup › Models › Sign in.").
    fix: str
    #: Short name for the banner ("Claude Code sign-in").
    label: str
    #: The provider's / CLI's own words, redacted — for a Details expander only.
    detail: str = ""
    engine: Optional[str] = None
    target: Optional[str] = None
    reset_at: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.cause}:{self.scope}"

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["key"] = self.key
        return out


def _redacted(value: str, n: int = 600) -> str:
    try:
        from .redaction import mask_url_credentials, redact_secrets

        return mask_url_credentials(redact_secrets(str(value or "")))[-n:].strip()
    except Exception:  # noqa: BLE001 — never keep what could not be redacted
        return ""


#: A test runner, an assertion or a compiler said this: it is the WORK failing, whatever else
#: the text quotes. Read before any environment pattern.
_WORK_FAILURE = re.compile(
    r"\bAssertionError\b|\bassert(?:ion)? failed\b|^\s*E\s+assert\b|\bFAILED\s+\S+::|"
    r"\b\d+ (?:failed|failing)\b|\btests? failed\b|^--- FAIL:|^FAIL\s+\S+|\bpytest\b|\bjest\b|"
    r"\bvitest\b|\bmocha\b|\bgo test\b|\bnpm (?:run )?test\b|\bexpect\(|\bexpected .{1,80} "
    r"(?:to (?:be|equal|have)|but (?:got|was|received))\b|\bTS\d{4}\b|\bSyntaxError\b|"
    r"\bcompil(?:e|ation) (?:error|failed)\b|\btypecheck\b|\blint(?:ing)? (?:error|failed)\b|"
    r"\berror\[E\d{4}\]|\bundefined: \w|\bcannot find (?:symbol|module|name)\b",
    re.I | re.M)

_NOT_LOGGED_IN = re.compile(
    r"\bnot logged in\b|please run /login|\"loggedin\"\s*:\s*false|logged in: false|"
    r"\bnot signed in\b|claude sign-in needed|run `?codex login`?|you are not authenticated", re.I)
_AUTH_EXPIRED = re.compile(
    r"oauth token has expired|token has expired|invalid_refresh_token|refresh token (?:was )?"
    r"(?:expired|revoked|invalid)|invalidated oauth token|session (?:has )?expired|"
    r"sign-?in expired|login expired", re.I)
_AUTH_INVALID = re.compile(
    r"invalid x-api-key|invalid api key|incorrect api key|invalid_api_key|authentication_error|"
    r"invalid bearer token|login was rejected", re.I)
#: A login's words only count beside the provider's own (an app's "invalid api key" from its
#: Stripe client is the work, not BOSS's model login).
_PROVIDER_CONTEXT = re.compile(
    r"claude|anthropic|codex|openai|chatgpt|gemini|grok|x\.ai|bedrock|azure openai|api error|"
    r"/login|oauth|model|engine", re.I)
_NOT_THE_LOGIN = re.compile(r"\bmcp\b|\bregistry\b|\bnpm (?:error|ERR!)|\bE40[13]\b|ERR_PNPM_|"
                            r"artifactory|nexus|pypi|maven|goproxy|\b407\b|proxy authentication",
                            re.I)

_DNS = re.compile(
    r"could not resolve host|temporary failure in name resolution|name or service not known|"
    r"nodename nor servname provided|getaddrinfo (?:ENOTFOUND|EAI_AGAIN)|\bENOTFOUND\b|"
    r"\bEAI_AGAIN\b|lookup \S+(?: on \S+)?: no such host|server misbehaving|"
    r"failed to resolve|name resolution failed|dns (?:lookup|resolution) failed", re.I)
_NETWORK = re.compile(
    r"network is unreachable|no route to host|\bENETUNREACH\b|\bEHOSTUNREACH\b|"
    r"dial tcp [^\n]*: (?:connect|write): (?:operation not permitted|network is unreachable)|"
    r"failed to connect to \S+ port \d+|connection timed out|\bETIMEDOUT\b|"
    r"\bAPIConnectionError\b|api error: connection error|connection error\.|\bfetch failed\b|"
    r"\bConnectError\b|unable to connect to (?:the )?(?:api|anthropic|openai)|"
    r"internet connection (?:appears to be )?offline|no internet", re.I)
_OUTAGE = re.compile(
    r"overloaded_error|\boverloaded\b|\b529\b|api error: 5\d\d|\b50[234] (?:bad gateway|service "
    r"unavailable|gateway time-?out)|service unavailable|internal server error|"
    r"upstream connect error|server_error", re.I)
_DISK = re.compile(r"no space left on device|\bENOSPC\b|\bDiskFull\b|disk quota exceeded|"
                   r"\bEDQUOT\b|could not extend file|disk is full", re.I)


def _chain(error: object) -> list[BaseException]:
    out: list[BaseException] = []
    current = error if isinstance(error, BaseException) else None
    while isinstance(current, BaseException) and len(out) < 8 and current not in out:
        out.append(current)
        current = current.__cause__ or current.__context__
    return out


def _said(error: object) -> str:
    chain = _chain(error)
    if not chain:
        return str(error or "")
    parts = []
    for exc in chain:
        parts.append(f"{type(exc).__name__}: {exc}")
        transport = getattr(getattr(exc, "verdict", None), "transport_text", "")
        if transport:
            parts.append(str(transport))
    return "\n".join(parts)


#: The probes. Each returns True when the cause no longer holds. Replaced in tests.
Probe = Callable[[Mapping[str, Any]], bool]


def _probe_tcp(host: str, port: int = 443) -> bool:
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


def _probe_dns(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 443)
        return True
    except OSError:
        return False


def _disk_path() -> str:
    return os.environ.get("BOSS_DATA_DIR") or os.environ.get("BOSS_HOME") or "/"


def disk_ok(path: Optional[str] = None) -> bool:
    try:
        usage = shutil.disk_usage(path or _disk_path())
    except OSError:
        return True
    return usage.free >= DISK_MIN_FREE_BYTES and usage.free / max(usage.total, 1) >= DISK_MIN_FREE_RATIO


def _probe_network(entry: Mapping[str, Any]) -> bool:
    return _probe_tcp(str(entry.get("target") or egress_host()))


def _probe_dns_entry(entry: Mapping[str, Any]) -> bool:
    return _probe_dns(str(entry.get("target") or egress_host()))


def _probe_disk(entry: Mapping[str, Any]) -> bool:
    return disk_ok()


def _reset_passed(entry: Mapping[str, Any]) -> bool:
    reset = _parse(entry.get("reset_at"))
    return reset is None or _now() >= reset


def _probe_rate(entry: Mapping[str, Any]) -> bool:
    # The provider said when: wait until then; the step's own next call is the probe.
    return _reset_passed(entry)


def _probe_quota(entry: Mapping[str, Any]) -> bool:
    # A person lifts a quota (a poke resolves it); between pokes it is tried this seldom.
    since = _parse(entry.get("last_probe_at") or entry.get("since"))
    return since is not None and (_now() - since).total_seconds() >= QUOTA_RETRY_SECONDS


def _probe_outage(entry: Mapping[str, Any]) -> bool:
    # The provider's address answers again: the step's own call tells whether it is serving.
    return _probe_tcp(str(entry.get("target") or egress_host(entry.get("engine"))))


def _probe_auth(entry: Mapping[str, Any]) -> bool:
    """A cheap login check first (the CLI's own status, no model call); only once it says it is
    signed in, one trivial test turn (setup_service.prove_coding_agent) proves it."""
    name = str(entry.get("engine") or "")
    cli = {"anthropic_claude_code": "claude_code", "claude": "claude_code",
           "openai_codex_chatgpt": "codex"}.get(name, name)
    try:
        from ..config import get_settings
        from .cli_harness import detect, load_specs

        settings = get_settings()
        spec = load_specs(settings).get(cli)
        if spec is None:
            return False                      # an API key: lifted by a credential change (poke)
        found = detect(spec, settings)
        if not found.get("installed") or found.get("ready") is not True:
            return False
        from .setup_service import prove_coding_agent

        return bool(prove_coding_agent(settings, cli, timeout=45).get("ok"))
    except Exception:  # noqa: BLE001 — a probe that could not run proves nothing
        _log.debug("auth probe for %s did not run", name, exc_info=True)
        return False


PROBES: dict[str, Probe] = {
    NETWORK_DOWN: _probe_network, DNS: _probe_dns_entry, DISK_FULL: _probe_disk,
    MODEL_RATE_LIMITED: _probe_rate, MODEL_QUOTA_EXHAUSTED: _probe_quota,
    PROVIDER_OUTAGE: _probe_outage, NOT_LOGGED_IN: _probe_auth, AUTH_EXPIRED: _probe_auth,
    AUTH_INVALID: _probe_auth, HOST_ASLEEP: lambda entry: True,
}


def _time(value: Optional[datetime]) -> str:
    return f"{value:%H:%M} UTC" if value else ""


def _sign_in_fix(name: Optional[str]) -> str:
    connect = _connect_name(name)
    if connect:
        return f"Run `boss connect {connect}` or Setup › Models › Sign in."
    return "Update its key or sign-in in Setup › Models."


def _auth_blocker(cause: str, name: Optional[str], detail: str) -> Blocker:
    who = engine_label(name)
    Who = who[0].upper() + who[1:]
    headline = {NOT_LOGGED_IN: f"{Who} isn't signed in.",
                AUTH_EXPIRED: f"{Who}'s sign-in expired.",
                AUTH_INVALID: f"{Who}'s key or sign-in was rejected."}[cause]
    return Blocker(cause, f"source:{name or 'model'}", headline, _sign_in_fix(name),
                   f"{who} sign-in", detail, engine=name)


def _limit_blocker(said: str, name: Optional[str], detail: str, *, strict: bool
                   ) -> Optional[Blocker]:
    from .model_router.headroom import NO_CREDIT, limit_verdict, retry_after_seconds

    verdict = limit_verdict(said, strict=strict)
    if verdict is None:
        return None
    who = engine_label(name)
    Who = who[0].upper() + who[1:]
    if verdict.state == NO_CREDIT:
        return Blocker(MODEL_QUOTA_EXHAUSTED, f"source:{name or 'model'}",
                       f"{Who} is out of credit or quota.",
                       "Add credit to that account, or connect another model in Setup › Models. "
                       "It resumes the moment either is done.", f"{who} credit", detail,
                       engine=name)
    reset = verdict.retry_at
    if reset is None:
        seconds = retry_after_seconds(said)
        reset = _now() + timedelta(seconds=min(max(seconds or 60.0, 1.0), 3600.0))
    return Blocker(MODEL_RATE_LIMITED, f"source:{name or 'model'}",
                   f"{Who} hit its usage limit; it resets at {_time(reset)}.",
                   f"Nothing to do: it resumes at {_time(reset)} by itself. To go on sooner, "
                   "connect another model in Setup › Models.", f"{who} usage limit", detail,
                   engine=name, reset_at=reset.isoformat())


def classify(error: object, *, source_id: Optional[str] = None, engine: Optional[str] = None,
             verdict: Any = None, verify: bool = True,
             probes: Optional[Mapping[str, Probe]] = None) -> Optional[Blocker]:
    """THE ONE CLASSIFIER: the environment cause behind `error`, or None (a normal failure).

    `verdict`: a harness verdict (harness_failures.HarnessVerdict) the caller already holds.
    `verify`: confirm a network, DNS or disk cause from this host before believing it — the
    text alone can be a test that mocks a dead network. With verify=False (an explanation that
    must not do I/O) only the words decide."""
    chain = _chain(error)
    from .harness_failures import HarnessFailure

    if verdict is None:
        verdict = next((exc.verdict for exc in chain if isinstance(exc, HarnessFailure)), None)
    said = _said(error)
    if verdict is not None and getattr(verdict, "transport_text", ""):
        said = f"{said}\n{verdict.transport_text}"
    if not said.strip():
        return None
    name = _engine_of(source_id, engine or getattr(verdict, "engine", None), said)
    detail = _redacted(said)
    probes = probes if probes is not None else PROBES
    # THE ENGINE SAID IT CANNOT RUN (harness_failures): its login or its account, in the
    # CLI's own words. A sandbox or a missing binary is a setup fix, not a wait: not here.
    if verdict is not None and getattr(verdict, "kind", "") == "auth_refused":
        words = f"{getattr(verdict, 'message', '')}\n{said}"
        cause = (NOT_LOGGED_IN if _NOT_LOGGED_IN.search(words) else
                 AUTH_EXPIRED if _AUTH_EXPIRED.search(words) else AUTH_INVALID)
        return _auth_blocker(cause, name, detail)
    if verdict is not None and getattr(verdict, "kind", "") == "credit_refused":
        return (_limit_blocker(said, name, detail, strict=False)
                or _limit_blocker("credit balance is too low", name, detail, strict=False))
    # A full disk, from the operating system itself or BOSS's database.
    for exc in chain:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            return _disk_blocker(detail)
    # From here on it is words, and a test runner's words are the work's, never the host's.
    if _WORK_FAILURE.search(said):
        return None
    if _DISK.search(said):
        if verify and not _full_now(probes):
            return None
        return _disk_blocker(detail)
    lines = [ln for ln in said.splitlines() if not _NOT_THE_LOGIN.search(ln)]
    login_words = "\n".join(lines)
    #: The caller says this IS a model call's own error: it named the source, or the engine
    #: itself said it (a harness verdict). `engine` alone only names who to blame: a build's
    #: failure carries its agent's words and its app's logs too.
    named_call = bool(source_id or verdict is not None)
    if named_call or _PROVIDER_CONTEXT.search(login_words):
        for pattern, cause in ((_NOT_LOGGED_IN, NOT_LOGGED_IN), (_AUTH_EXPIRED, AUTH_EXPIRED),
                               (_AUTH_INVALID, AUTH_INVALID)):
            if pattern.search(login_words):
                return _auth_blocker(cause, name, detail)
    model_call = (named_call or bool(_PROVIDER_CONTEXT.search(said))) and len(said) < 4000
    limited = _limit_blocker(said, name, detail, strict=not model_call)
    if limited is not None:
        return limited
    def host_near(pattern: "re.Pattern[str]") -> Optional[str]:
        # The host on the line that says it failed, before any host elsewhere in the text (a
        # module path such as golang.org/x/text is not where the download went).
        hit = pattern.search(said)
        if hit is not None:
            start = said.rfind("\n", 0, hit.start()) + 1
            end = said.find("\n", hit.end())
            found = _named_host(said[start:end if end >= 0 else len(said)])
            if found:
                return found
        return _named_host(said)

    if _DNS.search(said) or any(isinstance(e, socket.gaierror) for e in chain):
        target = host_near(_DNS) or egress_host(name)
        if _LOCAL.match(target):
            return None
        if verify and probes.get(DNS, _probe_dns_entry)({"target": target}):
            return None                        # this host resolves it: not the environment
        return Blocker(DNS, f"host:{target}", f"This host can't look up {target} (DNS).",
                       "Check this host's network or DNS settings. It resumes by itself the "
                       f"moment {target} resolves.", f"DNS for {target}", detail,
                       engine=name, target=target)
    try:
        import httpx

        network_exc = any(isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)) for e in chain)
    except Exception:  # noqa: BLE001
        network_exc = False
    if _NETWORK.search(said) or network_exc:
        target = host_near(_NETWORK) or egress_host(name)
        if _LOCAL.match(target):
            return None
        if verify and probes.get(NETWORK_DOWN, _probe_network)({"target": target}):
            return None
        return Blocker(NETWORK_DOWN, "network", "No internet on this host.",
                       f"Check this host's network. It resumes by itself the moment {target} "
                       "answers.", "the network", detail, engine=name, target=target)
    if model_call and _OUTAGE.search(said) and name and name != "github":
        who = engine_label(name)
        Who = who[0].upper() + who[1:]
        return Blocker(PROVIDER_OUTAGE, f"source:{name}", f"{Who} is having an outage.",
                       "Nothing to do: BOSS tries again within a minute and resumes when it "
                       "answers.", f"{who} outage", detail, engine=name,
                       target=egress_host(name))
    return None


def _full_now(probes: Mapping[str, Probe]) -> bool:
    try:
        return not probes.get(DISK_FULL, _probe_disk)({})
    except Exception:  # noqa: BLE001
        return False


def _disk_blocker(detail: str) -> Blocker:
    return Blocker(DISK_FULL, "host", "This host is out of disk space.",
                   "Free disk in Govern › Infrastructure or run `boss doctor`. It resumes by "
                   "itself when space is back.", "disk space", detail)


def host_asleep_blocker(seconds: int, *, woke_at: Optional[datetime] = None) -> Blocker:
    woke = woke_at or _now()
    return Blocker(HOST_ASLEEP, "host", f"This host was asleep for {seconds // 60} min.",
                   "Keep the host awake while work runs; BOSS resumed by itself on wake.",
                   "the host waking", extra={"seconds": int(seconds),
                                             "since": (woke - timedelta(seconds=seconds)).isoformat()})


# ── The registry ─────────────────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        found = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def _load(connection: Any, *, lock: bool = False) -> dict[str, Any]:
    if lock:
        connection.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, '{}'::jsonb, now()) "
            "ON CONFLICT (key) DO NOTHING"), {"k": KEY})
    raw = connection.execute(text(
        "SELECT value FROM system_state WHERE key = :k" + (" FOR UPDATE" if lock else "")),
        {"k": KEY}).scalar()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    state = raw if isinstance(raw, dict) else {}
    state.setdefault("active", {})
    state.setdefault("recent", [])
    return state


def _store(connection: Any, state: Mapping[str, Any]) -> None:
    connection.execute(text(
        "UPDATE system_state SET value = CAST(:v AS JSONB), updated_at = now() WHERE key = :k"),
        {"k": KEY, "v": json.dumps(state, default=str)})


def banner(entry: Mapping[str, Any]) -> str:
    """"Waiting on Claude Code sign-in · since 13:02 UTC · Run `boss connect claude` or Setup ›
    Models › Sign in." — the one sentence every surface shows."""
    since = _parse(entry.get("since"))
    reroute = entry.get("rerouted_to")
    tail = (f"Routing to {reroute} instead." if reroute else str(entry.get("fix") or ""))
    return (f"Waiting on {entry.get('label')} · since {_time(since)} · "
            f"{str(entry.get('headline') or '').rstrip('.')}. {tail}").strip()


def raise_blocker(connection: Any, blocker: Blocker, *, project_id: Optional[str] = None,
                  what: Optional[str] = None) -> dict[str, Any]:
    """Record the blocker (once — a second step on it joins the first) and return its entry.
    One `environment.blocker_raised` event per blocker is the notification."""
    state = _load(connection, lock=True)
    now = _now()
    entry = state["active"].get(blocker.key)
    first = entry is None
    if first:
        since = now
        for old in reversed(state["recent"]):
            resolved = _parse(old.get("resolved_at"))
            if old.get("key") == blocker.key and resolved is not None \
                    and (now - resolved).total_seconds() <= REOPEN_WITHIN_SECONDS:
                since = _parse(old.get("since")) or now
                break
        entry = {**blocker.as_dict(), "since": since.isoformat(), "waiting": [],
                 "probes": 0, "next_probe_at": (now + timedelta(
                     seconds=FIRST_BACKOFF_SECONDS)).isoformat()}
    else:
        # The newest words and reset win; `since` and the backoff stay.
        entry.update({k: v for k, v in blocker.as_dict().items()
                      if k in ("detail", "reset_at", "headline", "fix") and v})
    if what and what not in entry["waiting"]:
        entry["waiting"] = (entry["waiting"] + [what])[-50:]
    if project_id and not entry.get("project_id"):
        entry["project_id"] = project_id
    state["active"][blocker.key] = entry
    _store(connection, state)
    if first:
        _emit(connection, project_id, "environment.blocker_raised", blocker.key,
              {"cause": blocker.cause, "key": blocker.key, "headline": blocker.headline,
               "fix": blocker.fix, "sentence": banner(entry), "since": entry["since"],
               "reset_at": blocker.reset_at})
    _WAKE.set()
    return dict(entry)


def active(connection: Any) -> list[dict[str, Any]]:
    """Every active blocker, with the infra hold said as the disk blocker it is."""
    try:
        state = _load(connection)
    except Exception:  # noqa: BLE001 — an older schema has no system_state
        return []
    out = [dict(e, sentence=banner(e)) for e in state["active"].values()]
    try:
        from . import work_hold

        hold = work_hold.state(connection)
        if hold.get("active") and not any(e["cause"] == DISK_FULL for e in out):
            entry = {**_disk_blocker("").as_dict(), "since": hold.get("since"),
                     "from_hold": True, "incident_id": hold.get("incident_id")}
            out.append(dict(entry, sentence=banner(entry)))
    except Exception:  # noqa: BLE001
        pass
    return out


def waiting_words(entry: Mapping[str, Any]) -> str:
    """"Waiting on Claude Code sign-in · since 13:02 UTC" — the chip's words."""
    since = _parse(entry.get("since"))
    return f"Waiting on {entry.get('label') or 'the environment'}" + (
        f" · since {_time(since)}" if since else "")


def wait_reason_for(entry: Mapping[str, Any]) -> dict[str, Any]:
    """A build's or a run's wait, in stuck_work.wait_reason's shape: every "why" line (the
    build card, Project › Work, Agents at work) draws it the same way."""
    return {"code": f"{WAIT_CODE_PREFIX}:{entry.get('cause') or 'unknown'}", "who": "boss",
            "words": waiting_words(entry),
            "detail": " ".join(x for x in (str(entry.get("headline") or ""),
                                           str(entry.get("fix") or "")) if x),
            "since": entry.get("since"), "eta_minutes": None}


def banners(connection: Any) -> list[dict[str, Any]]:
    """ONE BANNER PER BLOCKER (the Command Center), in the host-advice shape the console's
    banner already draws: {show, severity, headline, detail, action, cause, key, since,
    waiting}. A blocker that keeps ten steps waiting is one banner, not ten."""
    out = []
    for entry in active(connection):
        out.append({"show": True, "key": entry.get("key"), "cause": entry.get("cause"),
                    "severity": "critical" if entry.get("cause") in AUTH_CAUSES | {
                        DISK_FULL, MODEL_QUOTA_EXHAUSTED} else "warning",
                    "headline": waiting_words(entry),
                    "detail": str(entry.get("headline") or ""),
                    "action": str(entry.get("fix") or ""), "since": entry.get("since"),
                    "waiting": len(entry.get("waiting") or [])})
    return out


def hold_sentence(connection: Any) -> Optional[str]:
    """The infra hold, said as the disk blocker it is, for a run it keeps."""
    found = next((e for e in active(connection) if e["cause"] == DISK_FULL), None)
    return found["sentence"] if found else None


def resolve(connection: Any, key: str, *, by: str, project_id: Optional[str] = None
            ) -> dict[str, Any]:
    """The blocker cleared: wake every step, job and build parked on it, now."""
    state = _load(connection, lock=True)
    entry = state["active"].pop(key, None)
    now = _now()
    if entry is None:
        return {"resolved": False, "woken_steps": 0, "woken_jobs": 0, "woken_builds": 0}
    entry.update(resolved_at=now.isoformat(), resolved_by=by[:120])
    state["recent"] = (state["recent"] + [entry])[-KEEP_RECENT:]
    _store(connection, state)
    steps = connection.execute(text("""
        UPDATE workflow_step_runs SET run_after = now(),
               output = jsonb_set(output, '{env_blocker,resumed_at}', to_jsonb(CAST(:at AS text))),
               updated_at = now()
         WHERE status = 'ready' AND output->'env_blocker'->>'key' = :k
         RETURNING workflow_run_id"""), {"k": key, "at": now.isoformat()}).scalars().all()
    runs = sorted(set(steps))
    if runs:
        connection.execute(text(
            "UPDATE workflow_runs SET blocked_reason = :r, updated_at = now() "
            "WHERE id = ANY(:ids) AND status IN ('running', 'waiting')"),
            {"r": f"Resumed at {_time(now)}: {entry.get('label')} is back.", "ids": runs})
    jobs = connection.execute(text("""
        UPDATE jobs SET run_after = now(),
               last_error = last_error || jsonb_build_object('resumed_at', CAST(:at AS text)),
               updated_at = now()
         WHERE status IN ('queued', 'failed_retryable') AND last_error->>'code' = :code
           AND last_error->>'blocker' = :k RETURNING id"""),
        {"k": key, "code": JOB_CODE, "at": now.isoformat()}).scalars().all()
    # BUILDS go back to `running` (their job, woken above, resumes from the last completed
    # stage); "Resumed at HH:MM" goes on each build's timeline.
    builds = connection.execute(text("""
        UPDATE code_task_runs SET status = 'running',
               finalize_ctx = jsonb_set(finalize_ctx, '{waiting_on_environment,resumed_at}',
                                        to_jsonb(CAST(:at AS text))),
               updated_at = now()
         WHERE status = :waiting AND finalize_ctx->'waiting_on_environment'->>'key' = :k
         RETURNING id, project_id"""),
        {"k": key, "at": now.isoformat(), "waiting": WAITING_STATUS}).mappings().all()
    for b in builds:
        _emit(connection, b["project_id"], "code_task.resumed_from_environment", b["id"],
              {"cause": entry.get("cause"), "key": key, "since": entry.get("since"),
               "resumed_at": now.isoformat(),
               "sentence": f"Resumed at {_time(now)}: {entry.get('label')} is back."},
              entity_type="code_task_run")
    try:
        from .workflow_advancer import wake_runs_with_ready_steps

        wake_runs_with_ready_steps(connection, reason=f"{entry.get('cause')} cleared")
    except Exception:  # noqa: BLE001 — the durable sweep still finds them
        _log.debug("wake after %s did not run", key, exc_info=True)
    _emit(connection, project_id or entry.get("project_id"), "environment.blocker_resolved", key,
          {"cause": entry.get("cause"), "key": key, "since": entry.get("since"),
           "resolved_at": now.isoformat(), "by": by[:120], "woken_steps": len(steps),
           "woken_jobs": len(jobs), "sentence": f"Resumed at {_time(now)}"})
    return {"resolved": True, "woken_steps": len(steps), "woken_jobs": len(jobs),
            "woken_builds": len(builds), "resumed_at": now.isoformat()}


def poke(connection: Any = None, *, reason: str, causes: Optional[Iterable[str]] = None,
         source_id: Optional[str] = None, resolve_now: bool = False) -> list[str]:
    """Something changed that may lift a blocker: re-probe it NOW (and, with `resolve_now`,
    resolve it: the step's own next call is the probe). Never raises."""
    touched: list[str] = []
    try:
        if connection is not None:
            wanted = set(causes or CAUSES)
            state = _load(connection, lock=True)
            now = _now()
            for key, entry in list(state["active"].items()):
                if entry.get("cause") not in wanted:
                    continue
                if source_id and entry.get("engine") and not _same_source(entry["engine"], source_id):
                    continue
                touched.append(key)
                entry["next_probe_at"] = now.isoformat()
            if touched:
                _store(connection, state)
            if resolve_now:
                for key in touched:
                    resolve(connection, key, by=reason)
    except Exception:  # noqa: BLE001 — a poke is a hint; the watcher's tick still comes
        _log.debug("poke (%s) failed", reason, exc_info=True)
    _WAKE.set()
    return touched


def _same_source(engine: str, source_id: str) -> bool:
    a, b = engine_label(engine), engine_label(source_id)
    return engine == source_id or (a == b and a not in ("the model",))


# ── Parking ──────────────────────────────────────────────────────────────────────────────────

def alternative_source(connection: Any, project_id: str, blocker: Blocker) -> Optional[str]:
    """Another connected, working model this project could route to, or None."""
    if blocker.cause not in ROUTABLE_CAUSES:
        return None
    try:
        rows = connection.execute(text(
            "SELECT source_id FROM entitlement_sources WHERE project_id = :p "
            "AND connection_status = 'connected' "
            "AND COALESCE(observed_capacity->>'credential_state', 'ok') <> 'rejected' "
            "ORDER BY updated_at DESC"), {"p": project_id}).scalars().all()
    except Exception:  # noqa: BLE001
        return None
    for sid in rows:
        if blocker.engine and _same_source(blocker.engine, str(sid)):
            continue
        return engine_label(str(sid))
    return None


def _pinned(connection: Any, row: Mapping[str, Any]) -> bool:
    try:
        from .workflows import _run_spec, _step_map

        template = _step_map(_run_spec(connection, row["workflow_run_id"])).get(
            str(row["step_id"])) or {}
    except Exception:  # noqa: BLE001
        return True
    binding = template.get("binding") or {}
    return bool(binding.get("engine") or binding.get("model") or template.get("engine")
                or template.get("model"))


def park_step(connection: Any, *, project_id: str, row: Mapping[str, Any],
              blocker: Blocker) -> dict[str, Any]:
    """A leased step met a blocker: back to `ready`, its attempt handed back, its run saying
    "Waiting on …". Woken by `resolve`; claimable again after SAFETY_NET_SECONDS regardless."""
    output = row.get("output") if isinstance(row.get("output"), dict) else {}
    if isinstance(row.get("output"), str):
        try:
            output = json.loads(row["output"]) or {}
        except ValueError:
            output = {}
    earlier = (output or {}).get("env_blocker") or {}
    entry = raise_blocker(connection, blocker, project_id=project_id,
                          what=f"step:{row['id']}")
    delay = SAFETY_NET_SECONDS
    rerouted = None
    if not (earlier.get("rerouted") and earlier.get("key") == blocker.key) \
            and not _pinned(connection, row):
        rerouted = alternative_source(connection, project_id, blocker)
        if rerouted:
            delay = 1
    shown = dict(entry, rerouted_to=rerouted) if rerouted else entry
    sentence = banner(shown)
    record = {"key": blocker.key, "cause": blocker.cause, "label": blocker.label,
              "headline": blocker.headline, "fix": blocker.fix, "since": entry["since"],
              "detail": blocker.detail, "sentence": sentence, "reset_at": blocker.reset_at,
              "rerouted": bool(rerouted) or bool(earlier.get("rerouted")),
              **({"rerouted_to": rerouted} if rerouted else {})}
    if blocker.cause == MODEL_RATE_LIMITED and blocker.reset_at and not rerouted:
        reset = _parse(blocker.reset_at)
        if reset is not None:
            delay = max(1, min(SAFETY_NET_SECONDS, int((reset - _now()).total_seconds()) + 1))
    wake_at = _now() + timedelta(seconds=delay)
    waiting = {"kind": f"environment:{blocker.cause}", "reason": blocker.headline,
               "until": wake_at.isoformat(), "sentence": sentence, "blocker": blocker.key}
    updated = connection.execute(text("""
        UPDATE workflow_step_runs
           SET status = 'ready', attempt = GREATEST(attempt - 1, 0), run_after = :wake,
               lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
               output = COALESCE(output, '{}'::jsonb) || CAST(:o AS JSONB), updated_at = now()
         WHERE id = :id RETURNING *"""),
        {"id": row["id"], "wake": wake_at,
         "o": json.dumps({"env_blocker": record, "waiting": waiting})}).mappings().one()
    connection.execute(text(
        "UPDATE workflow_runs SET status = 'waiting', blocked_reason = :s, updated_at = now() "
        "WHERE id = :id AND status IN ('running', 'waiting')"),
        {"id": row["workflow_run_id"], "s": sentence[:1000]})
    _emit(connection, project_id, "workflow.step_waiting_on_environment", row["workflow_run_id"],
          {"step_id": row["step_id"], "cause": blocker.cause, "key": blocker.key,
           "sentence": sentence, "until": wake_at.isoformat(),
           **({"rerouted_to": rerouted} if rerouted else {})}, entity_type="workflow_run")
    return dict(updated)


def park_job(connection: Any, jobs: Any, row: Mapping[str, Any], blocker: Blocker
             ) -> dict[str, Any]:
    """A job met a blocker: queued again with its attempt handed back, its last_error saying
    why; woken by `resolve`."""
    entry = raise_blocker(connection, blocker, project_id=row.get("project_id"),
                          what=f"job:{row['id']}")
    wake_at = _now() + timedelta(seconds=SAFETY_NET_SECONDS)
    connection.execute(text("""
        UPDATE jobs SET status = 'queued', attempt = GREATEST(attempt - 1, 0),
               lease_owner = NULL, lease_token_hash = NULL, lease_expires_at = NULL,
               heartbeat_at = NULL, run_after = :wake, last_error = CAST(:e AS JSONB),
               updated_at = now() WHERE id = :id"""),
        {"id": row["id"], "wake": wake_at, "e": json.dumps(_job_error(entry, blocker))})
    try:
        jobs.work_orchestration.release_job_slot(
            connection, project_id=row["project_id"], job_id=row["id"],
            allocation_id=row.get("allocation_id"),
            resource_units=int(row.get("resource_units") or 1), reason=JOB_CODE)
    except Exception:  # noqa: BLE001 — the slot is reaped either way
        _log.debug("slot of job %s not released", row["id"], exc_info=True)
    _emit(connection, row.get("project_id"), "job.waiting_on_environment", row["id"],
          {"cause": blocker.cause, "key": blocker.key, "sentence": banner(entry)},
          entity_type="job")
    return {"job_id": row["id"], "status": "queued", "run_after": wake_at.isoformat(),
            "deadletter_id": None, "waiting_on": blocker.cause, "sentence": banner(entry)}


def _job_error(entry: Mapping[str, Any], blocker: Blocker) -> dict[str, Any]:
    return {"code": JOB_CODE, "deferred_reason": JOB_CODE, "blocker": blocker.key,
            "cause": blocker.cause, "message": banner(entry), "detail": blocker.detail,
            "since": entry.get("since")}


def park_build(engine: Any, jobs: Any, run_id: str, project_id: Optional[str],
               fencing_token: Optional[str], blocker: Blocker, *, stage: str = ""
               ) -> dict[str, Any]:
    """A code-task build met a blocker: its leased job goes back with no attempt spent (the
    infra hold's own path, work_hold.hand_back_run) and resumes from its last completed stage
    once `resolve` wakes it. The run is never failed, and no partial PR carries the raw error."""
    import hashlib

    out: dict[str, Any] = {"status": WAITING_STATUS, "done": False, "job_deferred": True,
                           "waiting_on": blocker.cause}
    try:
        with engine.begin() as c:
            entry = raise_blocker(c, blocker, project_id=project_id, what=f"build:{run_id}")
            sentence = banner(entry)
            out["error"] = sentence
            c.execute(text(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
                "jsonb_build_object('waiting_on_environment', CAST(:w AS jsonb)), "
                "status = CASE WHEN status IN ('running', 'repairing', 'queued') "
                "THEN :waiting ELSE status END, "
                "updated_at = now() WHERE id = :id"),
                {"id": run_id, "waiting": WAITING_STATUS, "w": json.dumps({
                    "key": blocker.key, "cause": blocker.cause, "sentence": sentence,
                    "label": blocker.label, "headline": blocker.headline, "fix": blocker.fix,
                    "since": entry["since"], "detail": blocker.detail, "stage": stage})})
            if fencing_token and hasattr(jobs, "defer_leased"):
                job = c.execute(text(
                    "SELECT id, lease_owner FROM jobs WHERE kind = 'code.task' "
                    "AND payload->>'run_id' = :r AND lease_token_hash = :h "
                    "AND status IN ('leased', 'running') LIMIT 1"),
                    {"r": run_id, "h": hashlib.sha256(fencing_token.encode()).hexdigest()},
                ).mappings().first()
                if job is not None:
                    jobs.defer_leased(c, job["lease_owner"], job["id"], fencing_token,
                                      delay_seconds=SAFETY_NET_SECONDS, reason=JOB_CODE,
                                      message=sentence)
                    c.execute(text("UPDATE jobs SET last_error = CAST(:e AS JSONB) WHERE id = :id"),
                              {"id": job["id"], "e": json.dumps(_job_error(entry, blocker))})
                    out["job_id"] = job["id"]
            _emit(c, project_id, "code_task.waiting_on_environment", run_id,
                  {"cause": blocker.cause, "key": blocker.key, "sentence": sentence,
                   "stage": stage}, entity_type="code_task_run")
    except Exception:  # noqa: BLE001 — the lease lapses and is reclaimed either way
        _log.warning("could not park build %s on %s", run_id, blocker.key, exc_info=True)
    return out


# ── The watcher ──────────────────────────────────────────────────────────────────────────────

_WAKE = threading.Event()
_THREAD: dict[str, Any] = {"thread": None}


def _backoff(probes_done: int) -> float:
    return min(MAX_BACKOFF_SECONDS, FIRST_BACKOFF_SECONDS * (2 ** max(0, probes_done)))


def tick(engine: Any, *, probes: Optional[Mapping[str, Probe]] = None,
         now: Optional[datetime] = None) -> dict[str, Any]:
    """Re-probe every due blocker; resolve those that cleared. Probes run outside any
    transaction (they may take seconds)."""
    probes = probes if probes is not None else PROBES
    now = now or _now()
    with engine.begin() as c:
        entries = list(_load(c)["active"].values())
    resolved, still = [], []
    for entry in entries:
        due = _parse(entry.get("next_probe_at"))
        if due is not None and due > now:
            continue
        try:
            cleared = bool(probes.get(entry.get("cause"), lambda e: False)(entry))
        except Exception:  # noqa: BLE001
            cleared = False
        if cleared:
            with engine.begin() as c:
                resolve(c, entry["key"], by=f"probe:{entry.get('cause')}")
            resolved.append(entry["key"])
            continue
        still.append(entry["key"])
        with engine.begin() as c:
            state = _load(c, lock=True)
            live = state["active"].get(entry["key"])
            if live is not None:
                live["probes"] = int(live.get("probes") or 0) + 1
                live["last_probe_at"] = now.isoformat()
                wait = _backoff(live["probes"])
                reset = _parse(live.get("reset_at"))
                nxt = now + timedelta(seconds=wait)
                if live.get("cause") == MODEL_RATE_LIMITED and reset is not None and reset > now:
                    nxt = reset
                live["next_probe_at"] = nxt.isoformat()
                _store(c, state)
    return {"resolved": resolved, "still_blocked": still}


def note_clock(engine: Any, *, wall_seconds: float, awake_seconds: float
               ) -> Optional[dict[str, Any]]:
    """A heartbeat: across one wait the wall clock moved `wall_seconds` while this process ran
    for `awake_seconds` (the monotonic clock, which stops while the host sleeps). A gap past
    ASLEEP_AFTER_SECONDS is the host having been asleep: said once (a host_asleep blocker raised
    and resolved at once, so it is on the record and wakes everything parked), and every other
    blocker is re-probed now: the network may have changed while it slept."""
    gap = float(wall_seconds) - float(awake_seconds)
    if gap < ASLEEP_AFTER_SECONDS:
        return None
    blocker = host_asleep_blocker(int(gap))
    with engine.begin() as c:
        raise_blocker(c, blocker)
        resolve(c, blocker.key, by="host awake")
        poke(c, reason="host woke")
    return {"slept_seconds": int(gap)}


def _loop(engine: Any) -> None:
    while True:
        wall, mono = time.time(), time.monotonic()
        _WAKE.wait(TICK_SECONDS)
        _WAKE.clear()
        try:
            note_clock(engine, wall_seconds=time.time() - wall,
                       awake_seconds=time.monotonic() - mono)
            tick(engine)
            from . import system_services

            system_services.beat(engine, "environment_blockers")
        except Exception:  # noqa: BLE001 — the watcher never dies of one bad pass
            _log.debug("environment blocker tick failed", exc_info=True)


def start(engine: Any, settings: Any = None) -> None:
    if _THREAD.get("thread") is not None:
        return
    thread = threading.Thread(target=_loop, args=(engine,), name="boss-env-blockers", daemon=True)
    _THREAD["thread"] = thread
    thread.start()
    try:
        from . import system_services

        system_services.register(engine, "environment_blockers")
    except Exception:  # noqa: BLE001
        pass


def _emit(connection: Any, project_id: Optional[str], event_type: str, entity_id: str,
          data: dict[str, Any], *, entity_type: str = "environment_blocker") -> None:
    try:
        from .core import emit_event

        pid = project_id or connection.execute(text(
            "SELECT id FROM projects ORDER BY created_at LIMIT 1")).scalar()
        if pid:
            emit_event(connection, pid, event_type, "boss", entity_type, str(entity_id), data)
    except Exception:  # noqa: BLE001 — an event is a note, never a reason to fail the park
        _log.debug("event %s not emitted", event_type, exc_info=True)


__all__ = ["WAITING_STATUS", "WAIT_CODE_PREFIX", "banners", "wait_reason_for", "waiting_words",
           "AUTH_CAUSES", "Blocker", "CAUSES", "CREDENTIAL_CAUSES", "JOB_CODE", "KEY", "PROBES",
           "active", "alternative_source", "banner", "classify", "disk_ok", "engine_label",
           "hold_sentence", "host_asleep_blocker", "note_clock", "park_build", "park_job",
           "park_step", "poke", "raise_blocker", "resolve", "start", "tick"]
