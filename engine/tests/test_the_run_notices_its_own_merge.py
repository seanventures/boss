"""THE RUN NOTICES THE MERGE BOSS MADE, AT ONCE (video 2, laptop run 5, 2026-12-03).

wfr_a5fa21f3: change #35 was merged by BOSS ("Merged by boss as ecfff6e", 04:32:27, auto-approved
by the Release manager under dev autonomy) while its build was still finishing. The merge job's
write of the build's own merge record did not land; its `merge_result` artifact did. The merge
step read only the build's record and said "approved but not merged yet. Merge it in BOSS" for
twenty minutes; the poll (which read the artifact) requeued it, and it waited again. These hold,
through the real workflow runner, a real database and the real config deploy:

  * a merge BOSS made before the merge step ran: the step succeeds and the run ships to staging;
  * a merge BOSS makes while the step waits: the merge job moves the step at once (no poll),
    and the run ships to staging;
  * the step names who decided (the Release manager, under dev autonomy), never "a person",
    and a decided merge is never a wait on a person.
"""
from __future__ import annotations

import copy
import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import pr_merge
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows
from boss_engine.services.core import create_artifact

from .test_config_is_deployed_through_a_governed_changeset import tidy  # noqa: F401
from .test_config_onboarding_chain import (  # noqa: F401
    ENTRY, PERSON, TENANT, V1, _drive, _steps, gateway, world,
)
from .test_workflow_capability_runner import eng, project  # noqa: F401

RELEASE_MANAGER = "autonomy:dev:release_manager"


@pytest.fixture(autouse=True)
def _tidy_artifacts(eng, project):  # noqa: F811
    yield
    with eng.begin() as c:
        c.execute(text("DELETE FROM artifacts WHERE project_id = :p"), {"p": project})


def _build(c, project_id: str, *, url: str = "", head: str = "",
           status: str = "executed") -> tuple[str, str, str]:
    crun = f"crun_{uuid.uuid4().hex[:12]}"
    url = url or f"http://boss-local/local_northgate/gateway/pull/{uuid.uuid4().int % 9000 + 1}"
    dec = f"dec_{uuid.uuid4().hex[:12]}"
    c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, spec, state, "
                   "finalize_ctx, pull_request_url, pull_request_number, decision_id) VALUES "
                   "(:i, :p, 't', 'completed', '{}'::jsonb, '{}'::jsonb, CAST(:f AS JSONB), :u, "
                   "35, :d)"),
              {"i": crun, "p": project_id, "u": url, "d": dec,
               "f": json.dumps({"final_head_sha": head} if head else {})})
    c.execute(text("INSERT INTO decisions (id, project_id, question, recommendation, options, "
                   "risk_tier, status, approved_by, approved_at) VALUES (:i, :p, 'merge?', "
                   "CAST(:r AS JSONB), '[]'::jsonb, 2, :s, :a, now())"),
              {"i": dec, "p": project_id, "s": status,
               "a": RELEASE_MANAGER if status == "executed" else None,
               "r": json.dumps({"action": "review_pull_request", "pull_request_url": url,
                                "run_id": crun, **({"head_sha": head} if head else {})})})
    return crun, url, dec


def _boss_merges(c, settings, project_id: str, url: str, dec: str,
                 head: str = "") -> list[str]:
    """What the merge job's second transaction does (software_factory.merge_pull_request): the
    `merge_result` artifact, then the workflow step. The build's own record is NOT written —
    exactly the laptop's case."""
    create_artifact(c, settings, project_id, None, "merge_result", "Merge result",
                    {"decision_id": dec, "pull_request_url": url, "merged": True,
                     "merged_sha": "ecfff6ede3261a53cc6efba6185ab1ebf887ea16",
                     "merged_head_sha": head or None, "pull_request_number": 35})
    return runner.on_merge_landed(c, project_id, url)


def _start(eng, world, project_id, crun, url):  # noqa: F811
    def fake(connection, ctx, *, key, **kw):
        if key == "build":
            return {"capability": "build", "status": "succeeded", "code_task_run_id": crun,
                    "run_id": crun, "pull_request_url": url, "checks_passed": True}
        return real(connection, ctx, key=key, **kw)

    real = runner._perform_capability
    steps = [copy.deepcopy(s) for s in ENTRY["steps"]
             if s["id"] in ("fix", "merge", "staging", "contract_tests", "production", "report",
                            "roll_back", "report_rollback", "report_rollback_failed",
                            "rejected")]
    for step in steps:
        if step["id"] == "fix":
            step["next"] = ["merge"]
        if step["id"] == "staging":
            step["binding"]["inputs"] = {"files": {"from_input": "files"},
                                         "app_name": "Northgate Gateway",
                                         "environment": "staging"}
        if step["id"] == "contract_tests":
            step["next"] = ["production"]
            step["binding"]["inputs"]["cases"] = [
                {"name": "ping", "path": "/v1/payments/ping", "expect_status": 200}]
    with eng.begin() as c:
        definition = workflows.create_definition(
            c, project_id=project_id, workflow_key=f"merge_{uuid.uuid4().hex[:6]}",
            name="Onboard a config file", description=None, actor="test", namespace="product")
        version = workflows.publish_version(c, project_id=project_id,
                                            definition_id=definition["id"], actor="test",
                                            spec={"entry_step": "fix", "steps": steps})
        run = workflows.start_run(c, project_id=project_id, actor=PERSON,
                                  input_data={"title": "Lumen Pay", "files": {TENANT: V1},
                                              "directive": "onboard it",
                                              "start_from": "config/tenants/lumen-pay.yaml",
                                              "target_path": "config/tenants/lumen-pay.yaml",
                                              "notify_channel": "github:#12"},
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:10]}",
                                  workflow_version_id=version["id"])
    return run, fake


def _shipped(s):
    return s.get("contract_tests", {}).get("status") == "succeeded"


def test_a_merge_boss_made_before_the_step_ran_moves_the_run_to_staging(
        eng, project, world, monkeypatch):  # noqa: F811
    with eng.begin() as c:
        crun, url, dec = _build(c, project)
        _boss_merges(c, world["settings"], project, url, dec)
        assert pr_merge.recorded_sha(dict(c.execute(text(
            "SELECT finalize_ctx FROM code_task_runs WHERE id = :i"), {"i": crun}
        ).mappings().one())) == "", "the laptop's case: the build's own record is missing"
    run, fake = _start(eng, world, project, crun, url)
    monkeypatch.setattr(runner, "_perform_capability", fake)
    steps = _drive(eng, world, project, run["id"], until=_shipped)
    assert steps["merge"]["status"] == "succeeded", steps["merge"]
    assert steps["staging"]["status"] == "succeeded", steps["staging"]
    assert _shipped(steps)
    out = steps["merge"]["output"]
    assert out["ran_as"]["agent"] == "release_manager"
    assert out["decided"]["words"] == "Decided by Release manager under dev autonomy"
    with eng.begin() as c:   # the one reading wrote the record back onto the build
        assert pr_merge.merged_on_record(c, project, crun).startswith("ecfff6e")


def test_the_merge_job_moves_a_waiting_merge_step_at_once(eng, project, world,
                                                         monkeypatch):  # noqa: F811
    with eng.begin() as c:
        crun, url, dec = _build(c, project)
    run, fake = _start(eng, world, project, crun, url)
    monkeypatch.setattr(runner, "_perform_capability", fake)
    monkeypatch.setattr(runner, "_unmerged_build",       # no host to ask: BOSS's record only
                        lambda *a, **k: None)
    steps = _drive(eng, world, project, run["id"],
                   until=lambda s: s.get("merge", {}).get("status") == "waiting")
    held = steps["merge"]
    assert held["status"] == "waiting", held
    # Decided by the Release manager: nobody is waited on, and the step says who decided.
    assert held["output"]["merge"]["person_needed"] is False
    assert held["output"]["ran_as"]["agent"] == "release_manager"
    assert "waiting" not in held["output"]["note"].lower() or "Merge it in" not in held["output"]["note"]
    assert "Decided by Release manager under dev autonomy" in held["output"]["note"]
    with eng.begin() as c:
        moved = _boss_merges(c, world["settings"], project, url, dec)
        assert len(moved) == 1
        assert _steps(c, run["id"])["merge"]["status"] == "ready", "moved in the merge's own tx"
    steps = _drive(eng, world, project, run["id"], until=_shipped)
    assert steps["merge"]["status"] == "succeeded" and _shipped(steps), steps


def test_a_merge_that_lands_during_the_steps_first_look_moves_it_on_the_next_wake(
        eng, project, world, monkeypatch):  # noqa: F811
    """THE LOST WAKE (onboarding chain e2e, merge gate on a loaded laptop): the Release manager
    decides the merge card ~0.5 s after the build raises it, so BOSS's merge commits while the
    merge step's first look is still open. `on_merge_landed` then sees no `waiting` step and
    moves nothing; the step commits `waiting` with a fresh `looked_at`, and every wake that
    followed (the build's record, the card executed) hit the 30 s GitHub throttle in
    `_follow_merge` and was dropped — the run sat ~40 s until a recheck past it. BOSS's own
    record is read on every wake; within the throttle, with no time passing, the run ships."""
    with eng.begin() as c:
        crun, url, dec = _build(c, project)
    run, fake = _start(eng, world, project, crun, url)
    monkeypatch.setattr(runner, "_perform_capability", fake)
    monkeypatch.setattr(runner, "_unmerged_build",       # no host to ask: BOSS's record only
                        lambda *a, **k: None)
    steps = _drive(eng, world, project, run["id"],
                   until=lambda s: s.get("merge", {}).get("status") == "waiting")
    assert steps["merge"]["status"] == "waiting", steps["merge"]
    with eng.begin() as c:
        # The merge job's second transaction, but its scan for waiting steps ran before the
        # step's `waiting` committed: the record is written, nothing is moved.
        create_artifact(c, world["settings"], project, None, "merge_result", "Merge result",
                        {"decision_id": dec, "pull_request_url": url, "merged": True,
                         "merged_sha": "ecfff6ede3261a53cc6efba6185ab1ebf887ea16",
                         "pull_request_number": 35})
        assert _steps(c, run["id"])["merge"]["status"] == "waiting"
    # No clock moves: every look below is inside _MERGE_LOOK_SECONDS of the step's own.
    steps = _drive(eng, world, project, run["id"], until=_shipped)
    assert steps["merge"]["status"] == "succeeded", steps["merge"]
    assert _shipped(steps), steps
    with eng.begin() as c:
        by = c.execute(text("SELECT data->>'by' FROM events WHERE project_id = :p "
                            "AND event_type = 'workflow.merge_landed' AND entity_id = :r"),
                       {"p": project, "r": run["id"]}).scalars().all()
    assert by == ["record"], by


def test_the_merge_job_and_the_step_read_the_one_merged_record():
    import inspect

    from boss_engine.services import software_factory

    src = inspect.getsource(software_factory)
    assert src.index("_record_merge(c, project_id, pull_request_url") < src.index(
        "_on_merge_landed(c, project_id, pull_request_url)")
    assert "merged_on_record(" in inspect.getsource(runner._unmerged_on_record)
    assert "merged_on_record(" in inspect.getsource(pr_merge.observe)


def test_a_follow_up_committed_after_the_merge_is_not_merged_by_it(eng, project, world,
                                                                  monkeypatch):  # noqa: F811
    """Review of PR #443: build A merges; follow-up B, on the same branch and pull request,
    commits after the merge. B is not merged and its step does not advance; A's does."""
    a_head, b_head = "a" * 40, "b" * 40
    with eng.begin() as c:
        a, url, a_dec = _build(c, project, head=a_head)
        b, _, _ = _build(c, project, url=url, head=b_head, status="pending")
    monkeypatch.setattr(runner, "_unmerged_build", lambda *a, **k: None)
    run_a, fake_a = _start(eng, world, project, a, url)
    monkeypatch.setattr(runner, "_perform_capability", fake_a)
    _drive(eng, world, project, run_a["id"],
           until=lambda s: s.get("merge", {}).get("status") == "waiting")
    run_b, fake_b = _start(eng, world, project, b, url)
    monkeypatch.setattr(runner, "_perform_capability", fake_b)
    _drive(eng, world, project, run_b["id"],
           until=lambda s: s.get("merge", {}).get("status") == "waiting")
    with eng.begin() as c:
        moved = _boss_merges(c, world["settings"], project, url, a_dec, head=a_head)
        assert len(moved) == 1, "only A's step moves"
        assert _steps(c, run_a["id"])["merge"]["status"] == "ready"
        assert _steps(c, run_b["id"])["merge"]["status"] == "waiting"
        assert pr_merge.merged_on_record(c, project, a).startswith("ecfff6e")
        assert pr_merge.merged_on_record(c, project, b) == "", "B's commits are not in A's merge"
        held = runner._merge_wait_on_record(c, project, b)
        assert held["merge"]["state"] == pr_merge.MERGED_BEFORE
        assert held["merge"]["person_needed"] is True and "ran_as" not in held
        assert "merged before this build's commits" in held["note"]
        assert "Approve this build's change" in held["note"]
    monkeypatch.setattr(runner, "_perform_capability", fake_a)
    steps = _drive(eng, world, project, run_a["id"], until=_shipped)
    assert steps["merge"]["status"] == "succeeded" and _shipped(steps)
    with eng.begin() as c:
        assert _steps(c, run_b["id"])["merge"]["status"] == "waiting"


def test_a_merge_holds_a_build_only_when_it_holds_its_commits():
    merge = {"merged_sha": "e" * 40, "merged_head_sha": "a" * 40, "decision_id": "dec_a",
             "pull_request_url": "https://github.com/o/r/pull/3"}
    assert pr_merge.covers({"decision_id": "dec_a"}, merge)                  # its own card
    assert pr_merge.covers({"finalize_ctx": {"final_head_sha": "a" * 40}}, merge)
    assert pr_merge.covers({"finalize_ctx": {"final_head_sha": "e" * 40}}, merge)
    assert not pr_merge.covers({"finalize_ctx": {"final_head_sha": "b" * 40},
                                "decision_id": "dec_b"}, merge)
    assert not pr_merge.covers({"decision_id": "dec_b"}, merge)
