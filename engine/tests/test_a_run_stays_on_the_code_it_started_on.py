"""AN IN-FLIGHT RUN STAYS ON THE BOSS CODE IT STARTED ON (BOSSAPP-1518, ONE_RUN_ENGINE §3.10).

A run records the release and every handler's version when it starts; each step claim compares
its pinned handler version with the one this process runs:

  * the same version: the step runs, as before;
  * a bump that declares the old version compatible: the step runs on the new code and the
    run's timeline says so;
  * any other change: nothing runs. The run is held with a card (resume on the new behaviour
    after review, migrate to the running code, or cancel), and the upgrade receipt lists it.

Real database, recording tool registry; a capability "upgrade" is a version bump on the registry
entry, exactly what shipping a changed handler does to a process.
"""
from __future__ import annotations

import dataclasses

import pytest
from sqlalchemy import text

from boss_engine.services import run_code_pins as pins
from boss_engine.services import workflow_capabilities as wc
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows

from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    Ctx,
    RecordingRegistry,
    RecordingTool,
    _publish,
    _start,
    _steps,
    eng,
    project,
)


def _two_steps(c, project_id: str, key: str):
    _, version = _publish(c, project_id, key, [
        {"id": "a", "kind": "capability", "binding": {"capability": "cost_check", "inputs": {}},
         "next": ["b"]},
        {"id": "b", "kind": "capability", "binding": {"capability": "cost_check", "inputs": {}},
         "next": []},
    ], "a")
    return version


def _bump(monkeypatch, version: int, compatible_with: tuple[int, ...] = ()) -> None:
    """Ship a changed cost_check handler into this process."""
    changed = dataclasses.replace(wc.CAPABILITIES["cost_check"], version=version,
                                  compatible_with=compatible_with)
    monkeypatch.setitem(wc.CAPABILITIES, "cost_check", changed)


def _tick(c, eng, project_id: str, times: int = 3) -> None:
    for _ in range(times):
        runner.tick(c, Ctx(eng), project_id=project_id)


def _run(c, run_id: str) -> dict:
    return dict(c.execute(text("SELECT status, code_version, code_hold, blocked_reason "
                               "FROM workflow_runs WHERE id = :r"), {"r": run_id}).mappings().one())


def _events(c, run_id: str, kind: str) -> list[dict]:
    return [r["data"] for r in c.execute(text(
        "SELECT data FROM events WHERE entity_id = :r AND event_type = :k ORDER BY created_at"),
        {"r": run_id, "k": kind}).mappings().all()]


@pytest.fixture()
def tool(monkeypatch):
    costs = RecordingTool("get_costs", {"spend_usd": 0})
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([costs]))
    return costs


def test_the_rule_is_one_table():
    current = {"version": 3, "compatible_with": [2]}
    assert pins.verdict(3, current) == "same"
    assert pins.verdict(2, current) == "compatible"
    assert pins.verdict(1, current) == "incompatible"
    assert pins.verdict(4, current) == "incompatible"      # a rollback is a change too
    assert pins.verdict(None, current) == "unpinned"


def test_every_capability_has_a_handler_version():
    for key, capability in wc.CAPABILITIES.items():
        assert isinstance(capability.version, int) and capability.version >= 1, key
        assert all(v < capability.version for v in capability.compatible_with), key
    unversioned = pins.handler_of({"kind": "capability",
                                   "binding": {"agent_work": True}})
    assert unversioned == {"name": "agent_work", "version": 1, "compatible_with": [],
                           "versioned": False}


def test_a_run_records_the_code_it_started_on_and_each_step_its_versions(eng, project, tool):
    from boss_engine import __version__

    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_same")["id"])
        assert run["code_version"]["boss"] == __version__
        assert run["code_version"]["handlers"] == {"cost_check": 1}
        _tick(c, eng, project)
        steps = _steps(c, run["id"])
        rows = c.execute(text(
            "SELECT step_id, handler, handler_version, code_version FROM workflow_step_runs "
            "WHERE workflow_run_id = :r ORDER BY step_id"), {"r": run["id"]}).mappings().all()
        leased = _events(c, run["id"], "workflow.step_leased")
        upgraded = _events(c, run["id"], "workflow.step_code_upgraded")
        state = _run(c, run["id"])

    # Same version: unchanged behaviour, nothing held, nothing noted.
    assert steps["a"]["status"] == steps["b"]["status"] == "succeeded"
    assert len(tool.calls) == 2
    assert state["status"] == "completed" and state["code_hold"] is None
    assert not upgraded
    for row in rows:
        assert (row["handler"], row["handler_version"]) == ("cost_check", 1)
        # EVERY UNCOVERED COMPONENT is on the step's record, so a change can be traced.
        for part in ("kernel", "model_router", "capability_code", "prompts", "shared_libs",
                     "release"):
            assert row["code_version"][part], part
        assert row["code_version"]["handler"] == "cost_check@1"
    assert leased and all(e["code"]["handler"] == "cost_check@1" for e in leased)


def test_an_incompatible_change_holds_the_run_with_a_card_and_runs_nothing(
        eng, project, tool, monkeypatch):
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_incompatible")["id"])
        runner.tick(c, Ctx(eng), project_id=project)          # a runs on v1
        assert _steps(c, run["id"])["a"]["status"] == "succeeded"
        assert len(tool.calls) == 1

        _bump(monkeypatch, 2)                                  # the upgrade, incompatible
        _tick(c, eng, project)
        steps = _steps(c, run["id"])
        state = _run(c, run["id"])
        held = _events(c, run["id"], "workflow.run_held_for_code")
        receipt = pins.upgrade_receipt(c, project)

        # A plain Resume would change behaviour silently: refused, with what to do instead.
        with pytest.raises(workflows.WorkflowConflictError, match="held because BOSS changed"):
            workflows.resume_run(c, project, run["id"], "test")

    assert len(tool.calls) == 1, "a step ran on code its run did not start on"
    assert steps["b"]["status"] == "ready"
    assert state["status"] == "paused"
    card = state["code_hold"]
    assert card["kind"] == "code_version" and card["step_id"] == "b"
    assert card["changes"] == [{"handler": "cost_check", "from_version": 1, "to_version": 2,
                                "steps": ["b"]}]
    options = {o["key"]: o for o in card["options"]}
    assert set(options) == {"resume_on_old", "accept_code_change", "migrate_platform", "stop"}
    assert options["resume_on_old"]["enabled"] is False and options["resume_on_old"]["reason"]
    assert state["blocked_reason"] == card["sentence"] and "Nothing has run" in card["sentence"]
    assert len(held) == 1
    # THE UPGRADE RECEIPT lists it, with its card.
    assert [h["run_id"] for h in receipt["held"]] == [run["id"]]
    assert receipt["held"][0]["hold"]["changes"][0]["handler"] == "cost_check"


def test_resume_on_the_new_behaviour_after_review(eng, project, tool, monkeypatch):
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_accept")["id"])
        runner.tick(c, Ctx(eng), project_id=project)
        _bump(monkeypatch, 2)
        _tick(c, eng, project, times=1)
        assert _run(c, run["id"])["status"] == "paused"

        with pytest.raises(workflows.WorkflowValidationError):
            pins.accept_code_change(c, project_id=project, run_id=run["id"], actor="test",
                                    reason=" ")
        pins.accept_code_change(c, project_id=project, run_id=run["id"], actor="test",
                                reason="read the cost_check v2 change; fine for this run")
        _tick(c, eng, project)
        steps = _steps(c, run["id"])
        state = _run(c, run["id"])
        accepted = _events(c, run["id"], "workflow.run_code_change_accepted")

    assert steps["b"]["status"] == "succeeded" and len(tool.calls) == 2
    assert state["status"] == "completed" and state["code_hold"] is None
    assert state["code_version"]["handlers"] == {"cost_check": 2}
    assert state["code_version"]["accepted"][0]["handlers"][0]["to_version"] == 2
    assert accepted and accepted[0]["reason"].startswith("read the cost_check")


def test_migrate_a_held_run_to_the_running_code_and_roll_it_back(eng, project, tool, monkeypatch):
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_migrate")["id"])
        runner.tick(c, Ctx(eng), project_id=project)
        _bump(monkeypatch, 2)
        _tick(c, eng, project, times=1)

        migrated = workflows.migrate_run(c, project_id=project, run_id=run["id"],
                                         target_version_id=None, actor="test",
                                         reason="move it to the running release", platform=True)
        assert migrated["code_hold"] is None
        assert migrated["code_version"]["handlers"] == {"cost_check": 2}
        migration = migrated["migrations"][0]

        # Rolled back, the pins go back to v1: the next claim is held again, never run.
        workflows.rollback_migration(c, project_id=project, run_id=run["id"],
                                     migration_id=migration["id"], actor="test")
        assert _run(c, run["id"])["code_version"]["handlers"] == {"cost_check": 1}
        workflows.resume_run(c, project, run["id"], "test")
        _tick(c, eng, project, times=1)
        assert _run(c, run["id"])["status"] == "paused" and len(tool.calls) == 1

        # Migrated again and resumed: it finishes on the running code.
        workflows.migrate_run(c, project_id=project, run_id=run["id"], target_version_id=None,
                              actor="test", reason="for real this time", platform=True)
        workflows.resume_run(c, project, run["id"], "test")
        _tick(c, eng, project)
        state = _run(c, run["id"])

    assert state["status"] == "completed" and len(tool.calls) == 2


def test_a_compatible_change_goes_on_and_says_so_on_the_timeline(
        eng, project, tool, monkeypatch):
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_compatible")["id"])
        runner.tick(c, Ctx(eng), project_id=project)
        _bump(monkeypatch, 2, compatible_with=(1,))
        _tick(c, eng, project)
        steps = _steps(c, run["id"])
        state = _run(c, run["id"])
        noted = _events(c, run["id"], "workflow.step_code_upgraded")
        b = c.execute(text("SELECT handler_version FROM workflow_step_runs "
                           "WHERE workflow_run_id = :r AND step_id = 'b'"),
                      {"r": run["id"]}).scalar()

    assert steps["b"]["status"] == "succeeded" and len(tool.calls) == 2
    assert state["status"] == "completed" and state["code_hold"] is None
    assert b == 2
    assert [(n["step_id"], n["from_version"], n["to_version"]) for n in noted] == [("b", 1, 2)]


def test_the_receipt_lists_runs_pinned_to_another_release(eng, project, tool, monkeypatch):
    with eng.begin() as c:
        monkeypatch.setattr(pins, "_stamp", lambda: "a" * 40)
        run = _start(c, project, _two_steps(c, project, "pin_receipt")["id"])
        monkeypatch.setattr(pins, "_stamp", lambda: "b" * 40)   # upgraded since
        receipt = pins.upgrade_receipt(c, project)

    older = {o["run_id"]: o for o in receipt["pinned_to_older"]}
    assert run["id"] in older and older[run["id"]]["started_on"].endswith("@" + "a" * 12)
    assert receipt["running"].endswith("@" + "b" * 12)
    assert "kernel" in receipt["not_covered"]


def test_a_run_from_before_the_record_is_pinned_on_its_first_claim(eng, project, tool):
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_legacy")["id"])
        c.execute(text("UPDATE workflow_runs SET code_version = '{}'::jsonb WHERE id = :r"),
                  {"r": run["id"]})
        _tick(c, eng, project)
        state = _run(c, run["id"])

    assert state["status"] == "completed" and len(tool.calls) == 2
    assert state["code_version"]["handlers"] == {"cost_check": 1}
    assert state["code_version"]["pinned_on_first_claim"] is True


def test_the_event_driven_advancer_holds_it_too(eng, project, tool, monkeypatch):
    """The advancer (BOSSAPP-1508) claims through the same `claim_step`: a run started on v1,
    upgraded while it waited, is held the moment the advancer reaches it, and nothing runs."""
    import time

    from boss_engine.services import workflow_advancer

    with eng.begin() as c:
        run_id = _start(c, project, _two_steps(c, project, "pin_advancer")["id"])["id"]
    _bump(monkeypatch, 2)                          # upgraded before anything ran
    advancer = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng)).start()
    try:
        advancer.wake(run_id, "test")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with eng.connect() as c:
                if _run(c, run_id)["status"] == "paused":
                    break
            time.sleep(0.05)
        with eng.connect() as c:
            assert _run(c, run_id)["code_hold"]["step_id"] == "a"
        assert not tool.calls

        with eng.begin() as c:
            pins.accept_code_change(c, project_id=project, run_id=run_id, actor="test",
                                    reason="reviewed the v2 change")
        advancer.wake(run_id, "test")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with eng.connect() as c:
                if _run(c, run_id)["status"] == "completed":
                    break
            time.sleep(0.05)
        with eng.connect() as c:
            assert _run(c, run_id)["status"] == "completed"
        assert len(tool.calls) == 2
    finally:
        advancer.stop()
