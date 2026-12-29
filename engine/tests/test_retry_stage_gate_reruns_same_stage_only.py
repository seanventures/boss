"""Retrying a staged build's gate re-runs that stage's own build (`stage_build`), on the same
branch, leaving every earlier stage's commits and step-runs untouched (reviewer correction,
binding). This is the per-stage analogue of `retry_failed_step`'s existing "retry this step"
contract: a `stage_gate` step declares `retry_from: stage_build` so re-approving sends the
SAME iteration back to its build member, not the whole run back to stage 1.

Criterion: #3 (retry is same branch, earlier stages untouched).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from boss_engine.services import workflows
from boss_engine.services.workflows import retry_failed_step

from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures used by name

WORKER = "worker-retry"


def _staged_spec():
    return [
        {"id": "a", "kind": "task", "next": ["each"]},
        {"id": "each", "kind": "for_each", "items": "input.stages",
         "body": ["stage_build", "stage_gate"], "next": ["after"], "concurrency": 1},
        {"id": "stage_build", "kind": "task",
         "binding": {"inputs": {"scope": {"from_item": "scope"}}}},
        {"id": "stage_gate", "kind": "task", "retry_from": "stage_build"},
        {"id": "after", "kind": "task"},
    ]


def _run(c, project_id, steps, input_data=None, entry="a"):
    key = f"retry_{uuid.uuid4().hex[:6]}"
    definition = workflows.create_definition(
        c, project_id=project_id, workflow_key=key, name=key, description=None,
        actor="test", namespace="product",
    )
    version = workflows.publish_version(
        c, project_id=project_id, definition_id=definition["id"],
        spec={"entry_step": entry, "steps": steps}, actor="test",
    )
    return workflows.start_run(
        c, project_id=project_id, actor="test", input_data=input_data or {},
        dedupe_key=f"dk_{uuid.uuid4().hex[:10]}", workflow_version_id=version["id"],
        adopted={},
    )["id"]


def _claim(c, project_id, run_id):
    return workflows.claim_step(c, project_id=project_id, run_id=run_id, worker_id=WORKER,
                                lease_seconds=600)


def _complete(c, project_id, claimed, output):
    workflows.complete_step(c, project_id=project_id, step_run_id=claimed["id"],
                            worker_id=WORKER, output=output, evidence=[])


def _fail(c, project_id, claimed, error="gate refused"):
    workflows.fail_step(c, project_id=project_id, step_run_id=claimed["id"],
                        worker_id=WORKER, error=error)


def _finish(c, project_id, run_id, step_id, output=None):
    claimed = _claim(c, project_id, run_id)
    assert claimed is not None and claimed["step_id"] == step_id, claimed
    _complete(c, project_id, claimed, output if output is not None else {step_id: True})
    return claimed


def _row(c, run_id, step_id, iteration):
    return c.execute(text(
        "SELECT * FROM workflow_step_runs WHERE workflow_run_id=:r AND step_id=:s "
        "AND iteration=:i"), {"r": run_id, "s": step_id, "i": iteration}).mappings().one()


class TestRetryOnAFailedGateRestartsOnlyThatStagesBuild:
    def test_retry_resets_this_iterations_build_not_the_gate_alone(self, eng, project):
        with eng.begin() as c:
            run_id = _run(c, project, _staged_spec(),
                          {"stages": [{"scope": "stage one"}, {"scope": "stage two"}]})
            _finish(c, project, run_id, "a")

            # Stage 1 (iteration 0): build succeeds, gate fails ("needs changes").
            build0 = _finish(c, project, run_id, "stage_build",
                             {"commit": "c1", "iteration": 0})
            gate0 = _claim(c, project, run_id)
            assert gate0["step_id"] == "stage_gate" and gate0["iteration"] == 0
            _fail(c, project, gate0)

        with eng.begin() as c:
            retry_failed_step(c, project_id=project, run_id=run_id, step_id="stage_gate",
                              actor="op")
            build_row = _row(c, run_id, "stage_build", 0)
            gate_row = _row(c, run_id, "stage_gate", 0)
            assert build_row["status"] == "ready", build_row["status"]
            assert gate_row["status"] in ("pending", "ready", "blocked"), gate_row["status"]

    def test_retry_never_touches_an_earlier_stages_rows(self, eng, project):
        with eng.begin() as c:
            run_id = _run(c, project, _staged_spec(),
                          {"stages": [{"scope": "stage one"}, {"scope": "stage two"}]})
            _finish(c, project, run_id, "a")
            _finish(c, project, run_id, "stage_build", {"commit": "c1", "iteration": 0})
            _finish(c, project, run_id, "stage_gate", {"approved": True, "iteration": 0})
            before = dict(_row(c, run_id, "stage_build", 0))

            build1 = _finish(c, project, run_id, "stage_build", {"commit": "c2", "iteration": 1})
            gate1 = _claim(c, project, run_id)
            assert gate1["step_id"] == "stage_gate" and gate1["iteration"] == 1
            _fail(c, project, gate1)

        with eng.begin() as c:
            retry_failed_step(c, project_id=project, run_id=run_id, step_id="stage_gate",
                              actor="op")
            stage0_build_after = _row(c, run_id, "stage_build", 0)
            assert stage0_build_after["status"] == "succeeded"
            assert stage0_build_after["output"]["commit"] == before["output"]["commit"] == "c1"
            stage1_build_after = _row(c, run_id, "stage_build", 1)
            assert stage1_build_after["status"] == "ready"
