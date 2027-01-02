"""CREATING A PROJECT IS FAST (first-run walk 2027-01-01: Create and start showed "Creating…" for
about four minutes on a loaded laptop; on CI its "project" step alone took 8.9 s, all of it
`bootstrap.create_project` seeding the new project).

The synchronous part of making a project is measured here, with a profile of where it goes
(recorded as junit properties, so CI's log is the profile).
"""
from __future__ import annotations

import cProfile
import pstats
import time
import uuid

from sqlalchemy import event

from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine import bootstrap
from boss_engine.config import get_settings
from boss_engine.services.entitlements import EntitlementBrokerService
from boss_engine.services.members import MemberDirectoryService
from boss_engine.services.specpack import SpecPackService

#: The seeding steps whose cumulative time is reported (function names, as cProfile sees them).
PHASES = (
    "seed_project_defaults", "seed_default_members", "install_pack", "install_default_agent_modules",
    "seed", "skill_reference_diagnostics_for_module", "seed_default_sources", "seed_system_skills",
    "drop_unrunnable_grants", "sync_role_skills", "seed_sources", "seed_roles", "ensure_mcp_server",
    "sync_project", "sync_role_mcp", "seed_default_event_subscriptions", "seed_from_traceability",
    "seed_specpack_workflows", "seed_catalog", "map_agents", "seed_defaults", "create_channel",
    "sync_for", "ensure_for_project", "sealing_once", "emit_event",
)


def _profile(engine, fn):
    statements = {"n": 0, "s": 0.0}

    def before(conn, cursor, statement, params, context, executemany):
        context._boss_t0 = time.perf_counter()

    def after(conn, cursor, statement, params, context, executemany):
        statements["n"] += 1
        statements["s"] += time.perf_counter() - context._boss_t0

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    prof = cProfile.Profile()
    started = time.perf_counter()
    try:
        prof.enable()
        out = fn()
        prof.disable()
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    return out, time.perf_counter() - started, statements, pstats.Stats(prof)


def _phases(stats: pstats.Stats) -> dict[str, float]:
    out: dict[str, float] = {}
    for (filename, _line, name), (_cc, _nc, _tt, ct, _callers) in stats.stats.items():  # type: ignore[attr-defined]
        if name in PHASES and "boss_engine" in filename:
            out[name] = max(out.get(name, 0.0), ct)
    return out


#: Each seeding step, wrapped where bootstrap finds it: (module, attribute) or (module, class, method).
STEPS = (
    ("boss_engine.services.members", "MemberDirectoryService", "seed_default_members"),
    ("boss_engine.services.specpack", "SpecPackService", "install_pack"),
    ("boss_engine.services.specpack", "SpecPackService", "install_default_agent_modules"),
    ("boss_engine.services.workflow_catalogue", "seed"),
    ("boss_engine.services.entitlements", "EntitlementBrokerService", "seed_default_sources"),
    ("boss_engine.services.entitlements", "EntitlementBrokerService", "list_skills"),
    ("boss_engine.bootstrap", "seed_system_skills"),
    ("boss_engine.services.skill_definitions", "drop_unrunnable_grants"),
    ("boss_engine.services.skill_definitions", "sync_role_skills"),
    ("boss_engine.services.toolchain_registry", "ToolchainRegistryService", "seed_sources"),
    ("boss_engine.services.meeting_service", "seed_roles"),
    ("boss_engine.bootstrap", "ensure_mcp_server"),
    ("boss_engine.services.connector_catalog", "sync_project"),
    ("boss_engine.services.agents", "sync_role_mcp"),
    ("boss_engine.services.shipped_cast", "sync_project"),
    ("boss_engine.bootstrap", "seed_default_event_subscriptions"),
    ("boss_engine.services.feature_catalog", "FeatureCatalog", "seed_from_traceability"),
    ("boss_engine.bootstrap", "seed_specpack_workflows"),
    ("boss_engine.services.agent_studio", "AgentStudioService", "seed_catalog"),
    ("boss_engine.services.agent_templates", "map_agents"),
    ("boss_engine.services.work_orchestration", "WorkOrchestrationService", "seed_defaults"),
    ("boss_engine.services.agent_bus", "A2AService", "create_channel"),
    ("boss_engine.services.org_models", "sync_for"),
    ("boss_engine.identity.captain_authority", "ensure_for_project"),
)


def _wrap_steps(monkeypatch, counter):
    import importlib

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
        name = target[-1]
        label = ".".join(target[1:])
        monkeypatch.setattr(owner, name, wrap(label, getattr(owner, name)))
    return took


def test_making_a_project_steps(engine, record_property, monkeypatch):
    """Time and SQL statements per seeding step (no profiler overhead)."""
    world = IdentityWorld.create(engine)
    settings = get_settings()
    counter = {"n": 0}

    def count(*_a, **_k):
        counter["n"] += 1

    event.listen(engine, "before_cursor_execute", count)
    took = _wrap_steps(monkeypatch, counter)
    started = time.perf_counter()
    try:
        with engine.begin() as db:
            bootstrap.create_project(
                db, settings, org_id=world.org, name=f"Seed steps {uuid.uuid4().hex[:6]}",
                actor="test", entitlements=EntitlementBrokerService(settings),
                members=MemberDirectoryService(settings), specpack=SpecPackService(settings))
    finally:
        event.remove(engine, "before_cursor_execute", count)
    record_property("create_project_plain_s", round(time.perf_counter() - started, 3))
    record_property("create_project_plain_statements", counter["n"])
    for label, (secs, n) in sorted(took.items(), key=lambda kv: -kv[1][0]):
        record_property(f"step_{label}", f"{secs:.3f}s/{n}")


def test_making_a_project_profile(engine, record_property):
    world = IdentityWorld.create(engine)
    settings = get_settings()

    def make():
        with engine.begin() as db:
            return bootstrap.create_project(
                db, settings, org_id=world.org, name=f"Seed speed {uuid.uuid4().hex[:6]}",
                actor="test", entitlements=EntitlementBrokerService(settings),
                members=MemberDirectoryService(settings), specpack=SpecPackService(settings))

    made, took, statements, stats = _profile(engine, make)
    assert made["project_id"]
    record_property("create_project_s", round(took, 3))
    record_property("create_project_statements", statements["n"])
    record_property("create_project_sql_s", round(statements["s"], 3))
    for name, ct in sorted(_phases(stats).items(), key=lambda kv: -kv[1]):
        record_property(f"phase_{name}_s", round(ct, 3))
    top = sorted(((ct, f"{fn.rsplit('/', 1)[-1]}:{name}") for (fn, _l, name), (_c, _n, _t, ct, _x)
                  in stats.stats.items() if "boss_engine" in fn), reverse=True)[:60]  # type: ignore[attr-defined]
    record_property("top_cumulative", " | ".join(f"{n}={c:.2f}" for c, n in top))
    print("create_project", round(took, 2), "s;", statements)
