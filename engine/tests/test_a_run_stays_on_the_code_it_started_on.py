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

        # Rolled back, the pins go back to v1 and the hold comes back with them: nothing runs.
        workflows.rollback_migration(c, project_id=project, run_id=run["id"],
                                     migration_id=migration["id"], actor="test")
        back = _run(c, run["id"])
        assert back["code_version"]["handlers"] == {"cost_check": 1}
        assert back["status"] == "paused" and back["code_hold"]["changes"][0]["to_version"] == 2
        _tick(c, eng, project, times=1)
        assert len(tool.calls) == 1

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


def test_a_run_from_before_the_record_is_pinned_to_v1_of_every_handler(eng, project, tool):
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_legacy")["id"])
        c.execute(text("UPDATE workflow_runs SET code_version = '{}'::jsonb WHERE id = :r"),
                  {"r": run["id"]})
        _tick(c, eng, project)
        state = _run(c, run["id"])

    assert state["status"] == "completed" and len(tool.calls) == 2
    assert state["code_version"]["handlers"] == {"cost_check": 1}
    assert state["code_version"]["legacy"] is True


def test_a_run_from_before_the_record_is_held_when_a_release_bumps_its_handler(
        eng, project, tool, monkeypatch):
    """Every handler was v1 before this record existed: a pre-record run left unclaimed until a
    release bumps a handler incompatibly is held — never pinned to the new code it meets."""
    with eng.begin() as c:
        run = _start(c, project, _two_steps(c, project, "pin_legacy_bumped")["id"])
        c.execute(text("UPDATE workflow_runs SET code_version = '{}'::jsonb WHERE id = :r"),
                  {"r": run["id"]})
        _bump(monkeypatch, 2)
        _tick(c, eng, project)
        state = _run(c, run["id"])

    assert not tool.calls
    assert state["status"] == "paused"
    assert state["code_hold"]["changes"][0]["from_version"] == 1
    assert state["code_hold"]["started_on"] == "a release from before pinning"


# ── the person's card ────────────────────────────────────────────────────────────────────────

def _member(c, project_id: str, member_id: str, permissions: list[str]) -> None:
    import json as _json

    c.execute(text(
        "INSERT INTO project_members (id, project_id, member_id, display_name, member_type, "
        "role_keys, permissions) VALUES (:i, :p, :m, :m, 'human', '[\"ceo\"]'::jsonb, "
        "CAST(:perms AS JSONB)) ON CONFLICT DO NOTHING"),
        {"i": f"pm_{project_id}_{member_id}", "p": project_id, "m": member_id,
         "perms": _json.dumps(permissions)})


def _svc():
    from boss_engine.config import get_settings
    from boss_engine.services.decisions import DecisionService

    return DecisionService(get_settings())


def _cards(c, run_id: str) -> list[dict]:
    return [dict(r) for r in c.execute(text(
        "SELECT id, status, question, recommendation FROM decisions "
        "WHERE recommendation->>'held_run_id' = :r ORDER BY created_at"),
        {"r": run_id}).mappings().all()]


def _held(c, eng, project, monkeypatch, key):
    """A run started on cost_check v1, met by v2 at its first claim: held before anything ran."""
    run = _start(c, project, _two_steps(c, project, key)["id"])
    c.execute(text("UPDATE workflow_runs SET code_version = jsonb_set(code_version, "
                   "'{handlers,cost_check}', '1') WHERE id = :r"), {"r": run["id"]})
    if wc.CAPABILITIES["cost_check"].version < 2:
        _bump(monkeypatch, 2)
    _tick(c, eng, project, times=1)
    assert _run(c, run["id"])["status"] == "paused"
    return run


@pytest.fixture(autouse=True)
def _members_go_first(eng, project):
    yield
    with eng.begin() as c:
        c.execute(text("DELETE FROM project_members WHERE project_id = :p"), {"p": project})
        c.execute(text("DELETE FROM decision_effect_runs WHERE project_id = :p"), {"p": project})


def test_a_held_run_reaches_a_person_as_one_card_with_its_answers(
        eng, project, tool, monkeypatch):
    from boss_engine.services import decision_actions, workflow_run_actions

    with eng.begin() as c:
        run = _held(c, eng, project, monkeypatch, "pin_card")
        # Held again (a plain re-check of the run): still one open card, never a second.
        card = _run(c, run["id"])["code_hold"]
        pins.hold(c, workflows._run_row(c, run["id"]),
                  c.execute(text("SELECT * FROM workflow_step_runs WHERE workflow_run_id = :r "
                                 "AND step_id = 'b'"), {"r": run["id"]}).mappings().one(),
                  workflows._run_spec(c, run["id"]))
        cards = _cards(c, run["id"])
        decision = _svc().get_row(c, cards[0]["id"])
        offered = decision_actions.allowed_actions(decision)
        waiting = decision_actions.count_waiting_on_operator(c, project)
        actions = {a["key"]: a for a in workflow_run_actions.actions_for(
            c, project, [run["id"]])[run["id"]]}

    assert len(cards) == 1 and cards[0]["status"] == "pending"
    assert card["decision_id"] == cards[0]["id"]
    assert "cost_check" in cards[0]["question"] and "v1 → v2" in cards[0]["question"]
    rec = cards[0]["recommendation"]
    assert rec["code_hold"]["changes"][0]["handler"] == "cost_check"
    assert "v1 → v2" in rec["summary"]
    chosen = {a.get("choose"): a["label"] for a in offered if a["action"] == "approve"}
    assert chosen == {"accept": "Resume on the new behaviour",
                      "migrate": "Migrate to the running code", "cancel": "Cancel this run"}
    assert any(a["action"] == "reject" and a["label"] == "Leave it held" for a in offered)
    assert waiting >= 1                                   # it is in Needs you
    # The run's own page offers the same answers; never a plain Resume.
    assert actions["accept_code_change"]["enabled"] and actions["migrate_to_running_code"]["enabled"]


def test_choosing_resume_on_the_card_carries_it_out(eng, project, tool, monkeypatch):
    with eng.begin() as c:
        _member(c, project, "ceo", ["decision_resolve", "workflow_manage"])
        run = _held(c, eng, project, monkeypatch, "pin_card_accept")
        did = _cards(c, run["id"])[0]["id"]
        _svc().transition(c, did, action="approve", actor="ceo", note=None, choose="accept")
        _tick(c, eng, project)
        state = _run(c, run["id"])
        cards = _cards(c, run["id"])

    assert state["status"] == "completed" and len(tool.calls) == 2
    assert state["code_hold"] is None
    assert [c_["status"] for c_ in cards] == ["approved"]


def test_choosing_cancel_or_migrate_on_the_card(eng, project, tool, monkeypatch):
    with eng.begin() as c:
        _member(c, project, "ceo", ["decision_resolve", "workflow_manage"])
        cancelled = _held(c, eng, project, monkeypatch, "pin_card_cancel")
        _svc().transition(c, _cards(c, cancelled["id"])[0]["id"], action="approve", actor="ceo",
                          note=None, choose="cancel")
        migrated = _start(c, project, _two_steps(c, project, "pin_card_migrate")["id"])
        c.execute(text("UPDATE workflow_runs SET code_version = jsonb_set(code_version, "
                       "'{handlers,cost_check}', '1') WHERE id = :r"), {"r": migrated["id"]})
        _tick(c, eng, project, times=1)
        _svc().transition(c, _cards(c, migrated["id"])[0]["id"], action="approve", actor="ceo",
                          note=None, choose="migrate")
        _tick(c, eng, project)
        gone, moved = _run(c, cancelled["id"]), _run(c, migrated["id"])

    assert gone["status"] == "cancelled"
    assert moved["status"] == "completed" and moved["code_version"]["handlers"] == {
        "cost_check": 2}


def test_only_someone_who_may_migrate_runs_answers_the_card(eng, project, tool, monkeypatch):
    from boss_engine.services.decisions import InvalidDecisionTransitionError

    with eng.begin() as c:
        _member(c, project, "ceo", ["decision_resolve"])     # may approve, may not migrate
        run = _held(c, eng, project, monkeypatch, "pin_card_perm")
        did = _cards(c, run["id"])[0]["id"]
        with pytest.raises(InvalidDecisionTransitionError, match="workflow_manage"):
            with c.begin_nested():
                _svc().transition(c, did, action="approve", actor="ceo", note=None,
                                  choose="accept")
        state = _run(c, run["id"])
        status = _cards(c, run["id"])[0]["status"]

    assert state["status"] == "paused" and state["code_hold"] and status == "pending"
    assert not tool.calls


def test_migrate_is_refused_while_a_sibling_step_still_runs_and_the_card_stays_open(
        eng, project, tool, monkeypatch):
    """A parallel run: one branch is held, a sibling still executes (a live lease). Choosing
    Migrate must be refused BEFORE the approval is recorded — never "approved, effect failed",
    the card closed and the run left held with nobody told."""
    from boss_engine.services.decisions import InvalidDecisionTransitionError

    with eng.begin() as c:
        _member(c, project, "ceo", ["decision_resolve", "workflow_manage"])
        run = _held(c, eng, project, monkeypatch, "pin_card_sibling")
        did = _cards(c, run["id"])[0]["id"]
        c.execute(text("UPDATE workflow_step_runs SET status = 'running', lease_owner = 'w', "
                       "lease_expires_at = now() + interval '1 hour' "
                       "WHERE workflow_run_id = :r AND step_id = 'b'"), {"r": run["id"]})
        with pytest.raises(InvalidDecisionTransitionError, match="still executing"):
            with c.begin_nested():
                _svc().transition(c, did, action="approve", actor="ceo", note=None,
                                  choose="migrate")
        card = _cards(c, run["id"])[0]
        effects = c.execute(text("SELECT count(*) FROM decision_effect_runs WHERE decision_id = "
                                 ":d"), {"d": did}).scalar()
        held = _run(c, run["id"])
        # The sibling finishes: the same card now migrates the run.
        c.execute(text("UPDATE workflow_step_runs SET status = 'ready', lease_owner = NULL, "
                       "lease_expires_at = NULL WHERE workflow_run_id = :r AND step_id = 'b'"),
                  {"r": run["id"]})
        _svc().transition(c, did, action="approve", actor="ceo", note=None, choose="migrate")
        moved = _run(c, run["id"])

    assert card["status"] == "pending" and effects == 0
    assert held["status"] == "paused" and held["code_hold"]
    assert moved["code_hold"] is None and moved["code_version"]["handlers"] == {"cost_check": 2}


def test_an_answer_that_fails_refuses_the_approval_and_keeps_the_card(
        eng, project, tool, monkeypatch):
    from boss_engine.services.decisions import InvalidDecisionTransitionError

    def broken(*_a, **_k):
        raise RuntimeError("the store is read-only")

    with eng.begin() as c:
        _member(c, project, "ceo", ["decision_resolve", "workflow_manage"])
        run = _held(c, eng, project, monkeypatch, "pin_card_fails")
        did = _cards(c, run["id"])[0]["id"]
        monkeypatch.setattr(pins, "accept_code_change", broken)
        with pytest.raises(InvalidDecisionTransitionError,
                           match="could not be carried out.*read-only"):
            with c.begin_nested():
                _svc().transition(c, did, action="approve", actor="ceo", note=None,
                                  choose="accept")
        card = _cards(c, run["id"])[0]
        state = _run(c, run["id"])

    assert card["status"] == "pending"
    assert state["status"] == "paused" and state["code_hold"]["decision_id"] == did


def test_boot_repair_withdraws_a_card_whose_held_run_ended_elsewhere(
        eng, project, tool, monkeypatch):
    from boss_engine.services import run_decisions

    with eng.begin() as c:
        run = _held(c, eng, project, monkeypatch, "pin_card_orphan")
        did = _cards(c, run["id"])[0]["id"]
        # Ended by a path that did not withdraw it (a run from before this rule, a raw write).
        c.execute(text("UPDATE workflow_runs SET status = 'cancelled' WHERE id = :r"),
                  {"r": run["id"]})
        withdrawn = run_decisions.withdraw_orphaned(c, project)
        status = _cards(c, run["id"])[0]["status"]

    assert did in withdrawn and status == "withdrawn"


def test_answering_on_the_run_page_closes_the_card_and_cancel_withdraws_it(
        eng, project, tool, monkeypatch):
    with eng.begin() as c:
        accepted = _held(c, eng, project, monkeypatch, "pin_close_accept")
        pins.accept_code_change(c, project_id=project, run_id=accepted["id"], actor="test",
                                reason="reviewed")
        stopped = _held(c, eng, project, monkeypatch, "pin_close_cancel")
        workflows.cancel_run(c, project, stopped["id"], "test", reason="not wanted")
        closed = [_cards(c, accepted["id"])[0]["status"], _cards(c, stopped["id"])[0]["status"]]

    assert closed == ["withdrawn", "withdrawn"]


def test_rollback_goes_newest_first_and_brings_the_hold_back(eng, project, tool, monkeypatch):
    with eng.begin() as c:
        run = _held(c, eng, project, monkeypatch, "pin_rollback_order")
        first = workflows.migrate_run(c, project_id=project, run_id=run["id"],
                                      target_version_id=None, actor="test", reason="one",
                                      platform=True)["migrations"][0]
        # A second hold and a second platform migration on top of the first.
        _bump(monkeypatch, 3)
        workflows.resume_run(c, project, run["id"], "test")
        _tick(c, eng, project, times=1)
        assert _run(c, run["id"])["status"] == "paused"
        second = workflows.migrate_run(c, project_id=project, run_id=run["id"],
                                       target_version_id=None, actor="test", reason="two",
                                       platform=True)["migrations"][0]
        assert second["id"] != first["id"]
        with pytest.raises(workflows.WorkflowConflictError, match="newer migration"):
            with c.begin_nested():
                workflows.rollback_migration(c, project_id=project, run_id=run["id"],
                                             migration_id=first["id"], actor="test")
        workflows.rollback_migration(c, project_id=project, run_id=run["id"],
                                     migration_id=second["id"], actor="test")
        state = _run(c, run["id"])
        cards = [x for x in _cards(c, run["id"]) if x["status"] == "pending"]

    assert state["code_version"]["handlers"] == {"cost_check": 2}
    assert state["code_hold"] and state["code_hold"]["changes"][0]["to_version"] == 3
    assert len(cards) == 1 and state["code_hold"]["decision_id"] == cards[0]["id"]


def test_no_path_revives_a_held_run_behind_its_card():
    """Every UPDATE that moves a PAUSED run back to running says `code_hold IS NULL`, so a run
    held for a BOSS code change is only ever answered by a person (follow_authority_park
    revived one, and each claim then raised the hold again)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "boss_engine"
    offenders = []
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"UPDATE workflow_runs SET status\s*=\s*'running'", source):
            statement = source[match.start():match.start() + 260]
            where = statement[:statement.find("{")] if "{" in statement else statement
            if "paused" in where and "code_hold" not in where:
                offenders.append(f"{path.name}:{source[:match.start()].count(chr(10)) + 1}")
    assert not offenders, f"these revive a paused run without checking code_hold: {offenders}"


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
