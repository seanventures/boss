"""A soak never marks the operator's real Codex or Claude login lost (soak_mode.py).

The soak masks every coding CLI's home in the build-executing containers, so from inside them
each connected login looks gone. With BOSS_SOAK_PAUSE_CLI_LOGINS=1 (and the scripted engine) the
keep-alive does not look, re-prove, mark or ask; nothing refreshes; nothing restores a login into
the CLI's home or syncs one to the store; and no check result is written onto a source. Once the
flag is gone (`soak.py disable`), every one of those paths runs again as usual.

No database: in soak mode each path must return before it touches its connection, engine or
files, which the tripwires below prove.
"""
from __future__ import annotations

import logging

import pytest

from boss_engine.services import (claude_login, cli_harness, codex_login, setup_actions,
                                  soak_mode, subscription_keepalive, subscription_sign_in)


class Tripwire:
    """A connection / engine / harness that fails the test the moment anything uses it."""

    def __init__(self, label: str):
        self._label = label

    def __getattr__(self, name):
        raise AssertionError(f"{self._label}.{name} was used: the login record was touched")


@pytest.fixture
def soak(monkeypatch):
    soak_mode.reset()
    monkeypatch.setenv("BOSS_SOAK_PAUSE_CLI_LOGINS", "1")
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    yield monkeypatch
    soak_mode.reset()


def _touch_nothing(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("a login path ran in soak mode")
    monkeypatch.setattr(subscription_sign_in, "sign_in_sources", boom)
    monkeypatch.setattr(subscription_keepalive, "_judge_look", boom)
    monkeypatch.setattr(subscription_keepalive, "_reprove", boom)
    monkeypatch.setattr(codex_login, "read_tokens", boom)


def test_in_soak_mode_the_keepalive_does_not_run_and_the_login_record_is_untouched(soak, caplog):
    _touch_nothing(soak)
    caplog.set_level(logging.INFO, logger="boss.soak_mode")
    db = Tripwire("engine")
    assert subscription_keepalive.sweep(db, Tripwire("settings"), "proj") == {
        "checked": 0, "reproved": 0, "paused": "soak_mode"}
    subscription_keepalive.recheck(db, {"project_id": "proj", "source_id": "s", "provider": "codex"})
    out = subscription_keepalive.record_cli_sign_out_check(
        Tripwire("connection"), project_id="proj", source_id="s", provider="codex",
        output='{"loggedIn": false}')
    assert out["status"] == "soak_mode" and not out["signed_out"] and not out["escalated"]
    assert codex_login.refresh_if_due() == {"result": "soak_mode"}
    assert claude_login.refresh_if_due() == {"result": "soak_mode"}
    restored = cli_harness.GenericCliCodeAgent._authorise_from_file(Tripwire("harness"))
    assert restored["authorised"] is None and "soak mode" in restored["reason"]
    synced = cli_harness.sync_rotated_credential(Tripwire("spec"), Tripwire("settings"))
    assert synced["state"] == "soak_mode" and not synced["synced"]
    setup_actions._record_model_check(Tripwire("connection"), "proj", "s",
                                      {"ok": False, "state": "login_expired"}, "system")
    said = [r.getMessage() for r in caplog.records]
    assert any("soak mode: subscription_keepalive.sweep paused" in m for m in said)
    assert len([m for m in said if "subscription_keepalive.sweep" in m]) == 1, "said once"


def test_after_disable_the_keepalive_resumes(monkeypatch):
    soak_mode.reset()
    monkeypatch.delenv("BOSS_SOAK_PAUSE_CLI_LOGINS", raising=False)
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    looked, reproved = [], []
    monkeypatch.setattr(subscription_sign_in, "sign_in_sources", lambda s: {"src-codex": "codex"})
    monkeypatch.setattr(subscription_keepalive, "_judge_look",
                        lambda e, s, p, sid, prov: looked.append((sid, prov)))
    monkeypatch.setattr(subscription_keepalive, "_reprove",
                        lambda e, s, p: reproved.append(p) or 1)
    assert subscription_keepalive.sweep(object(), object(), "proj") == {"checked": 1, "reproved": 1}
    assert looked == [("src-codex", "codex")] and reproved == ["proj"]
    monkeypatch.setattr(codex_login, "read_tokens", lambda home=None: None)
    assert codex_login.refresh_if_due() == {"result": "absent"}, "the refresher runs again"
    out = subscription_keepalive.record_cli_sign_out_check(
        _NotConnected(), project_id="proj", source_id="s", provider="codex", output="")
    assert out["status"] == "not_connected"


def test_the_flag_alone_never_pauses_a_real_install(monkeypatch, caplog):
    """Only a soak (scripted engine) may pause logins: on a real engine a stray flag must not
    hide a real sign-out."""
    soak_mode.reset()
    monkeypatch.setenv("BOSS_SOAK_PAUSE_CLI_LOGINS", "1")
    monkeypatch.delenv("BOSS_SCRIPTED_ENGINE", raising=False)
    caplog.set_level(logging.WARNING, logger="boss.soak_mode")
    assert not soak_mode.cli_logins_paused()
    assert not soak_mode.paused("subscription_keepalive.sweep")
    assert any("IGNORED" in r.getMessage() for r in caplog.records)


class _NotConnected:
    """Answers the keep-alive's connection-status query with "no such source"."""

    def execute(self, *_a, **_k):
        return self

    def first(self):
        return None

    def fetchone(self):
        return None

    def mappings(self):
        return self

    def scalar(self):
        return None
