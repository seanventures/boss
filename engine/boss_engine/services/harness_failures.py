"""WHEN THE ENGINE ITSELF CANNOT RUN, STOP — DO NOT LET THE AGENT WORK BLIND.

WHY THIS EXISTS
---------------
Build crun_f103065efc52457fb60c ran on `claude_agent_sdk`, whose Claude CLI sandbox could not
start. 19 of its 206 agent turns came back

    Sandbox is required but failed to initialize: Sandbox dependencies not available:
    socat not installed. Restart to retry.

in place of the command the agent asked for. So the agent never ran a shell command — no
install, no typecheck — and wrote code blind through design, implement and repair for fifteen
minutes, until the build ended `blocked` on the app's own typecheck. The operator read "the
app's checks failed"; the truth was "BOSS could not run its engine".

A failing test is the agent's work. A sandbox that will not start, a runtime binary that is not
installed, a login or account the provider refuses, a CLI that crashed: those are the HARNESS,
and nothing the agent does can fix them. This module is the one place that tells them apart:

  * `classify(text, engine=…, where=…)` — the generic words every engine's harness uses, plus
    the words each engine DECLARED for itself (harness_registry.FailurePattern, registered with
    the engine, the same idiom as its RuntimeBinary).
  * `check_turn` — every STREAMING engine's turns go through it (Claude Code CLI, Agent SDK,
    Codex, the ACP engines; the native, azure and scripted engines stream no turns and run no
    inner sandbox): a tool result that is the harness
    answering in the command's place stops the session at its FIRST occurrence (HarnessFailure).
    BY CONSTRUCTION, not by each driver remembering to: the engine contract hands every session
    a checked turn sink (`TurnSink`, engine_contract.ContractedAgent.run_role) and every driver
    hands its turns over through `deliver_turns`, which checks each turn exactly once. A driver
    that swallows the sink's error still stops: the contract re-raises what the sink saw. Codex
    was the one driver not wired (a bwrap failure on every command read as "no test files"), and
    the ACP engines (gemini_cli, opencode) were not wired either.
  * `note_engine_error` — an engine's own final error (its stderr, its session error) is read
    the same way before the engine raises it.
  * the latch — inside a governed build (`run_scope`), a harness failure is remembered for the
    run: every later agent session of that run refuses at once (`raise_if_tripped`, no spend),
    and the pipeline's stage boundary ends the build with the harness verdict
    (`BOSS could not run <engine>: <message>; fix: <fix>.`), never a repair round on blind code.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Optional

from .harness_registry import FailurePattern

#: Where the words were seen. A tool result can be the agent's own command printing them (a grep
#: of BOSS's source finds this very file), so it is believed only for patterns that may appear
#: there and only as the result's first line. `stream`: the engine CLI's own output, live.
#: `engine`: the engine's final error — every pattern, the refused login and account included.
WHERE = ("tool_result", "stream", "engine")

#: Every engine's harness, in the words harnesses use. An engine adds its own through the
#: registry (`register_harness(failure_patterns=…)`).
GENERIC_PATTERNS: tuple[FailurePattern, ...] = (
    # bubblewrap could not create its user namespace: Docker's default seccomp profile, or a
    # kernel that restricts unprivileged user namespaces (Ubuntu 24.04's AppArmor
    # `apparmor_restrict_unprivileged_userns`, which a Colima VM runs). Every command the engine's
    # own sandbox runs answers with this line instead of its output.
    # ANCHORED: bubblewrap opens its own line with `bwrap:`, and only a FAILED tool result counts
    # — a grep of this file, a sed of a test that quotes it, or a test log that mentions it
    # succeeded or starts with its own words (review of #258).
    FailurePattern("sandbox_unavailable",
                   r"(?m)^[ \t]*bwrap: (?:No permissions to create a new namespace"
                   r"|Creating new namespace failed: (?:Operation not permitted|Permission denied))",
                   "have the BOSS host administrator enable the engine's required nested "
                   "user namespaces in the container seccomp and AppArmor policies (see "
                   "docs/community/ENGINE_SANDBOX.md, \"Agent commands fail with a namespace "
                   "error\"); verify sandbox startup before retrying (changing the task or "
                   "connecting a GitHub repository will not fix this)",
                   failed_results_only=True),
    FailurePattern("sandbox_unavailable",
                   r"failed to (?:initiali[sz]e|start|create) (?:the |its )?sandbox"
                   r"|sandbox (?:failed to (?:initiali[sz]e|start)|initiali[sz]ation failed)",
                   "install what {engine}'s sandbox needs where BOSS runs it, then retry"),
    FailurePattern("missing_runtime",
                   r"\bcli not found\b|package is not installed on this server"
                   r"|\bspawn \S+ enoent\b",
                   "install {engine} where BOSS runs it, then retry",
                   in_tool_results=False),
    FailurePattern("credit_refused",
                   r"credit balance is too low|insufficient[_ ]credits?|insufficient_quota"
                   r"|out of credits",
                   "add credit to the account {engine} bills, or connect another source in "
                   "Setup, then retry",
                   in_tool_results=False),
    FailurePattern("cli_crashed",
                   r"segmentation fault|core dumped|javascript heap out of memory"
                   r"|\bexited -(?:4|6|7|8|11)\b|thread '[^']*' panicked at",
                   "update {engine} (or give its host more memory) and retry; the engine's "
                   "own log has the crash",
                   in_tool_results=False),
)

#: "Sandbox dependencies not available: bubblewrap (bwrap) not installed / socat not installed"
_DEPENDENCIES = re.compile(r"dependencies (?:are )?not available:?\s*(?P<what>[^\n]*)", re.I)
_NOT_INSTALLED = re.compile(r"([\w.+-]+)(?:\s*\(([\w.+-]+)\))?\s+(?:is )?not installed", re.I)

#: How much of a tool result is read: the harness answers on the first line, in its own words.
_FIRST_LINE_CHARS = 400
#: A tool result that did NOT report an error must open with the words (an "Error: " prefix at
#: most) — a grep or cat that merely contains them starts with its own path.
_LEADING_SLACK = 12


@dataclass(frozen=True)
class HarnessVerdict:
    engine: str
    kind: str
    message: str
    fix: str
    where: str
    #: Which account was refused, when the run knows ("pool:<member id>" for a pool account);
    #: empty = the engine's one default login. Keyed by account so several accounts compose.
    source_id: str = ""
    #: The CLI's OWN stderr (never the agent's summary), read only to tell a provider-transport
    #: refusal from an app's 401. Never persisted, never in as_dict()/repr.
    transport_text: str = field(default="", repr=False, compare=False)

    def sentence(self) -> str:
        return f"BOSS could not run {self.engine}: {self.message}; fix: {self.fix}."

    def as_dict(self) -> dict[str, str]:
        return {"engine": self.engine, "kind": self.kind, "message": self.message,
                "fix": self.fix, "where": self.where, "sentence": self.sentence()}


class HarnessFailure(RuntimeError):
    """The engine could not run — not the agent's work failing. Its words are the verdict."""

    def __init__(self, verdict: HarnessVerdict):
        super().__init__(verdict.sentence())
        self.verdict = verdict


#: The sentence, read back from a recorded error (a run's `error`, a step's last_error).
SENTENCE = re.compile(r"BOSS could not run (?P<engine>[\w.-]+): (?P<message>.+?); "
                      r"fix: (?P<fix>.+?)\.(?:\s|$)", re.S)


def parse_sentence(text: object) -> Optional[dict[str, str]]:
    found = SENTENCE.search(str(text or ""))
    return found.groupdict() if found else None


# ── Classifying ──────────────────────────────────────────────────────────────────────────────

def patterns_for(engine: Optional[str]) -> tuple[FailurePattern, ...]:
    """The engine's own declared words first (they are the more specific), then the generic."""
    from .harness_registry import failure_patterns

    try:
        own = failure_patterns(engine) if engine else ()
    except Exception:  # noqa: BLE001 — a registry that cannot load still has the generic words
        own = ()
    return tuple(own) + GENERIC_PATTERNS


def _clean(text: str) -> str:
    from ..identity.redaction import redact_text

    one = re.sub(r"\s+", " ", redact_text(str(text or ""))).strip()
    return one[:300]


def _missing_fix(text: str, engine: str) -> Optional[str]:
    """The fix for "dependencies not available: X not installed", naming how to install each
    binary the engine declared (harness_registry.RuntimeBinary)."""
    found = _DEPENDENCIES.search(text)
    names = _NOT_INSTALLED.findall(found.group("what")) if found else []
    if not names:
        return None
    from .harness_registry import runtime_requirements

    try:
        declared = runtime_requirements(engine)
    except Exception:  # noqa: BLE001
        declared = ()
    hints = []
    for name, alias in names:
        known = next((r for r in declared if r.binary in (name, alias) or r.package == name),
                     None)
        hints.append(f"{name} (`{known.install_hint()}`)" if known else name)
    return f"install {', '.join(hints)} where BOSS runs {engine}, then retry"


def _message(text: str, at: int) -> str:
    """The line the words are on, without the CLI's "Restart to retry." (BOSS retries)."""
    start = text.rfind("\n", 0, at) + 1
    end = text.find("\n", at)
    line = text[start:end if end >= 0 else len(text)]
    return _clean(re.split(r"\.?\s*restart to retry", line, flags=re.I)[0])


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        return str(content.get("text") or content.get("content") or "")
    if isinstance(content, (list, tuple)):
        return "\n".join(_tool_result_text(c) for c in content)
    return str(content or "")


def _harness_said(stream: str) -> str:
    """What the CLI itself said in a stream, without what its model wrote.

    A JSON event stream (codex --json, claude stream-json) carries the model's own messages,
    reasoning and command output alongside the CLI's errors. A model reviewing sandbox code
    writes "failed to start sandbox" in its review, and reading that as the harness ended a
    healthy build (crun_1be7a5f3, 2026-10-29). So an event line counts only for its error;
    a line that is not JSON (stderr, a plain-text CLI) counts as it is."""
    kept: list[str] = []
    for line in stream.splitlines():
        body = line.strip()
        if not body.startswith("{"):
            kept.append(line)
            continue
        try:
            event = json.loads(body)
        except ValueError:
            kept.append(line)
            continue
        if not isinstance(event, Mapping):
            continue
        kind = str(event.get("type") or "")
        item = event.get("item") if isinstance(event.get("item"), Mapping) else {}
        error = event.get("error")
        if kind in ("error", "turn.failed"):
            said = error.get("message") if isinstance(error, Mapping) else error
            kept.append(str(said or event.get("message") or ""))
        elif item.get("type") == "error":
            kept.append(str(item.get("message") or ""))
        elif kind == "result" and event.get("is_error"):
            kept.append(str(event.get("result") or ""))
    return "\n".join(kept)


#: Lines that carry a 401 that is NOT the engine's own login: an MCP server the session reaches
#: (BOSS's own, with an expired run token, or a connector), a package registry (npm E401,
#: pnpm ERR_PNPM_FETCH_401, Artifactory/Nexus), a proxy asking for its own credentials (407).
#: Read as the engine's login refused, they marked a working subscription "Sign-in expired" and
#: stopped the build with "reconnect in Setup".
_NOT_THE_LOGIN = re.compile(
    r"\bmcp\b|\bmcp_|rmcp|mcp[_ ]?server|model context protocol"
    r"|\bregistry\b|\bnpm (?:error|ERR!)|\bE40[13]\b|ERR_PNPM_|\byarn\b|artifactory|nexus"
    r"|\bpip\b|pypi|maven|\.m2/|proxy\.golang|goproxy|\b407\b|proxy authentication", re.I)


def _login_words(raw: str) -> str:
    """The engine's final error without the lines that name someone else's 401."""
    return "\n".join(ln for ln in raw.splitlines() if not _NOT_THE_LOGIN.search(ln))


def classify(text: object, *, engine: Optional[str] = None, where: str = "engine",
             ok: Optional[bool] = None, writer: Optional[bool] = None
             ) -> Optional[HarnessVerdict]:
    """The harness failure `text` reports, or None when it is ordinary output (a failing test,
    a compiler error, a 404 — the agent's work, which the agent can fix).

    `where` ∈ WHERE. `ok`: for a tool result, whether the tool reported success. `writer`: the
    session must write (a writer, not a review seat); `writer_only` patterns (an organisation's
    policy holding the engine to read-only) count only then."""
    raw = str(text or "")
    if where == "stream":
        raw = _harness_said(raw)
    if not raw.strip():
        return None
    name = str(engine or "the engine")
    if where == "tool_result":
        line = next((ln for ln in raw.strip().splitlines() if ln.strip()), "")[:_FIRST_LINE_CHARS]
        scan = line
    else:
        scan = raw
    lowered = scan.lower()
    for pattern in patterns_for(engine):
        if where == "tool_result" and not pattern.in_tool_results:
            continue
        if where == "stream" and not (pattern.in_tool_results if pattern.in_stream is None
                                      else pattern.in_stream):
            continue
        if pattern.writer_only and writer is not True:
            continue
        if where == "tool_result" and pattern.failed_results_only and ok is not False:
            continue
        hit = re.search(pattern.pattern, scan, re.I)
        if hit is None:
            continue
        if where == "tool_result" and pattern.failed_results_only and hit.start() != len(
                scan) - len(scan.lstrip()):
            continue                     # the words must OPEN the result: nothing printed before
        if where == "tool_result" and ok is not False:
            body = re.sub(r"^error:?\s*", "", lowered.lstrip())
            if body.find(hit.group(0).lower()) not in range(0, _LEADING_SLACK + 1):
                continue
        fix = _missing_fix(scan, name)
        return HarnessVerdict(name, "missing_runtime" if fix else pattern.kind,
                              _message(scan, hit.start()), fix or pattern.fix.format(engine=name),
                              where)
    # The binaries themselves, said without any of the words above.
    fix = _missing_fix(scan, name)
    if fix and (where != "tool_result" or ok is False):
        at = _DEPENDENCIES.search(scan).start()
        return HarnessVerdict(name, "missing_runtime", _message(scan, at), fix, where)
    if where == "engine":
        from .model_failures import is_login_rejected, provider_name

        if is_login_rejected(_login_words(raw)):
            who = provider_name(engine)
            whose = f"the {who}" if who != "the model" else name
            return HarnessVerdict(name, "auth_refused", _clean(raw),
                                  f"reconnect {whose} in Setup, then retry", where)
    return None


# ── The latch: one governed run ──────────────────────────────────────────────────────────────

_RUN: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "boss_harness_failure_run", default=None)
_TRIPPED: dict[str, HarnessVerdict] = {}
_LOCK = threading.Lock()
_KEEP = 500


@contextlib.contextmanager
def run_scope(run_id: str) -> Iterator[None]:
    """Everything inside belongs to governed run `run_id`: a harness failure seen by any of its
    sessions (a review seat on a copied context included) stops the run, not just the session.
    A new execution of the run starts with the latch clear."""
    reset(run_id)
    token = _RUN.set(str(run_id))
    try:
        yield
    finally:
        _RUN.reset(token)
        # BOSSAPP-866: the run's resolved secret values stay scrubbed for a grace period
        # (a late event, the failure reason), then are forgotten.
        from .run_secret_redaction import release

        release(str(run_id))


def current_run() -> Optional[str]:
    return _RUN.get()


def reset(run_id: Optional[str]) -> None:
    with _LOCK:
        _TRIPPED.pop(str(run_id or ""), None)
    # A new execution of the run starts without a budget stop too (BOSSAPP-863): a retry after
    # the budget was raised is checked again on its own calls.
    from .scoped_budgets import clear

    clear(str(run_id or ""))


def trip(verdict: HarnessVerdict) -> HarnessFailure:
    """Remember the verdict for the current run (its first one stands) and return the error to
    raise. Outside a governed run nothing is remembered."""
    if verdict.kind == "auth_refused":
        # A multi-account pool member's refused login leaves rotation (BOSSAPP-1343).
        try:
            from .subscription_pools import mark_refused_from_context

            mark_refused_from_context()
        except Exception:  # noqa: BLE001
            pass
    run_id = _RUN.get()
    if run_id:
        with _LOCK:
            _TRIPPED.setdefault(run_id, verdict)
            while len(_TRIPPED) > _KEEP:
                _TRIPPED.pop(next(iter(_TRIPPED)))
    if verdict.kind == "auth_refused":
        # THE ONE PLACE every harness refusal passes (a build, a review seat, a workflow step, a
        # discovery): Setup learns of a refused login wherever it was seen (BOSSAPP-1347).
        try:
            from .harness_refusal import note

            note(verdict, run_id)
        except Exception:  # noqa: BLE001 — recording never masks the failure itself
            pass
    return HarnessFailure(verdict)


def tripped(run_id: Optional[str] = None) -> Optional[HarnessVerdict]:
    key = str(run_id or _RUN.get() or "")
    if not key:
        return None
    with _LOCK:
        return _TRIPPED.get(key)


def raise_if_tripped() -> None:
    """At the start of every agent session: a run whose engine already could not run starts no
    new session (no spend, no blind work)."""
    verdict = tripped()
    if verdict is not None:
        raise HarnessFailure(verdict)
    # BOSSAPP-863: a scoped budget reached mid-stage stops the run before a new session.
    from .scoped_budgets import raise_if_stopped

    raise_if_stopped()


def failure_of(exc: Optional[BaseException], run_id: Optional[str] = None
               ) -> Optional[HarnessVerdict]:
    """The harness verdict behind a run's failure: the exception itself, or the run's latch (a
    stage that swallowed the HarnessFailure still failed because of it)."""
    seen = 0
    current = exc
    while isinstance(current, BaseException) and seen < 5:
        if isinstance(current, HarnessFailure):
            return current.verdict
        current = current.__cause__ or current.__context__
        seen += 1
    return tripped(run_id)


# ── What the engines call ────────────────────────────────────────────────────────────────────

def check_turn(turn: Mapping[str, Any], *, engine: Optional[str],
               writer: Optional[bool] = None) -> None:
    """Raise HarnessFailure when a captured turn is the harness answering in a tool's place."""
    from .knowledge.learning_writeback import observe_turn  # learning while executing (BOSSAPP-768)

    observe_turn(turn)
    # BOSSAPP-863: a scoped budget reached mid-stage stops the run at this turn.
    from .scoped_budgets import raise_if_stopped

    raise_if_stopped()
    if not isinstance(turn, Mapping) or turn.get("direction") != "tool_result":
        return
    ok = turn.get("ok")
    verdict = classify(_tool_result_text(turn.get("content")), engine=engine,
                       where="tool_result", ok=(None if ok is None else bool(ok)),
                       writer=writer)
    if verdict is not None:
        raise trip(verdict)


def _with_transport(verdict: HarnessVerdict, text: object) -> HarnessVerdict:
    """Attach the CLI/engine's OWN output (stderr line, engine error) as the verdict's transport
    text, for harness_refusal to tell a provider refusal from an app's words. Not for tool
    results: those are the agent's output."""
    import dataclasses

    if verdict.kind != "auth_refused":
        return verdict
    return dataclasses.replace(verdict, transport_text=str(text or "")[-4000:])


def check_stream(text: object, *, engine: Optional[str], writer: Optional[bool] = None) -> None:
    """Raise HarnessFailure when the engine CLI's own output (stderr, live) says it cannot run.

    Never a refused login: the stream carries diagnostics (an MCP server's 401, a retried
    request) that are not the engine's login. That is read only from the engine's final error
    (`note_engine_error`, `where="engine"`)."""
    verdict = classify(text, engine=engine, where="stream", writer=writer)
    if verdict is not None:
        raise trip(_with_transport(verdict, text))


def note_engine_error(text: object, *, engine: Optional[str]) -> Optional[HarnessVerdict]:
    """Read an engine's final error before it raises it: a harness failure trips the run's latch
    (so the build ends with the harness verdict, whichever stage swallowed the error). The
    engine raises its own error unchanged; never raises."""
    try:
        verdict = classify(text, engine=engine, where="engine")
    except Exception:  # noqa: BLE001 — a reading of an error never replaces the error
        return None
    if verdict is not None:
        trip(_with_transport(verdict, text))
    return verdict


# ── The one turn path every engine shares ────────────────────────────────────────────────────

class TurnSink:
    """The `on_turn` the engine contract hands every session: each turn is checked
    (`check_turn`) BEFORE the caller's own callback sees it, and the first harness failure is
    kept, so the contract can raise it even from a driver that swallowed it.

    The caller's callback is best-effort (a progress indicator never fails the work); the check
    is not."""

    boss_harness_checked = True

    def __init__(self, inner: Optional[Any], *, engine: Optional[str],
                 writer: Optional[bool] = None) -> None:
        if isinstance(inner, TurnSink):        # already checked: keep the innermost caller
            inner = inner.inner
        self.inner = inner
        self.engine = engine
        self.writer = writer
        self.failure: Optional[HarnessFailure] = None
        #: The session's start-profile handle (start_profile.session_asked), set by the contract.
        self.profile: Optional[tuple] = None

    def __call__(self, turn: Mapping[str, Any]) -> None:
        if self.failure is not None:
            raise self.failure
        if self.profile is not None:
            from . import start_profile

            start_profile.first_event(self.profile)
        # The caller sees the turn first (the operator watching the session sees the harness's
        # own words), then the check stops the session on it.
        _best_effort(self.inner, turn)
        try:
            check_turn(turn, engine=self.engine, writer=self.writer)
        except HarnessFailure as failure:
            self.failure = failure
            raise


def _best_effort(callback: Optional[Any], turn: Mapping[str, Any]) -> None:
    if callback is None:
        return
    try:
        callback(turn)
    except HarnessFailure:
        raise
    except Exception:  # noqa: BLE001 — a progress callback never fails the session
        pass


def deliver_turns(produced: Any, on_turn: Optional[Any], *, engine: Optional[str],
                  writer: Optional[bool] = None) -> None:
    """How every driver hands its turns over. A contract-held session's sink checks each turn
    once; a driver run without the contract (a direct call, a probe) is checked here. Raises
    HarnessFailure at the first turn that is the harness answering in a tool's place."""
    for turn in produced or ():
        if getattr(on_turn, "boss_harness_checked", False):
            on_turn(turn)
            continue
        _best_effort(on_turn, turn)
        check_turn(turn, engine=engine, writer=writer)


__all__ = ["GENERIC_PATTERNS", "HarnessFailure", "HarnessVerdict", "TurnSink", "check_stream",
           "check_turn", "classify", "current_run", "deliver_turns", "failure_of",
           "note_engine_error", "parse_sentence", "patterns_for", "raise_if_tripped", "reset",
           "run_scope", "trip", "tripped"]
