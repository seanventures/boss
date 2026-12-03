"""A LOST LOGIN IS CONFIRMED TWICE BEFORE A CARD, AND WITHDRAWN WHEN A CALL WORKS (video 2,
laptop run 4, 2026-12-03).

"The Claude Code subscription login stopped working — sign in again?" was raised at 01:19:33,
17 s after the worker started, from the keep-alive's first look (`claude auth status` said
"loggedIn": false: the CLI's own login was absent while every build ran on BOSS's long-lived
token) — and the same card had been raised every hour before it. BOSS's own proof answered OK
6 s later and builds ran on the login at 01:27 and 01:35. These hold:

  * a look that finds BOSS holding the token builds run on is not "signed out";
  * one "signed out" look is a suspicion in the environment-blocker registry, never a card;
  * no look counts in the first minutes after the process starts;
  * a second look at least LOGIN_CONFIRM_GAP_SECONDS later confirms it: one card;
  * the watcher (environment_blockers.tick) is what looks again;
  * a look that works clears the suspicion, and a successful call on the login withdraws the card.

Real, disposable postgres (DATABASE_URL), every test in one rolled-back transaction; the CLI is
faked.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.db import ensure_schema
from boss_engine.services import environment_blockers as eb
from boss_engine.services import subscription_keepalive, subscription_sign_in

SOURCE = "anthropic_claude_code"
SIGNED_OUT = '{"loggedIn": false, "authMethod": "none"}'


@pytest.fixture(scope="module")
def pg_engine():
    url = os.environ.get("DATABASE_URL") or ""
    name = url.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not url or "test" not in name:
        pytest.skip("DATABASE_URL must name a disposable test database")
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        pytest.skip(f"disposable postgres is not reachable: {exc.__class__.__name__}")
    ensure_schema(engine)
    return engine


class _Same:
    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def begin(self):
        with self.connection.begin_nested():
            yield self.connection


@pytest.fixture()
def conn(pg_engine):
    with pg_engine.connect() as c:
        tx = c.begin()
        org, ws, proj = (f"org_{uuid.uuid4().hex[:8]}", f"ws_{uuid.uuid4().hex[:8]}",
                         f"proj_{uuid.uuid4().hex[:8]}")
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'LL')"), {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'LL')"),
                  {"w": ws, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES "
                       "(:p, :w, 'LL', :p)"), {"p": proj, "w": ws})
        c.execute(text(
            "INSERT INTO entitlement_sources (id, project_id, provider, source_id, source_kind,"
            " entitlement_kind, owner_type, owner_id, auth_method, connection_status)"
            " VALUES (:id, :p, 'claude_code', :s, 'subscription', 'quota', 'project', :p,"
            " 'official_cli_oauth', 'connected')"),
            {"id": f"ent_{uuid.uuid4().hex[:8]}", "p": proj, "s": SOURCE})
        # Whatever an earlier test left in the shared registry row is not this test's.
        state = eb._load(c, lock=True)
        state[eb.SUSPECTED] = {}
        eb._store(c, state)
        c.project_id = proj  # type: ignore[attr-defined]
        try:
            yield c
        finally:
            tx.rollback()


class _Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 3, 1, 19, 33, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture()
def world(conn, monkeypatch):
    clock = _Clock()
    looks: list[str] = []
    state = {"ping": (False, SIGNED_OUT), "uptime": 17.0, "token": False}
    monkeypatch.setattr(eb, "_now", clock)
    monkeypatch.setattr(eb, "process_uptime", lambda: state["uptime"])
    monkeypatch.setattr(subscription_sign_in, "sign_in_sources",
                        lambda settings=None: {SOURCE: "claude_code"})
    monkeypatch.setattr(subscription_keepalive, "_ping_claude_code",
                        lambda binary, spec: looks.append("look") or state["ping"])
    monkeypatch.setattr(subscription_keepalive, "_boss_token_held",
                        lambda provider, settings: state["token"])
    monkeypatch.setattr(subscription_keepalive, "_reprove", lambda *a, **k: 0)
    return clock, looks, state


def _cards(conn) -> int:
    return conn.execute(text(
        "SELECT count(*) FROM decisions WHERE project_id = :p AND status = 'pending' "
        "AND recommendation->>'action' = 'sign_in_to_subscription_again'"),
        {"p": conn.project_id}).scalar()


def _sweep(conn):
    subscription_keepalive.sweep(_Same(conn), settings=None, project_id=conn.project_id)


def test_a_look_right_after_start_and_a_single_look_raise_no_card(conn, world):
    clock, looks, state = world
    _sweep(conn)                                  # 17 s after start: does not count
    assert looks and _cards(conn) == 0
    assert eb.login_suspicions(conn)[0]["looks"] == []
    state["uptime"] = 900.0
    clock.now += timedelta(minutes=10)
    _sweep(conn)                                  # one look past the grace: a suspicion
    assert _cards(conn) == 0 and len(eb.login_suspicions(conn)[0]["looks"]) == 1
    clock.now += timedelta(seconds=eb.LOGIN_CONFIRM_GAP_SECONDS - 30)
    _sweep(conn)                                  # a second look too soon: still a suspicion
    assert _cards(conn) == 0


def test_two_looks_minutes_apart_confirm_it_and_the_watcher_takes_the_second(conn, world,
                                                                              monkeypatch):
    clock, looks, state = world
    state["uptime"] = 900.0
    _sweep(conn)
    assert _cards(conn) == 0
    clock.now += timedelta(seconds=eb.LOGIN_CONFIRM_GAP_SECONDS + 5)
    # THE ONE WATCHER (PR #440) looks again: its tick, no second loop.
    monkeypatch.setattr(eb, "refresh_readings", lambda *a, **k: {})
    monkeypatch.setattr(eb, "_unstick_orphans", lambda engine: [])
    from boss_engine import config

    monkeypatch.setattr(config, "get_settings", lambda: None)
    eb.tick(_Same(conn), probes={}, now=clock.now)
    assert _cards(conn) == 1 and eb.login_suspicions(conn) == []


def test_a_look_that_works_clears_the_suspicion(conn, world):
    clock, looks, state = world
    state["uptime"] = 900.0
    _sweep(conn)
    assert eb.login_suspicions(conn)
    state["ping"] = (True, '{"loggedIn": true, "authMethod": "claude.ai"}')
    clock.now += timedelta(minutes=5)
    _sweep(conn)
    assert eb.login_suspicions(conn) == [] and _cards(conn) == 0


def test_the_token_builds_run_on_is_not_signed_out(conn, world):
    clock, looks, state = world
    state.update(uptime=900.0, token=True)
    for _ in range(3):
        _sweep(conn)
        clock.now += timedelta(hours=1)
    assert looks == [] and eb.login_suspicions(conn) == [] and _cards(conn) == 0


def test_a_successful_call_on_the_login_withdraws_the_card(conn, world, monkeypatch):
    clock, looks, state = world
    monkeypatch.setattr(eb, "LOGIN_CONFIRM_GAP_SECONDS", 0)
    state["uptime"] = 900.0
    _sweep(conn)
    assert _cards(conn) == 1
    raised = conn.execute(text(
        "SELECT id, created_at FROM decisions WHERE project_id = :p AND status = 'pending' "
        "AND recommendation->>'action' = 'sign_in_to_subscription_again'"),
        {"p": conn.project_id}).mappings().one()
    from boss_engine.services import cleared_causes

    # A codex call says nothing about the Claude login.
    conn.execute(text(
        "INSERT INTO llm_calls (id, project_id, engine, ok, included_in_subscription, created_at)"
        " VALUES (:i, :p, 'codex', true, true, :at)"),
        {"i": f"llmc_{uuid.uuid4().hex[:12]}", "p": conn.project_id,
         "at": raised["created_at"] + timedelta(seconds=6)})
    assert cleared_causes.on_login_worked(conn, "codex") == [] and _cards(conn) == 1
    conn.execute(text(
        "INSERT INTO llm_calls (id, project_id, engine, ok, included_in_subscription, created_at)"
        " VALUES (:i, :p, 'claude_code', true, true, :at)"),
        {"i": f"llmc_{uuid.uuid4().hex[:12]}", "p": conn.project_id,
         "at": raised["created_at"] + timedelta(seconds=6)})
    assert cleared_causes.on_login_worked(conn, "claude_code") == [raised["id"]]
    assert _cards(conn) == 0
    note = conn.execute(text("SELECT status, resolution_note FROM decisions WHERE id = :d"),
                        {"d": raised["id"]}).mappings().one()
    assert note["status"] == "withdrawn" and "succeeded" in note["resolution_note"]


def test_every_successful_subscription_call_reaches_the_withdrawal():
    import inspect

    from boss_engine.services import llm_telemetry

    src = inspect.getsource(llm_telemetry.record_llm_call)
    assert "on_login_worked(c, str(engine_name))" in src and "if ok and included:" in src
