"""A `for_each` step's body can be a LIST of steps, mirroring `bounded_loop.loop_body()`, so a
staged build's per-stage work (build -> review -> tests -> release -> gate) runs as one
iteration instead of being hand-expanded per increment.

Written red first: `for_each` with a list `body` does not exist until `workflows.py` is
generalised to resolve it with `loop_body()` the way `bounded_loop` already does.

Criterion: #2 (each stage runs its own sequence of steps within one iteration).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from boss_engine.services import workflows

from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures used by name

WORKER = "worker-multi"


def _multi_body_spec(**fe):
    return [
        {"id": "a", "kind": "task", "next": ["each"]},
        {"id": "each", "kind": "for_each", "items": "input.urls",
         "body": ["visit", "record"], "next": ["after"], **fe},
        {"id": "visit", "kind": "task",
         "binding": {"inputs": {"url": {"from_item": ""}}}},
        {"id": "record", "kind": "task",
         "binding": {"inputs": {"n": {"from_item_index": True}}}},
        {"id": "after", "kind": "task"},
    ]


def _run(c, project_id, steps, input_data=None, entry="a"):
    key = f"femb_{uuid.uuid4().hex[:6]}"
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


def _finish(c, project_id, run_id, step_id, output=None):
    claimed = _claim(c, project_id, run_id)
    assert claimed is not None and claimed["step_id"] == step_id, claimed
    _complete(c, project_id, claimed, output if output is not None else {step_id: True})
    return claimed


def _rows(c, run_id, step_id):
    return c.execute(text("SELECT * FROM workflow_step_runs WHERE workflow_run_id=:r "
                          "AND step_id=:s ORDER BY iteration"),
                     {"r": run_id, "s": step_id}).mappings().all()


class TestANormalisedForEachAcceptsAListBody:
    def test_a_list_body_normalises_without_problems(self):
        spec, problems = workflows.normalise_workflow_spec(
            {"entry_step": "a", "steps": _multi_body_spec()}, check_agents=False)
        assert problems == []
        each = next(s for s in spec["steps"] if s["id"] == "each")
        assert each["body"] == ["visit", "record"]


class TestEachIterationRunsEveryBodyMemberInOrder:
    def test_visit_then_record_run_before_the_next_items_visit(self, eng, project):
        with eng.begin() as c:
            run_id = _run(c, project, _multi_body_spec(), {"urls": ["u0", "u1"]})
            _finish(c, project, run_id, "a")

            claimed = _claim(c, project, run_id)
            assert claimed["step_id"] == "visit" and claimed["iteration"] == 0
            _complete(c, project, claimed, {"visited": "u0"})

            claimed = _claim(c, project, run_id)
            assert claimed["step_id"] == "record" and claimed["iteration"] == 0
            _complete(c, project, claimed, {"recorded": "u0"})

            # Second item's body starts only after the first item's whole body finished.
            claimed = _claim(c, project, run_id)
            assert claimed["step_id"] == "visit" and claimed["iteration"] == 1
            _complete(c, project, claimed, {"visited": "u1"})
            claimed = _claim(c, project, run_id)
            assert claimed["step_id"] == "record" and claimed["iteration"] == 1
            _complete(c, project, claimed, {"recorded": "u1"})

            _finish(c, project, run_id, "after")
            run_row = c.execute(text("SELECT status FROM workflow_runs WHERE id=:r"),
                                {"r": run_id}).mappings().one()
            assert run_row["status"] == "completed"


class TestOnlyTheLastBodyMemberReportsTheIterationsResult:
    def test_the_for_each_result_is_the_last_members_output(self, eng, project):
        with eng.begin() as c:
            run_id = _run(c, project, _multi_body_spec(), {"urls": ["only"]})
            _finish(c, project, run_id, "a")
            _finish(c, project, run_id, "visit", {"visited": "only"})
            _finish(c, project, run_id, "record", {"recorded": "only", "final": True})
            _finish(c, project, run_id, "after")

            each_row = c.execute(text(
                "SELECT output FROM workflow_step_runs WHERE workflow_run_id=:r AND step_id=:s"),
                {"r": run_id, "s": "each"}).mappings().first()
            results = (each_row or {}).get("output", {}).get("results") if each_row else None
            if results is None:
                run_row = c.execute(text("SELECT output FROM workflow_runs WHERE id=:r"),
                                    {"r": run_id}).mappings().one()
                results = run_row["output"].get("each", {}).get("results")
            assert results == [{"recorded": "only", "final": True}]
