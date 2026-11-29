"""What a custom step is told about the attempt it is running, and how it says "later" or "never".

THE GAP (BOSSAPP-1520, ONE_RUN_ENGINE.md §3.2 and §3.9). BOSS's own side effects are protected:
the kernel's tool classes (kernel/idempotency.py) and the durable operations' classes with their
`unknown_outcome` (durable_operations.py). A customer's custom step had none of it. Its MCP tool,
its command or its program did not know which run and step it served, which attempt this was, or
a key that stays the same when the step is retried — so a payment step that timed out and was
retried charged twice unless its author invented a key of their own. And it could only fail:
not "try again in 30 seconds" (a provider's rate limit), not "never retry" (a declined card).

THE CONTRACT, one shape on every road:

* `StepAttempt` — run_id, step_id, iteration, attempt, max_attempts and
  ``idempotency_key = f"{run_id}:{step_id}:{iteration}"``. The key names the step's WORK, not the
  attempt, so it is the same on attempt 1, 2 and 3 and a provider can deduplicate on it. Each
  for_each item or loop pass (`iteration`) is a different piece of work and gets its own key.
  Handed over as MCP `_meta` (`meta()`), as environment variables for a command or a program
  (`env()`), as HTTP headers on a call BOSS makes for the step (`headers()`), and on the skill
  runtime's context (`SkillExecutorContext.step_attempt`) for a built-in skill.
  Nothing else goes in it: ids and counters only, never an input, an output or a credential.

* `retryable(after=N)` / `fatal(reason)` — what a step answers with. Raised by a Python skill as
  `RetryableStepError` / `FatalStepError`, returned by a tool, command or program as
  ``{"boss_step": {"outcome": "retryable", "retry_after_seconds": N, "reason": "…"}}`` or
  ``{"boss_step": {"outcome": "fatal", "reason": "…"}}``, or said by an MCP tool's error text
  as ``retryable(after=N): …`` / ``fatal(…)``. The workflow's step retry honours it: a retryable
  step is not claimed again before N seconds (and never sooner than its own back-off); a fatal
  one spends no retries and goes to its `on_error` step, or is dead-lettered.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional

#: The longest a step may ask to be left alone. A day: past that it is not a retry, it is a
#: schedule, and a typo (`after=86400000`) must not park a run for three years.
MAX_RETRY_AFTER_SECONDS = 86_400

#: The reserved key a returned result signals under. Namespaced, so a tool's own `status` or
#: `outcome` field is never read as an instruction to the workflow.
SIGNAL_KEY = "boss_step"

#: MCP `_meta` keys. Prefixed, as the MCP spec asks of anything that is not the protocol's own.
META_PREFIX = "boss/"

_RETRY_TEXT = re.compile(r"^\s*retryable\(\s*after\s*=\s*(\d+)\s*s?\s*\)\s*[:\-]?\s*(.*)$",
                         re.IGNORECASE | re.DOTALL)
#: On the FIRST line, greedy to its last ")": "fatal(card declined (code 51))" keeps its code.
_FATAL_TEXT = re.compile(r"^\s*fatal\((.*)\)\s*(?:[:\-]\s*(.*))?$", re.IGNORECASE)


@dataclass(frozen=True)
class StepAttempt:
    run_id: str
    step_id: str
    iteration: int = 0
    attempt: int = 1
    max_attempts: int = 1

    @property
    def work_id(self) -> str:
        """`run_id:step_id:iteration` — the WORK, the same on every attempt. BOSS's own name for
        it (receipts); never sent to a third party as is, see `idempotency_key`."""
        return f"{self.run_id}:{self.step_id}:{self.iteration}"

    @property
    def idempotency_key(self) -> str:
        """Stable across attempts, and OPAQUE: an HMAC of `work_id` under the install's server
        key, so a provider can deduplicate on it without learning BOSS's run or step ids."""
        return opaque_key(self.work_id)

    def meta(self, *, forward_ids: bool = False) -> dict[str, Any]:
        """MCP `_meta` for a tools/call. The key and the counters always; the run and step ids
        only where the server's headers policy forwards run metadata (`forward: [run_id]`)."""
        out: dict[str, Any] = {f"{META_PREFIX}idempotency_key": self.idempotency_key,
                               f"{META_PREFIX}attempt": self.attempt,
                               f"{META_PREFIX}max_attempts": self.max_attempts}
        if forward_ids:
            out.update({f"{META_PREFIX}run_id": self.run_id,
                        f"{META_PREFIX}step_id": self.step_id,
                        f"{META_PREFIX}iteration": self.iteration})
        return out

    def env(self) -> dict[str, str]:
        """Environment variables for a sandboxed command or an agent program."""
        return {"BOSS_RUN_ID": self.run_id, "BOSS_STEP_ID": self.step_id,
                "BOSS_ITERATION": str(self.iteration), "BOSS_ATTEMPT": str(self.attempt),
                "BOSS_MAX_ATTEMPTS": str(self.max_attempts),
                "BOSS_IDEMPOTENCY_KEY": self.idempotency_key}

    def headers(self, *, forward_ids: bool = False) -> dict[str, str]:
        """HTTP headers on a call BOSS makes for this step. `Idempotency-Key` (the IETF draft's
        name, the one payment providers already read) always: it is opaque. X-BOSS-Run-Id,
        X-BOSS-Step-Id and X-BOSS-Attempt only when the server opted into run metadata."""
        out = {"Idempotency-Key": self.idempotency_key}
        if forward_ids:
            out.update({"X-BOSS-Run-Id": self.run_id, "X-BOSS-Step-Id": self.step_id,
                        "X-BOSS-Attempt": str(self.attempt)})
        return out


#: The HMAC label: a key derived for this purpose only, never the server key itself.
_KEY_LABEL = "workflow-step-idempotency-v1"


def opaque_key(work_id: str) -> str:
    """`work_id` as an idempotency key a third party may see: HMAC-SHA256 under the install's
    server key (identity.authn_support.keyed_hash) — stable across attempts and processes,
    not reversible, and different on every install."""
    from ..identity.authn_support import keyed_hash

    return "bsk_" + keyed_hash(_KEY_LABEL, work_id)[:40]


def from_context(run_id: Any, step: Mapping[str, Any], context: Mapping[str, Any]
                 ) -> Optional[StepAttempt]:
    """The attempt the workflow runner is running, or None outside a run."""
    run = str(run_id or "").strip()
    step_id = str((step or {}).get("id") or "").strip()
    if not run or not step_id:
        return None
    return StepAttempt(run_id=run, step_id=step_id,
                       iteration=_whole(context.get("step_iteration"), 0),
                       attempt=max(1, _whole(context.get("step_attempt"), 1)),
                       max_attempts=max(1, _whole(context.get("step_max_attempts"), 1)))


def _whole(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else default
    except (TypeError, ValueError):
        return default


# ── retryable(after=N) / fatal(reason) ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class StepSignal:
    outcome: str                  # "retryable" | "fatal"
    reason: str = ""
    retry_after_seconds: int = 0

    def render(self) -> str:
        """The text form, which survives every layer that only keeps an error's words."""
        if self.outcome == "fatal":
            return f"fatal({self.reason})"
        said = f"retryable(after={self.retry_after_seconds})"
        return f"{said}: {self.reason}" if self.reason else said

    def sentence(self) -> str:
        """What the run records for a person."""
        why = self.reason.strip().rstrip(".") or "the step said so"
        if self.outcome == "fatal":
            return f"{why}. The step said this cannot succeed, so it is not retried."
        return f"{why}. The step asked to be retried in {self.retry_after_seconds}s."


def retryable(after: Any = 0, reason: str = "") -> dict[str, Any]:
    """The result a step returns to be retried no sooner than `after` seconds."""
    return {SIGNAL_KEY: {"outcome": "retryable", "retry_after_seconds": _seconds(after),
                         "reason": str(reason or "")}}


def fatal(reason: str = "") -> dict[str, Any]:
    """The result a step returns when no retry can help."""
    return {SIGNAL_KEY: {"outcome": "fatal", "reason": str(reason or "")}}


class RetryableStepError(RuntimeError):
    """Raised by a Python skill: try the step again, no sooner than `retry_after` seconds.

    `retryable = False` is read by the skill runtime (skill_runtime.invoke): it must not retry
    on the spot, since the whole point is to wait. The STEP retries, on its own policy."""

    retryable = False

    def __init__(self, reason: str = "", *, retry_after: Any = 0):
        self.signal = StepSignal("retryable", str(reason or ""), _seconds(retry_after))
        super().__init__(self.signal.render())


class FatalStepError(RuntimeError):
    """Raised by a Python skill: no retry can make this succeed (a declined card)."""

    retryable = False

    def __init__(self, reason: str = ""):
        self.signal = StepSignal("fatal", str(reason or ""))
        super().__init__(self.signal.render())


def _seconds(value: Any) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(number, MAX_RETRY_AFTER_SECONDS))


def from_text(message: Any) -> Optional[StepSignal]:
    """`retryable(after=N): reason` or `fatal(reason)` at the start of an error's words."""
    said = str(message or "")
    hit = _RETRY_TEXT.match(said)
    if hit:
        return StepSignal("retryable", hit.group(2).strip(), _seconds(hit.group(1)))
    hit = _FATAL_TEXT.match(said.strip().splitlines()[0] if said.strip() else "")
    if hit:
        reason = hit.group(1).strip() or (hit.group(2) or "").strip()
        return StepSignal("fatal", reason)
    return None


def from_output(output: Any) -> Optional[StepSignal]:
    """The signal a returned result carries, or None.

    Read where each kind of step puts its result: the top level (an MCP tool's structured
    result, a built-in skill), `result` (an agent program prints JSON, read into `result`), and
    the last line a command printed (a sandboxed command has no structured result of its own)."""
    if not isinstance(output, dict):
        return None
    found = _signal_in(output)
    if found is not None:
        return found
    code = output.get("exit_code")
    if "exit_code" in output and (isinstance(code, bool) or not isinstance(code, int)
                                  or code == 0):
        # A COMMAND OR PROGRAM THAT SUCCEEDED SAID NOTHING. What it printed may echo text it
        # was given (a ticket, a web page), so printed output is a signal only alongside a
        # non-zero exit — never a way for that text to stop or delay the step.
        return None
    for candidate in (output.get("result"), output.get("output")):
        found = _signal_in(candidate)
        if found is not None:
            return found
    for field in ("log_tail", "stdout"):
        last = _last_line(output.get(field))
        if last.startswith("{"):
            try:
                found = _signal_in(json.loads(last))
            except ValueError:
                found = None
            if found is not None:
                return found
    return None


def _signal_in(candidate: Any) -> Optional[StepSignal]:
    if not isinstance(candidate, dict) or not isinstance(candidate.get(SIGNAL_KEY), dict):
        return None
    raw = candidate[SIGNAL_KEY]
    outcome = str(raw.get("outcome") or "").strip().lower()
    reason = str(raw.get("reason") or "")[:500]
    if outcome == "fatal":
        return StepSignal("fatal", reason)
    if outcome == "retryable":
        return StepSignal("retryable", reason, _seconds(raw.get("retry_after_seconds")))
    return None


def _last_line(value: Any) -> str:
    lines = [line.strip() for line in str(value or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


__all__ = ["FatalStepError", "MAX_RETRY_AFTER_SECONDS", "RetryableStepError", "SIGNAL_KEY",
           "StepAttempt", "StepSignal", "fatal", "from_context", "from_output", "from_text",
           "retryable"]
