"""A key proof whose request provably never left BOSS releases its hold (laptop P0, 2026-12-08).

OpenRouter's Connect showed "No reply from OpenRouter (RuntimeError: request() got an unexpected
keyword argument 'extensions'). BOSS cannot tell whether the call was billed, so its hold
remains." plus a "Proof held" chip — for a request BOSS never sent. Through the real Setup path
(setup_actions._key_proof → governed_proof → complete_once → model_http → the real httpx client)
with only the wire faked: every provider proves OK, and a request BOSS could not build settles
at zero, failed, with no active reservation, no held proof and words that name a BOSS bug."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text

from boss_engine.services import setup_actions, setup_checks
from boss_engine.services.connection_spend import held_proofs

from .test_connection_governance import database, scope  # noqa: F401  (fixtures)

KEY = "proof-test-not-a-real-key-0123456789"
ACTOR = "usr_owned_owner"
KEYED = ["openrouter", "openai", "anthropic", "gemini", "xai", "custom"]


def _prove(scope, provider, intent):  # noqa: F811
    e, p, s = scope
    return setup_actions._key_proof(
        None, s, p, provider, api_key=KEY,
        base_url="https://llm.example.test/v1" if provider == "custom" else "",
        model="m-test", actor=ACTOR, http=None, intent=intent, backend="database",
        db_engine=e)


@pytest.fixture(autouse=True)
def _custom_server_resolves(monkeypatch):
    """The custom server's name resolves (custom_model_http pins it): to a TEST-NET address the
    operator lists as their own model server. Only the wire is faked."""
    import socket

    real = socket.getaddrinfo

    def resolve(host, port, *a, **k):
        if str(host).rstrip(".") == "llm.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", port))]
        return real(host, port, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setenv(setup_checks.MODEL_PRIVATE_SERVERS_ENV, "llm.example.test")


def _active_holds(e, p):
    with e.connect() as c:
        return c.execute(text("SELECT count(*) FROM budget_reservations WHERE project_id=:p "
                              "AND status='active'"), {"p": p}).scalar_one()


@pytest.mark.parametrize("provider", KEYED)
def test_each_provider_proves_through_the_real_client(scope, provider, monkeypatch):  # noqa: F811
    e, p, _ = scope
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"usage": {"prompt_tokens": 3, "completion_tokens": 1}})

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(handler))
    result = _prove(scope, provider, f"ok-{provider}")
    assert result["ok"] is True, result.get("summary") or result.get("error")
    assert len(sent) == 1 and _active_holds(e, p) == 0


@pytest.mark.parametrize("provider", KEYED)
def test_a_request_boss_could_not_build_is_a_bug_and_releases_the_hold(scope, provider,  # noqa: F811
                                                                         monkeypatch):
    e, p, _ = scope

    def broken(self, *a, **k):
        raise TypeError("request() got an unexpected keyword argument 'extensions'")

    monkeypatch.setattr(httpx.Client, "build_request", broken)
    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(
        lambda r: pytest.fail("nothing may be sent")))
    result = _prove(scope, provider, f"bug-{provider}")
    assert result["ok"] is False
    assert result["not_sent"] == "boss_bug"
    assert not result.get("reconciliation_required")
    assert "A BOSS bug stopped the check" in result["summary"]
    assert "cannot tell whether" not in result["summary"]
    assert _active_holds(e, p) == 0
    with e.connect() as c:
        assert held_proofs(c, p) == []
        row = c.execute(text("SELECT status, result FROM receipts WHERE id=:r"),
                        {"r": result["receipt_id"]}).mappings().one()
        assert row["status"] == "failed"
        assert row["result"]["connection_outcome"]["kind"] == "not_sent"
        events = c.execute(text("SELECT count(*) FROM events WHERE project_id=:p AND "
                                "event_type='connection.proof_not_sent'"),
                           {"p": p}).scalar_one()
        assert events == 1
        everything = c.execute(text(
            "SELECT coalesce(string_agg(result::text, ''), '') FROM receipts WHERE project_id=:p"
        ), {"p": p}).scalar_one()
    assert KEY not in everything


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.WriteError,
                                   httpx.RemoteProtocolError])
def test_a_send_after_the_request_left_still_holds(scope, monkeypatch, error):  # noqa: F811
    """A failure after connecting may have been billed: that hold stays (unchanged)."""
    e, p, _ = scope

    def slow(request):
        raise error("failed after connecting", request=request)

    monkeypatch.setattr(setup_checks, "TRANSPORT", httpx.MockTransport(slow))
    result = _prove(scope, "openrouter", f"slow-{error.__name__}")
    assert result.get("reconciliation_required") is True and not result.get("not_sent")
    assert _active_holds(e, p) == 1
