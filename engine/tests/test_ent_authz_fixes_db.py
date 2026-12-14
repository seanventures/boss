"""Only the requester approves a write on their own account — through the real approval path
(DecisionService.transition), on a database (ent/authz-fixes #1)."""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services.core import create_blocking_decision
from boss_engine.services.decisions import DecisionService, InvalidDecisionTransitionError

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"),
)


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT 1 FROM agent_runs LIMIT 1"))
    except Exception as error:  # pragma: no cover
        pytest.skip(f"test database unavailable or not migrated: {error}")
    return engine


@pytest.fixture()
def project(eng):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT id FROM workspaces LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("test database has no workspace")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'ent authz', :s)"), {"i": pid, "w": wid, "s": pid})
        for who in ("alice", "bob"):
            c.execute(text(
                "INSERT INTO project_members (id, project_id, member_id, display_name, "
                "member_type, role_keys, permissions) VALUES (:i, :p, :m, :m, 'human', "
                "CAST(:r AS JSONB), CAST(:perm AS JSONB)) ON CONFLICT DO NOTHING"),
                {"i": f"pm_{pid}_{who}", "p": pid, "m": who, "r": json.dumps(["ceo"]),
                 "perm": json.dumps(["decision_resolve"])})
    yield pid
    with eng.begin() as c:
        for table in ("jobs", "events", "decisions", "agent_runs", "project_members"):
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id=:p"), {"p": pid})
            except Exception:  # noqa: BLE001
                pass
        try:
            with c.begin_nested():
                c.execute(text("DELETE FROM projects WHERE id=:p"), {"p": pid})
        except Exception:  # noqa: BLE001 — a row another table still names: the test DB keeps it
            pass


def _held_write_on_alices_account(eng, pid):
    run_id = f"arun_{uuid.uuid4().hex[:12]}"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO agent_runs (id, project_id, status, messages, transcript, usage, "
            "finalize_ctx) VALUES (:i, :p, 'awaiting_approval', '[]'::jsonb, '[]'::jsonb, "
            "'{}'::jsonb, CAST(:f AS jsonb))"),
            {"i": run_id, "p": pid, "f": json.dumps({"agent_step": {
                "mcp_only": True, "requester": "alice", "account_grant_id": "dlg_alice",
                "role_key": "pm"}})})
        return create_blocking_decision(
            c, pid, None, "Approve MCP tool: tracker / update ticket",
            {"action": "resume_agent_run", "run_id": run_id, "tool": "mcp_tracker_update_ticket",
             "kind": "mcp", "args": {"key": "OPS-1"}}, {}, "mcp_tool_risk", risk_tier=2)


def _approve(eng, decision_id, actor):
    from boss_engine.config import get_settings

    with eng.begin() as c:
        DecisionService(get_settings()).transition(c, decision_id, action="approve", actor=actor, note=None)
    with eng.connect() as c:
        return c.execute(text("SELECT status, approved_by FROM decisions WHERE id = :d"),
                         {"d": decision_id}).mappings().one()


def test_bob_cannot_approve_alices_write(eng, project):
    decision = _held_write_on_alices_account(eng, project)
    with pytest.raises(InvalidDecisionTransitionError, match="only alice can approve it"):
        _approve(eng, decision, "bob")
    with eng.connect() as c:
        assert c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                         {"d": decision}).scalar() == "pending"


def test_alice_approves_her_own_write(eng, project):
    decision = _held_write_on_alices_account(eng, project)
    got = _approve(eng, decision, "alice")
    assert got["status"] in ("approved", "executed") and got["approved_by"] == "alice"
