"""CREATING A PROJECT IS FAST (first-run walk 2027-01-01: Create and start showed "Creating…" for
about four minutes on a loaded laptop; on CI its "project" step alone took 8.9 s, all of it
`bootstrap.create_project` seeding the new project).

Profiled on CI (9,165 statements, 6.6 s without the profiler): the 33 governance workflows of the
spec pack (2.0 s), the agents' skill grants (1.2 s, a dozen reads per grant), the delivery
catalogue (0.7 s; every publish re-read and re-linted every agent), the MCP grants (0.7 s), the
Agent Studio catalog (0.6 s). Now:

  * what a first run needs is seeded in the request (its agents, their skills, the delivery
    catalogue, the MCP servers and every MCP and connector grant), and the rest
    (bootstrap.LATER_PARTS) by the `project.seed` job queued in the same transaction;
  * the grants and the publishes read the project's agents, skills and rules once, not per row;
  * a persona is linted once per content, not on every read.

The synchronous part is held to a budget here, and the job seeds exactly what a whole seed does.
"""
from __future__ import annotations

import time
import uuid

import pytest
from sqlalchemy import event, text

from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine import bootstrap
from boss_engine.config import get_settings
from boss_engine.services.entitlements import EntitlementBrokerService
from boss_engine.services.members import MemberDirectoryService
from boss_engine.services.specpack import SpecPackService

#: Create's synchronous seed on a CI runner (it was 6.6 s whole; ~8.9 s inside Create and start).
BUDGET_S = 3.0


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    return IdentityWorld.create(engine)


def _make(engine, world, *, background: bool) -> tuple[str, float]:
    settings = get_settings()
    started = time.perf_counter()
    with engine.begin() as db:
        made = bootstrap.create_project(
            db, settings, org_id=world.org, name=f"Seed speed {uuid.uuid4().hex[:6]}",
            actor="test", entitlements=EntitlementBrokerService(settings),
            members=MemberDirectoryService(settings), specpack=SpecPackService(settings),
            background=background)
    return made["project_id"], time.perf_counter() - started


def _counted(engine):
    counter = {"n": 0}

    def count(*_a, **_k):
        counter["n"] += 1

    event.listen(engine, "before_cursor_execute", count)
    return counter, lambda: event.remove(engine, "before_cursor_execute", count)


def _rows(engine, sql: str, pid: str) -> set:
    with engine.connect() as db:
        return {tuple(r) for r in db.execute(text(sql), {"p": pid}).all()}


SEEDED = {
    "workflows": "SELECT workflow_key, status FROM workflow_definitions WHERE project_id = :p",
    "role_skills": "SELECT role_key, skill_id FROM role_skills WHERE project_id = :p",
    "role_mcp": "SELECT r.role_key, s.name FROM role_mcp_servers r JOIN mcp_servers s "
                "ON s.id = r.mcp_server_id WHERE r.project_id = :p",
    "mcp_servers": "SELECT name FROM mcp_servers WHERE project_id = :p",
    "roles": "SELECT role_key FROM roles WHERE project_id = :p",
    "agent_definitions": "SELECT agent_key FROM agent_definitions WHERE project_id = :p",
}


def test_create_answers_within_its_budget_and_the_job_seeds_the_rest(engine, world,
                                                                     record_property):
    # BEFORE: the whole seed in the request (what Create did).
    counter, stop = _counted(engine)
    whole, whole_s = _make(engine, world, background=False)
    whole_n = counter["n"]
    stop()
    # AFTER: what a first run needs now, the rest queued. The better of two presses: a shared CI
    # runner's noise is not the code's (a regression slows both).
    counter, stop = _counted(engine)
    fast, fast_s = _make(engine, world, background=True)
    fast_n = counter["n"]
    stop()
    _again, again_s = _make(engine, world, background=True)
    fast_s = min(fast_s, again_s)
    record_property("create_whole_s", round(whole_s, 3))
    record_property("create_whole_statements", whole_n)
    record_property("create_sync_s", round(fast_s, 3))
    record_property("create_sync_statements", fast_n)
    print(f"create: whole {whole_s:.2f}s/{whole_n} statements; sync {fast_s:.2f}s/{fast_n}")
    assert fast_s < BUDGET_S, f"Create's synchronous seed took {fast_s:.2f}s (budget {BUDGET_S}s)"

    # The rest is a job, queued with the project (the same transaction), once.
    with engine.connect() as db:
        jobs = db.execute(text("SELECT status FROM jobs WHERE project_id = :p AND kind = :k"),
                          {"p": fast, "k": bootstrap.PROJECT_SEED_JOB}).scalars().all()
    assert jobs == ["queued"], jobs
    # What a first run needs is there before the job runs: the core pack's agents and their
    # skills, the delivery catalogue and the built-in MCP servers.
    roles = {r for (r,) in _rows(engine, SEEDED["roles"], fast)}
    assert roles <= {r for (r,) in _rows(engine, SEEDED["roles"], whole)}
    assert {"engineering_captain", "pm"} <= roles, roles
    assert _rows(engine, SEEDED["role_skills"], fast) <= _rows(engine, SEEDED["role_skills"], whole)
    assert _rows(engine, SEEDED["role_skills"], fast)
    assert _rows(engine, SEEDED["mcp_servers"], fast)
    assert {k for k, _s in _rows(engine, SEEDED["workflows"], fast)} >= {
        "standard_product_delivery", "minor_feature"}

    # THE JOB (another connection, as the worker's lease would run it) completes the seed: the
    # project then holds exactly what a whole seed gives.
    started = time.perf_counter()
    with engine.begin() as db:
        bootstrap.seed_project_later(db, get_settings(), fast, actor="test")
    record_property("seed_later_s", round(time.perf_counter() - started, 3))
    for name, sql in SEEDED.items():
        assert _rows(engine, sql, fast) == _rows(engine, sql, whole), name


def test_a_run_started_right_after_create_reaches_its_agents_mcp_tools(engine, world):
    """The MCP servers and every grant to them are made in Create itself, never by the job: a run
    started the moment Create answers reads its agents' tools through `agent_steps.holdings`
    (what the runtime offers an agent), and each agent holds exactly what a whole seed gives it."""
    from boss_engine.services.agent_steps import holdings

    whole, _ = _make(engine, world, background=False)
    fast, _ = _make(engine, world, background=True)
    with engine.connect() as db:
        queued = db.execute(text("SELECT count(*) FROM jobs WHERE project_id = :p AND kind = :k "
                                 "AND status = 'queued'"),
                            {"p": fast, "k": bootstrap.PROJECT_SEED_JOB}).scalar()
        assert queued == 1, "the job has not run: this is the moment a first run starts"
        now = holdings(db, get_settings(), fast)
        full = holdings(db, get_settings(), whole)
    tools = {role: sorted((held or {}).get("mcp") or []) for role, held in now.items()}
    assert any(tools.values()), "no agent holds an MCP server right after Create"
    for role, servers in tools.items():
        assert servers == sorted((full.get(role) or {}).get("mcp") or []), role
    assert _rows(engine, SEEDED["role_mcp"], fast) <= _rows(engine, SEEDED["role_mcp"], whole)
    core = {r for r in tools} & {r for r, _s in _rows(engine, SEEDED["role_mcp"], whole)}
    assert {r for r, _s in _rows(engine, SEEDED["role_mcp"], fast)} == core


def test_the_seed_job_runs_under_its_lease(engine, world, monkeypatch):
    from boss_engine.services import jobs

    pid, _ = _make(engine, world, background=True)
    with engine.connect() as db:
        job = db.execute(text("SELECT * FROM jobs WHERE project_id = :p AND kind = :k"),
                         {"p": pid, "k": bootstrap.PROJECT_SEED_JOB}).mappings().first()
    assert job is not None
    monkeypatch.setattr(jobs.JobLeaseService, "require_active_lease",
                        lambda self, c, worker_id, job_id, token: dict(job))
    done = bootstrap.execute_seed_job(engine, get_settings(), job_id=job["id"], worker_id="w",
                                      lease_token="t")
    assert done["status"] == "succeeded" and done["seeded"] == list(bootstrap.LATER_PARTS), done
    with engine.connect() as db:
        finished = db.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND "
                                   "event_type = 'project.seed_finished'"), {"p": pid}).scalar()
    assert finished == 1

    # A lease that is not the job's runs nothing.
    def refused(self, c, worker_id, job_id, token):
        raise jobs.LeaseNotFoundError("not yours")

    monkeypatch.setattr(jobs.JobLeaseService, "require_active_lease", refused)
    out = bootstrap.execute_seed_job(engine, get_settings(), job_id=job["id"], worker_id="w",
                                     lease_token="x")
    assert out["status"] == "failed" and out["retry"] is False


def test_the_worker_leases_and_dispatches_the_seed_job():
    import inspect

    from apps.worker.boss_worker import control_plane, runner

    assert '"project.seed"' in inspect.getsource(runner)
    assert "/v1/projects/seed/execute" in inspect.getsource(control_plane)


#: Each step of the synchronous seed, wrapped where bootstrap finds it (its profile, on record).
STEPS = (
    ("boss_engine.services.members", "MemberDirectoryService", "seed_default_members"),
    ("boss_engine.services.specpack", "SpecPackService", "install_pack"),
    ("boss_engine.services.specpack", "SpecPackService", "install_default_agent_modules"),
    ("boss_engine.services.specpack", "SpecPackService", "skill_reference_diagnostics_for_module"),
    ("boss_engine.services.workflow_catalogue", "seed"),
    ("boss_engine.services.entitlements", "EntitlementBrokerService", "seed_default_sources"),
    ("boss_engine.services.entitlements", "EntitlementBrokerService", "list_skills"),
    ("boss_engine.bootstrap", "seed_system_skills"),
    ("boss_engine.services.skill_definitions", "drop_unrunnable_grants"),
    ("boss_engine.services.skill_definitions", "sync_role_skills"),
    ("boss_engine.services.toolchain_registry", "ToolchainRegistryService", "seed_sources"),
    ("boss_engine.bootstrap", "ensure_mcp_server"),
    ("boss_engine.bootstrap", "_seed_shipped_cast"),
    ("boss_engine.bootstrap", "seed_default_event_subscriptions"),
    ("boss_engine.services.feature_catalog", "FeatureCatalog", "seed_from_traceability"),
    ("boss_engine.services.work_orchestration", "WorkOrchestrationService", "seed_defaults"),
    ("boss_engine.services.agent_bus", "A2AService", "create_channel"),
    ("boss_engine.services.org_models", "sync_for"),
    ("boss_engine.identity.captain_authority", "ensure_for_project"),
    ("boss_engine.services.agent_identity", "sealing_once"),
)


def test_the_synchronous_seed_step_by_step(engine, world, record_property, monkeypatch):
    """Where the synchronous seed's time goes, warm (no assertion: the budget test holds it)."""
    import importlib

    _make(engine, world, background=True)      # warm: the API process is, after its first read
    counter, stop = _counted(engine)
    took: dict[str, list] = {}

    def wrap(label, fn):
        def inner(*a, **k):
            n0, t0 = counter["n"], time.perf_counter()
            try:
                return fn(*a, **k)
            finally:
                got = took.setdefault(label, [0.0, 0])
                got[0] += time.perf_counter() - t0
                got[1] += counter["n"] - n0
        return inner

    for target in STEPS:
        module = importlib.import_module(target[0])
        owner = getattr(module, target[1]) if len(target) == 3 else module
        monkeypatch.setattr(owner, target[-1], wrap(".".join(target[1:]), getattr(owner, target[-1])))
    try:
        _pid, secs = _make(engine, world, background=True)
    finally:
        stop()
    record_property("warm_sync_s", round(secs, 3))
    record_property("warm_sync_statements", counter["n"])
    for label, (s, n) in sorted(took.items(), key=lambda kv: -kv[1][0]):
        record_property(f"step_{label}", f"{s:.3f}s/{n}")
