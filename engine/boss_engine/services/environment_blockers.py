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
  * an unpinned step with another connected model tries ONCE more at once, so routing (which
    holds the pins and data restrictions) may take it elsewhere; nothing claims which model.
  * `park_refusal`: never forever. A park right after a probe found the cause healthy is not
    the environment; past MAX_PARKS unexplained parks or MAX_PARK_HOURS, the work fails, saying
    "Waited N times for <cause>; …".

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
from urllib.parse import urlsplit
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
#: The sealed sandbox the Acceptance Agent's commands need is not there (acceptance.session
#: fence_problem): never run unfenced; wait, say the fix, resume when it is there.
SANDBOX_ISOLATION = "sandbox_isolation"
#: The project has nowhere for a deploy step to ship to in its environment (no production config
#: target, say): checked BEFORE the step's approval card (deploy_target_preflight), so nobody is
#: asked to approve a deploy that cannot run. Cleared by a person adding the target.
NO_DEPLOY_TARGET = "no_deploy_target"

CAUSES = (NETWORK_DOWN, DNS, MODEL_RATE_LIMITED, MODEL_QUOTA_EXHAUSTED, AUTH_EXPIRED,
          AUTH_INVALID, NOT_LOGGED_IN, HOST_ASLEEP, DISK_FULL, PROVIDER_OUTAGE, SANDBOX_ISOLATION,
          NO_DEPLOY_TARGET)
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


def readings_host() -> str:
    """The host the background readings probe for network and DNS; "" for none.

    BOSS_EGRESS_PROBE_HOST names it ("off" or "none": no probe). Otherwise the install's own Git
    host (BOSS_GITHUB_API_URL, BOSS_GITLAB_BASE_URL) when it has one: that is what its builds
    reach. Otherwise api.github.com, UNLESS the fence admits only the hosts the install lists
    (BOSS_EGRESS_CONNECT_DEFAULTS=off, the air-gapped setting): then no public host is probed,
    because the install reaches none. An air-gapped install probed api.github.com every 10 s
    (deploy-e2e, 2027-01-01)."""
    named = (os.environ.get("BOSS_EGRESS_PROBE_HOST") or "").strip()
    if named:
        return "" if named.lower() in ("off", "none", "0") else named
    for key in ("BOSS_GITHUB_API_URL", "BOSS_GITLAB_BASE_URL"):
        value = (os.environ.get(key) or "").strip()
        if value:
            host = urlsplit(value if "://" in value else f"https://{value}").hostname
            if host:
                return host
    if (os.environ.get("BOSS_EGRESS_CONNECT_DEFAULTS") or "").strip().lower() in ("off", "0", "false"):
        return ""
    return DEFAULT_EGRESS_HOST


def egress_host(name: Optional[str] = None) -> str:
    return _PROVIDER_HOSTS.get(str(name or "")) or readings_host() or DEFAULT_EGRESS_HOST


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
            return False                      # the CLI says not ready: no test turn
        # AT MOST ONE TEST TURN PER BLOCKER PER AUTH_TURN_EVERY_SECONDS, for the whole install
        # (shared_state, BOSSAPP-1641): the watcher's lock can move between API processes.
        from .. import shared_state

        key = str(entry.get("key") or name)
        if not shared_state.turn(_LAST_TURN_KEY + key, AUTH_TURN_EVERY_SECONDS):
            return False
        from .setup_service import prove_coding_agent

        return bool(prove_coding_agent(settings, cli, timeout=45).get("ok"))
    except Exception:  # noqa: BLE001 — a probe that could not run proves nothing
        _log.debug("auth probe for %s did not run", name, exc_info=True)
        return False


def _probe_sandbox(entry: Mapping[str, Any]) -> bool:
    """The sealed sandbox is there again: the Acceptance Agent's own check (it runs in this
    process's container, the API's)."""
    try:
        from ..config import get_settings
        from .acceptance.session import fence_problem

        return fence_problem(get_settings()) is None
    except Exception:  # noqa: BLE001 — a probe that could not run proves nothing
        return False


def sandbox_blocker(detail: str) -> Blocker:
    """"Waiting on sandbox isolation · since 10:02 UTC · The Acceptance Agent's sealed sandbox
    is not available on this host. …" — never a run of its commands without it."""
    return Blocker(SANDBOX_ISOLATION, "host",
                   "The Acceptance Agent's sealed sandbox is not available on this host.",
                   "Fix: start BOSS's api service with its sandbox (the installer's compose runs it "
                   "as root with NET_ADMIN, then as boss); `boss doctor` names what is missing. "
                   "Acceptance resumes by itself when it is there.",
                   "sandbox isolation", _redacted(detail))


def _probe_target(entry: Mapping[str, Any]) -> bool:
    """The deploy target the entry names exists now (deploy_target_preflight.still_missing),
    read on the engine the watcher's tick runs on."""
    engine = _TICK_ENGINE.get("engine")
    if engine is None:
        return False
    try:
        from .deploy_target_preflight import still_missing

        with engine.begin() as c:
            return not still_missing(c, entry)
    except Exception:  # noqa: BLE001 — a probe that could not run proves nothing
        return False


#: The engine the current `tick` runs on, for a probe that reads the database (_probe_target).
_TICK_ENGINE: dict[str, Any] = {}

#: A login's test turn, at most once per blocker in this long.
AUTH_TURN_EVERY_SECONDS = 600
_LAST_TURN_KEY = "environment_blockers.auth_turn:"

PROBES: dict[str, Probe] = {
    NETWORK_DOWN: _probe_network, DNS: _probe_dns_entry, DISK_FULL: _probe_disk,
    MODEL_RATE_LIMITED: _probe_rate, MODEL_QUOTA_EXHAUSTED: _probe_quota,
    PROVIDER_OUTAGE: _probe_outage, NOT_LOGGED_IN: _probe_auth, AUTH_EXPIRED: _probe_auth,
    AUTH_INVALID: _probe_auth, HOST_ASLEEP: lambda entry: True,
    SANDBOX_ISOLATION: _probe_sandbox, NO_DEPLOY_TARGET: _probe_target,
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


class ModelCallFailed(RuntimeError):
    """A failure of BOSS's OWN model, engine or harness call, carrying the source it called.
    The only kind of failure (with a harness verdict and an exception from a model adapter) whose
    login, limit, quota or outage words are believed (`classify`)."""

    def __init__(self, message: str, *, source_id: Optional[str] = None):
        super().__init__(message)
        self.boss_source_id = source_id


#: Where BOSS's own model, engine and harness calls raise from. An exception whose class lives
#: in one of these is BOSS's call failing; the same words in a step's, an app's, a test's, a
#: deploy's or a preview's output are that output, never BOSS's environment.
_BOSS_CALL_MODULES = tuple(f"boss_engine.services.{m}" for m in (
    "claude_cli_adapter", "codex_cli_adapter", "openai_adapter", "aws_bedrock_adapter",
    "azure_adapter", "model_gateway", "streaming_model_gateway", "model_routing", "model_router",
    "cli_harness", "agent_sdk_engine", "code_agent", "codex_code_agent", "acp_code_agent",
    "chat_adapters", "claude_login", "codex_login", "harness_failures")) + ("anthropic.", "openai.")


def _boss_call(chain: list[BaseException]) -> Optional[str]:
    """"" (unnamed) or the source id when `chain` holds BOSS's own model/engine call failing;
    None when it does not."""
    for exc in chain:
        sid = getattr(exc, "boss_source_id", None)
        if isinstance(exc, ModelCallFailed) or sid:
            return str(sid or "")
        module = type(exc).__module__ or ""
        if module.startswith(_BOSS_CALL_MODULES) or module in ("anthropic", "openai"):
            return ""
    return None


#: confirm(cause, target) → True: confirmed down right now; False: healthy; None: unknown.
Confirm = Callable[[str, str], Optional[bool]]


def _confirm_live(probes: Mapping[str, Probe]) -> Confirm:
    def confirm(cause: str, target: str) -> Optional[bool]:
        probe = probes.get(cause)
        if probe is None:
            return None
        try:
            return not probe({"target": target})
        except Exception:  # noqa: BLE001
            return None
    return confirm


def classify(error: object, *, source_id: Optional[str] = None, engine: Optional[str] = None,
             verdict: Any = None, verify: bool = True,
             probes: Optional[Mapping[str, Probe]] = None, connection: Any = None,
             boss_call: Optional[bool] = None) -> Optional[Blocker]:
    """THE ONE CLASSIFIER: the environment cause behind `error`, or None (a normal failure).

    TWO RULES keep the work's own failures out (review of #440):
      * a LOGIN, LIMIT, QUOTA or OUTAGE is believed only from BOSS's own model, engine or harness
        call: a `source_id` from the caller, a harness `verdict`, or an exception raised by a
        model adapter (`_boss_call`). "verify failed: app log: model client error: Not logged
        in" is the app's output, whatever it says;
      * a NETWORK, DNS or DISK cause is believed only when BOSS confirms it right now: with
        `probes`, by probing; with a `connection` (a caller inside a transaction), from the
        watcher's latest readings, with no I/O (`readings_confirm`); otherwise by probing.
    `verify=False` (an explanation that must do no I/O): only BOSS's own call's words count."""
    chain = _chain(error)
    from .harness_failures import HarnessFailure

    if verdict is None:
        verdict = next((exc.verdict for exc in chain if isinstance(exc, HarnessFailure)), None)
    said = _said(error)
    if verdict is not None and getattr(verdict, "transport_text", ""):
        said = f"{said}\n{verdict.transport_text}"
    if not said.strip():
        return None
    called = _boss_call(chain)
    source_id = source_id or (called or None)
    if boss_call is None:
        boss_call = bool(source_id) or verdict is not None or called is not None
    name = _engine_of(source_id, engine or getattr(verdict, "engine", None), said)
    detail = _redacted(said)
    if not verify:
        def confirm(cause: str, target: str) -> Optional[bool]:
            return True if boss_call else None
    elif probes is not None:
        confirm = _confirm_live(probes)
    elif connection is not None:
        confirm = readings_confirm(connection)
    else:
        confirm = _confirm_live(PROBES)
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
    disk_os = any(isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
                  for exc in chain)
    # From here on it is words, and a test runner's words are the work's, never the host's.
    if not disk_os and _WORK_FAILURE.search(said):
        return None
    if disk_os or _DISK.search(said):
        return _disk_blocker(detail) if confirm(DISK_FULL, "host") is True else None
    if boss_call:
        lines = [ln for ln in said.splitlines() if not _NOT_THE_LOGIN.search(ln)]
        login_words = "\n".join(lines)
        for pattern, cause in ((_NOT_LOGGED_IN, NOT_LOGGED_IN), (_AUTH_EXPIRED, AUTH_EXPIRED),
                               (_AUTH_INVALID, AUTH_INVALID)):
            if pattern.search(login_words):
                return _auth_blocker(cause, name, detail)
        limited = _limit_blocker(said, name, detail, strict=len(said) >= 4000)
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
        if _LOCAL.match(target) or confirm(DNS, target) is not True:
            return None                        # not confirmed from BOSS: not the environment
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
        if _LOCAL.match(target) or confirm(NETWORK_DOWN, target) is not True:
            return None
        return Blocker(NETWORK_DOWN, "network", "No internet on this host.",
                       f"Check this host's network. It resumes by itself the moment {target} "
                       "answers.", "the network", detail, engine=name, target=target)
    if boss_call and len(said) < 4000 and _OUTAGE.search(said) and name and name != "github":
        who = engine_label(name)
        Who = who[0].upper() + who[1:]
        return Blocker(PROVIDER_OUTAGE, f"source:{name}", f"{Who} is having an outage.",
                       "Nothing to do: BOSS tries again within a minute and resumes when it "
                       "answers.", f"{who} outage", detail, engine=name,
                       target=egress_host(name))
    return None


# ── Readings: what the watcher last saw, for a caller inside a transaction (no I/O there) ──

READINGS_KEY = "environment_readings"
#: A reading older than this confirms nothing.
READING_FRESH_SECONDS = 30
#: The watcher re-reads at least this often while nothing is blocked.
READINGS_EVERY_SECONDS = 10


def readings_confirm(connection: Any) -> Confirm:
    """confirm() from the watcher's latest readings: network and DNS to the egress host, free
    disk. Unknown (None) when they are stale or missing: then nothing is believed."""
    try:
        raw = connection.execute(text("SELECT value FROM system_state WHERE key = :k"),
                                 {"k": READINGS_KEY}).scalar()
    except Exception:  # noqa: BLE001
        raw = None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    readings = raw if isinstance(raw, dict) else {}
    now = _now()

    def confirm(cause: str, target: str) -> Optional[bool]:
        got = readings.get(cause)
        if not isinstance(got, dict):
            return None
        at = _parse(got.get("at"))
        if at is None or (now - at).total_seconds() > READING_FRESH_SECONDS:
            return None
        return not bool(got.get("ok"))
    return confirm


def refresh_readings(engine: Any, probes: Optional[Mapping[str, Probe]] = None) -> dict[str, Any]:
    """Probe the egress host's network and DNS and the free disk (outside any transaction), then
    store the readings for `readings_confirm`."""
    probes = probes if probes is not None else PROBES
    host = readings_host()
    out: dict[str, Any] = {}
    # No host to probe (an install that reaches no public host): no network or DNS reading, so
    # readings_confirm believes nothing about them; the disk is still read.
    checks = ((NETWORK_DOWN, {"target": host}), (DNS, {"target": host})) if host else ()
    for cause, entry in (*checks, (DISK_FULL, {})):
        try:
            ok = bool(probes[cause](entry))
        except Exception:  # noqa: BLE001
            continue
        out[cause] = {"ok": ok, "at": _now().isoformat(), "target": entry.get("target")}
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, CAST(:v AS JSONB), now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"),
            {"k": READINGS_KEY, "v": json.dumps(out)})
    return out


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
    state.setdefault(SUSPECTED, {})
    return state


def _store(connection: Any, state: Mapping[str, Any]) -> None:
    connection.execute(text(
        "UPDATE system_state SET value = CAST(:v AS JSONB), updated_at = now() WHERE key = :k"),
        {"k": KEY, "v": json.dumps(state, default=str)})


def banner(entry: Mapping[str, Any]) -> str:
    """"Waiting on Claude Code sign-in · since 13:02 UTC · Run `boss connect claude` or Setup ›
    Models › Sign in." — the one sentence every surface shows."""
    since = _parse(entry.get("since"))
    tail = str(entry.get("fix") or "")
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
                        DISK_FULL, MODEL_QUOTA_EXHAUSTED, NO_DEPLOY_TARGET} else "warning",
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
    entry.update(resolved_at=now.isoformat(), resolved_by=by[:120],
                 observed_down=int(entry.get("probes") or 0) > 0)
    state["recent"] = (state["recent"] + [entry])[-KEEP_RECENT:]
    _store(connection, state)
    # The parked steps are found and stamped in Python: run data encryption seals the step
    # output, so an in-SQL key read or jsonb_set would match or merge ciphertext (design §5).
    steps: list[str] = []
    for step_id, run_id, raw, seen_at in connection.execute(text(
            "SELECT id, workflow_run_id, output, updated_at FROM workflow_step_runs "
            "WHERE status = 'ready'")).all():
        output = json.loads(raw) if isinstance(raw, str) else raw
        blocker = output.get("env_blocker") if isinstance(output, dict) else None
        if not isinstance(blocker, dict) or blocker.get("key") != key:
            continue
        output = {**output, "env_blocker": {**blocker, "resumed_at": now.isoformat()}}
        # Only the row as read: a step another pass moved meanwhile is no longer parked here.
        if connection.execute(text(
                "UPDATE workflow_step_runs SET run_after = now(), output = CAST(:o AS JSONB), "
                "updated_at = now() WHERE id = :i AND status = 'ready' "
                "AND updated_at IS NOT DISTINCT FROM :u"),
                {"o": json.dumps(output, default=str), "i": step_id, "u": seen_at}).rowcount:
            steps.append(run_id)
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


# ── A lost login is confirmed, never taken from one look ─────────────────────────────────────
#
# VIDEO 2, LAPTOP RUN 4 (2026-12-03 01:19 UTC): "Claude Code subscription login stopped working —
# sign in again?" was raised 17 s after the worker started, by the keep-alive's first look — and
# every hour before it, on every look, while builds ran on the subscription (01:27, 01:35) and
# BOSS's own proof answered OK 6 s after the card. One look of a CLI's status is not a lost login.
#
# THE RULE: a look that says "signed out" makes a SUSPICION here (the registry's `suspected`),
# never a card. The watcher (`tick`) looks again with BOSS's own check after
# LOGIN_CONFIRM_GAP_SECONDS; only a second "signed out" that far from the first CONFIRMS it
# (`suspect_login_loss` returns True and the caller raises the card). No look counts in the first
# STARTUP_GRACE_SECONDS of this process: a CLI or credential not ready yet just after a container
# start is not a lost login. Any look, proof or model call on that login that works clears the
# suspicion (`clear_login_suspicion`), and the card itself is withdrawn the moment a call on the
# login succeeds (cleared_causes.on_login_worked).

#: The registry's key for suspected login losses: {key: {project_id, source_id, provider, looks,
#: next_check_at, detail}}.
SUSPECTED = "suspected_logins"
#: Two "signed out" looks at least this far apart confirm a lost login.
LOGIN_CONFIRM_GAP_SECONDS = 180
#: No look counts this soon after this process started.
STARTUP_GRACE_SECONDS = 300
#: How long a suspicion nobody looks at again is kept.
SUSPICION_TTL_SECONDS = 6 * 3600
_PROCESS_STARTED = time.monotonic()


def process_uptime() -> float:
    """Seconds since this process started: the process's own start time where the platform says
    it (/proc), else since this module was imported."""
    try:
        with open(f"/proc/{os.getpid()}/stat", "rb") as fh:
            ticks = int(fh.read().rsplit(b")", 1)[1].split()[19])
        with open("/proc/uptime", "rb") as fh:
            boot_up = float(fh.read().split()[0])
        return max(0.0, boot_up - ticks / os.sysconf("SC_CLK_TCK"))
    except Exception:  # noqa: BLE001 — not Linux: this module's import time
        return time.monotonic() - _PROCESS_STARTED


def _suspicion_key(project_id: str, source_id: str) -> str:
    return f"login:{project_id}:{source_id}"


def suspect_login_loss(connection: Any, *, project_id: str, source_id: str, provider: str,
                       detail: str = "", now: Optional[datetime] = None,
                       uptime: Optional[float] = None) -> bool:
    """One look said this login is signed out. True when this look CONFIRMS it (a second look at
    least LOGIN_CONFIRM_GAP_SECONDS after the first, both past the start-up grace): the caller
    then raises the card. False: suspected, and the watcher looks again."""
    now = now or _now()
    up = process_uptime() if uptime is None else float(uptime)
    state = _load(connection, lock=True)
    table = state[SUSPECTED]
    key = _suspicion_key(project_id, source_id)
    entry = dict(table.get(key) or {"project_id": project_id, "source_id": source_id,
                                    "provider": provider, "looks": []})
    entry["detail"] = _redacted(detail, 240) if detail else entry.get("detail", "")
    confirmed = False
    if up < STARTUP_GRACE_SECONDS:
        # Too soon after start to count: looked at again once the grace is over.
        entry["next_check_at"] = (now + timedelta(seconds=STARTUP_GRACE_SECONDS - up
                                                  + 1)).isoformat()
        entry.setdefault("ignored_at_start", now.isoformat())
    else:
        looks = [x for x in entry.get("looks") or [] if _parse(x)] + [now.isoformat()]
        first = _parse(looks[0]) or now
        if (now - first).total_seconds() >= LOGIN_CONFIRM_GAP_SECONDS:
            confirmed = True
        else:
            entry["looks"] = looks[-5:]
            entry["next_check_at"] = (first + timedelta(
                seconds=LOGIN_CONFIRM_GAP_SECONDS + 1)).isoformat()
    first_seen = key not in table
    if confirmed:
        table.pop(key, None)
    else:
        table[key] = entry
    _store(connection, state)
    if confirmed:
        _emit(connection, project_id, "environment.login_loss_confirmed", source_id,
              {"source_id": source_id, "provider": provider,
               "looks": (entry.get("looks") or []) + [now.isoformat()],
               "gap_seconds": LOGIN_CONFIRM_GAP_SECONDS})
    elif first_seen:
        _emit(connection, project_id, "environment.login_loss_suspected", source_id,
              {"source_id": source_id, "provider": provider,
               "next_check_at": entry.get("next_check_at"),
               "at_start": up < STARTUP_GRACE_SECONDS})
    _WAKE.set()
    return confirmed


def clear_login_suspicion(connection: Any, *, source_id: str, project_id: Optional[str] = None,
                          by: str = "") -> int:
    """A look, proof or model call on this login worked: its suspicions go (every project's,
    when `project_id` is None — a subscription login is the install's). Never raises."""
    def _mine(table: Mapping[str, Any]) -> list[str]:
        return [k for k, e in table.items() if e.get("source_id") == source_id
                and (project_id is None or e.get("project_id") == project_id)]

    try:
        # Read first, lock only when there is something to clear: this runs on every
        # successful subscription call (cleared_causes.on_login_worked).
        if not _mine(_load(connection)[SUSPECTED]):
            return 0
        state = _load(connection, lock=True)
        table = state[SUSPECTED]
        gone = _mine(table)
        if not gone:
            return 0
        for k in gone:
            entry = table.pop(k)
            _emit(connection, entry.get("project_id"), "environment.login_loss_cleared",
                  source_id, {"source_id": source_id, "by": by[:120]})
        _store(connection, state)
        return len(gone)
    except Exception:  # noqa: BLE001 — a suspicion left is looked at again and cleared then
        _log.debug("login suspicion of %s not cleared", source_id, exc_info=True)
        return 0


def login_suspicions(connection: Any) -> list[dict[str, Any]]:
    try:
        return [dict(e, key=k) for k, e in _load(connection)[SUSPECTED].items()]
    except Exception:  # noqa: BLE001
        return []


def _recheck_logins(engine: Any, now: datetime) -> list[str]:
    """The watcher's second look at each suspected login that is due (outside any transaction:
    the look runs a CLI). The look itself, and the card on a confirmation, are the keep-alive's
    (subscription_keepalive.recheck): the one check BOSS has for a login."""
    with engine.begin() as c:
        entries = login_suspicions(c)
    looked = []
    for entry in entries:
        due = _parse(entry.get("next_check_at"))
        if due is not None and due > now:
            continue
        seen = _parse((entry.get("looks") or [None])[-1]) or _parse(entry.get("ignored_at_start"))
        if seen is not None and (now - seen).total_seconds() > SUSPICION_TTL_SECONDS:
            with engine.begin() as c:
                clear_login_suspicion(c, source_id=str(entry.get("source_id")),
                                      project_id=entry.get("project_id"), by="expired")
            continue
        with engine.begin() as c:
            # A look that cannot tell (a CLI missing, a timeout) is tried again in a minute,
            # never on every tick.
            state = _load(c, lock=True)
            live = state[SUSPECTED].get(str(entry.get("key")))
            if live is not None:
                live["next_check_at"] = (now + timedelta(seconds=60)).isoformat()
                _store(c, state)
        try:
            from . import subscription_keepalive

            subscription_keepalive.recheck(engine, entry)
        except Exception:  # noqa: BLE001 — looked at again on a later tick
            _log.debug("login recheck of %s failed", entry.get("key"), exc_info=True)
        looked.append(str(entry.get("key")))
    return looked


# ── Parking ──────────────────────────────────────────────────────────────────────────────────

#: A step, job or build parks at most this many times on blockers that were never seen down
#: and then up again; then it fails, saying so (review of #440: no parking forever).
MAX_PARKS = int(os.environ.get("BOSS_ENV_BLOCKER_MAX_PARKS", "5") or 5)
#: … and never longer than this in all (hours).
MAX_PARK_HOURS = float(os.environ.get("BOSS_ENV_BLOCKER_MAX_HOURS", "6") or 6)
#: Failing again the same way this soon after a probe found the cause healthy is not the
#: environment: it fails as itself.
REFAIL_WINDOW_SECONDS = 120


def _last_resolution(connection: Any, key: str) -> Optional[dict[str, Any]]:
    try:
        recent = _load(connection)["recent"]
    except Exception:  # noqa: BLE001
        return None
    return next((r for r in reversed(recent) if r.get("key") == key), None)


def park_refusal(connection: Any, blocker: Blocker, prior: Optional[Mapping[str, Any]]
                 ) -> tuple[Optional[str], dict[str, Any]]:
    """Whether this park is allowed: (None, counts) to park, or (the failure sentence, counts).

    * Failing again the same way within REFAIL_WINDOW_SECONDS of a PROBE finding the cause
      healthy is not the environment (a sandbox with no egress while the host has it): fail.
    * A park counts unless the blocker was seen down and then up since the last one (a real
      outage that came back); after MAX_PARKS counted parks, or MAX_PARK_HOURS in all: fail,
      "Waited N times for <cause>; <reason>"."""
    now = _now()
    # THE COUNT AND THE CLOCK SPAN CAUSES (review of #440): alternating network → login →
    # network must not restart them. Only the "seen down, then up" explanation and the
    # failed-again-right-after-a-healthy-probe rule are per cause.
    earlier = dict(prior) if prior and prior.get("key") else {}
    same = earlier if earlier.get("key") == blocker.key else {}
    parks = int(earlier.get("parks") or 0)
    first = _parse(earlier.get("first_parked_at")) or now
    last = _last_resolution(connection, blocker.key)
    if last is not None:
        resolved = _parse(last.get("resolved_at"))
        by_probe = str(last.get("resolved_by") or "").startswith("probe:")
        recent = resolved is not None and (now - resolved).total_seconds() <= REFAIL_WINDOW_SECONDS
        if same and by_probe and recent and blocker.cause != MODEL_RATE_LIMITED:
            return (f"Not the environment: BOSS found {blocker.label} healthy at "
                    f"{_time(resolved)} and this failed again the same way.",
                    {"parks": parks, "first_parked_at": first.isoformat()})
        # EXPLAINED: the watcher's own probe saw it down and then up (a real outage that came
        # back). A wake by a poke (a credential stored) proves nothing: that park counts.
        explained = same and by_probe and last.get("observed_down") and resolved is not None \
            and _parse(same.get("parked_at")) is not None and resolved >= _parse(same["parked_at"])
    else:
        explained = False
    if not explained:
        parks += 1
    counts = {"parks": parks, "first_parked_at": first.isoformat(), "parked_at": now.isoformat()}
    hours = (now - first).total_seconds() / 3600
    if parks > MAX_PARKS or hours >= MAX_PARK_HOURS:
        waited = (f"Waited {parks - 1} times" if parks > MAX_PARKS
                  else f"Waited {hours:.1f} h")
        return (f"{waited} for {blocker.label}; {blocker.headline.rstrip('.')}. It did not "
                "clear, so this stopped here. " + blocker.fix, counts)
    return None, counts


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


def _another_connected(connection: Any, project_id: str, blocker: Blocker) -> bool:
    """Is another connected, working model there for routing to consider? Says nothing about
    WHICH one it would pick (pins and data restrictions are the router's), so nobody claims one."""
    if blocker.cause not in ROUTABLE_CAUSES:
        return False
    try:
        rows = connection.execute(text(
            "SELECT source_id FROM entitlement_sources WHERE project_id = :p "
            "AND connection_status = 'connected' "
            "AND COALESCE(observed_capacity->>'credential_state', 'ok') <> 'rejected'"),
            {"p": project_id}).scalars().all()
    except Exception:  # noqa: BLE001
        return False
    return any(not (blocker.engine and _same_source(blocker.engine, str(sid))) for sid in rows)


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def park_step(connection: Any, *, project_id: str, row: Mapping[str, Any],
              blocker: Blocker) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """A leased step met a blocker: back to `ready`, its attempt handed back, its run saying
    "Waiting on …". Woken by `resolve`; claimable again after SAFETY_NET_SECONDS regardless.
    Returns (the step, None), or (None, the failure sentence) when the park is refused
    (`park_refusal`): the caller fails the step with it."""
    earlier = _json_dict(_json_dict(row.get("output")).get("env_blocker"))
    refused, counts = park_refusal(connection, blocker, earlier)
    if refused:
        return None, refused
    entry = raise_blocker(connection, blocker, project_id=project_id,
                          what=f"step:{row['id']}")
    delay = SAFETY_NET_SECONDS
    # ANOTHER MODEL MAY TAKE IT: an unpinned step tries once more at once, and routing (which
    # holds the pins and the data restrictions) decides where. Nothing claims which model.
    retry_now = (not (earlier.get("retried_now") and earlier.get("key") == blocker.key)
                 and not _pinned(connection, row) and _another_connected(connection, project_id, blocker))
    if retry_now:
        delay = 1
    sentence = banner(entry)
    if retry_now:
        sentence = (f"{sentence} Trying once more now in case routing can use another "
                    "connected model; if it can't, this waits here.")
    record = {"key": blocker.key, "cause": blocker.cause, "label": blocker.label,
              "headline": blocker.headline, "fix": blocker.fix, "since": entry["since"],
              "detail": blocker.detail, "sentence": sentence, "reset_at": blocker.reset_at,
              "retried_now": bool(retry_now) or bool(earlier.get("retried_now")), **counts}
    if blocker.cause == MODEL_RATE_LIMITED and blocker.reset_at and not retry_now:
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
           "sentence": sentence, "until": wake_at.isoformat(), "parks": counts["parks"]},
          entity_type="workflow_run")
    return dict(updated), None


def park_job(connection: Any, jobs: Any, row: Mapping[str, Any], blocker: Blocker,
             prior: Optional[Mapping[str, Any]] = None) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """A job met a blocker: queued again with its attempt handed back, its last_error saying
    why; woken by `resolve`. (None, sentence) when the park is refused."""
    refused, counts = park_refusal(connection, blocker, _job_prior(prior))
    if refused:
        return None, refused
    entry = raise_blocker(connection, blocker, project_id=row.get("project_id"),
                          what=f"job:{row['id']}")
    wake_at = _now() + timedelta(seconds=SAFETY_NET_SECONDS)
    connection.execute(text("""
        UPDATE jobs SET status = 'queued', attempt = GREATEST(attempt - 1, 0),
               lease_owner = NULL, lease_token_hash = NULL, lease_expires_at = NULL,
               heartbeat_at = NULL, run_after = :wake, last_error = CAST(:e AS JSONB),
               updated_at = now() WHERE id = :id"""),
        {"id": row["id"], "wake": wake_at, "e": json.dumps(_job_error(entry, blocker, counts))})
    try:
        jobs.work_orchestration.release_job_slot(
            connection, project_id=row["project_id"], job_id=row["id"],
            allocation_id=row.get("allocation_id"),
            resource_units=int(row.get("resource_units") or 1), reason=JOB_CODE)
    except Exception:  # noqa: BLE001 — the slot is reaped either way
        _log.debug("slot of job %s not released", row["id"], exc_info=True)
    _emit(connection, row.get("project_id"), "job.waiting_on_environment", row["id"],
          {"cause": blocker.cause, "key": blocker.key, "sentence": banner(entry),
           "parks": counts["parks"]}, entity_type="job")
    return ({"job_id": row["id"], "status": "queued", "run_after": wake_at.isoformat(),
             "deadletter_id": None, "waiting_on": blocker.cause, "sentence": banner(entry)}, None)


def _job_prior(last_error: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    err = _json_dict(last_error)
    if err.get("code") != JOB_CODE:
        return {}
    return {"key": err.get("blocker"), "parks": err.get("parks"),
            "first_parked_at": err.get("first_parked_at"), "parked_at": err.get("parked_at")}


def _job_error(entry: Mapping[str, Any], blocker: Blocker,
               counts: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    return {"code": JOB_CODE, "deferred_reason": JOB_CODE, "blocker": blocker.key,
            "cause": blocker.cause, "message": banner(entry), "detail": blocker.detail,
            "since": entry.get("since"), **dict(counts or {})}


def park_build(engine: Any, jobs: Any, run_id: str, project_id: Optional[str],
               fencing_token: Optional[str], blocker: Blocker, *, stage: str = ""
               ) -> Optional[dict[str, Any]]:
    """A code-task build met a blocker: its leased job goes back with no attempt spent (the
    infra hold's own path, work_hold.hand_back_run) and resumes from its last completed stage
    once `resolve` wakes it. The run is never failed for it, and no partial PR carries the raw
    error. None when the park is refused (`park_refusal`): `out["refused"]` is not set; the
    caller fails the build with `refusal_of_build(run_id)`."""
    import hashlib

    out: dict[str, Any] = {"status": WAITING_STATUS, "done": False, "job_deferred": True,
                           "waiting_on": blocker.cause}
    try:
        with engine.begin() as c:
            fctx = _json_dict(c.execute(text("SELECT finalize_ctx FROM code_task_runs WHERE id = :id"),
                                        {"id": run_id}).scalar())
            refused, counts = park_refusal(c, blocker, _json_dict(fctx.get("waiting_on_environment")))
            if refused:
                _REFUSED[run_id] = refused
                return None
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
                    "since": entry["since"], "detail": blocker.detail, "stage": stage,
                    **counts})})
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
                              {"id": job["id"], "e": json.dumps(_job_error(entry, blocker, counts))})
                    out["job_id"] = job["id"]
            _emit(c, project_id, "code_task.waiting_on_environment", run_id,
                  {"cause": blocker.cause, "key": blocker.key, "sentence": sentence,
                   "stage": stage, "parks": counts["parks"]}, entity_type="code_task_run")
    except Exception:  # noqa: BLE001 — the lease lapses and is reclaimed either way
        _log.warning("could not park build %s on %s", run_id, blocker.key, exc_info=True)
    return out


#: A build whose park was refused: the sentence it fails with (read once by the caller).
_REFUSED: dict[str, str] = {}


def refusal_of_build(run_id: str) -> Optional[str]:
    return _REFUSED.pop(run_id, None)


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
    _TICK_ENGINE["engine"] = engine
    with engine.begin() as c:
        entries = list(_load(c)["active"].values())
        _readings_at = c.execute(text("SELECT updated_at FROM system_state WHERE key = :k"),
                                 {"k": READINGS_KEY}).scalar()
    # THE READINGS a caller inside a transaction confirms network/DNS/disk from: every tick
    # while something is blocked, else every READINGS_EVERY_SECONDS.
    stale = _readings_at is None or (now - _parse(_readings_at)).total_seconds() >= READINGS_EVERY_SECONDS
    if entries or stale:
        try:
            refresh_readings(engine, probes)
        except Exception:  # noqa: BLE001
            _log.debug("readings not refreshed", exc_info=True)
    _unstick_orphans(engine)
    try:
        _recheck_logins(engine, now)
    except Exception:  # noqa: BLE001 — the blockers below still get their probes
        _log.debug("login rechecks failed", exc_info=True)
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


def _unstick_orphans(engine: Any) -> list[str]:
    """A BUILD PARKED WITH NO WAY BACK: `waiting_on_environment`, no live job, and its blocker
    no longer active (a park that hit its except path, a job that was lost). Back to `running`,
    where the Shepherd's stuck-work sweep restarts a build with no live job (stuck_work)."""
    try:
        with engine.begin() as c:
            keys = list(_load(c)["active"].keys())
            from .run_liveness import live_job_sql

            ids = c.execute(text(
                "UPDATE code_task_runs c SET status = 'running', updated_at = now() "
                "WHERE c.status = :w AND c.updated_at < now() - interval '5 minutes' "
                "AND NOT " + live_job_sql("c") + " "
                "AND NOT (COALESCE(c.finalize_ctx->'waiting_on_environment'->>'key', '') = ANY(:k)) "
                "RETURNING c.id"), {"w": WAITING_STATUS, "k": keys or [""]}).scalars().all()
        return list(ids)
    except Exception:  # noqa: BLE001
        _log.debug("orphan sweep failed", exc_info=True)
        return []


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


#: The watcher runs in exactly one process: the holder of this session advisory lock (the
#: leader-lock idiom of telemetry_retention). The others stand by and try again.
LEADER_LOCK = "boss.environment_blockers.watcher"
STANDBY_SECONDS = 30


def _hold_leader(engine: Any) -> Any:
    """A connection holding the leader lock, or None when another process holds it."""
    conn = engine.connect()
    try:
        held = bool(conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                                 {"k": LEADER_LOCK}).scalar())
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.close()
        raise
    if not held:
        conn.close()
        return None
    return conn


def _release_leader(conn: Any) -> None:
    try:
        conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": LEADER_LOCK})
        conn.commit()
    finally:
        conn.close()


def _leader_alive(conn: Any) -> bool:
    try:
        conn.execute(text("SELECT 1"))
        conn.commit()
        return True
    except Exception:  # noqa: BLE001 — a lost session lost the lock with it
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        return False


def _loop(engine: Any) -> None:
    leader = None
    while True:
        if leader is None or not _leader_alive(leader):
            try:
                leader = _hold_leader(engine)
            except Exception:  # noqa: BLE001
                leader = None
            if leader is None:
                time.sleep(STANDBY_SECONDS)
                continue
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
           "active", "ModelCallFailed", "park_refusal", "readings_confirm", "refresh_readings", "refusal_of_build", "banner", "classify", "disk_ok", "engine_label",
           "hold_sentence", "host_asleep_blocker", "note_clock", "park_build", "park_job",
           "park_step", "poke", "raise_blocker", "resolve", "start", "tick",
           "LOGIN_CONFIRM_GAP_SECONDS", "STARTUP_GRACE_SECONDS", "clear_login_suspicion",
           "login_suspicions", "process_uptime", "suspect_login_loss"]
