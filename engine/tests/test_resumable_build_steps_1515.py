"""Tests for resumable recorded build steps and worker-side execution (BOSSAPP-1515).

Proves:
1. Full 8-step governed build sequence (workspace -> design -> plan -> write ->
   test -> review -> repair -> pr) durably records each step's result and checkpoint.
2. Killing/interrupting mid-build (after workspace, design, plan complete and during
   write) and restarting resumes at write with EXACT call count == 1 for every
   finished step — never repeating completed steps — and restores recorded outputs
   and checkpoints.
3. Step failures record visible errors and retry only the failed step.
4. Worker-side step execution (execute_build_step_in_worker + code.task.step job)
   runs the full build in the worker process without calling the blocking API route.
5. GET /v1/code-tasks/{run_id}/steps enforces P.CODE_TASK_READ and project scope.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from apps.api.app.routers import build_steps as build_steps_router_mod
from apps.worker.boss_worker import runner as worker_runner
from apps.worker.boss_worker.control_plane import LeasedJob
from boss_engine.identity import P, access_of
from boss_engine.services import build_steps
from boss_engine.services import governed_code_task_service as gcts


def _make_sqlite_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE code_task_runs ("
                "  id TEXT PRIMARY KEY,"
                "  project_id TEXT NOT NULL,"
                "  status TEXT NOT NULL DEFAULT 'running',"
                "  phase TEXT NOT NULL DEFAULT 'queued',"
                "  title TEXT NOT NULL,"
                "  finalize_ctx TEXT NOT NULL DEFAULT '{}',"
                "  updated_at TIMESTAMP"
                ")"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE build_recorded_steps ("
                "  id TEXT PRIMARY KEY,"
                "  project_id TEXT NOT NULL,"
                "  run_id TEXT NOT NULL,"
                "  step_name TEXT NOT NULL,"
                "  step_index INTEGER NOT NULL,"
                "  attempt INTEGER NOT NULL DEFAULT 1,"
                "  status TEXT NOT NULL DEFAULT 'pending',"
                "  input_snapshot TEXT NOT NULL DEFAULT '{}',"
                "  result TEXT NOT NULL DEFAULT '{}',"
                "  checkpoint TEXT NOT NULL DEFAULT '{}',"
                "  worker_id TEXT,"
                "  started_at TIMESTAMP,"
                "  completed_at TIMESTAMP,"
                "  error TEXT,"
                "  created_at TIMESTAMP,"
                "  updated_at TIMESTAMP,"
                "  UNIQUE (run_id, step_name, attempt)"
                ")"
            )
        )
    return engine


def _seed_run(engine, *, project_id: str = "proj_1", run_id: str = "crun_1") -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO code_task_runs (id, project_id, status, phase, title) "
                "VALUES (:id, :project_id, 'running', 'coding', 'Resumable build test')"
            ),
            {"id": run_id, "project_id": project_id},
        )


def _recording_handlers(
    call_counts: dict[str, int],
    *,
    fail_on: dict[tuple[str, int], BaseException] | None = None,
    seen_prior: dict[str, dict[str, Any]] | None = None,
    skip_steps: set[str] | None = None,
) -> dict[str, Any]:
    fail_map = fail_on or {}
    skips = skip_steps or set()

    def _make(step_name: str):
        def _handler(ctx: build_steps.BuildStepContext):
            call_counts[step_name] = call_counts.get(step_name, 0) + 1
            if seen_prior is not None:
                seen_prior[step_name] = {
                    "attempt": ctx.attempt,
                    "prior_results": dict(ctx.prior_results),
                    "prior_checkpoints": dict(ctx.prior_checkpoints),
                    "worker_id": ctx.worker_id,
                }
            exc = fail_map.get((step_name, ctx.attempt))
            if exc is not None:
                raise exc
            if step_name in skips:
                return build_steps.StepOutcome(
                    result={"skipped_step": step_name},
                    checkpoint={"step": step_name, "skipped": True},
                    skipped=True,
                    skip_reason="clean_review_no_repair_needed",
                )
            return build_steps.StepOutcome(
                result={"step": step_name, "artifact": f"{step_name}_out_v{ctx.attempt}"},
                checkpoint={"step": step_name, "git_sha": f"sha_{step_name}_{ctx.attempt}"},
            )

        return _handler

    return {step: _make(step) for step in build_steps.BUILD_STEP_ORDER}


def test_full_eight_step_sequence_records_durable_results_and_checkpoints():
    engine = _make_sqlite_engine()
    _seed_run(engine)
    call_counts: dict[str, int] = {}
    seen_prior: dict[str, dict[str, Any]] = {}

    out = build_steps.run_build_steps_resumable(
        engine,
        project_id="proj_1",
        run_id="crun_1",
        handlers=_recording_handlers(call_counts, seen_prior=seen_prior),
        worker_id="worker-alpha",
    )

    assert out["status"] == "completed"
    assert out["executed_steps"] == list(build_steps.BUILD_STEP_ORDER)
    assert out["resumed_steps"] == []
    assert all(call_counts[s] == 1 for s in build_steps.BUILD_STEP_ORDER)

    # Every later step saw the durable results and checkpoints of earlier steps.
    assert seen_prior["pr"]["prior_results"]["workspace"]["artifact"] == "workspace_out_v1"
    assert seen_prior["pr"]["prior_checkpoints"]["write"]["git_sha"] == "sha_write_1"

    with engine.connect() as conn:
        assert build_steps.next_pending_step(conn, "crun_1", project_id="proj_1") is None
        summary = build_steps.build_resume_summary(conn, "crun_1", project_id="proj_1")
        assert summary["is_complete"] is True
        assert summary["resumable"] is False
        assert summary["completed_steps"] == list(build_steps.BUILD_STEP_ORDER)
        assert all(s["worker_id"] == "worker-alpha" for s in summary["steps"])


def test_kill_mid_build_resumes_at_interrupted_step_without_repeating_finished_steps():
    """BOSSAPP-1515 acceptance: kill API/worker mid-build; resume at exact interrupted step."""
    engine = _make_sqlite_engine()
    _seed_run(engine)
    call_counts: dict[str, int] = {}
    seen_prior_before_kill: dict[str, dict[str, Any]] = {}

    # Simulate hard API/worker kill during 'write' (after workspace, design, plan completed).
    handlers_run1 = _recording_handlers(
        call_counts,
        fail_on={("write", 1): SystemExit("simulated API kill mid-build")},
        seen_prior=seen_prior_before_kill,
    )

    with pytest.raises(SystemExit, match="simulated API kill mid-build"):
        build_steps.run_build_steps_resumable(
            engine,
            project_id="proj_1",
            run_id="crun_1",
            handlers=handlers_run1,
            worker_id="worker-before-crash",
        )

    assert call_counts == {"workspace": 1, "design": 1, "plan": 1, "write": 1}

    with engine.connect() as conn:
        completed = build_steps.load_completed_steps(conn, "crun_1", project_id="proj_1")
        assert set(completed.keys()) == {"workspace", "design", "plan"}
        assert build_steps.next_pending_step(conn, "crun_1", project_id="proj_1") == "write"
        mid_summary = build_steps.build_resume_summary(conn, "crun_1", project_id="proj_1")
        assert mid_summary["resumable"] is True
        assert mid_summary["next_step"] == "write"

    # Restart with a fresh BuildStepRunner and a new worker_id.
    seen_prior_after_restart: dict[str, dict[str, Any]] = {}
    handlers_run2 = _recording_handlers(call_counts, seen_prior=seen_prior_after_restart)
    resumed = build_steps.BuildStepRunner(engine, worker_id="worker-after-restart").run(
        project_id="proj_1",
        run_id="crun_1",
        handlers=handlers_run2,
    )

    assert resumed["status"] == "completed"
    assert resumed["resumed_steps"] == ["workspace", "design", "plan"]
    assert resumed["executed_steps"] == ["write", "test", "review", "repair", "pr"]

    # CRITICAL INVARIANT: finished steps were NEVER repeated!
    assert call_counts["workspace"] == 1
    assert call_counts["design"] == 1
    assert call_counts["plan"] == 1
    # Interrupted step ran attempt #1 (killed) and attempt #2 (succeeded).
    assert call_counts["write"] == 2
    assert call_counts["test"] == 1
    assert call_counts["review"] == 1
    assert call_counts["repair"] == 1
    assert call_counts["pr"] == 1

    # Write attempt #2 received restored outputs & checkpoints from workspace, design, plan.
    assert seen_prior_after_restart["write"]["attempt"] == 2
    assert seen_prior_after_restart["write"]["worker_id"] == "worker-after-restart"
    assert seen_prior_after_restart["write"]["prior_results"]["plan"]["artifact"] == "plan_out_v1"
    assert (
        seen_prior_after_restart["write"]["prior_checkpoints"]["workspace"]["git_sha"]
        == "sha_workspace_1"
    )
    assert "workspace" not in seen_prior_after_restart
    assert "design" not in seen_prior_after_restart
    assert "plan" not in seen_prior_after_restart


def test_step_failure_records_error_and_retry_only_reruns_failed_step():
    engine = _make_sqlite_engine()
    _seed_run(engine)
    call_counts: dict[str, int] = {}

    handlers_fail = _recording_handlers(
        call_counts,
        fail_on={("test", 1): RuntimeError("pytest container OOM")},
    )
    with pytest.raises(RuntimeError, match="pytest container OOM"):
        build_steps.run_build_steps_resumable(
            engine,
            project_id="proj_1",
            run_id="crun_1",
            handlers=handlers_fail,
            worker_id="worker-1",
        )

    with engine.connect() as conn:
        rows = build_steps.load_recorded_steps(conn, "crun_1", project_id="proj_1")
        test_row = [r for r in rows if r["step_name"] == "test"][0]
        assert test_row["status"] == "failed"
        assert "pytest container OOM" in (test_row["error"] or "")
        assert build_steps.next_pending_step(conn, "crun_1", project_id="proj_1") == "test"

    # Retry completes from 'test' without repeating workspace/design/plan/write.
    resumed = build_steps.run_build_steps_resumable(
        engine,
        project_id="proj_1",
        run_id="crun_1",
        handlers=_recording_handlers(call_counts),
        worker_id="worker-2",
    )
    assert resumed["resumed_steps"] == ["workspace", "design", "plan", "write"]
    assert resumed["executed_steps"] == ["test", "review", "repair", "pr"]
    assert call_counts["workspace"] == 1
    assert call_counts["design"] == 1
    assert call_counts["plan"] == 1
    assert call_counts["write"] == 1
    assert call_counts["test"] == 2


def test_cannot_restart_already_completed_step_and_skipped_steps_stay_done():
    engine = _make_sqlite_engine()
    _seed_run(engine)
    call_counts: dict[str, int] = {}

    res = build_steps.run_build_steps_resumable(
        engine,
        project_id="proj_1",
        run_id="crun_1",
        handlers=_recording_handlers(call_counts, skip_steps={"repair"}),
        worker_id="worker-1",
    )
    assert res["status"] == "completed"

    with engine.begin() as conn:
        with pytest.raises(build_steps.StepAlreadyCompletedError):
            build_steps.record_step_start(
                conn,
                project_id="proj_1",
                run_id="crun_1",
                step_name="design",
            )
        rows = build_steps.load_recorded_steps(conn, "crun_1")
        repair_row = [r for r in rows if r["step_name"] == "repair"][0]
        assert repair_row["status"] == "skipped"
        assert repair_row["result"]["skip_reason"] == "clean_review_no_repair_needed"

    # Re-running the completed build executes zero handlers.
    res2 = build_steps.run_build_steps_resumable(
        engine,
        project_id="proj_1",
        run_id="crun_1",
        handlers=_recording_handlers(call_counts, skip_steps={"repair"}),
        worker_id="worker-2",
    )
    assert res2["executed_steps"] == []
    assert res2["resumed_steps"] == list(build_steps.BUILD_STEP_ORDER)
    assert call_counts["repair"] == 1


def test_worker_side_step_executor_runs_in_worker_without_blocking_api():
    engine = _make_sqlite_engine()
    _seed_run(engine, project_id="proj_w", run_id="crun_w")
    call_counts: dict[str, int] = {}
    handlers = _recording_handlers(call_counts)

    # 1) Single-step worker execution advances exactly one step per invocation.
    step1 = worker_runner.execute_build_step_in_worker(
        engine,
        project_id="proj_w",
        run_id="crun_w",
        worker_id="worker-node-1",
        handlers=handlers,
        single_step=True,
    )
    assert step1["step_name"] == "workspace"
    assert step1["done"] is False
    assert step1["next_step"] == "design"
    assert call_counts == {"workspace": 1}

    # 2) Dispatch through worker execute_job(kind="code.task.step") finishes the remaining steps
    #    in the worker process and NEVER calls client.run_code_task (the 7200 s API endpoint).
    class FakeWorkerClient:
        worker_id = "worker-node-2"

        def __init__(self, eng):
            self.engine = eng
            self.api_step_calls = 0

        def run_code_task(self, payload):  # pragma: no cover - must never be called
            self.api_step_calls += 1
            raise AssertionError("code.task.step must run in worker, not POST /v1/code-tasks/step")

    prev_handlers = worker_runner.get_worker_build_step_handlers()
    try:
        worker_runner.register_worker_build_step_handlers(handlers)
        client = FakeWorkerClient(engine)
        job = LeasedJob(
            id="job_step_1",
            project_id="proj_w",
            task_id="task_1",
            kind="code.task.step",
            payload={"run_id": "crun_w"},
            lease_token="lease_tok_1",
            lease_expires_at="2026-11-29T13:00:00Z",
            attempt=1,
            max_attempts=3,
        )
        result = worker_runner.execute_job(job, client)  # type: ignore[arg-type]
    finally:
        worker_runner.register_worker_build_step_handlers(prev_handlers)

    assert "code.task.step" in worker_runner.capabilities()
    assert client.api_step_calls == 0
    assert result["status"] == "completed"
    assert result["resumed_steps"] == ["workspace"]
    assert result["executed_steps"] == ["design", "plan", "write", "test", "review", "repair", "pr"]
    assert all(call_counts[s] == 1 for s in build_steps.BUILD_STEP_ORDER)


def test_governed_code_task_recorded_stage_sync_and_resume_lookup():
    engine = _make_sqlite_engine()
    _seed_run(engine, project_id="proj_g", run_id="crun_g")

    with engine.begin() as conn:
        build_steps.record_stage_completion_idempotent(
            conn, project_id="proj_g", run_id="crun_g", stage="design"
        )
        build_steps.record_stage_completion_idempotent(
            conn, project_id="proj_g", run_id="crun_g", stage="write_tests"
        )
        build_steps.record_stage_completion_idempotent(
            conn, project_id="proj_g", run_id="crun_g", stage="implement"
        )
        # Idempotent second call does not fail or duplicate.
        build_steps.record_stage_completion_idempotent(
            conn, project_id="proj_g", run_id="crun_g", stage="implement"
        )

    stages = gcts.recorded_completed_stages(engine, "crun_g")
    assert {"design", "test", "write_tests", "write", "implement"}.issubset(stages)


def test_get_code_task_steps_api_route_decorator_and_tenant_scope(monkeypatch):
    engine = _make_sqlite_engine()
    _seed_run(engine, project_id="proj_api", run_id="crun_api")
    with engine.begin() as conn:
        s1 = build_steps.record_step_start(
            conn, project_id="proj_api", run_id="crun_api", step_name="workspace", worker_id="w1"
        )
        build_steps.record_step_complete(
            conn,
            run_id="crun_api",
            step_name="workspace",
            attempt=s1["attempt"],
            result={"branch": "boss/test"},
            checkpoint={"sha": "abc123"},
        )

    # Verify @permit(P.CODE_TASK_READ, scope=Scope.project(query="project_id")) declaration.
    routes = [r for r in build_steps_router_mod.router.routes if isinstance(r, APIRoute)]
    assert len(routes) == 1
    route = routes[0]
    assert route.path == "/v1/code-tasks/{run_id}/steps"
    access = access_of(route.endpoint)
    assert access is not None
    assert access.permission == P.CODE_TASK_READ

    @contextmanager
    def _begin(_eng=None):
        with engine.begin() as conn:
            yield conn

    monkeypatch.setattr(build_steps_router_mod, "get_engine", lambda: engine)
    monkeypatch.setattr(build_steps_router_mod, "begin", _begin)

    app = FastAPI()
    app.include_router(build_steps_router_mod.router)
    client = TestClient(app)

    ok_resp = client.get("/v1/code-tasks/crun_api/steps", params={"project_id": "proj_api"})
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["run_id"] == "crun_api"
    assert body["completed_steps"] == ["workspace"]
    assert body["next_step"] == "design"
    assert body["resumable"] is True
    assert body["steps"][0]["result"] == {"branch": "boss/test"}

    # Tenant isolation: another project cannot inspect this run.
    other_resp = client.get("/v1/code-tasks/crun_api/steps", params={"project_id": "proj_other"})
    assert other_resp.status_code == 404
