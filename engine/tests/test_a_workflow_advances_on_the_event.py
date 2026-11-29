"""A product workflow run moves when what it waits on settles, not on a tick (BOSSAPP-1508/1509).

The advancer (services/workflow_advancer.py) is driven here exactly as the API drives it: woken by
Postgres NOTIFY from the triggers in db/schema.sql, claiming every ready step of a run in a pass
and running each in a transaction of its own. Nobody calls the tick in these tests.
"""
from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import text

from boss_engine.services import workflow_advancer
from boss_engine.services import workflow_capability_runner as runner

from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    Ctx,
    RecordingRegistry,
    RecordingTool,
    _finish_code_task,
    _publish,
    _start,
    _steps,
    eng,
    project,
)


class Costs:
    """`cost_check`'s tool: records each call by its `since` input; `slow` sleeps first."""

    def __init__(self, slow_seconds: float = 0.0) -> None:
        self.name, self.kind, self.description, self.parameters = "get_costs", "read", "x", {}
        self.calls: list[str] = []
        self.slow_seconds = slow_seconds
        self._lock = threading.Lock()

    def handler(self, ctx, *, project_id, actor, args):
        since = str(args.get("since") or "")
        if since == "slow":
            time.sleep(self.slow_seconds)
        with self._lock:
            self.calls.append(since)
        return {"spend_usd": 0}


def _noop(step_id, nxt, since=None):
    return {"id": step_id, "kind": "capability",
            "binding": {"capability": "cost_check",
                        **({"inputs": {"since": since}} if since else {})},
            "next": nxt}


def _status(eng, run_id):  # noqa: F811
    with eng.connect() as c:
        return c.execute(text("SELECT status FROM workflow_runs WHERE id = :r"),
                         {"r": run_id}).scalar()


def _steps_now(eng, run_id):  # noqa: F811
    with eng.connect() as c:
        return _steps(c, run_id)


def _until(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.fixture()
def advancer(eng):  # noqa: F811
    made = []

    def make(**kwargs):
        a = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng), **kwargs).start()
        made.append(a)
        return a
    yield make
    for a in made:
        a.stop()


def test_six_no_op_steps_finish_with_a_step_boundary_under_250_ms(
        eng, project, monkeypatch, advancer):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    advancer()
    ids = [f"s{i}" for i in range(1, 7)]
    with eng.begin() as c:
        _, version = _publish(c, project, "six", [
            _noop(sid, [ids[i + 1]] if i + 1 < 6 else []) for i, sid in enumerate(ids)], "s1")
        run_id = _start(c, project, version["id"], {})["id"]
    assert _until(lambda: _status(eng, run_id) == "completed", 10), _status(eng, run_id)
    with eng.connect() as c:
        rows = {r["step_id"]: r for r in c.execute(text(
            "SELECT step_id, started_at, completed_at FROM workflow_step_runs "
            "WHERE workflow_run_id = :r"), {"r": run_id}).mappings()}
    gaps = sorted((rows[ids[i + 1]]["started_at"] - rows[ids[i]]["completed_at"]).total_seconds()
                  for i in range(5))
    assert gaps[2] < 0.25, gaps                # p50
    assert len(tool.calls) == 6


def test_a_step_waiting_on_a_build_moves_within_a_second_of_the_build_finishing(
        eng, project, monkeypatch, advancer):  # noqa: F811
    build = RecordingTool("create_code_task", {"code_task_run_id": "crun_evt"})
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([build, tool]))
    advancer()
    with eng.begin() as c:
        _finish_code_task(c, project, "crun_evt", "running")
        _, version = _publish(c, project, "build_then", [
            {"id": "build", "kind": "capability",
             "binding": {"capability": "build", "inputs": {"title": "t", "instructions": "i"}},
             "next": ["after"]},
            _noop("after", [])], "build")
        run_id = _start(c, project, version["id"], {})["id"]
    assert _until(lambda: _steps_now(eng, run_id)["build"]["status"] == "waiting", 10), {k: (v["status"], v["last_error"], v["output"]) for k, v in _steps_now(eng, run_id).items() if v["status"] != "pending"}
    with eng.begin() as c:
        c.execute(text("UPDATE code_task_runs SET status = 'completed' WHERE id = 'crun_evt'"))
        finished = c.execute(text("SELECT clock_timestamp()")).scalar()
    assert _until(lambda: _status(eng, run_id) == "completed", 5), _steps_now(eng, run_id)
    with eng.connect() as c:
        started = c.execute(text("SELECT started_at FROM workflow_step_runs "
                                 "WHERE workflow_run_id = :r AND step_id = 'after'"),
                            {"r": run_id}).scalar()
    assert (started - finished).total_seconds() < 1.0


def test_an_approval_resumes_its_run_within_500_ms_and_says_when(
        eng, project, monkeypatch, advancer):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    advancer()
    with eng.begin() as c:
        _, version = _publish(c, project, "gate", [
            _noop("a", ["gate"]),
            {"id": "gate", "kind": "decision", "question": "Go on?", "next": ["b"]},
            _noop("b", [])], "a")
        run_id = _start(c, project, version["id"], {})["id"]

    def gate():
        with eng.connect() as c:
            return c.execute(text(
                "SELECT decision_id FROM workflow_step_runs WHERE workflow_run_id = :r "
                "AND step_id = 'gate' AND status = 'waiting'"), {"r": run_id}).scalar()
    assert _until(lambda: gate() is not None, 10)
    decision_id = gate()
    with eng.begin() as c:
        decided = c.execute(text(
            "UPDATE decisions SET status = 'approved', approved_by = 'tester', "
            "approved_at = clock_timestamp(), updated_at = now() WHERE id = :d "
            "RETURNING approved_at"), {"d": decision_id}).scalar()
    assert _until(lambda: _status(eng, run_id) == "completed", 5)
    with eng.connect() as c:
        started = c.execute(text("SELECT started_at FROM workflow_step_runs "
                                 "WHERE workflow_run_id = :r AND step_id = 'b'"),
                            {"r": run_id}).scalar()
        resumed = c.execute(text(
            "SELECT data FROM events WHERE event_type = 'workflow.resumed' AND entity_id = :r"),
            {"r": run_id}).scalar()
    assert (started - decided).total_seconds() < 0.5
    assert resumed and resumed["decision_id"] == decision_id and resumed["resume_ms"] < 500


def test_sixteen_branches_run_together_exactly_once_under_two_advancers(
        eng, project, monkeypatch, advancer):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    advancer(worker_id="advancer-one")
    advancer(worker_id="advancer-two")
    branches = [f"b{i}" for i in range(1, 17)]
    with eng.begin() as c:
        _, version = _publish(c, project, "fan", [
            _noop("pre", ["fan"]),
            {"id": "fan", "kind": "parallel", "branches": branches, "join": "j"},
            *[_noop(b, ["j"], since=b) for b in branches],
            {"id": "j", "kind": "join", "wait_for": branches, "next": ["post"]},
            _noop("post", [])], "pre")
        run_id = _start(c, project, version["id"], {})["id"]
    assert _until(lambda: _status(eng, run_id) == "completed", 15), _steps_now(eng, run_id)
    assert sorted(x for x in tool.calls if x) == sorted(branches), tool.calls  # once each
    with eng.connect() as c:
        starts = [r[0] for r in c.execute(text(
            "SELECT started_at FROM workflow_step_runs WHERE workflow_run_id = :r "
            "AND step_id LIKE 'b%'"), {"r": run_id})]
        attempts = {r[0] for r in c.execute(text(
            "SELECT attempt FROM workflow_step_runs WHERE workflow_run_id = :r "
            "AND step_kind = 'capability'"), {"r": run_id})}
    assert (max(starts) - min(starts)).total_seconds() < 2.0
    assert attempts == {1}


def test_a_slow_step_never_holds_up_other_runs(eng, project, monkeypatch, advancer):  # noqa: F811
    tool = Costs(slow_seconds=3.0)
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    advancer()
    with eng.begin() as c:
        _, slow = _publish(c, project, "slow", [_noop("x", [], since="slow")], "x")
        _, quick = _publish(c, project, "quick", [
            _noop("q1", ["q2"]), _noop("q2", ["q3"]), _noop("q3", [])], "q1")
        slow_run = _start(c, project, slow["id"], {})["id"]
        quick_run = _start(c, project, quick["id"], {})["id"]
    assert _until(lambda: _status(eng, quick_run) == "completed", 2.5)
    assert _status(eng, slow_run) != "completed"            # still thinking
    assert _until(lambda: _status(eng, slow_run) == "completed", 10)


def test_a_wake_during_a_pass_gets_another_pass(eng):  # noqa: F811
    """The settle that lands while its run's pass is running is never lost (the case a fixed
    dedupe key loses): it marks the run for another pass when this one ends."""
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: None, listen=False)
    release, passes = threading.Event(), []

    def advance(run_id, cause="event"):
        passes.append(cause)
        if len(passes) == 1:
            release.wait(5)
        return []
    a.advance = advance  # type: ignore[method-assign]
    a.start()
    try:
        a.wake("wfr_x")
        assert _until(lambda: len(passes) == 1, 2)
        a.wake("wfr_x", "settled")            # lands mid-pass
        release.set()
        assert _until(lambda: len(passes) == 2, 2), passes
        assert passes[1] == "again"
        time.sleep(0.2)
        assert len(passes) == 2               # and only one more
    finally:
        a.stop()


def test_a_timer_wakes_its_run_when_it_is_due(eng):  # noqa: F811
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: None, listen=False)
    seen = []
    a.advance = lambda run_id, cause="event": seen.append((time.monotonic(), cause)) or []  # type: ignore[method-assign]
    a.start()
    try:
        asked = time.monotonic()
        a.wake("wfr_t", after=0.3)
        assert _until(lambda: seen, 2)
        assert 0.28 <= seen[0][0] - asked < 0.6 and seen[0][1] == "timer"
    finally:
        a.stop()


def test_the_sweep_counts_work_no_event_moved(eng, project, monkeypatch):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        _, version = _publish(c, project, "missed", [_noop("m", [])], "m")
        run_id = _start(c, project, version["id"], {})["id"]
        c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 minute', "
                       "updated_at = now() - interval '1 minute' WHERE workflow_run_id = :r"),
                  {"r": run_id})
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng), listen=False).start()
    try:
        swept = a.sweep([project])
        assert swept["found_work"] == 1
        assert _until(lambda: _status(eng, run_id) == "completed", 10)
    finally:
        a.stop()
    with eng.connect() as c:
        assert c.execute(text("SELECT count(*) FROM events WHERE event_type = "
                              "'engine.sweep_found_work' AND entity_id = :r"),
                         {"r": run_id}).scalar() == 1


def test_every_awaited_table_announces_its_end():
    """The schema's wake triggers cover every table a waiting step's work lives in."""
    from pathlib import Path

    schema = (Path(__file__).resolve().parents[2] / "db/schema.sql").read_text()
    block = schema[schema.index("CREATE OR REPLACE FUNCTION boss_workflow_wake_awaited()"):]
    for table, _ok, _bad in runner._AWAIT_TABLES.values():
        column = runner._STATUS_COLUMN.get(table, "status")
        assert f"('{table}', '{column}')" in block, table


def test_a_step_lane_keeps_thinking_steps_apart():
    assert runner.step_lane({"kind": "capability", "binding": {"capability": "cost_check"}}) == "fast"
    assert runner.step_lane({"kind": "external_agent"}) == "slow"
    assert runner.step_lane({"kind": "capability", "binding": {"agent_work": {"x": 1}}}) == "slow"
    assert runner.step_lane({"kind": "capability", "binding": {"custom_step": "c"}}) == "slow"


class Blocking(Costs):
    """`cost_check`'s tool, holding inside the call until released (a step mid-work)."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def handler(self, ctx, *, project_id, actor, args):
        self.entered.set()
        self.release.wait(20)
        return super().handler(ctx, project_id=project_id, actor=actor, args=args)


def test_a_step_a_stopped_advancer_held_runs_again_within_seconds_of_boot(
        eng, project, monkeypatch, advancer):  # noqa: F811
    """An upgrade SIGKILLs the API mid-step: its claim is handed back at the next boot, not when
    its lease lapses minutes later, and it runs once."""
    from boss_engine.services import workflows

    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        _, version = _publish(c, project, "killed", [_noop("k1", ["k2"]), _noop("k2", [])], "k1")
        run_id = _start(c, project, version["id"], {})["id"]
    with eng.begin() as c:                           # the dead process's claim, never executed
        claimed = workflows.claim_step(c, project_id=project, run_id=run_id,
                                       worker_id="advancer-gonehost-7-deadbeef",
                                       lease_seconds=900)
    assert claimed and claimed["step_id"] == "k1"
    booted = time.monotonic()
    advancer()
    assert _until(lambda: _status(eng, run_id) == "completed", 5), _steps_now(eng, run_id)
    assert time.monotonic() - booted < 5
    assert tool.calls.count("") == 2               # k1 and k2, each once
    with eng.connect() as c:
        attempts = {r[0]: r[1] for r in c.execute(text(
            "SELECT step_id, attempt FROM workflow_step_runs WHERE workflow_run_id = :r"),
            {"r": run_id})}
    assert attempts == {"k1": 1, "k2": 1}, attempts


def test_a_step_its_executor_still_holds_is_never_handed_back(eng, project):  # noqa: F811
    from boss_engine.services import workflows

    with eng.begin() as c:
        _, version = _publish(c, project, "held", [_noop("h1", [])], "h1")
        run_id = _start(c, project, version["id"], {})["id"]
    with eng.begin() as c:
        claimed = workflows.claim_step(c, project_id=project, run_id=run_id,
                                       worker_id="advancer-otherhost-9-cafef00d",
                                       lease_seconds=900)
    holder = eng.connect()
    tx = holder.begin()
    holder.execute(text("SELECT 1 FROM workflow_step_runs WHERE id = :i FOR UPDATE"),
                   {"i": claimed["id"]})                    # a live executor in another process
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng), listen=False)
    try:
        assert run_id not in a.reclaim_dead()
    finally:
        tx.rollback()
        holder.close()
    assert run_id in a.reclaim_dead()                       # its executor is gone now


def test_cancelling_a_run_while_its_step_works_never_deadlocks(
        eng, project, monkeypatch, advancer):  # noqa: F811
    """cancel_run takes the run, then its steps; the executor holds its step, then takes the run
    to record. The cancel skips the row its executor holds; the executor sees the run cancelled,
    rolls its attempt back whole and cancels the step. No 40P01, nothing recorded."""
    from boss_engine.services import workflows

    tool = Blocking()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    advancer()
    with eng.begin() as c:
        _, version = _publish(c, project, "cancel_mid", [_noop("w", ["after"]),
                                                        _noop("after", [])], "w")
        run_id = _start(c, project, version["id"], {})["id"]
    assert tool.entered.wait(10)
    started = time.monotonic()
    with eng.begin() as c:
        workflows.cancel_run(c, project, run_id, "tester", reason="stop it")
    assert time.monotonic() - started < 3                # never waited on the executing step
    tool.release.set()
    assert _until(lambda: _steps_now(eng, run_id)["w"]["status"] == "cancelled", 10), \
        _steps_now(eng, run_id)
    steps = _steps_now(eng, run_id)
    assert _status(eng, run_id) == "cancelled"
    assert steps["w"]["output"] in ({}, None)            # its attempt was rolled back
    assert steps["after"]["status"] in ("pending", "cancelled")


def test_the_boot_pass_and_the_sweep_reach_every_live_run(eng, project):  # noqa: F811
    with eng.begin() as c:
        _, version = _publish(c, project, "many", [
            {"id": "t", "kind": "timer", "wait_seconds": 3600, "next": []}], "t")
        first = _start(c, project, version["id"], {})["id"]
        cols = list(c.execute(text("SELECT * FROM workflow_runs WHERE id = :r"),
                              {"r": first}).mappings().one())
        pick = {"id": "r.id || '_' || g", "dedupe_key": "'many_' || g || r.id",
                "status": "'waiting'"}
        c.execute(text(
            f"INSERT INTO workflow_runs ({', '.join(cols)}) SELECT "
            f"{', '.join(pick.get(k, 'r.' + k) for k in cols)} "
            "FROM workflow_runs r, generate_series(1, 600) g WHERE r.id = :r"), {"r": first})
    a = workflow_advancer.Advancer(eng, ctx_factory=lambda: Ctx(eng), listen=False)
    live = set(a.live_runs([project]))
    assert len(live) == 601 and first in live


def test_a_deaf_advancer_says_so_and_the_worker_sweeps_at_the_old_pace(eng, project):  # noqa: F811
    from boss_engine.services import workflow_advancer as wa

    class Deaf:
        ready = threading.Event()

        def stop(self):
            pass

    a = wa.Advancer(eng, ctx_factory=lambda: Ctx(eng), listen=False)
    a.listen, a._listener = True, Deaf()
    try:
        assert a.sweep([project])["sweep_seconds"] == wa.RECHECK_SECONDS
        with eng.connect() as c:
            assert c.execute(text("SELECT count(*) FROM system_findings WHERE kind = :k "
                                  "AND status = 'open'"),
                             {"k": wa.FINDING_NOT_LISTENING}).scalar() == 1
        Deaf.ready.set()
        assert a.sweep([project])["sweep_seconds"] == wa.SWEEP_SECONDS
        with eng.connect() as c:
            assert c.execute(text("SELECT count(*) FROM system_findings WHERE kind = :k "
                                  "AND status = 'open'"),
                             {"k": wa.FINDING_NOT_LISTENING}).scalar() == 0
    finally:
        with eng.begin() as c:
            c.execute(text("DELETE FROM system_findings WHERE kind IN (:a, :b)"),
                      {"a": wa.FINDING_NOT_LISTENING, "b": wa.FINDING_SWEEP_FOUND_WORK})
