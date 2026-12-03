"""A RUN THAT WILL REJECT ITS BUILD RAISES NO MERGE CARD (video 2, laptop run 5).

The bad-file run (wfr_8a293eaa): change #34's build raised "Not ready — an open P0 finding, a
failing test suite" at 04:24:25; the run's "Checks pass?" step routed it to the rejection at
04:24:31 and the card was withdrawn — six seconds in Needs you for a merge nobody was going to
make. The rejection is now decided before the card: a remediation its repository checker still
rejects, built for a run that routes on its checks, opens its pull request (the run reports it as
the proposed fix) and raises no merge question.
"""
from __future__ import annotations

import copy
import inspect
import uuid

from boss_engine.services import governed_code_task_service as gov
from boss_engine.services import software_factory, workflows
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflow_catalogue as wc

from .test_workflow_capability_runner import eng, project  # noqa: F401

ENTRY = next(e for e in wc.CATALOGUE if e["key"] == "onboard_config_file")
REJECTED = {"input": {"file": "config/tenants/lumen-pay.yaml"}, "validator": {"id": "gwlint"},
            "findings": [{"id": "V-05", "severity": "P0", "status": "open",
                          "title": "inlined secret", "fix_kind": "human"}]}


def _run(eng, project, steps):  # noqa: F811
    with eng.begin() as c:
        d = workflows.create_definition(c, project_id=project,
                                        workflow_key=f"r_{uuid.uuid4().hex[:6]}", name="R",
                                        description=None, actor="test", namespace="product")
        v = workflows.publish_version(c, project_id=project, definition_id=d["id"], actor="test",
                                      spec={"entry_step": steps[0]["id"], "steps": steps})
        return workflows.start_run(c, project_id=project, actor="executive_console",
                                   input_data={"directive": "x", "start_from": "a.yaml",
                                               "target_path": "a.yaml"},
                                   dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                   workflow_version_id=v["id"])


def test_the_onboarding_run_routes_on_its_checks_and_a_plain_build_run_does_not(
        eng, project):  # noqa: F811
    onboard = _run(eng, project, [copy.deepcopy(s) for s in ENTRY["steps"]])
    plain = _run(eng, project, [{"id": "fix", "kind": "task", "next": []}])
    with eng.begin() as c:
        assert runner.workflow_rejects_on_checks(c, onboard["id"]) is True
        assert runner.workflow_rejects_on_checks(c, plain["id"]) is False


def test_a_rejected_remediation_of_such_a_run_raises_no_merge_card(monkeypatch):
    monkeypatch.setattr(runner, "workflow_rejects_on_checks", lambda c, r: True)

    class _Tx:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(gov, "_transaction", lambda engine: _Tx())
    remediation = {"input": "config/tenants/lumen-pay.yaml"}
    assert gov._workflow_rejects_it(None, {"workflow_run_id": "wfr_1"}, remediation, REJECTED)
    # Not a workflow's build, not a remediation, or a file its checker passes: the card is raised.
    assert not gov._workflow_rejects_it(None, {}, remediation, REJECTED)
    assert not gov._workflow_rejects_it(None, {"workflow_run_id": "wfr_1"}, None, REJECTED)
    passing = {**REJECTED, "findings": [{**REJECTED["findings"][0], "status": "fixed"}]}
    assert not gov._workflow_rejects_it(None, {"workflow_run_id": "wfr_1"}, remediation, passing)


def test_every_proposal_asks_the_rejection_first_and_the_factory_honours_it():
    src = inspect.getsource(gov._run_governed_code_task)
    decided = src.index("_no_merge_card = _workflow_rejects_it(")
    calls = [i for i in range(len(src)) if src.startswith("sf.propose_pull_request(", i)]
    later = [i for i in calls if i > decided]
    assert later and src.count("merge_question=not _no_merge_card") == len(later)
    factory = inspect.getsource(software_factory.SoftwareFactoryService.propose_pull_request)
    assert "if not set_member and merge_question:" in factory
