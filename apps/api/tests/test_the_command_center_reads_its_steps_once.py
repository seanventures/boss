"""The Command Center reads its runs' steps once, within a statement budget (console navigation
perf, 2026-12-08).

GET /v1/command-center/view took 1.1-5.2 s on the laptop install for a project with long-lived
runs, and /v1/agents/live-board (the same compose) 1.1 s. Profiled on a seeded project with 55
waiting runs of 12 steps each: `command_center.read` and `workflow_run_actions.load_runs` each
fetched every step of the last 60 runs with its whole `output` (build logs, review text) — the
same megabytes of JSON parsed twice per read, polled every 10 s. Now one query feeds both.

Breaks if a second reader of the steps comes back, or the view's statement count grows past its
budget (per-run reads creeping in). Real Postgres and the HelpDesk seed; no model, no GitHub.
"""
from __future__ import annotations

import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.project_experience_seed import seed

#: The whole view's statements on a warm process (memoised pulse/metrics/headroom): measured 102
#: after this fix. Generous enough for a new card; a statement per run or per step fails it.
VIEW_STATEMENTS = 120
EXTRA_RUNS = 30


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("cc-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def busy_project(world, engine) -> str:
    client = TestClient(main.app, raise_server_exceptions=False)
    slug = f"cc-{uuid.uuid4().hex[:6]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": "HelpDesk", "slug": slug})
    assert made.status_code == 201, made.text
    with engine.begin() as db:
        seed(db, slug)
        # Many runs waiting on a person, each with its steps and a long output, as on an install
        # whose runs have sat for weeks.
        src = db.execute(text(
            "SELECT r.id FROM workflow_runs r JOIN workflow_step_runs s ON s.workflow_run_id = r.id "
            "WHERE r.project_id = :p GROUP BY r.id ORDER BY count(*) DESC LIMIT 1"), {"p": slug}).scalar()
        for g in range(EXTRA_RUNS):
            rid = f"wfr_busy{g}_{uuid.uuid4().hex[:6]}"
            db.execute(text(
                "INSERT INTO workflow_runs SELECT (jsonb_populate_record(NULL::workflow_runs, "
                "to_jsonb(r) || jsonb_build_object('id', CAST(:rid AS text), 'dedupe_key', "
                "CAST(:rid AS text), 'status', 'waiting', 'updated_at', now() - make_interval(mins => :g)))).* "
                "FROM workflow_runs r WHERE r.id = :src"), {"rid": rid, "src": src, "g": g})
            db.execute(text(
                "INSERT INTO workflow_step_runs SELECT (jsonb_populate_record(NULL::workflow_step_runs, "
                "to_jsonb(s) || jsonb_build_object('id', 'wsr_' || md5(random()::text), 'workflow_run_id', "
                "CAST(:rid AS text), 'output', COALESCE(s.output, '{}'::jsonb) || "
                "jsonb_build_object('log', repeat('x', 4000))))).* "
                "FROM workflow_step_runs s WHERE s.workflow_run_id = :src"), {"rid": rid, "src": src})
    return slug


def test_the_view_reads_the_steps_once_and_stays_in_budget(world, busy_project):
    client = TestClient(main.app, raise_server_exceptions=False)
    statements: list[str] = []

    def on_exec(_conn, _cursor, statement, *_a):
        statements.append(" ".join(statement.split()))
    with world.acting_as(world.ctx(world.owner)):
        assert client.get(f"/v1/command-center/view?project_id={busy_project}").status_code == 200
        event.listen(Engine, "before_cursor_execute", on_exec)
        try:
            r = client.get(f"/v1/command-center/view?project_id={busy_project}")
        finally:
            event.remove(Engine, "before_cursor_execute", on_exec)
    assert r.status_code == 200, r.text
    # The heavy read: step rows WITH their output (light lookups of a step's decision stay).
    step_reads = [s for s in statements if "FROM workflow_step_runs" in s
                  and re.search(r"\boutput\b", s.split("FROM workflow_step_runs")[0])]
    # At most once — and on this warm read not at all: the first view read every step at its row
    # version, and nothing changed since (command_center._step_rows, API-wide stalls 2026-12-10).
    assert len(step_reads) <= 1, "the steps are read once for the whole view:\n" + "\n".join(
        s[:160] for s in step_reads)
    assert len(statements) <= VIEW_STATEMENTS, f"{len(statements)} statements for one view"
    # The board still reads the busy runs (nothing dropped to save the read).
    assert len(r.json()["missions"]) >= 1


def test_load_runs_given_the_rows_says_what_it_reads_itself(engine, busy_project):
    from boss_engine.services import command_center
    from boss_engine.services.workflow_run_actions import load_runs

    from apps.api.app.main import settings
    with engine.begin() as db:
        rows = command_center.read(db, settings, busy_project)
        ids = [r["id"] for r in rows["runs"]]
        assert len(ids) > EXTRA_RUNS // 2
        own = load_runs(db, busy_project, ids)
    with engine.begin() as db:
        step_rows = [dict(s) for s in db.execute(text(
            "SELECT s.id, s.workflow_run_id, s.step_id, s.step_kind, s.status, s.output, s.last_error, "
            "s.completed_at, s.updated_at, s.created_at, s.iteration, s.binding_snapshot "
            "FROM workflow_step_runs s WHERE s.workflow_run_id = ANY(:ids) "
            "ORDER BY s.created_at, s.iteration"), {"ids": ids}).mappings()]
        given = load_runs(db, busy_project, ids, prefetched=(rows["runs"], step_rows))
    assert given == own


def test_the_workflows_runs_list_reads_the_steps_once(world, busy_project):
    """/v1/delivery-workflows/runs (1.5-3 s live) read every step with its output, then
    `actions_for` read the runs and their steps again; one read feeds both now."""
    client = TestClient(main.app, raise_server_exceptions=False)
    statements: list[str] = []

    def on_exec(_conn, _cursor, statement, *_a):
        statements.append(" ".join(statement.split()))
    with world.acting_as(world.ctx(world.owner)):
        event.listen(Engine, "before_cursor_execute", on_exec)
        try:
            r = client.get(f"/v1/delivery-workflows/runs?project_id={busy_project}")
        finally:
            event.remove(Engine, "before_cursor_execute", on_exec)
    assert r.status_code == 200, r.text
    assert len(r.json()["runs"]) >= EXTRA_RUNS // 2
    step_reads = [s for s in statements if "FROM workflow_step_runs" in s
                  and re.search(r"\boutput\b", s.split("FROM workflow_step_runs")[0])]
    assert len(step_reads) == 1, "\n".join(s[:160] for s in step_reads)


def test_the_runs_lists_buttons_are_the_same_from_the_rows_it_read(engine, busy_project):
    from boss_engine.services import workflow_run_actions

    with engine.begin() as db:
        runs = [dict(r) for r in db.execute(text(
            "SELECT r.id, r.status, r.input, r.code_hold, v.spec FROM workflow_runs r "
            "JOIN workflow_versions v ON v.id = r.workflow_version_id WHERE r.project_id = :p"),
            {"p": busy_project}).mappings()]
        ids = [r["id"] for r in runs]
        steps = [dict(s) for s in db.execute(text(
            "SELECT id, workflow_run_id, step_id, step_kind, status, output, binding_snapshot, "
            "iteration, created_at, completed_at, updated_at, last_error FROM workflow_step_runs "
            "WHERE workflow_run_id = ANY(:ids) ORDER BY created_at, iteration"), {"ids": ids}).mappings()]
        own = workflow_run_actions.actions_for(db, busy_project, ids)
        given = workflow_run_actions.actions_for(db, busy_project, ids, prefetched=(runs, steps))
    assert given == own


def test_a_deploy_steps_run_context_from_the_rows_read_is_the_one_it_reads(engine, busy_project):
    from boss_engine.services import workflow_capability_runner as wcr

    with engine.begin() as db:
        runs = {r["id"]: dict(r) for r in db.execute(text(
            "SELECT r.id, r.input, v.spec, d.name AS workflow_name FROM workflow_runs r "
            "JOIN workflow_versions v ON v.id = r.workflow_version_id "
            "JOIN workflow_definitions d ON d.id = v.workflow_definition_id "
            "WHERE r.project_id = :p"), {"p": busy_project}).mappings()}
        steps = [dict(s) for s in db.execute(text(
            "SELECT id, workflow_run_id, step_id, step_kind, status, output, iteration, created_at, "
            "completed_at FROM workflow_step_runs WHERE workflow_run_id = ANY(:ids) "
            "ORDER BY created_at, iteration"), {"ids": list(runs)}).mappings()]
        for rid, run in runs.items():
            assert wcr.run_context_from(db, rid, steps, run) == wcr._run_context(db, rid), rid
