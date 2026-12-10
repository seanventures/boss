"""THE ENVIRONMENT IS ONE CLASSIFIER, AND IT NEVER TAKES THE WORK'S FAILURE (BOSSAPP-1561).

Seen in two days: a Claude CLI "Not logged in" posted raw on a PR; a Go module download that
failed for want of a network read as "the file is bad"; a full disk. Every cause has one plain
line and one fix (environment_blockers.classify), every engine adapter's own words for its login,
its limit and its network reach that classifier, and a failing test or compiler stays a failure.

No network, disk or model is touched: the probes are injected.
"""
from __future__ import annotations

import errno
import socket
from datetime import datetime, timedelta, timezone

import pytest

from boss_engine.services import environment_blockers as eb
from boss_engine.services import model_failures
from boss_engine.services.harness_failures import HarnessFailure, HarnessVerdict

#: The world as the probes see it: everything down (so the text is believed) …
DOWN = {eb.NETWORK_DOWN: lambda e: False, eb.DNS: lambda e: False, eb.DISK_FULL: lambda e: False}
#: … or everything fine from this host (so a network word in the text is not the environment).
UP = {eb.NETWORK_DOWN: lambda e: True, eb.DNS: lambda e: True, eb.DISK_FULL: lambda e: True}


def _cause(error, **kw):
    found = eb.classify(error, probes=kw.pop("probes", DOWN), **kw)
    return found.cause if found else None


# ── each cause: detected, said plainly, with its fix ─────────────────────────────────────────

def test_claude_not_logged_in_is_a_plain_reason_with_the_exact_fix():
    found = eb.classify(eb.ModelCallFailed("claude CLI exited 1: Not logged in · Please run /login",
                                           source_id="anthropic_claude_code"), probes=DOWN)
    assert found.cause == eb.NOT_LOGGED_IN
    assert found.headline == "Claude Code isn't signed in."
    assert found.fix == "Run `boss connect claude` or Setup › Models › Sign in."
    assert eb.banner({**found.as_dict(), "since": "2026-12-02T13:02:00+00:00"}) == (
        "Waiting on Claude Code sign-in · since 13:02 UTC · Claude Code isn't signed in. "
        "Run `boss connect claude` or Setup › Models › Sign in.")


def test_a_harness_auth_verdict_is_classified_from_the_engines_own_words():
    verdict = HarnessVerdict("codex", "auth_refused", "401 Unauthorized", "reconnect", "engine",
                             transport_text="codex_api::auth: invalid_refresh_token")
    found = eb.classify(HarnessFailure(verdict), probes=DOWN)
    assert found.cause == eb.AUTH_EXPIRED and "Codex" in found.headline
    assert "boss connect codex" in found.fix


def test_no_network_is_named_and_its_target_is_the_host_the_error_named():
    go = ("go: downloading golang.org/x/text v0.14.0\nverifying module: dial tcp "
          "142.250.72.17:443: connect: operation not permitted (proxy.golang.org)")
    found = eb.classify(go, probes=DOWN)
    assert found.cause == eb.NETWORK_DOWN and found.headline == "No internet on this host."
    assert found.target == "proxy.golang.org"


def test_dns_from_the_socket_itself():
    try:
        raise socket.gaierror(8, "nodename nor servname provided, or not known")
    except socket.gaierror as error:
        assert _cause(error) == eb.DNS


def test_a_rate_limit_carries_the_providers_reset():
    now = datetime.now(timezone.utc)
    found = eb.classify("Error code: 429 - Rate limit reached for gpt-4o on tokens per min. "
                        "Please try again in 20s.", source_id="openai", probes=DOWN)
    assert found.cause == eb.MODEL_RATE_LIMITED
    reset = datetime.fromisoformat(found.reset_at)
    assert timedelta(seconds=15) < reset - now < timedelta(seconds=30)
    assert "resumes at" in found.fix


def test_no_credit_is_quota_exhausted_not_a_wait_on_a_clock():
    assert _cause("Your credit balance is too low to access the Anthropic API.",
                  source_id="anthropic") == eb.MODEL_QUOTA_EXHAUSTED


def test_a_full_disk_from_the_operating_system():
    assert _cause(OSError(errno.ENOSPC, "No space left on device")) == eb.DISK_FULL


def test_a_provider_outage():
    assert _cause("claude CLI exited 1: API Error: 529 {\"type\":\"overloaded_error\"}",
                  source_id="claude_code") \
        == eb.PROVIDER_OUTAGE


def test_the_raw_text_is_kept_only_redacted():
    found = eb.classify("Not logged in · Please run /login (token sk-ant-api03-"
                        + "A" * 40 + ")", source_id="claude_code", probes=DOWN)
    assert "AAAAAAAAAAAAAAAAAAAA" not in found.detail


# ── never the work's own failure ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "FAILED tests/test_api.py::test_login - AssertionError: expected 200, got 401",
    "--- FAIL: TestFetch (0.01s)\n    fetch_test.go:20: dial tcp: lookup api.example.com: "
    "no such host",
    "npm test exited 1: Error: connect ECONNREFUSED; 3 failed",
    "src/app.ts(4,7): error TS2322: Type 'string' is not assignable to type 'number'.",
    "expected 'Weekly limit reached' to be visible but got hidden",
    "Stripe error: Invalid API key provided: sk_test_****",
    "psql: connection to server at localhost (127.0.0.1), port 5432 failed: Connection refused",
])
def test_a_real_code_or_test_failure_stays_a_failure(text):
    assert eb.classify(text, probes=DOWN) is None


@pytest.mark.parametrize("text", [
    "verify failed: app log: model client error: Not logged in",
    "HTTP 503 Service Unavailable from model gateway",
    "Error: 429 Too Many Requests: rate limit reached for gpt-4o",
    "anthropic: invalid x-api-key",
])
@pytest.mark.parametrize("world", [UP, DOWN])
def test_app_output_is_never_boss_s_login_limit_or_outage(text, world):
    """Review of #440: a step's, app's, test's or deploy's output that SAYS login, limit or
    outage is that output; only BOSS's own model/engine/harness call's words count."""
    assert eb.classify(text, probes=world) is None
    assert eb.classify(RuntimeError(text), probes=world) is None
    # The same words from BOSS's own call are believed.
    assert eb.classify(eb.ModelCallFailed(text, source_id="claude_code"), probes=world) is not None


def test_network_dns_and_disk_need_a_confirmation_from_boss_right_now():
    unknown = {}                               # no probe: nothing is confirmed
    assert eb.classify("dial tcp: lookup api.github.com: no such host", probes=unknown) is None
    assert eb.classify(OSError(errno.ENOSPC, "No space left on device"), probes=UP) is None
    assert eb.classify(OSError(errno.ENOSPC, "No space left on device"),
                       probes=DOWN).cause == eb.DISK_FULL


def test_network_words_are_not_believed_when_this_host_reaches_the_target():
    assert eb.classify("curl: (6) Could not resolve host: api.github.com", probes=UP) is None
    assert eb.classify("curl: (6) Could not resolve host: api.github.com",
                       probes=DOWN).cause == eb.DNS


def test_model_failures_explain_says_the_same_line():
    said = model_failures.explain("anthropic API Error: Connection error. Could not resolve "
                                  "host: api.anthropic.com", source_id="anthropic")
    assert said["kind"] == "environment_dns" and said["retry"] is True
    assert "api.anthropic.com" in said["headline"]


# ── every engine adapter's own words reach the classifier ───────────────────────────────────

#: What each engine family actually says (from its adapter/CLI) for a refused login, a limit
#: and a lost network. A NEW ENGINE MUST BE ADDED HERE: the test below fails for one that is not.
_FAMILIES = {
    "claude": {
        "auth": "Invalid API key · Please run /login",
        "rate": "Claude AI usage limit reached. Your limit will reset at 3pm (UTC).",
        "network": "API Error: Connection error. (getaddrinfo ENOTFOUND api.anthropic.com)",
    },
    "codex": {
        "auth": "stream error: 401 Unauthorized: invalid_refresh_token; please sign in again",
        "rate": "You've hit your usage limit. try again at Sep 22nd, 2030 10:06 PM.",
        "network": "error sending request for url (https://chatgpt.com/backend-api/codex/"
                   "responses): dns error: failed to lookup address information: nodename "
                   "nor servname provided, or not known",
    },
    "openai_compatible": {
        "auth": "Error code: 401 - {'error': {'message': 'Incorrect API key provided', "
                "'code': 'invalid_api_key'}}",
        "rate": "Error code: 429 - Rate limit reached for model. Please try again in 7s.",
        "network": "APIConnectionError: Connection error. [Errno 51] Network is unreachable "
                   "(api.openai.com)",
    },
    "other_cli": {
        "auth": "Error: not logged in. Run the CLI's login command (session expired).",
        "rate": "429 Too Many Requests: rate_limit_exceeded, retry-after: 30",
        "network": "fetch failed: getaddrinfo EAI_AGAIN generativelanguage.googleapis.com",
    },
}
_FAMILY_OF = {
    "claude_code": "claude", "claude_agent_sdk": "claude", "codex": "codex",
    "native": "openai_compatible", "azure": "openai_compatible", "deepseek": "openai_compatible",
    "gemini": "openai_compatible", "groq": "openai_compatible", "ollama": "openai_compatible",
    "openrouter": "openai_compatible", "vllm": "openai_compatible", "xai": "openai_compatible",
    "aider": "other_cli", "cursor": "other_cli", "grok": "other_cli", "gemini_cli": "other_cli",
    "opencode": "other_cli",
}


def test_every_engine_adapter_maps_auth_rate_limit_and_network_through_the_classifier():
    from boss_engine.services.harness_registry import available_harnesses

    names = [h["name"] for h in available_harnesses() if h.get("kind") != "conformance"]
    missing = [n for n in names if n not in _FAMILY_OF]
    assert not missing, f"add these engines' own error words to _FAMILIES: {missing}"
    for name in names:
        words = _FAMILIES[_FAMILY_OF[name]]
        assert _cause(words["auth"], source_id=name) in eb.AUTH_CAUSES, (name, "auth")
        assert _cause(words["rate"], source_id=name) == eb.MODEL_RATE_LIMITED, (name, "rate")
        assert _cause(words["network"], source_id=name) in (eb.NETWORK_DOWN, eb.DNS), \
            (name, "network")


# ── the watcher ──────────────────────────────────────────────────────────────────────────────

def test_the_backoff_is_short_and_capped_at_a_minute_while_someone_waits():
    waits = [eb._backoff(n) for n in range(10)]
    assert waits[0] <= 2 and max(waits) == eb.MAX_BACKOFF_SECONDS == 60


def test_a_login_test_turn_runs_at_most_once_per_blocker_per_ten_minutes(monkeypatch):
    from types import SimpleNamespace

    from boss_engine.services import cli_harness, setup_service

    turns, ready = [], {"ready": True}
    monkeypatch.setattr(cli_harness, "load_specs", lambda settings: {"claude_code": SimpleNamespace()})
    monkeypatch.setattr(cli_harness, "detect", lambda spec, settings: {"installed": True, **ready})
    monkeypatch.setattr(setup_service, "prove_coding_agent",
                        lambda settings, cli, timeout=0: turns.append(cli) or {"ok": False})
    from boss_engine import shared_state

    entry = {"key": "not_logged_in:source:claude_code", "engine": "claude_code"}
    shared_state.forget(eb._LAST_TURN_KEY + entry["key"])  # noqa: SLF001
    ready["ready"] = False
    assert eb._probe_auth(entry) is False and turns == [], "no turn while the CLI is not ready"
    ready["ready"] = True
    eb._probe_auth(entry)
    eb._probe_auth(entry)
    assert turns == ["claude_code"], "one test turn per blocker per 10 min"


def test_a_clock_that_jumped_is_a_host_that_slept_and_a_busy_probe_is_not():
    assert eb.note_clock(None, wall_seconds=45.0, awake_seconds=45.0) is None
    assert eb.note_clock(None, wall_seconds=2.5, awake_seconds=2.0) is None
