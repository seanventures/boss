"""No GitHub token is minted inside a caller's written transaction (API-wide stalls, second
round, 2026-12-10).

After #517 reused control-plane tokens for half their life, the laptop still logged
"github_app.POST cannot run inside a written database transaction" in bursts of one to four
every ~5 minutes (13:48:45, 13:54:14, 13:59:26, 14:04:31): the reuse window closed, and the
first caller after it minted — the workflow advancer's CI and merge looks (`_look_at_ci`,
`_follow_merge`, `_start_ci_wait`), inside the tick's transaction that holds the run's row lock.
The warning could not say who; it now names the caller's frames.

These hold, on a real database:

  * a background loop that asks for the same repository's token every 30 s, each time inside a
    transaction that holds a row lock, mints inside it only once (its very first ask); every
    later token is minted ahead by the identity maintenance pass, with no transaction open and
    no connection checked out while it talks to GitHub;
  * a repository nobody asks for any more is not renewed;
  * the guard's warning names the code that held the transaction.
"""
from __future__ import annotations

import logging
import uuid

import pytest
from sqlalchemy import text

from boss_engine import db as boss_db
from boss_engine.identity import github_app, github_setup, maintenance

TICK_SECONDS = 30.0
MINUTES = 20


class _GitHub:
    def __init__(self, engine) -> None:  # noqa: ANN001
        self.engine = engine
        self.mints: list[dict] = []

    def _token(self, repos, permissions, where: str) -> github_app.InstallationToken:  # noqa: ANN001
        self.mints.append({"where": where, "in_written_tx": boss_db.in_written_transaction(),
                           "checked_out": self.engine.pool.checkedout()})
        return github_app.InstallationToken(token=f"ghs_test_{uuid.uuid4().hex}",
                                            repositories=tuple(repos),
                                            permissions=dict(permissions))

    def mint(self, repos, permissions, *, db):  # noqa: ANN001 — the caller's inline mint
        return self._token(repos, permissions, "caller")

    def prepare(self, repos, permissions, *, db):  # noqa: ANN001
        return github_app.PreparedMint(installation_id="7", jwt="jwt", body={},
                                       repos=tuple(repos), permissions=dict(permissions))

    def mint_prepared(self, prepared):  # noqa: ANN001 — the maintenance pass's mint
        return self._token(prepared.repos, prepared.permissions, "ahead")


@pytest.fixture()
def github(engine, monkeypatch):
    gh = _GitHub(engine)
    clock = [10_000.0]
    monkeypatch.setattr(github_setup, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(github_setup, "app_config",
                        lambda db, org_id=None: {"source": "setup", "app_id": "1",
                                                 "installation_id": "7", "slug": "boss"})
    monkeypatch.setattr(github_setup, "app_ready", lambda db, org_id=None: True)
    monkeypatch.setattr(github_setup, "installation_for_owner", lambda db, owner: None)
    monkeypatch.setattr(github_setup, "control_plane_permissions",
                        lambda db, full: dict(github_setup.CONTROL_PLANE_PERMISSIONS))
    monkeypatch.setattr(github_app, "mint_installation_token", gh.mint)
    monkeypatch.setattr(github_app, "prepare_installation_token", gh.prepare)
    monkeypatch.setattr(github_app, "mint_prepared", gh.mint_prepared)
    monkeypatch.setattr(github_app, "revoke_installation_token", lambda token: True)
    monkeypatch.setattr(github_setup, "_UNSCOPED", [])
    monkeypatch.setattr(github_setup, "_REUSABLE", {})
    monkeypatch.setattr(github_setup, "_ASKED", {})
    gh.clock = clock  # type: ignore[attr-defined]
    return gh


def _a_ci_look(engine, repo: str = "shop") -> str:  # noqa: ANN001
    """What the advancer's tick does around a CI look: the run's row lock, then the token."""
    with boss_db.begin(engine) as c:
        c.execute(text("SELECT id FROM workflow_runs LIMIT 1 FOR UPDATE"))
        assert boss_db.in_written_transaction()
        return github_setup.control_plane_token(c, "acme", repo) or ""


def test_a_loop_in_a_written_transaction_mints_only_its_first_token(engine, github):
    seen: set[str] = set()
    for _ in range(int(MINUTES * 60 / TICK_SECONDS)):
        seen.add(_a_ci_look(engine))
        # The identity maintenance pass, as it runs every 30 s in this process.
        github_setup.refresh_reusable_tokens(engine)
        github_setup.sweep_control_plane_tokens()
        github.clock[0] += TICK_SECONDS
    in_tx = [m for m in github.mints if m["in_written_tx"]]
    assert len(in_tx) == 1, github.mints[:5]              # the cold first ask, nothing after
    ahead = [m for m in github.mints if m["where"] == "ahead"]
    assert ahead and all(not m["in_written_tx"] and m["checked_out"] == 0 for m in ahead), ahead
    # Renewed, not minted per ask: one token per ~(reuse window - REFRESH_BEFORE_SECONDS).
    window = github_setup.reuse_seconds() - github_setup.REFRESH_BEFORE_SECONDS
    assert len(github.mints) <= MINUTES * 60 / window + 2, len(github.mints)
    assert all(seen)                                      # every ask got a token


def test_a_repository_nobody_asks_for_is_not_renewed(engine, github):
    _a_ci_look(engine)
    for _ in range(int(2 * github_setup.reuse_seconds() / TICK_SECONDS)):
        github_setup.refresh_reusable_tokens(engine)
        github.clock[0] += TICK_SECONDS
    assert len(github.mints) <= 2                         # the ask, at most one renewal
    assert github_setup._ASKED == {}


def test_the_maintenance_pass_renews_them(engine, github):
    _a_ci_look(engine)
    github.clock[0] += github_setup.reuse_seconds() - github_setup.REFRESH_BEFORE_SECONDS + 1
    out = maintenance.tick(engine)
    assert out.get("control_plane_tokens_renewed") == 1, out
    assert [m["where"] for m in github.mints] == ["caller", "ahead"]


def test_the_warning_names_who_held_the_transaction(engine, caplog, monkeypatch):
    monkeypatch.delenv(boss_db.STRICT_TX_GUARD_ENV, raising=False)
    with caplog.at_level(logging.WARNING, logger="boss.db"):
        with boss_db.begin(engine) as c:
            c.execute(text("SELECT id FROM workflow_runs LIMIT 1 FOR UPDATE"))
            boss_db.assert_not_in_written_tx("github_app.POST")
    line = next(r.getMessage() for r in caplog.records
                if "cannot run inside a written database transaction" in r.getMessage())
    assert "test_no_github_call_inside_a_written_transaction.py" in line, line
    assert "test_the_warning_names_who_held_the_transaction" in line, line
