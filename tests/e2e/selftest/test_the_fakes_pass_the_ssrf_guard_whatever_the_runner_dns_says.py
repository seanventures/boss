"""The stack's calls to a faked provider never depend on what the machine's own DNS answers.

The incident: core-smoke failed on unrelated PRs (#639, #644, #645) and passed on a re-run.
POST /v1/identity/github/token -> 500 OutboundRefused "destination is a private, loopback or
link-local address", so the test repository was never registered and the template build
deadlettered. The identity client tunnels https://api.github.com through the fakes' proxy, but
first resolves the REAL name on the runner and refuses any private answer. Some runners answer a
private address for a GitHub name; the stack allowed nothing, so the result was the runner's.

Pinned here: with the stack's environment the guard's decision for every faked host is the same
whatever DNS answers (public, RFC 1918, loopback, a mix with a ULA, answers that change between
calls), and the guard stays strict: without the allowance a private answer is still refused, a
host the fakes do not answer for is still refused, and cloud metadata is never reachable.
"""
from __future__ import annotations

import pytest

from e2e.harness import stack as stack_mod

import egress
from boss_engine.config import get_settings
from boss_engine.identity import http as identity_http
from boss_engine.services import outbound_guard

RUNNER_ANSWERS = [
    ["140.82.112.6"],                    # what api.github.com usually resolves to
    ["10.1.0.4"],                        # a runner whose resolver answers a private address
    ["127.0.0.1"],                       # a loopback answer
    ["140.82.112.6", "fd00:1::4"],       # a mix: any private answer used to refuse the host
]


def _state(tmp_path) -> stack_mod.StackState:
    return stack_mod.StackState(
        run_dir=str(tmp_path), pg_container="c", pg_port=1, db_password="pw", api_port=2,
        model_port=3, fakes_port=4, smtp_port=5, web_port=6, owner_key="owner-k",
        worker_key="worker-k", console_password="p" * 32, session_secret="s" * 32)


@pytest.fixture
def through_the_fakes(monkeypatch):
    """identity/http.fetch as the stack runs it: HTTPS via the fakes' proxy, DNS scripted."""
    answers: list[list[str]] = []
    monkeypatch.setattr(identity_http, "_proxy_for", lambda url: "http://127.0.0.1:4")

    class _Sock:
        def close(self):
            pass

    monkeypatch.setattr(identity_http, "_open_tunnel", lambda proxy, host, port, timeout: _Sock())
    monkeypatch.setattr(identity_http, "_http_exchange",
                        lambda *a, **k: (200, {"content-type": "application/json"}, b"{}"))

    def resolve(host, port):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(identity_http, "_resolve", resolve)

    def run(url: str, dns: list[list[str]], allowance: str):
        answers[:] = dns
        monkeypatch.setattr(get_settings(), "outbound_allow_private", allowance)
        return identity_http.fetch("GET", url, purpose="github")

    return run


def test_the_stack_allows_exactly_the_hosts_the_fakes_answer_for(tmp_path):
    allowed = stack_mod.service_env(_state(tmp_path))["BOSS_OUTBOUND_ALLOW_PRIVATE"].split(",")
    assert set(allowed) == {n for names in egress.FAKED_HOSTS.values() for n in names}
    assert {"api.github.com", "github.com"} <= set(allowed)
    for host in allowed:
        assert egress.host_route(host) is not None, f"{host} is allowed but no fake answers it"


@pytest.mark.parametrize("dns", RUNNER_ANSWERS, ids=["public", "rfc1918", "loopback", "mixed-ula"])
def test_the_org_token_check_reaches_the_fake_whatever_the_runner_resolves(
        tmp_path, through_the_fakes, dns):
    allowance = stack_mod.service_env(_state(tmp_path))["BOSS_OUTBOUND_ALLOW_PRIVATE"]
    assert through_the_fakes("https://api.github.com/user", [dns], allowance).status == 200


def test_the_decision_is_stable_when_the_answer_changes_between_calls(tmp_path, through_the_fakes):
    allowance = stack_mod.service_env(_state(tmp_path))["BOSS_OUTBOUND_ALLOW_PRIVATE"]
    for _ in range(3):
        assert through_the_fakes("https://api.github.com/user", list(RUNNER_ANSWERS),
                                 allowance).status == 200


@pytest.mark.parametrize("dns", RUNNER_ANSWERS[1:], ids=["rfc1918", "loopback", "mixed-ula"])
def test_without_the_allowance_a_private_answer_is_still_refused(through_the_fakes, dns):
    # The flake, reproduced: the stack before the fix allowed nothing.
    with pytest.raises(identity_http.OutboundRefused, match="api.github.com resolves to"):
        through_the_fakes("https://api.github.com/user", [dns], "")


def test_a_host_the_fakes_do_not_answer_for_is_still_refused(tmp_path, through_the_fakes):
    allowance = stack_mod.service_env(_state(tmp_path))["BOSS_OUTBOUND_ALLOW_PRIVATE"]
    with pytest.raises(identity_http.OutboundRefused):
        through_the_fakes("https://idp.example.com/.well-known/openid-configuration",
                          [["10.1.0.4"]], allowance)


def test_cloud_metadata_is_never_reachable_even_for_an_allowed_name(tmp_path, monkeypatch):
    allowance = stack_mod.service_env(_state(tmp_path))["BOSS_OUTBOUND_ALLOW_PRIVATE"]
    monkeypatch.setattr(get_settings(), "outbound_allow_private", allowance)
    monkeypatch.setattr(identity_http, "_resolve", lambda host, port: ["10.1.0.4"])
    assert outbound_guard.check_url("https://api.github.com/user") == ["10.1.0.4"]
    monkeypatch.setattr(identity_http, "_resolve", lambda host, port: ["169.254.169.254"])
    with pytest.raises(outbound_guard.OutboundBlocked, match="metadata"):
        outbound_guard.check_url("https://api.github.com/user")
