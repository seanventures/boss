"""The sample chain "Onboard a config file" (wfr_bd86e029, 2026-12-01) ended rejected for reasons
that had nothing to do with the file, and then started work outside the ended run.

1. A CONFIG-ONLY CHANGE TAKES THE LEAN PATH. A fix of one tenant YAML ran a write-tests stage,
   the repository's full suite as "the build's own tests" and the consistency seat, and ended
   "New tests fail, Not consistent with the code". A change that is only data the repository's
   validator checks is checked BY THAT VALIDATOR (input fidelity): no test authoring, no
   new-tests gate, no consistency seat; security, regression and acceptance still sit.
2. NOTHING STARTS AFTER A TERMINAL RUN. The run ended rejected at 20:39:42 and its build's
   finalize started "Follow-up: checks failing" (crun_c9c02b4f) a second later. Work BOSS itself
   starts for a workflow run (a follow-up, an automatic retry) is refused once the run has ended.
"""
from __future__ import annotations

import inspect
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import code_task_service as cts
from boss_engine.services import governed_code_task_service as g
from boss_engine.services import quality_bar
from boss_engine.services import remediation_guards as rg

from .test_workflow_capability_runner import _publish, _start, eng, project  # noqa: F401

VALIDATOR = {"name": "tenantlint", "check": "python3 tools/tenantlint.py {file}"}


def _contract(output="config/tenants/lumen-pay.yaml", validator=VALIDATOR):
    return {"input": output, "output": output, "in_place": True, "validator": validator}


# ── 1. the lean path ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["config/tenants/lumen-pay.yaml", "deploy/values.yml",
                                  "settings/app.json", "pyproject.toml", "conf/app.ini"])
def test_a_remediation_of_a_data_file_is_config_only(path):
    assert rg.config_only(_contract(path)) is True


def test_code_or_no_validator_is_not_config_only():
    assert rg.config_only(_contract("internal/config/loader.go")) is False
    assert rg.config_only(_contract(validator={})) is False
    assert rg.config_only(None) is False
    assert rg.config_only({"output": "a.yaml"}) is False


def test_the_real_diff_decides_a_build_that_wrote_code_is_held_to_every_gate():
    c = _contract()
    assert rg.config_only(c, ["config/tenants/lumen-pay.yaml"]) is True
    assert rg.config_only(c, ["config/tenants/lumen-pay.yaml", "internal/lint/rules.go"]) is False
    assert rg.config_only(c, []) is False      # nothing written: no lean verdict to give


def test_a_path_the_repos_validator_applies_to_is_data_whatever_its_suffix(tmp_path):
    (tmp_path / ".boss").mkdir()
    (tmp_path / ".boss" / "validators.yaml").write_text(
        "validators:\n  - id: routes\n    applies_to: ['routes/*.route']\n"
        "    run: tool check {file}\n")
    c = _contract("routes/pay.route")
    assert rg.config_only(c, root=tmp_path) is True
    assert rg.config_only(c) is False


def test_the_panel_of_a_config_only_change_drops_consistency_but_keeps_the_floor():
    full = {"review_code", "security_check", "regression", "consistency_check", "acceptance_check"}
    seats = g.config_only_seats(full)
    assert "consistency_check" not in seats
    assert {"review_code", "security_check", "regression", "acceptance_check"} <= seats
    assert "review_code" in g.config_only_seats({"acceptance_check"})


def test_a_not_applicable_gate_holds_at_every_assignment_and_is_never_a_followup():
    gates = quality_bar.BarGates("standard", {}, {"written_tests_pass": False, "consistent": False})
    for gate in rg.CONFIG_ONLY_GATES:
        gates.not_applicable_because(gate, rg.CONFIG_ONLY_WHY)
    assert gates["written_tests_pass"] is True and gates["consistent"] is True
    gates["written_tests_pass"] = False          # a later fix round re-judges the suite
    gates["consistent"] = False
    assert gates["written_tests_pass"] is True and gates["consistent"] is True
    assert "written_tests_pass" not in gates.followups
    assert gates.not_applicable["written_tests_pass"] == rg.CONFIG_ONLY_WHY
    # Every other gate is untouched: security and the validator still decide.
    gates["security_clean"] = False
    gates["input_fidelity"] = False
    assert gates["security_clean"] is False and gates["input_fidelity"] is False


def test_the_pipeline_wires_the_lean_path_in_one_place():
    src = inspect.getsource(g._run_governed_code_task)
    decide = src.index("_config_only = bool(_remediation) and _co_guards.config_only(")
    # no test authoring, no mutation check, no consistency seat, and the gates are not applicable
    assert src.index("if _config_only:\n            # No test authoring") > decide
    assert "if not tests_passed or _config_only:" in src
    assert "enabled_seats = config_only_seats(enabled_seats)" in src
    assert "gates.not_applicable_because(_g, _co_guards.CONFIG_ONLY_WHY)" in src
    # ... only while the real diff is still config-only, and only with the validator's gate set
    na = src.index("gates.not_applicable_because(_g")
    assert "_co_guards.config_only(_remediation, impl_files, root=root)" in src[na - 600:na]
    assert "_fidelity is not None" in src[na - 600:na]
    # the record says skipped, never passed
    assert 'evidence["gates_skipped"] = {**dict(evidence.get("gates_skipped") or {}),' in src
    assert "**gates.not_applicable}" in src


# ── 2. nothing starts after a terminal run ────────────────────────────────────────────────────

def _ended_run(c, project, status):
    _, version = _publish(c, project, f"wf_{uuid.uuid4().hex[:6]}", [
        {"id": "m", "kind": "capability",
         "binding": {"capability": "meeting", "inputs": {"directive": "x"}}, "next": []}], "m")
    run = _start(c, project, version["id"])
    c.execute(text("UPDATE workflow_runs SET status = :s WHERE id = :r"),
              {"s": status, "r": run["id"]})
    return run["id"]


def _followup(c, project, fctx, **kw):
    return cts.start_code_task(
        c, project_id=project, task_id=None, title="Follow-up: checks failing — x",
        instructions="fix", acceptance_criteria=[], test_commands=[], owner="local",
        repo="r", base_branch="main", finalize_ctx=fctx, jobs=None, **kw)


@pytest.mark.parametrize("status", ["rejected", "cancelled", "completed", "failed"])
def test_a_follow_up_never_starts_for_an_ended_workflow_run(eng, project, status):  # noqa: F811
    with eng.begin() as c:
        wfr = _ended_run(c, project, status)
        before = c.execute(text("SELECT count(*) FROM code_task_runs WHERE project_id = :p"),
                           {"p": project}).scalar()
        with pytest.raises(cts.WorkflowRunEnded) as refused:
            _followup(c, project, {"workflow_run_id": wfr, "parent_run_id": "crun_parent",
                                   "is_followup": True}, continuation=True)
        assert wfr in str(refused.value) and status in str(refused.value)
        # a RetryNeedsPerson: every automatic caller's "withheld" handling applies
        assert isinstance(refused.value, cts.RetryNeedsPerson)
        after = c.execute(text("SELECT count(*) FROM code_task_runs WHERE project_id = :p"),
                          {"p": project}).scalar()
    assert after == before


def test_the_workflow_run_is_found_through_the_parent_build(eng, project):  # noqa: F811
    with eng.begin() as c:
        wfr = _ended_run(c, project, "rejected")
        parent = f"crun_{uuid.uuid4().hex[:16]}"
        c.execute(text("INSERT INTO code_task_runs (id, project_id, status, title, spec, state, "
                       "finalize_ctx) VALUES (:i, :p, 'completed', 'x', '{}'::jsonb, "
                       "'{}'::jsonb, CAST(:f AS JSONB))"),
                  {"i": parent, "p": project, "f": f'{{"workflow_run_id": "{wfr}"}}'})
        with pytest.raises(cts.WorkflowRunEnded):
            cts.refuse_after_ended_workflow_run(c, {"parent_run_id": parent},
                                                continuation=True, automatic_retry=False)
        c.execute(text("DELETE FROM code_task_runs WHERE id = :i"), {"i": parent})


def test_a_failed_run_may_still_retry_its_build_and_a_person_is_never_refused(eng, project):  # noqa: F811
    with eng.begin() as c:
        failed = _ended_run(c, project, "failed")
        running = _ended_run(c, project, "running")
        rejected = _ended_run(c, project, "rejected")
        # failure_owner revives a failed run by retrying its build: still allowed
        cts.refuse_after_ended_workflow_run(c, {"workflow_run_id": failed},
                                            continuation=False, automatic_retry=True)
        # a live run takes follow-ups as before
        cts.refuse_after_ended_workflow_run(c, {"workflow_run_id": running},
                                            continuation=True, automatic_retry=False)
        # a person's own start is theirs
        cts.refuse_after_ended_workflow_run(c, {"workflow_run_id": rejected},
                                            continuation=False, automatic_retry=False)
        with pytest.raises(cts.WorkflowRunEnded):
            cts.refuse_after_ended_workflow_run(c, {"workflow_run_id": rejected},
                                                continuation=False, automatic_retry=True)


def test_the_follow_up_spawn_records_a_skip_not_a_failure():
    src = inspect.getsource(g)
    i = src.index("except _WorkflowRunEnded as ended:")
    assert '"code_task.followup_skipped"' in src[i:i + 500]
    start = inspect.getsource(cts.start_code_task)
    assert start.index("refuse_after_ended_workflow_run(") < start.index("fctx = dict(finalize_ctx")
