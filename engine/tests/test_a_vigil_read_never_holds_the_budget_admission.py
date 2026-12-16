"""A VIGIL METRIC READ NEVER HOLDS THE PROJECT'S BUDGET ADMISSION (egress evaluation, v1.5.3).

Vigil's governed reads go through the skill runtime, which reserved each read's budget on the
caller's connection: a region's collection (dozens of reads in one transaction) then held the
project's transaction-scoped admission lock for the whole region, and every read of the region
collected beside it — and every re-query a validator agent made — was refused "Budget admission
is busy with another transaction" (15 of 20 us-central queries; every agent ``vigil_requery``).
A transient read reserves apart: the lock is released as soon as the reservation is made.
"""
from __future__ import annotations

from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.services import budget
from boss_engine.services.skill_runtime import SkillRuntimeService

from ._ambient_support import eng, project, purge  # noqa: F401

def _spec():
    from boss_engine.services.agent_loop import _mcp_skill_spec

    return _mcp_skill_spec({"id": "mcp_test", "name": "metrics", "risk_tier": 0,
                            "data_boundary": "internal", "provenance": {"trusted": True}},
                           {"name": "query_prometheus", "description": "Range query.",
                            "inputSchema": {"type": "object"}})


def _admits(engine, pid) -> bool:
    with engine.begin() as other:
        return bool(other.execute(text(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('boss-budget:' || :p, 0))"),
            {"p": pid}).scalar_one())


def _read(connection, pid, apart):
    spec = _spec()
    return SkillRuntimeService(get_settings()).invoke(
        connection, pid, spec["id"], "agent_loop", {}, mock=False,
        executor=lambda _inputs: {"ok": True}, skill_spec=spec, actor="vigil",
        reserve_apart=apart)


def test_a_read_reserved_apart_leaves_admission_free_for_the_next_region(eng, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(budget, "ADMISSION_RETRY_PAUSES", ())
    with eng.begin() as region:                  # one region's collection, still open
        first = _read(region, project, apart=False)
        assert first.get("status") == "succeeded", first.get("reason")
        assert not _admits(eng, project), "the old way: the region holds admission"
    with eng.begin() as region:
        assert _read(region, project, apart=True)["status"] == "succeeded"
        assert _admits(eng, project), "the next region's read can reserve"


def test_a_read_reserved_apart_is_settled_apart_when_the_caller_rolls_back(eng, project, monkeypatch):  # noqa: F811
    """#569 review: the reservation is committed on its own, so its settlement is too. A caller
    whose transaction rolls back after the read (a region that fails later) leaves no reservation
    holding budget, and the spend it records stays recorded."""
    monkeypatch.setattr(budget, "ADMISSION_RETRY_PAUSES", ())

    class Rollback(Exception):
        pass

    got = {}
    try:
        with eng.begin() as region:
            got = _read(region, project, apart=True)
            assert got["status"] == "succeeded", got.get("reason")
            raise Rollback()
    except Rollback:
        pass
    reservation = got.get("reservation_id")
    assert reservation
    with eng.connect() as c:
        status = c.execute(text("SELECT status FROM budget_reservations WHERE id = :r"),
                           {"r": reservation}).scalar()
    assert status is not None and status != "active", status
