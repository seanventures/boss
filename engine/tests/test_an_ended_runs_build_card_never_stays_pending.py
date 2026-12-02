"""A BUILD'S MERGE CARD CLOSES WITH ITS RUN, HOWEVER LATE (laptop, 2026-12-02): "Merge change
#26" (a build of the REJECTED run wfr_bd86e029) was still pending a day later — raised 4 s before
the run ended on an install from before `with_builds`, and the boot sweep only read a card's own
recommendation, which for a build card does not name its run. The sweep now ties a build card to
its run through the build, and a card raised after its run ended is closed at birth. A COMPLETED
run keeps its builds' cards (the merge stays the person's)."""
import json
import uuid

from sqlalchemy import text

from boss_engine.services import core, run_decisions

from .test_a_finished_run_reads_right_on_camera import _build, _merge_decision
from .test_every_build_gets_a_more_tests_pass import _run
from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures by name


def _end(c, run_id, status):
    c.execute(text("UPDATE workflow_runs SET status = :s, completed_at = now() WHERE id = :r"),
              {"s": status, "r": run_id})


def _status(c, did):
    return c.execute(text("SELECT status FROM decisions WHERE id = :d"), {"d": did}).scalar()


def test_the_boot_sweep_closes_a_rejected_runs_build_card(eng, project):  # noqa: F811
    with eng.begin() as c:
        run = _run(c, project)
        card = _merge_decision(c, project)
        _build(c, project, run["id"], decision=card)
        _end(c, run["id"], "rejected")
        assert card in run_decisions.withdraw_orphaned(c, project, actor="t")
        assert _status(c, card) == "withdrawn"
        assert run_decisions.withdraw_orphaned(c, project, actor="t") == []   # idempotent


def test_a_completed_runs_build_card_stays_the_persons(eng, project):  # noqa: F811
    with eng.begin() as c:
        run = _run(c, project)
        card = _merge_decision(c, project)
        _build(c, project, run["id"], decision=card)
        _end(c, run["id"], "completed")
        assert card not in run_decisions.withdraw_orphaned(c, project, actor="t")
        assert _status(c, card) == "pending"


def test_a_card_raised_after_its_run_was_rejected_is_closed_at_birth(eng, project):  # noqa: F811
    with eng.begin() as c:
        run = _run(c, project)
        _end(c, run["id"], "rejected")
        did = core._create_blocking_decision_postgres(
            c, project, None, f"Merge change #{uuid.uuid4().int % 1000}?",
            {"action": "review_pull_request",
             "packet": {"work": {"workflow_run": run["id"], "change": 26}}},
            {}, "review_pull_request")
        assert _status(c, did) == "withdrawn"
        live = _run(c, project)
        did2 = core._create_blocking_decision_postgres(
            c, project, None, f"Merge change #{uuid.uuid4().int % 1000}?",
            {"action": "review_pull_request",
             "packet": {"work": {"workflow_run": live["id"], "change": 27}}},
            {}, "review_pull_request")
        assert _status(c, did2) == "pending"
        assert json.loads(json.dumps({"ok": True}))["ok"]


def test_a_failed_runs_build_card_stays_open_it_can_be_revived(eng, project):  # noqa: F811
    """PR #439 review: a FAILED run can be revived (Retry), and its merge card is its way on."""
    with eng.begin() as c:
        run = _run(c, project)
        card = _merge_decision(c, project)
        _build(c, project, run["id"], decision=card)
        _end(c, run["id"], "failed")
        assert card not in run_decisions.withdraw_orphaned(c, project, actor="t")
        assert _status(c, card) == "pending"


def test_a_cancelled_runs_build_card_closes(eng, project):  # noqa: F811
    with eng.begin() as c:
        run = _run(c, project)
        card = _merge_decision(c, project)
        _build(c, project, run["id"], decision=card)
        _end(c, run["id"], "cancelled")
        assert card in run_decisions.withdraw_orphaned(c, project, actor="t")
    assert run_decisions.BUILD_CARD_ENDINGS >= {"rejected", "cancelled"}
    assert "failed" not in run_decisions.BUILD_CARD_ENDINGS
