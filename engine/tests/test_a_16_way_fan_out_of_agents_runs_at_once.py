"""A workflow's parallel agent steps run at once, up to what the machine has room for
(BOSSAPP-1512).

A sixteen-way `parallel` of agent steps, on the scripted engine (no model spend), each branch an
agent run admitted by the step and executed on a worker job slot (AP-P2). Before, the worker
leased at most 4 jobs whatever the machine measured, so the branches ran four at a time: on a
roomy host the 16th agent started three agent-lengths after the first. Now:

  * the job slots are sized from the machine (heavy builds + "Agents at once": memory after the
    builds' share at ~300 MB an agent, two per core, at most 16) — on an 8-core / 16 GB host all
    sixteen start within 2 s of the first, and the join completes once, with every branch's
    output;
  * every model round-trip holds a slot on its provider's lane shared by every process
    (model_call_slots), and a 16-way fan-out fits that lane;
  * cancelling the parent run stops every branch: the step rows, the queued agent runs and their
    jobs — none starts after the cancel;
  * a light agent the machine has no memory for stays QUEUED, saying why
    (`deferred_reason=host_capacity`), and runs once there is room — never failed.

Numbers (time to start the 16th branch, total wall time) are printed as JSON; run with -s.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Optional

import pytest
from sqlalchemy import create_engine, text

from boss_engine.kernel.scripted import Reply, Say, ScriptedEngine
from boss_engine.services import admission
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows
from boss_engine.services.admission import Capacity

TEST_DB = os.environ.get("BOSS_TEST_DATABASE_URL",
                         "postgresql+psycopg://boss:boss@localhost:5432/boss_test")
GIB = 1024.0
#: boss-1: 8 vCPU / 16 GB, most of it free.
ROOMY = Capacity(total_mb=16 * GIB, available_mb=12 * GIB, cores=8, disk_free_gb=60.0,
                 load_per_core=0.2, scope="machine")
#: The same box with ~1.3 GB available: past the 15 % reserve there is no room for an agent.
SHORT = Capacity(total_mb=8 * GIB, available_mb=1.3 * GIB, cores=4, disk_free_gb=60.0,
                 load_per_core=0.2, scope="machine")
#: A worker container sized for agents at once (install.sh: 35% of Docker's memory, 16 GB host).
ROOMY_WORKER = {"limit_mb": 5734.0, "used_mb": 110.0, "unreclaimable_mb": 100.0}
#: The compose default before this change: 512 MiB, ~100 MB of it the worker itself.
SMALL_WORKER = {"limit_mb": 512.0, "used_mb": 110.0, "unreclaimable_mb": 100.0}
BRANCHES = 16
#: How long each scripted agent "thinks" (its one model turn).
THINK_S = 1.0


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True, pool_size=8, max_overflow=40)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT 1 FROM workflow_step_runs LIMIT 1"))
            c.execute(text("SELECT 1 FROM model_call_slots LIMIT 1"))
    except Exception as error:  # pragma: no cover
        pytest.skip(f"test database unavailable: {error}")
    yield engine
    engine.dispose()


@pytest.fixture()
def project(eng):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("the test database has no workspace")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'fan-out', :s)"), {"i": pid, "w": wid, "s": pid})
        # Only this test's agent jobs may be leased (the claim is install-wide).
        c.execute(text("DELETE FROM jobs WHERE kind = 'agent.run' AND status IN "
                       "('queued', 'failed_retryable', 'leased', 'running')"))
        c.execute(text("DELETE FROM model_call_slots"))
        c.execute(text("DELETE FROM model_call_lanes"))
        c.execute(text("DELETE FROM system_state WHERE key IN ('agent_capacity', "
                       "'builds_at_once', 'degradation')"))
        c.execute(text(
            "INSERT INTO roles (id, project_id, role_key, display_name, spec) VALUES "
            "(:i, :p, 'researcher', 'researcher', '{}'::jsonb) ON CONFLICT DO NOTHING"),
            {"i": f"role_{uuid.uuid4().hex[:10]}", "p": pid})
        c.execute(text(
            "INSERT INTO role_skills (id, project_id, role_key, skill_id, source) VALUES "
            "(:i, :p, 'researcher', 'video.trim', 'builtin') ON CONFLICT DO NOTHING"),
            {"i": f"rs_{uuid.uuid4().hex[:10]}", "p": pid})
    yield pid
    with eng.begin() as c:
        runs = [r[0] for r in c.execute(text("SELECT id FROM agent_runs WHERE project_id = :p"),
                                        {"p": pid}).all()]
        c.execute(text("DELETE FROM agent_checkpoints WHERE run_id = ANY(:r)"), {"r": runs})
        for table in ("trace_spans", "jobs", "decisions", "events", "agent_runs",
                      "agent_threads", "workflow_step_runs", "workflow_runs", "workflow_mappings",
                      "workflow_versions", "workflow_definitions", "receipts", "deadletters",
                      "llm_calls", "role_skills", "roles"):
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
            except Exception:  # noqa: BLE001 — a table this schema does not have
                pass
        c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": pid})


class _Ctx:
    def __init__(self, engine):
        self._engine = engine

    def begin(self):
        return self._engine.begin()


class _Health:
    """The control plane's /v1/system/health for the worker, answering `body`."""

    def __init__(self, body):
        response = type("R", (), {"raise_for_status": lambda _s: None,
                                  "json": lambda _s: body})()
        self._client = type("H", (), {"get": lambda _s, *_a, **_k: response})()


class _WorkerSettings:
    worker_slots = "auto"


def _fan_out(c, project: str, n: int = BRANCHES) -> dict:
    branches = [f"a{i:02d}" for i in range(n)]
    steps = [{"id": "fork", "kind": "parallel", "branches": branches, "join": "j"}]
    steps += [{"id": b, "kind": "capability", "next": ["j"], "max_attempts": 1,
               "binding": {"agent_work": True, "agent": "researcher",
                           "inputs": {"instructions": f"research angle {b}"}}}
              for b in branches]
    steps.append({"id": "j", "kind": "join", "wait_for": branches, "next": []})
    definition = workflows.create_definition(
        c, project_id=project, workflow_key=f"fan_{uuid.uuid4().hex[:6]}", name="fan out",
        description=None, actor="test", namespace="product")
    version = workflows.publish_version(
        c, project_id=project, definition_id=definition["id"],
        spec={"entry_step": "fork", "steps": steps}, actor="test")
    return workflows.start_run(c, project_id=project, actor="test", input_data={},
                               dedupe_key=f"dk_{uuid.uuid4().hex[:10]}",
                               workflow_version_id=version["id"])


class _Agents:
    """The scripted model every branch's agent speaks through, recording when each agent run
    started thinking and how many were thinking at once."""

    def __init__(self, think_s: float = THINK_S):
        self.think_s = think_s
        self.lock = threading.Lock()
        self.started: list[float] = []
        self.started_wall: list[float] = []
        self.now = self.peak = 0

    def _turn(self, messages, _tools):
        with self.lock:
            self.started.append(time.monotonic())
            self.started_wall.append(time.time())
            self.now += 1
            self.peak = max(self.peak, self.now)
        try:
            time.sleep(self.think_s)
        finally:
            with self.lock:
                self.now -= 1
        return Say('{"outcome": "completed", "summary": "angle researched"}')

    def engine(self):
        return ScriptedEngine([], after=Reply(self._turn))


def _patch_agents(monkeypatch, agents: _Agents):
    """The agent step as on main (agent_steps.run with on_worker): its run admitted with its
    `agent.run` job in the step's transaction, on the step's own thread — minus choosing and
    briefing the agent, which this test is not about."""
    from boss_engine.services import agent_loop, agent_steps

    monkeypatch.setattr(agent_loop, "project_chat_adapter", lambda *a, **k: agents.engine())
    monkeypatch.setattr(agent_loop, "governed", lambda raw, *a, **k: raw)
    hold = agent_steps.hold_run_for_admit

    def admitted(connection, settings, project_id, *, instructions, role_key=None,
                 route_ref=None, actor="workflow", **_kw):
        route = {k: v for k, v in (route_ref or {}).items() if v}
        hold(connection, route["workflow_run_id"])      # as agent_steps.run does on_worker
        out = agent_loop.admit_agent_run(
            connection, settings, project_id, "You are the researcher.",
            f"WHAT I WANT DONE\n{instructions}", max_steps=4, actor=actor,
            thread_ref=f"workflow_step:{route.get('workflow_run_id')}:{route.get('step_id')}",
            finalize_ctx={"agent_step": {"role_key": role_key or "researcher", "skill_ids": [],
                                         "mcp_server_ids": [], "actor": actor, **route}})
        return {"status": out["status"], "agent_run_id": out["run_id"],
                "agent": role_key or "researcher", "summary": ""}

    monkeypatch.setattr(agent_steps, "run", admitted)


class _Workers:
    """`slots` lease loops, as the worker runs them: claim an agent job (admission included),
    execute it on the kernel in this process (agent_run_worker), repeat."""

    def __init__(self, eng, slots: int, memory: Optional[dict] = None):
        from boss_engine.config import get_settings
        from boss_engine.services.jobs import JobLeaseService

        self.eng, self.slots = eng, slots
        #: What the worker container reports on each poll (control_plane.worker_memory).
        self.memory = memory if memory is not None else ROOMY_WORKER
        self.settings = get_settings()
        self.jobs = JobLeaseService(self.settings)
        self.stop = threading.Event()
        self.errors: list[str] = []
        self.threads = [threading.Thread(target=self._loop,
                                         args=("w_fan" if i == 0 else f"w_fan-s{i}",),
                                         daemon=True)
                        for i in range(slots)]

    def _loop(self, worker_id: str) -> None:
        from boss_engine.services import agent_run_worker

        while not self.stop.is_set():
            try:
                with self.eng.begin() as c:
                    job = self.jobs.claim_job(c, worker_id, ["agent.run"], 60,
                                              worker_memory={**self.memory, "worker": "w_fan"})
                if not job:
                    time.sleep(0.02)
                    continue
                agent_run_worker.execute(self.eng, self.settings, kind=job["kind"],
                                         job_id=job["id"], run_id=job["payload"]["run_id"],
                                         worker_id=worker_id, lease_token=job["lease_token"])
            except Exception as exc:  # noqa: BLE001 — recorded, asserted on
                self.errors.append(f"{type(exc).__name__}: {exc}")
                time.sleep(0.05)

    def __enter__(self):
        for t in self.threads:
            t.start()
        return self

    def __exit__(self, *_exc):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=30)


def _tick(eng, project: str) -> None:
    with eng.begin() as c:
        runner.tick(c, _Ctx(eng), project_id=project)


def _steps(eng, run_id: str) -> dict:
    with eng.begin() as c:
        rows = c.execute(text("SELECT step_id, status, output FROM workflow_step_runs "
                              "WHERE workflow_run_id = :r"), {"r": run_id}).mappings().all()
    return {r["step_id"]: dict(r) for r in rows}


def _agent_jobs(eng, project: str) -> list[dict]:
    with eng.begin() as c:
        return [dict(r) for r in c.execute(text(
            "SELECT id, status, last_error, created_at FROM jobs WHERE project_id = :p "
            "AND kind = 'agent.run'"), {"p": project}).mappings().all()]


def _slots_on(eng, cap: Capacity) -> int:
    """What the worker leases at once on `cap` — the real chain: admission.snapshot (as
    /v1/system/health serves it) read by the worker's own worker_slots()."""
    import apps.worker.boss_worker.main as worker_main

    with eng.begin() as c:
        body = json.loads(json.dumps({"admission": admission.snapshot(c, cap=cap)},
                                     default=str))
    return worker_main.worker_slots(_Health(body), _WorkerSettings())


def _until(predicate, timeout: float, *, tick=None, every: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if tick is not None:
            tick()
        if predicate():
            return True
        time.sleep(every)
    return predicate()


def test_sixteen_parallel_agent_steps_start_together_and_join_once(eng, project, monkeypatch):
    monkeypatch.setattr(admission, "sample", lambda: ROOMY)
    agents = _Agents()
    _patch_agents(monkeypatch, agents)
    slots = _slots_on(eng, ROOMY)
    assert slots >= BRANCHES, f"an 8-core / 16 GB host leases {slots} jobs at once"

    with eng.begin() as c:
        run = _fan_out(c, project)
    # ENQUEUED: the workflow admits each branch's agent run with its job (the tick — event-driven
    # advancing is perf/workflow-advance-on-event's, so this half is measured, not asserted).
    t_fan = time.monotonic()
    assert _until(lambda: len(_agent_jobs(eng, project)) >= BRANCHES, 30,
                  tick=lambda: _tick(eng, project))
    enqueued_s = time.monotonic() - t_fan
    # ADMITTED AND EXECUTING: the worker's job slots lease them (light admission included) and
    # each agent's first model turn starts (its shared model-call slot taken). This is the half
    # this change owns: before it, four job slots ran the sixteen four at a time.
    t0 = time.monotonic()
    with _Workers(eng, slots) as workers:
        assert _until(lambda: len(agents.started) >= BRANCHES, 20), \
            f"only {len(agents.started)} of {BRANCHES} branches started; {workers.errors[:3]}"
        done = _until(lambda: _steps(eng, run["id"]).get("j", {}).get("status") == "succeeded",
                      30, tick=lambda: _tick(eng, project), every=0.05)
        wall = time.monotonic() - t0
        assert not workers.errors, workers.errors[:3]
    starts = sorted(agents.started)
    numbers = {"slots": slots, "think_s": THINK_S,
               "all_16_enqueued_s": round(enqueued_s, 2),
               "first_branch_executing_s": round(starts[0] - t0, 2),
               "sixteenth_branch_executing_s": round(starts[BRANCHES - 1] - t0, 2),
               "peak_agents_at_once": agents.peak,
               "workers_to_join_wall_s": round(wall, 2)}
    print(json.dumps({"fan_out_16": numbers}))
    assert done, "the join never completed"
    assert starts[BRANCHES - 1] - t0 <= 2.0, numbers
    assert agents.peak == BRANCHES, numbers
    steps = _steps(eng, run["id"])
    branches = [s for s in steps if s.startswith("a")]
    assert len(branches) == BRANCHES and all(steps[b]["status"] == "succeeded" for b in branches)
    assert all(steps[b]["output"].get("summary") for b in branches), "a branch lost its output"
    with eng.begin() as c:
        joins = c.execute(text("SELECT count(*) FROM workflow_step_runs WHERE "
                               "workflow_run_id = :r AND step_id = 'j'"), {"r": run["id"]}).scalar()
        status = c.execute(text("SELECT status FROM workflow_runs WHERE id = :r"),
                           {"r": run["id"]}).scalar()
        left = c.execute(text("SELECT count(*) FROM model_call_slots")).scalar()
    assert joins == 1, "the join ran more than once"
    assert status == "completed"
    assert left == 0, "every shared model-call slot was given back"


def test_cancelling_the_parent_cancels_every_branch(eng, project, monkeypatch):
    monkeypatch.setattr(admission, "sample", lambda: ROOMY)
    agents = _Agents(think_s=1.5)
    _patch_agents(monkeypatch, agents)
    with eng.begin() as c:
        run = _fan_out(c, project)
    # Admit every branch first, then let two slots start on them.
    assert _until(lambda: len(_agent_jobs(eng, project)) >= BRANCHES, 20,
                  tick=lambda: _tick(eng, project))
    with _Workers(eng, 2):
        assert _until(lambda: len(agents.started) >= 2, 10)
        with eng.begin() as c:
            workflows.cancel_run(c, project, run["id"], "test", reason="operator stopped it")
        cancelled_at = time.monotonic()
        time.sleep(agents.think_s + 1.0)
        for _ in range(3):
            _tick(eng, project)
    late = [t for t in agents.started if t > cancelled_at]
    assert not late, f"{len(late)} branch(es) started after the run was cancelled"
    steps = _steps(eng, run["id"])
    assert all(steps[s]["status"] == "cancelled" for s in steps if s.startswith("a")), steps
    assert steps.get("j", {}).get("status") in (None, "pending", "cancelled")
    jobs = _agent_jobs(eng, project)
    assert len(jobs) == BRANCHES
    assert not [j for j in jobs if j["status"] in ("queued", "failed_retryable", "leased")], jobs
    with eng.begin() as c:
        runs = dict(c.execute(text("SELECT status, count(*) FROM agent_runs WHERE project_id = :p "
                                   "GROUP BY status"), {"p": project}).all())
        status = c.execute(text("SELECT status FROM workflow_runs WHERE id = :r"),
                           {"r": run["id"]}).scalar()
    assert status == "cancelled"
    assert runs.get("cancelled", 0) >= BRANCHES - 2, runs
    assert not runs.get("queued") and not runs.get("running"), runs


def test_an_agent_with_no_room_on_its_worker_waits_queued_with_the_reason_and_then_runs(
        eng, project, monkeypatch):
    """The agents run in the WORKER container, so its cap is what they are admitted against —
    not the API's view of the machine (review of #392): a roomy host and a 512 MiB worker run
    one CLI-sized agent at a time, the rest queued, saying why, then all once the worker has
    room. And a wait that goes on backs off (5 s, then 10 s ...), never a flat poll."""
    monkeypatch.setattr(admission, "sample", lambda: ROOMY)
    agents = _Agents(think_s=1.5)
    _patch_agents(monkeypatch, agents)
    with eng.begin() as c:
        run = _fan_out(c, project, n=4)
    assert _until(lambda: len(_agent_jobs(eng, project)) >= 4, 20,
                  tick=lambda: _tick(eng, project))
    worker = dict(SMALL_WORKER)
    with _Workers(eng, 4, memory=worker):
        assert _until(lambda: len(agents.started) >= 1, 10)
        time.sleep(0.5)
        assert len(agents.started) == 1, "no room on the worker for a second agent, yet it started"
        jobs = _agent_jobs(eng, project)
        held = [j for j in jobs if j["status"] == "queued"]
        assert len(held) == 3, jobs
        for job in held:
            error = job["last_error"] or {}
            assert error.get("deferred_reason") == "host_capacity", error
            assert error.get("admission") == "agents"
            assert "agents at once already running on the worker" in error.get("message", ""), error
            assert "BOSS_WORKER_MEM_LIMIT" in error.get("message", "")
        steps = _steps(eng, run["id"])
        assert not [s for s in steps.values() if s["status"] in ("failed", "deadlettered")]
        # Asked again while still short: the next wait is longer.
        with eng.begin() as c:
            c.execute(text("UPDATE jobs SET run_after = now() WHERE project_id = :p "
                           "AND status = 'queued'"), {"p": project})
        assert _until(lambda: all((j["last_error"] or {}).get("deferrals", 0) >= 2
                                  for j in _agent_jobs(eng, project)
                                  if j["status"] == "queued"), 10)
        again = [(j["last_error"] or {}) for j in _agent_jobs(eng, project)
                 if j["status"] == "queued"]
        assert again and all(e["retry_in_seconds"] > 5 for e in again), again
        # Room again (the operator raised BOSS_WORKER_MEM_LIMIT): leased and joined.
        worker.update(ROOMY_WORKER)
        with eng.begin() as c:
            c.execute(text("UPDATE jobs SET run_after = now() WHERE project_id = :p "
                           "AND status = 'queued'"), {"p": project})
        assert _until(lambda: _steps(eng, run["id"]).get("j", {}).get("status") == "succeeded",
                      30, tick=lambda: _tick(eng, project), every=0.05)
    assert len(agents.started) == 4


def test_a_cancelled_run_stops_the_agent_runs_it_set_going():
    """The enforcing half: an agent step's awaited run is work a cancel must reach."""
    assert workflows._WORK_TABLES.get("agent_run") == "agent_runs"


def test_job_slots_and_agents_at_once_follow_the_machine():
    from engine.tests._small_host import SMALL_HOST

    from boss_engine.services.workload_profiles import DEFAULTS

    build = DEFAULTS["code.task"].request_mb
    roomy = admission.light_agents_at_once(ROOMY, 4, build)
    assert roomy["value"] == 16 and "2 per core" in roomy["why"]
    assert admission.derived_worker_slots(ROOMY, 4, build)["value"] == admission.MAX_JOB_SLOTS
    # The 4-core / 8 GiB host: two per core bounds it, and its two heavy builds come first.
    small = admission.light_agents_at_once(SMALL_HOST, 2, build)
    assert small["value"] == 8
    assert admission.derived_worker_slots(SMALL_HOST, 2, build)["value"] == 10
    # Memory short: one agent may run when none is running; a second waits, saying why.
    light = DEFAULTS["light_agent"]
    assert admission.decide_light(SHORT, light, in_flight=0, slots=8).admitted
    second = admission.decide_light(SHORT, light, in_flight=1, slots=8)
    assert not second.admitted and "an agent needs 0.3 GB" in second.shortfall
    full = admission.decide_light(ROOMY, light, in_flight=16, slots=16)
    assert not full.admitted and full.shortfall == "16 of 16 agents at once already running"


def test_light_admission_reads_the_workers_cap_and_a_saved_slot_count(monkeypatch):
    from boss_engine.services.workload_profiles import DEFAULTS

    light = DEFAULTS["light_agent"]
    small = admission.worker_room(SMALL_WORKER, "w_1-s3")
    assert small.worker == "w_1" and small.agents(light.request_mb) == 1
    assert admission.worker_room(ROOMY_WORKER, "w_1").agents(light.request_mb) >= 16
    assert admission.worker_room({"used_mb": 90}, "w") is None, "no cap: the machine's reading"
    # A roomy machine does not admit a second agent into a 512 MiB worker.
    second = admission.decide_light(ROOMY, light, in_flight=1, slots=16, worker=small,
                                    worker_in_flight=1)
    assert not second.admitted and "on the worker" in second.shortfall
    full = admission.WorkerRoom("w", limit_mb=512, used_mb=460)
    short = admission.decide_light(ROOMY, light, in_flight=1, slots=16, worker=full,
                                   worker_in_flight=0)
    assert not short.admitted and "the worker has 0.0 GB free of its 0.5 GB cap" in short.shortfall
    # A saved job-slot count leaves the heavy builds their slots: agents get what is left.
    state = {"agent_capacity": {"worker_slots": 6}}
    monkeypatch.setattr(admission, "_state", lambda _c, key: state.get(key, {}))
    monkeypatch.setattr(admission, "builds_at_once", lambda *_a, **_k: {"value": 4})
    monkeypatch.setattr(admission, "load_profile", lambda _c, kind: DEFAULTS[kind])
    capped = admission.agents_at_once(None, ROOMY)
    assert capped["value"] == 2 and "6 job slots saved in Setup" in capped["why"]
    state["agent_capacity"] = {"worker_slots": 3}
    assert admission.agents_at_once(None, ROOMY)["value"] == 1


def _lanes(eng, **kw):
    from boss_engine.services.model_call_slots import SharedModelSlots

    return SharedModelSlots(eng, **kw)


@pytest.fixture()
def lane(eng):
    name = f"lane_{uuid.uuid4().hex[:6]}"
    yield name
    with eng.begin() as c:
        c.execute(text("DELETE FROM model_call_slots WHERE provider LIKE :p"), {"p": name + "%"})
        c.execute(text("DELETE FROM model_call_lanes WHERE provider LIKE :p"), {"p": name + "%"})


def test_model_calls_are_counted_across_processes(eng, lane):
    """Two processes (the API and a worker) share one lane: neither passes the cap the other
    holds, and a freed slot goes to the other process's waiter."""
    from boss_engine.services.model_rate_limiter import RateLimitAcquireTimeout

    api = _lanes(eng, limit=2, holder="api:1")
    worker = _lanes(eng, limit=2, holder="worker:1", acquire_timeout_s=1.0)
    held = [api.acquire(lane), api.acquire(lane)]
    started = time.monotonic()
    with pytest.raises(RateLimitAcquireTimeout):
        worker.acquire(lane)
    assert time.monotonic() - started >= 0.9, "the worker waited for the API's slots"
    api.release(held.pop())
    mine = worker.acquire(lane)
    api.release(held.pop())
    worker.release(mine)
    with eng.begin() as c:
        assert c.execute(text("SELECT count(*) FROM model_call_slots WHERE provider = :p"),
                         {"p": lane}).scalar() == 0, "a timed-out waiter leaves no row behind"


def test_a_burst_of_429s_halves_the_cap_once_and_backs_everyone_off(eng, lane):
    from boss_engine.services.model_rate_limiter import RateLimitAcquireTimeout

    api = _lanes(eng, limit=16, holder="api:1")
    for _ in range(16):                    # sixteen agents meet the same 429 at once
        api.report_rate_limited(lane, retry_after_s=1.0)
    row = [r for r in api.snapshot() if r["lane"] == lane][0]
    assert row["cap"] == 8, f"halved once per backoff window, not to one: {row}"
    started = time.monotonic()
    late = _lanes(eng, limit=16, holder="worker:2", acquire_timeout_s=5.0)
    first = late.acquire(lane)
    assert time.monotonic() - started >= 0.8, "the worker honoured the API's backoff"
    late.release(first)
    # The window over, the next 429 halves again.
    api.report_rate_limited(lane, retry_after_s=3.0)
    assert [r for r in api.snapshot() if r["lane"] == lane][0]["cap"] == 4
    with pytest.raises(RateLimitAcquireTimeout):
        _lanes(eng, limit=16, holder="w:3", acquire_timeout_s=1.0).acquire(lane)


def test_a_long_session_never_starves_short_turns_and_subscriptions_are_their_own_lane(
        eng, lane):
    """A build's CLI session holds its slot for half an hour: on the `:sessions` lane, so a
    short kernel turn on the same provider is never left waiting behind it. And a
    subscription's usage limit backs off the subscription's lane only."""
    from boss_engine.services.model_call_slots import lane_of
    from boss_engine.services.model_rate_limiter import ModelRateLimiter

    shared = _lanes(eng, limit=1, session_limit=1, holder="api:1", acquire_timeout_s=2.0)
    local = ModelRateLimiter(max_concurrency=3)
    local.shared = shared
    with local.slot(lane):                              # the long session, cap 1
        started = time.monotonic()
        with shared.slot(f"{lane}:api"):                # a short turn, cap 1, same provider
            assert time.monotonic() - started < 1.0, "the short turn waited for the session"
        with eng.begin() as c:
            held = dict(c.execute(text(
                "SELECT provider, count(*) FROM model_call_slots WHERE provider LIKE :p "
                "AND state = 'held' GROUP BY provider"), {"p": lane + "%"}).all())
        assert held == {f"{lane}:sessions": 1}
    assert lane_of("claude_cli") == "anthropic:subscription"
    assert lane_of("anthropic:claude-sonnet") == "anthropic:api"
    assert lane_of("codex") == "openai:subscription" and lane_of("openai") == "openai:api"
    shared.report_rate_limited(f"{lane}:subscription", retry_after_s=30)
    started = time.monotonic()
    with shared.slot(f"{lane}:api"):
        assert time.monotonic() - started < 1.0, "an API-key caller was backed off"


def test_waiters_are_served_first_come_first_served(eng, lane):
    holder = _lanes(eng, limit=1, holder="api:1")
    first = holder.acquire(lane)
    order: list[str] = []

    def wait(name: str, delay: float):
        time.sleep(delay)
        slot = _lanes(eng, limit=1, holder=name, acquire_timeout_s=20).acquire(lane)
        order.append(name)
        time.sleep(0.1)
        holder.release(slot)

    threads = [threading.Thread(target=wait, args=(f"w{i}", 0.15 * i)) for i in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.9)
    holder.release(first)
    for t in threads:
        t.join(30)
    assert order == ["w0", "w1", "w2", "w3"], order


def test_an_unreachable_database_is_skipped_for_a_cooldown_then_tried_again(eng, lane,
                                                                            monkeypatch):
    from boss_engine.services import model_call_slots as mcs

    clock = {"t": 1000.0}
    shared = _lanes(eng, limit=4, holder="api:1", clock=lambda: clock["t"])
    real = shared.acquire
    calls = {"n": 0}

    def broken(_lane):
        calls["n"] += 1
        raise RuntimeError("connection refused")

    monkeypatch.setattr(shared, "acquire", broken)
    with shared.slot(lane):
        pass                                            # never blocks the call
    with shared.slot(lane):
        pass
    assert calls["n"] == 1, "skipped during the cooldown"
    clock["t"] += mcs.UNAVAILABLE_COOLDOWN_SECONDS + 1
    monkeypatch.setattr(shared, "acquire", real)
    with shared.slot(lane):
        with eng.begin() as c:
            assert c.execute(text("SELECT count(*) FROM model_call_slots WHERE provider = :p"),
                             {"p": lane}).scalar() == 1, "counted again after the cooldown"
