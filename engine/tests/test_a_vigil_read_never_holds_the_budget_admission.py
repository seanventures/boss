"""A VIGIL METRIC READ NEVER HOLDS THE PROJECT'S BUDGET ADMISSION (egress evaluation, v1.5.3).

Vigil's governed reads go through the skill runtime, which reserved each read's budget on the
caller's connection: a region's collection (dozens of reads in one transaction) then held the
project's transaction-scoped admission lock for the whole region, and every read of the region
collected beside it — and every re-query a validator agent made — was refused "Budget admission
is busy with another transaction" (15 of 20 us-central queries; every agent ``vigil_requery``).
A transient read reserves apart: the lock is released as soon as the reservation is made.
"""
from __future__ import annotations

import pytest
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


# ── v1.5.3 regression: a governed read inside an OPEN caller transaction, the real path ───────────

@pytest.fixture()
def vproject(eng):  # noqa: F811
    """A project for a governed read: its receipts, cost receipts, tool-call audit and MCP
    server are removed before the project is."""
    from ._ambient_support import make_project

    pid = make_project(eng)
    yield pid
    with eng.begin() as c:
        c.execute(text("SET LOCAL boss.ledger_purge = 'on'"))
        for table in ("cost_receipts", "budget_reservations", "skill_invocations",
                      "tool_call_audit", "receipts", "mcp_tool_catalog", "mcp_servers",
                      "policy_evaluations", "events"):
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
            except Exception:  # noqa: BLE001 — a table this install lacks, or an append-only one
                pass
    try:
        purge(eng, pid)
    except Exception:  # noqa: BLE001 — a row an append-only table keeps: the test DB keeps it too
        pass

def _server(eng, project):
    """A reviewed, tier-0, shared MCP metrics server, committed (as a registered server is)."""
    from boss_engine.services import mcp_registry

    with eng.begin() as c:
        server = mcp_registry.register_mcp_server(
            c, project, f"metrics-{project[-6:]}", "https://metrics.example.com/mcp",
            actor="usr_test", risk_tier=0, provenance={"trusted": True},
            tool_risk_overrides={"query_prometheus": 0})
        c.execute(text("UPDATE mcp_servers SET tools = CAST(:t AS jsonb) WHERE id = :i"),
                  {"i": server["id"], "t": '[{"name": "query_prometheus", "description": '
                                           '"Range query.", "inputSchema": {"type": "object"}}]'})
        return mcp_registry.get_mcp_server(c, project, server["id"])


@pytest.fixture()
def fake_mcp(monkeypatch):
    """The MCP server's answer (no network): the real _invoke_mcp_skill, receipt and settlement
    paths run; only the HTTP call is replaced."""
    from boss_engine.services import mcp_client

    calls = []

    def call_tool(self, url, tool, args, headers=None, **kw):
        calls.append((url, tool))
        return {"content": [{"type": "text", "text": '{"data": []}'}]}

    monkeypatch.setattr(mcp_client.MCPClient, "call_tool", call_tool)
    return calls


def _governed_read(connection, project, server):
    from boss_engine.services import agent_loop

    return agent_loop._invoke_mcp_skill(
        connection, get_settings(), project, server, {"name": "query_prometheus"},
        {"query": "up"}, run_id="wfr_test", step=0, actor="usr_test", transient_read=True)


def _settled(eng, project):
    """Every reservation of the project, and the cost receipts written against it."""
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT r.id, r.status, (SELECT count(*) FROM cost_receipts cr WHERE "
            "cr.reservation_id = r.id) AS costs FROM budget_reservations r "
            "WHERE r.project_id = :p"), {"p": project}).mappings().all()
    return [dict(r) for r in rows]


def test_a_governed_read_inside_an_open_transaction_succeeds_and_is_settled(eng, vproject, fake_mcp, monkeypatch):  # noqa: F811
    project = vproject
    """The regression: every governed read failed "cost reconciliation failed: Receipt not
    found for project" (the settlement ran apart, the receipt was on the open caller)."""
    monkeypatch.setattr(budget, "ADMISSION_RETRY_PAUSES", ())
    server = _server(eng, project)
    with eng.begin() as region:                  # a region's collection: never committed between reads
        first = _governed_read(region, project, server)
        second = _governed_read(region, project, server)
        assert first["status"] == "succeeded", first.get("reason") or first.get("result")
        assert second["status"] == "succeeded", second.get("reason") or second.get("result")
        assert _admits(eng, project), "a read holds no admission across the transaction"
    assert len(fake_mcp) == 2
    rows = _settled(eng, project)
    assert len(rows) >= 2 and all(r["status"] != "active" for r in rows), rows


def test_the_spend_of_a_governed_read_survives_a_caller_rollback(eng, vproject, fake_mcp, monkeypatch):  # noqa: F811
    project = vproject
    monkeypatch.setattr(budget, "ADMISSION_RETRY_PAUSES", ())
    server = _server(eng, project)

    class StepFailed(Exception):
        pass

    try:
        with eng.begin() as region:
            got = _governed_read(region, project, server)
            assert got["status"] == "succeeded", got.get("reason") or got.get("result")
            raise StepFailed()                   # the step fails after the read
    except StepFailed:
        pass
    rows = _settled(eng, project)
    assert rows and all(r["status"] != "active" for r in rows), rows
    with eng.connect() as c:
        receipts = c.execute(text(
            "SELECT count(*) FROM receipts WHERE project_id = :p"), {"p": project}).scalar()
    assert receipts >= 1, "the read's receipt is kept"


def test_no_second_connection_is_held_while_the_mcp_server_answers(eng, vproject, monkeypatch):  # noqa: F811
    """#572 review: the receipt is written in short transactions of its own, never one held
    across the upstream call. While a (slow) server is answering, the only connection checked
    out is the caller's own: 3 regions x 4 reads at once plus validators must not drain the
    pool."""
    import threading

    from boss_engine.services import mcp_client

    monkeypatch.setattr(budget, "ADMISSION_RETRY_PAUSES", ())
    project = vproject
    server = _server(eng, project)
    entered, release = threading.Event(), threading.Event()

    def call_tool(self, url, tool, args, headers=None, **kw):
        entered.set()
        assert release.wait(30), "the test never released the server"
        return {"content": [{"type": "text", "text": '{"data": []}'}]}

    monkeypatch.setattr(mcp_client.MCPClient, "call_tool", call_tool)
    out = {}

    def region():
        with eng.begin() as step:
            out["got"] = _governed_read(step, project, server)

    before = eng.pool.checkedout()
    worker = threading.Thread(target=region)
    worker.start()
    try:
        assert entered.wait(30), "the read never reached the server"
        during = eng.pool.checkedout()
    finally:
        release.set()
        worker.join(60)
    assert during == before + 1, f"{during - before} connections held during the call (want 1)"
    assert out["got"]["status"] == "succeeded", out["got"].get("reason")
    assert all(r["status"] != "active" for r in _settled(eng, project))
