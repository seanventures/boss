"""A step that needs a person's approval is never leased before its approval card exists.

THE RACE (review of the advancer, an e2e run leased a staging step 16 ms after it turned ready):
`_advance_one_run` opened gates with one statement — `status='ready' AND decision_id IS NULL` —
and claimed ready work with another, in one READ COMMITTED transaction. The step's executor
records its outcome, and makes the NEXT step `ready`, in a transaction of its own. A next step
committed between the two statements was invisible to the gate scan and visible to the claim,
so it was leased with no card and nothing asked again.

Two locks close it, and each is tested here:

* `workflows.claim_step` re-checks the gate rule (`runner.gate_holds_claim`) for every
  candidate, with the run's row held — every claim path, whoever calls it.
* `_advance_one_run` holds the run's row from before the gate scan, so an executor (which
  records under that row, `_hold_run`) cannot make a step ready between scan and claim.

These are database tests (the `eng` fixture skips without the test database).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from boss_engine.services import agent_acts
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

WORKER = "gate-claim-race"

#: A non-gate capability whose only approval is the workflow gate: the exposure the review named.
MANUAL_STEP = {
    "id": "stage", "kind": "capability",
    "binding": {"capability": "meeting", "inputs": {"directive": "Ship to staging"}},
    "approval": {"mode": "manual"},
    "next": [],
}


def _two_step_run(eng, project):
    """`first` is being executed by somebody else (leased, live lease); `stage`, the gated step
    after it, is not active yet. Committed, so a second connection sees it."""
    with eng.begin() as c:
        _, version = _publish(c, project, f"race_{uuid.uuid4().hex[:6]}", [
            {"id": "first", "kind": "capability",
             "binding": {"capability": "meeting", "inputs": {"directive": "Plan it"}},
             "next": ["stage"]},
            dict(MANUAL_STEP),
        ], "first")
        run = _start(c, project, version["id"])
        c.execute(text(
            "UPDATE workflow_step_runs SET status='leased', lease_owner='an-executor', "
            "lease_expires_at = now() + interval '10 minutes' "
            "WHERE workflow_run_id=:r AND step_id='first'"), {"r": run["id"]})
        c.execute(text(
            "UPDATE workflow_step_runs SET status='pending' "
            "WHERE workflow_run_id=:r AND step_id='stage'"), {"r": run["id"]})
    return run


def _executor_commits_the_next_step(eng, run_id):
    """What the executor of `first` does, in its own committed transaction: `first` done, the
    gated step after it `ready`. Never touches the run's row, so it cannot wait on the pass."""
    with eng.begin() as other:
        other.execute(text("SET LOCAL lock_timeout = '5s'"))
        other.execute(text(
            "UPDATE workflow_step_runs SET status='succeeded', lease_owner=NULL, "
            "completed_at=now() WHERE workflow_run_id=:r AND step_id='first'"), {"r": run_id})
        other.execute(text(
            "UPDATE workflow_step_runs SET status='ready', decision_id=NULL, "
            "run_after = now() - interval '1 minute' "
            "WHERE workflow_run_id=:r AND step_id='stage'"), {"r": run_id})


def _between_scan_and_claim(monkeypatch, eng, run_id):
    """Commit the activation at the one point between the gate scan and the claim: the pass
    signs the run's work (`agent_acts.quietly(..., "sign a run's work", ...)`) after its gate
    scan and before its claim."""
    real = agent_acts.quietly
    fired: list[bool] = []

    def quietly(connection, label, *a, **k):
        if label == "sign a run's work" and not fired:
            fired.append(True)
            _executor_commits_the_next_step(eng, run_id)
        return real(connection, label, *a, **k)

    monkeypatch.setattr(agent_acts, "quietly", quietly)
    return fired


def _stage(c, run_id):
    return c.execute(text(
        "SELECT status, decision_id, lease_owner FROM workflow_step_runs "
        "WHERE workflow_run_id=:r AND step_id='stage'"), {"r": run_id}).mappings().one()


def test_a_step_made_ready_between_scan_and_claim_is_gated_not_leased(eng, project, monkeypatch):
    meeting = RecordingTool("request_meeting", {"meeting_run_id": "mrun_r", "task_id": "tsk_r"})
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([meeting]))
    run = _two_step_run(eng, project)
    fired = _between_scan_and_claim(monkeypatch, eng, run["id"])

    with eng.begin() as c:
        runner.tick(c, Ctx(eng), project_id=project, worker_id=WORKER)
    assert fired, "the activation was never injected between the gate scan and the claim"

    with eng.begin() as c:
        stage = _stage(c, run["id"])
        refused = c.execute(text(
            "SELECT count(*) FROM events WHERE project_id=:p "
            "AND event_type='workflow.step_claim_gated'"), {"p": project}).scalar()
    assert not meeting.calls, "the gated step ran with nobody asked"
    assert stage["status"] == "ready" and stage["lease_owner"] is None, (
        f"the gated step was leased before its approval card existed: {dict(stage)}")
    assert refused == 1, "the refused claim is not on the record"

    # The next pass opens its card; the step waits for a person, still not run.
    with eng.begin() as c:
        opened = runner.tick(c, Ctx(eng), project_id=project, worker_id=WORKER)
        stage = _stage(c, run["id"])
    assert any(p.get("outcome") == "gate_opened" and p.get("step_id") == "stage"
               for p in opened["performed"]), opened
    assert stage["status"] == "waiting" and stage["decision_id"], dict(stage)
    assert not meeting.calls


def test_every_claim_path_refuses_a_gated_step_until_its_card_is_answered(eng, project,
                                                                          monkeypatch):
    """claim_step by run (a tick, a worker's claim API), by step (the advancer's pass), and the
    advancer's `_claim_ready_steps`: none leases the step until its gate has a decision."""
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([]))
    with eng.begin() as c:
        _, version = _publish(c, project, f"paths_{uuid.uuid4().hex[:6]}",
                              [dict(MANUAL_STEP)], "stage")
        run = _start(c, project, version["id"])
        step_id = c.execute(text(
            "SELECT id FROM workflow_step_runs WHERE workflow_run_id=:r AND step_id='stage'"),
            {"r": run["id"]}).scalar()

    with eng.begin() as c:
        assert _stage(c, run["id"])["status"] == "ready"
        assert workflows.claim_step(c, project_id=project, run_id=run["id"],
                                    worker_id=WORKER) is None
        assert workflows.claim_step(c, project_id=project, run_id=run["id"], worker_id=WORKER,
                                    step_run_id=step_id) is None

        class Dispatch:
            claimed: list = []

            def reserve(self, _spec):
                return "fast"

            def release(self, _lane):
                pass

        dispatch = Dispatch()
        spec_steps = {"stage": dict(MANUAL_STEP)}
        runner._claim_ready_steps(c, {"id": run["id"]}, spec_steps, project_id=project,
                                  worker_id=WORKER, dispatch=dispatch)
        assert dispatch.claimed == []
        assert _stage(c, run["id"])["status"] == "ready"

    # Its card opens; once a person approves, the step is released and claimed as normal.
    with eng.begin() as c:
        runner.tick(c, Ctx(eng), project_id=project, worker_id=WORKER)
        stage = _stage(c, run["id"])
        assert stage["status"] == "waiting" and stage["decision_id"]
        c.execute(text("UPDATE decisions SET status='approved', approved_by='usr_t' "
                       "WHERE id=:d"), {"d": stage["decision_id"]})
        runner._resume_answered_gates(c, project, {"id": run["id"], "actor": "test"})
        assert _stage(c, run["id"])["status"] == "ready"
        claimed = workflows.claim_step(c, project_id=project, run_id=run["id"],
                                       worker_id=WORKER, step_run_id=step_id)
        assert claimed is not None and claimed["status"] == "leased"


def test_a_step_with_no_gate_is_claimed_as_before(eng, project, monkeypatch):
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([]))
    with eng.begin() as c:
        _, version = _publish(c, project, f"plain_{uuid.uuid4().hex[:6]}", [
            {"id": "plain", "kind": "capability",
             "binding": {"capability": "meeting", "inputs": {"directive": "Go"}},
             "next": []},
        ], "plain")
        run = _start(c, project, version["id"])
        claimed = workflows.claim_step(c, project_id=project, run_id=run["id"],
                                       worker_id=WORKER)
    assert claimed is not None and claimed["step_id"] == "plain"


def test_the_pass_holds_the_run_row_between_scan_and_claim(eng, project, monkeypatch):
    """The second lock: at the point between scan and claim, the run's row is already held, so
    an executor recording its outcome under it (`_hold_run`) waits for the pass to end."""
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([]))
    run = _two_step_run(eng, project)
    real = agent_acts.quietly
    seen: list[str] = []

    def quietly(connection, label, *a, **k):
        if label == "sign a run's work" and not seen:
            with eng.connect() as other:
                try:
                    with other.begin():
                        other.execute(text(
                            "SELECT 1 FROM workflow_runs WHERE id=:r FOR UPDATE NOWAIT"),
                            {"r": run["id"]})
                    seen.append("free")
                except Exception as error:  # noqa: BLE001 — lock_not_available is the pass
                    seen.append(str(getattr(getattr(error, "orig", None), "sqlstate", "")))
        return real(connection, label, *a, **k)

    monkeypatch.setattr(agent_acts, "quietly", quietly)
    with eng.begin() as c:
        runner.tick(c, Ctx(eng), project_id=project, worker_id=WORKER)
    assert seen == ["55P03"], f"the run's row was not held between gate scan and claim: {seen}"


def test_a_card_that_cannot_open_holds_the_step_says_why_and_does_not_spin(eng, project,
                                                                          monkeypatch):
    """The scan tries to open the card and fails. The claim holds the step (never runs it
    ungated), says why on the run, and does NOT ask for another pass at once — the advancer
    re-woke itself on that request with no pause, failing the same way every time."""
    meeting = RecordingTool("request_meeting", {"meeting_run_id": "mrun_s", "task_id": "tsk_s"})
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([meeting]))

    def broken_open_gate(*_a, **_k):
        raise RuntimeError("the card store is down")

    monkeypatch.setattr(runner, "_open_gate", broken_open_gate)
    with eng.begin() as c:
        _, version = _publish(c, project, f"spin_{uuid.uuid4().hex[:6]}",
                              [dict(MANUAL_STEP)], "stage")
        run = _start(c, project, version["id"])
        c.execute(text("UPDATE workflow_runs SET advance_requested_at = NULL WHERE id=:r"),
                  {"r": run["id"]})

    with eng.begin() as c:
        runner.tick(c, Ctx(eng), project_id=project, worker_id=WORKER)
    with eng.begin() as c:
        stage = _stage(c, run["id"])
        after = c.execute(text(
            "SELECT advance_requested_at, blocked_reason FROM workflow_runs WHERE id=:r"),
            {"r": run["id"]}).mappings().one()
        rescan = c.execute(text(
            "SELECT data->>'rescan' FROM events WHERE project_id=:p "
            "AND event_type='workflow.step_claim_gated' ORDER BY created_at DESC LIMIT 1"),
            {"p": project}).scalar()
    assert not meeting.calls, "a step whose card could not open ran with nobody asked"
    assert stage["status"] == "ready" and stage["lease_owner"] is None, dict(stage)
    assert after["advance_requested_at"] is None, "the held step asked for a pass at once: a spin"
    assert str(after["blocked_reason"] or "").startswith(workflows.GATE_HELD_PREFIX), dict(after)
    assert rescan == "false"

    # Once the card can open, the next pass clears the sentence and opens it.
    monkeypatch.undo()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([meeting]))
    with eng.begin() as c:
        runner.tick(c, Ctx(eng), project_id=project, worker_id=WORKER)
        stage = _stage(c, run["id"])
        reason = c.execute(text("SELECT blocked_reason FROM workflow_runs WHERE id=:r"),
                           {"r": run["id"]}).scalar()
    assert stage["status"] == "waiting" and stage["decision_id"], dict(stage)
    assert not str(reason or "").startswith(workflows.GATE_HELD_PREFIX), reason
    assert not meeting.calls
