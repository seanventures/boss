"""Queued is not Running, on every surface (enterprise validation OBS-02).

The QA install had one build executing and two follow-ups waiting for the heavy slot: their runs
said status running, phase queued, and their jobs were still queued. Project › Work history
called all three Running. One definition now decides it (run_liveness.waiting_for_worker_sql /
executing_sql): a build that has not started and whose job no worker holds is queued. Every
surface that labels or counts running work reads it: the Work rows and their counts, the
project card's "N building" and Running count (cards.live_work), Observability's runs running
and in-flight stage, the MCP tools list_running_work and project_status, and the Live board's
missions (a workflow run whose builds all wait is "queued", not counted running).

Breaks if any of those calls a build that is waiting for a worker Running again.
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from apps.api.app import main
from boss_engine.services import agents_live_board, run_liveness, self_observability
from boss_engine.services.project_experience import cards, work
from boss_engine.tools.builtin import build_default_registry


@pytest.fixture
def project(engine):
    pid = f"q-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        db.execute(text("INSERT INTO projects (id, slug, name, workspace_id) SELECT :p, :p, 'Queue Truth', "
                        "workspace_id FROM projects WHERE id = 'boss-dogfood'"), {"p": pid})
    return pid


def _build(engine, pid, *, phase, job, title, wfr=None):
    rid = f"crun_q_{uuid.uuid4().hex[:10]}"
    ctx = {"workflow_run_id": wfr} if wfr else {}
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, state, "
            "finalize_ctx, created_at, updated_at) VALUES (:id, :p, 'running', :ph, :t, "
            "'{}'::jsonb, '{}'::jsonb, CAST(:f AS jsonb), now() - interval '3 minutes', now())"),
            {"id": rid, "p": pid, "ph": phase, "t": title, "f": json.dumps(ctx)})
        db.execute(text(
            "INSERT INTO jobs (id, project_id, kind, status, payload, attempt, max_attempts, "
            "lease_owner, lease_expires_at, heartbeat_at, on_behalf_of, chain, on_behalf_system) "
            "VALUES (:j, :p, 'code.task', :s, CAST(:pl AS jsonb), :a, 3, :o, :exp, :hb, "
            "'sys_worker', '[]'::jsonb, true)"),
            {"j": f"job_q_{uuid.uuid4().hex[:10]}", "p": pid, "s": job,
             "pl": json.dumps({"run_id": rid}), "a": 0 if job == "queued" else 1,
             "o": None if job == "queued" else "w-1",
             "exp": None if job == "queued" else "2999-01-01T00:00:00Z",
             "hb": None if job == "queued" else "2026-01-01T00:00:00Z"})
    return rid


@pytest.fixture
def three(engine, project):
    """Recipe Box executing; Tile Swap and CSV waiting for the slot (the QA records' shape)."""
    return {
        "executing": _build(engine, project, phase="implement", job="running", title="Recipe Box"),
        "starting": _build(engine, project, phase="queued", job="leased", title="Hello World"),
        "tile": _build(engine, project, phase="queued", job="queued", title="Tile Swap"),
        "csv": _build(engine, project, phase="queued", job="queued", title="CSV Quality Desk"),
    }


def test_the_one_definition(engine, project, three):
    with engine.connect() as db:
        waiting = set(db.execute(text(
            f"SELECT c.id FROM code_task_runs c WHERE c.project_id = :p AND "
            f"{run_liveness.waiting_for_worker_sql('c')}"), {"p": project}).scalars())
        executing = set(db.execute(text(
            f"SELECT c.id FROM code_task_runs c WHERE c.project_id = :p AND "
            f"{run_liveness.executing_sql('c')}"), {"p": project}).scalars())
    assert waiting == {three["tile"], three["csv"]}
    assert executing == {three["executing"], three["starting"]}


def test_work_rows_and_counts(engine, project, three):
    with engine.connect() as db:
        found = work.everything(db, project)
    by_title = {w["title"]: w["state"] for w in found}
    # Waiting builds are never Running. Planned, or needs_you when what they wait for is a
    # person's (no model, a budget cap: stuck_work.wait_reason), depending on the install.
    assert by_title.get("Tile Swap") in ("planned", "needs_you")
    assert by_title.get("CSV Quality Desk") in ("planned", "needs_you")
    assert by_title.get("Recipe Box") == "running"
    assert work.counts(found)["running"] == 2


def test_the_project_card(engine, project, three):
    with engine.connect() as db:
        live = cards.live_work(db, [project])[project]
    assert live["count"] == 2 and live["queued"] == 2


def test_observability(engine, project, three):
    with engine.connect() as db:
        metrics = self_observability.delivery_metrics(db, project)
        flights = self_observability.in_flight(db, project)
    assert metrics["runs_running"] == 2
    assert all(f["stage"] != "coding" for f in flights)   # no task: nothing is coding


def test_the_mcp_tools(engine, project, three):
    ctx = SimpleNamespace(begin=engine.begin, jobs=main.jobs)
    reg = build_default_registry()
    listed = reg.get("list_running_work").handler(ctx, project_id=project, actor="t", args={})
    assert {r["id"] for r in listed["running_code_tasks"]} == {three["executing"], three["starting"]}
    assert {r["id"] for r in listed["queued_code_tasks"]} == {three["tile"], three["csv"]}
    assert listed["count"] == 2 and listed["queued"] == 2
    status = reg.get("project_status").handler(ctx, project_id=project, actor="t", args={})
    assert status["running_code_tasks"] == 2 and status["queued_code_tasks"] == 2


def _workflow_run(engine, pid, *, status="running"):
    did, vid, rid = (f"{k}_q_{uuid.uuid4().hex[:8]}" for k in ("wfd", "wfv", "wfr"))
    with engine.begin() as db:
        db.execute(text("INSERT INTO workflow_definitions (id, project_id, workflow_key, name, "
                        "created_by, namespace) VALUES (:i, :p, :k, 'Ship it', 'test', 'product')"),
                   {"i": did, "p": pid, "k": did.replace("_", "-")})
        db.execute(text("INSERT INTO workflow_versions (id, project_id, workflow_definition_id, "
                        "version, spec, content_hash, created_by) VALUES (:i, :p, :d, 1, "
                        "'{\"steps\": []}'::jsonb, :h, 'test')"),
                   {"i": vid, "p": pid, "d": did, "h": uuid.uuid4().hex})
        db.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                        "workflow_version_id, actor, status, input) VALUES (:i, :p, :d, :v, 'ceo', "
                        ":s, '{}'::jsonb)"), {"i": rid, "p": pid, "d": did, "v": vid, "s": status})
    return rid


def test_a_workflow_run_whose_builds_all_wait_is_queued(engine, project):
    """Review of #387: a RUNNING workflow run whose only build waits for a worker counted as
    Running on the project card (its build is not counted apart when its run is live). The card
    and the Live board read one rule (run_liveness.workflow_waits_for_worker_sql)."""
    waiting_run, moving_run, bare_run = (_workflow_run(engine, project) for _ in range(3))
    _build(engine, project, phase="queued", job="queued", title="Follow-up", wfr=waiting_run)
    _build(engine, project, phase="implement", job="running", title="Feature", wfr=moving_run)
    _build(engine, project, phase="queued", job="queued", title="Second", wfr=moving_run)
    with engine.connect() as db:
        queued = agents_live_board.runs_waiting_for_a_worker(db, project)
        live = cards.live_work(db, [project])[project]
    assert queued == {waiting_run}
    # moving_run and bare_run (no build yet: other steps) run; waiting_run is queued.
    assert live["count"] == 2 and live["queued"] == 1
    assert "queued" in agents_live_board.NOT_RUNNING and "running" not in agents_live_board.NOT_RUNNING
