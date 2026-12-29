"""Skipping a stage's gate records who skipped it and why (the existing skip-step event shape)
and the `for_each` advances into the NEXT stage's build without re-running the skipped stage's
build member.

Criterion: #3 (skip is recorded, the next stage proceeds).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from boss_engine.services import workflows
from boss_engine.services.workflows import skip_failed_step

from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures used by name

WORKER = "worker-skip"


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
    key = f"skip_{uuid.uuid4().hex[:6]}"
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


class TestSkippingAStagesGateRecordsItAndAdvances:
    def test_skip_is_recorded_with_who_and_why(self, eng, project):
        with eng.begin() as c:
            run_id = _run(c, project, _staged_spec(),
                          {"stages": [{"scope": "stage one"}, {"scope": "stage two"}]})
            _finish(c, project, run_id, "a")
            _finish(c, project, run_id, "stage_build", {"commit": "c1", "iteration": 0})
            gate0 = _claim(c, project, run_id)
            _fail(c, project, gate0)

        with eng.begin() as c:
            skip_failed_step(c, project_id=project, run_id=run_id, step_id="stage_gate",
                             actor="op_jane", reason="no deploy target on this project yet")
            gate_row = _row(c, run_id, "stage_gate", 0)
            assert gate_row["status"] == "skipped"
            assert gate_row["output"]["skip_reason"] == "no deploy target on this project yet"
            assert gate_row["output"]["skipped_by_operator"]

    def test_the_next_stage_proceeds_without_rebuilding_the_skipped_one(self, eng, project):
        with eng.begin() as c:
            run_id = _run(c, project, _staged_spec(),
                          {"stages": [{"scope": "stage one"}, {"scope": "stage two"}]})
            _finish(c, project, run_id, "a")
            build0 = _finish(c, project, run_id, "stage_build", {"commit": "c1", "iteration": 0})
            gate0 = _claim(c, project, run_id)
            _fail(c, project, gate0)
            skip_failed_step(c, project_id=project, run_id=run_id, step_id="stage_gate",
                             actor="op_jane", reason="low-risk stage, approved out of band")

        with eng.begin() as c:
            stage0_build_after = _row(c, run_id, "stage_build", 0)
            # The skipped stage's build never re-runs: same attempt, same output as before skip.
            assert stage0_build_after["status"] == "succeeded"
            assert stage0_build_after["output"]["commit"] == "c1"

            claimed = _claim(c, project, run_id)
            assert claimed is not None
            assert claimed["step_id"] == "stage_build" and claimed["iteration"] == 1
