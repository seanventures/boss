"""Org-wide facts are read once per console read, not once per project (API capacity, 2026-12-09).

The console's burst on a project switch came to ~7,000 SQL statements on a 28-project install,
all served by one API process: reads that took 10-170 ms alone took 2-10 s together. Many of them
asked the same question again: the Projects summary looked up each project's org, the org's model
home and its `models.*` settings once per card (three statements a time, in a savepoint), and
Setup re-read the org's settings at every model-routing decision (352 statements for one Setup).

boss_engine/read_memo.py keeps those answers for the rest of ONE GET request. These tests hold
its rules: only a GET or HEAD; never across requests; a write to a table a kept read reads ends
it; never older than MAX_AGE_SECONDS; a caller gets a copy. And they hold the outcome: the
summary and Setup read the org's facts a bounded number of times, however many projects there
are. Breaks if a per-project org lookup creeps back, or if the memo ever outlives its rules.
Real Postgres and the HelpDesk seed; no model, no GitHub.
"""
from __future__ import annotations

import re
import uuid
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.project_experience_seed import seed
from boss_engine import read_memo
from boss_engine.services import org_models, project_settings

#: org_models.org_of's own statement (other readers join the same tables with other filters).
ORG_OF = re.compile(r"SELECT w\.org_id FROM projects p JOIN workspaces w ON w\.id = p\.workspace_id "
                    r"WHERE p\.id = %\(p\)s")
ORG_SETTINGS = re.compile(r"\bFROM org_settings\b", re.I)
#: org_models.org_values's own statement (its LIKE pattern is escaped in the compiled SQL).
ORG_VALUES = re.compile(r"SELECT key, value FROM org_settings WHERE org_id = %\(o\)s AND key LIKE")


class Statements:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def __enter__(self) -> "Statements":
        event.listen(Engine, "before_cursor_execute", self._on)
        return self

    def __exit__(self, *exc) -> None:
        event.remove(Engine, "before_cursor_execute", self._on)

    def _on(self, _conn, _cursor, statement, *_a) -> None:
        self.seen.append(statement)

    def count(self, pattern: re.Pattern) -> int:
        return sum(1 for s in self.seen if pattern.search(s))


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("memo-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _projects(world, client, engine, count: int, full: int = 0) -> list[str]:
    ids = []
    for i in range(count):
        slug = f"memo-{uuid.uuid4().hex[:6]}"
        with world.acting_as(world.ctx(world.owner)):
            made = client.post("/v1/projects", json={"name": f"Memo {i}", "slug": slug})
        assert made.status_code == 201, made.text
        if i < full:
            with engine.begin() as db:
                seed(db, slug)
        ids.append(slug)
    return ids


@contextmanager
def a_get_request():
    """The memo a GET request has. Opened AFTER the test's own setup requests: the test client
    runs the app in a copy of this context, so a POST made inside would close it (a write)."""
    token = read_memo.start()
    try:
        yield
    finally:
        read_memo.close()
        read_memo.reset(token)


# ── the rules ─────────────────────────────────────────────────────────────────────────────────

def test_outside_a_request_every_call_reads_the_database(world, client, engine):
    [p] = _projects(world, client, engine, 1)
    with engine.connect() as db, Statements() as seen:
        for _ in range(3):
            assert org_models.org_of(db, p)
    assert seen.count(ORG_OF) == 3


def test_inside_a_read_it_is_read_once_and_each_caller_gets_its_own_copy(world, client, engine):
    [p] = _projects(world, client, engine, 1)
    with a_get_request(), engine.connect() as db, Statements() as seen:
        org = org_models.org_of(db, p)
        assert org_models.org_of(db, p) == org
        first = project_settings.get_own(db, p)
        first["mutated by a caller"] = True
        assert "mutated by a caller" not in project_settings.get_own(db, p)
    assert seen.count(ORG_OF) == 1
    assert sum(1 for s in seen.seen if "FROM project_settings WHERE project_id" in s) == 1


def test_a_write_to_what_it_read_ends_it_and_other_writes_do_not(world, client, engine):
    [p] = _projects(world, client, engine, 1)
    with a_get_request(), engine.begin() as db, Statements() as seen:
        org = org_models.org_of(db, p)
        # A GET's unrelated write (Setup expires stale budget holds) leaves the memo open...
        db.execute(text("UPDATE budget_reservations SET status = status WHERE false"))
        assert read_memo.active()
        org_models.org_of(db, p)
        assert seen.count(ORG_OF) == 1
        # ...a write to org_settings ends it, and every later read is live.
        org_models.write_org(db, org, "home", {"project_id": p}, "memo-test")
        assert not read_memo.active()
        assert org_models.home_project(db, org) == p
        org_models.org_of(db, p)
        assert seen.count(ORG_OF) == 2


def test_a_failed_read_is_answered_but_never_kept(world, client, engine, monkeypatch):
    """org_of / org_values / org_row answer None / {} when their read fails, as before; a
    transient error is not kept for the rest of the request, and neither is an answer that was
    built on one."""
    [p] = _projects(world, client, engine, 1)
    failing = [True]
    real_nested = org_models._nested

    def flaky(connection):
        if failing[0]:
            raise RuntimeError("the database blinked")
        return real_nested(connection)
    monkeypatch.setattr(org_models, "_nested", flaky)
    with a_get_request(), engine.connect() as db:
        assert org_models.org_of(db, p) is None
        assert org_models.org_values(db, p) == {}
        assert org_models.org_row(db, "org_x", "home") is None
        failing[0] = False
        with Statements() as seen:
            assert org_models.org_of(db, p), "read again, and answered"
            org_models.org_values(db, p)
        assert seen.count(ORG_OF) == 1
        assert seen.count(ORG_VALUES) == 1
        with Statements() as seen:
            org_models.org_of(db, p)
            org_models.org_values(db, p)
        assert seen.seen == [], "the real answers are kept"


def test_outside_a_request_a_failed_read_still_answers_its_fallback(monkeypatch):
    def broken(connection):
        raise RuntimeError("no database")
    monkeypatch.setattr(org_models, "_nested", broken)
    assert org_models.org_of(object(), "p") is None
    assert org_models.org_values(object(), "p", org_id="org_x") == {}
    assert org_models.org_row(object(), "org_x", "home") is None


@pytest.mark.parametrize("statement, write", [
    ("SELECT 1", False),
    ("SAVEPOINT sa_savepoint_1", False),
    ("  insert into org_settings (org_id) values (1)", True),
    ("UPDATE project_settings SET value = 1", True),
    ("DELETE FROM projects WHERE id = 'x'", True),
    ("SELECT * FROM projects WHERE id = 'x' FOR UPDATE", True),
    ("SELECT * FROM projects WHERE id = 'x' FOR NO KEY UPDATE", True),
    ("WITH gone AS (DELETE FROM org_settings WHERE false RETURNING 1) SELECT * FROM gone", True),
    ("WITH x AS (SELECT 1) SELECT * FROM x", False),
    ("TRUNCATE project_settings", True),
])
def test_what_counts_as_a_write(statement, write):
    assert read_memo.is_write(statement) is write


def test_only_a_write_naming_a_kept_table_ends_it():
    assert read_memo.touches_kept("UPDATE org_settings SET value = 1")
    assert read_memo.touches_kept("INSERT INTO projects (id) VALUES ('x')")
    assert not read_memo.touches_kept("UPDATE budget_reservations SET status = 'expired'")
    assert not read_memo.touches_kept("SELECT * FROM org_settings")


def test_a_kept_read_must_name_its_tables():
    with pytest.raises(ValueError):
        read_memo.per_read("nothing", tables=())


def test_an_answer_is_never_older_than_its_limit(world, client, engine, monkeypatch):
    [p] = _projects(world, client, engine, 1)
    clock = [1000.0]
    monkeypatch.setattr(read_memo.time, "monotonic", lambda: clock[0])
    with a_get_request(), engine.connect() as db, Statements() as seen:
        org_models.org_of(db, p)
        clock[0] += read_memo.MAX_AGE_SECONDS / 2
        org_models.org_of(db, p)
        clock[0] += read_memo.MAX_AGE_SECONDS
        org_models.org_of(db, p)
    assert seen.count(ORG_OF) == 2


def test_only_a_get_or_head_has_a_memo_and_it_closes_with_the_request():
    kept: list[dict] = []

    def where(request):   # a sync endpoint: the threadpool, as the API's handlers run
        kept.append(read_memo.MEMO.get())
        return JSONResponse({"active": read_memo.active()})

    app = read_memo.ReadMemoMiddleware(Starlette(routes=[
        Route("/x", where, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])]))
    with TestClient(app) as c:
        assert c.get("/x").json() == {"active": True}
        for verb in ("post", "put", "patch", "delete"):
            assert getattr(c, verb)("/x").json() == {"active": False}, verb
    assert kept[0] is not None and kept[0].get(read_memo._OFF), \
        "the GET's memo is closed once the request ends (a task still holding it reads live)"
    assert all(m is None for m in kept[1:])
    assert read_memo.MEMO.get() is None


def test_two_requests_never_share_answers(world, client, engine):
    """Each GET starts empty: what one request read, the next reads again."""
    [p] = _projects(world, client, engine, 1, full=1)
    with world.acting_as(world.ctx(world.owner)), Statements() as seen:
        client.get(f"/v1/setup?project_id={p}")
        once = seen.count(ORG_OF)
        client.get(f"/v1/setup?project_id={p}")
    assert once >= 1 and seen.count(ORG_OF) == 2 * once


# ── the outcome ───────────────────────────────────────────────────────────────────────────────

def test_the_summary_reads_the_orgs_facts_a_bounded_number_of_times(world, client, engine):
    """However many projects: org lookups do not grow with the cards (they were 2 per project for
    the org, 4 for the org's model home: 168 + 56 savepoints on a 28-project install)."""
    def counts(n: int) -> tuple[int, int]:
        projects = _projects(world, client, engine, n, full=min(2, n))
        with world.acting_as(world.ctx(world.owner)), Statements() as seen:
            r = client.get("/v1/projects/summary")
        assert r.status_code == 200, r.text
        assert {p for p in projects} <= {c["id"] for c in r.json()["items"]}
        return seen.count(ORG_OF), seen.count(ORG_SETTINGS)

    small = counts(2)
    large = counts(8)     # 10 projects now
    assert large[0] <= small[0] + 1, f"org lookups grew with projects: {small} → {large}"
    assert large[1] <= small[1] + 1, f"org settings reads grew with projects: {small} → {large}"


def test_setup_reads_the_orgs_settings_once(world, client, engine):
    """Setup asked for the org and its `models.*` settings at every routing decision (29 org
    lookups and 30 settings reads for one Setup)."""
    [p] = _projects(world, client, engine, 1, full=1)
    with world.acting_as(world.ctx(world.owner)), Statements() as seen:
        r = client.get(f"/v1/setup?project_id={p}")
    assert r.status_code == 200, r.text
    # org_models.org_of once; setup_view._builds_reach, setup_accounts and embedding_slot run the
    # same statement themselves, once each.
    assert seen.count(ORG_OF) <= 4, seen.count(ORG_OF)
    assert 1 <= seen.count(ORG_VALUES) <= 2, seen.count(ORG_VALUES)
