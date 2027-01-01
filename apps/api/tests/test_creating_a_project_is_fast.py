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
