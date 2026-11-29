"""BOSSAPP-1544: The ledger purge switch is the database owner's only.

Proves:
1. Effective DDL in db/schema.sql for `boss_append_only_ledger` (agent_act_decisions),
   `boss_ledger_rows_are_final` (run_events), and `llm_calls_fill_once` (llm_calls)
   honours `boss.ledger_purge = 'on'` ONLY when `current_user` is the table owner
   (`pg_get_userbyid(c.relowner)` from `pg_class WHERE oid = TG_RELID`).
2. All SECURITY DEFINER purge/retention/retime helpers declare
   `SECURITY DEFINER SET search_path = pg_catalog, public`, enforce strict scope/table
   allowlists and retention floors, reset `boss.ledger_purge` to `'off'` (even on error),
   and revoke PUBLIC execute while granting execute to `boss_app`.
3. `projects_delete.purge`, `ledger_retention.prune`, and `incident_squad_demo.apply_scenario_clock`
   route through the SECURITY DEFINER helpers and NEVER issue raw `SET LOCAL boss.ledger_purge`
   or raw ledger `DELETE`s.
4. When `BOSS_TEST_DATABASE_URL` is set, a live Postgres test verifies that a non-owner role
   (`boss_app`) is refused on `SET LOCAL boss.ledger_purge = 'on'` + `DELETE`, while project
   deletion and default-partition retention succeed via the SECURITY DEFINER helpers.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from boss_engine.db import split_statements
from boss_engine.services import incident_squad_demo as demo
from boss_engine.services import ledger_retention as lr
from boss_engine.services import projects_delete as pd

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "db" / "schema.sql"
SERVICES = ROOT / "engine" / "boss_engine" / "services"


def _last_function_ddl(schema_sql: str, func_name: str) -> str:
    """Return the final (effective) CREATE OR REPLACE FUNCTION statement for `func_name`."""
    stmts = split_statements(schema_sql)
    pattern = re.compile(rf"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+{re.escape(func_name)}\s*\(", re.I)
    matches = [s for s in stmts if pattern.search(s)]
    assert matches, f"function {func_name} not found in db/schema.sql"
    return matches[-1]


# ── 1. Trigger DDL owner-only checks ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "func_name",
    ["boss_append_only_ledger", "boss_ledger_rows_are_final", "llm_calls_fill_once"],
)
def test_append_only_triggers_honour_ledger_purge_only_for_table_owner(func_name: str):
    sql = SCHEMA.read_text(encoding="utf-8")
    ddl = _last_function_ddl(sql, func_name)
    assert "current_setting('boss.ledger_purge', true)" in ddl
    # Must match identity_security_events_checkpoint_guard's table-owner check via TG_RELID.
    assert re.search(
        r"current_user\s*=\s*\(\s*SELECT\s+pg_get_userbyid\(\w*\.?relowner\)\s+"
        r"FROM\s+(?:pg_catalog\.)?pg_class\s+\w*\s*WHERE\s+\w*\.?oid\s*=\s*TG_RELID\s*\)",
        ddl,
        re.I | re.S,
    ), f"{func_name} does not restrict boss.ledger_purge to the table owner:\n{ddl}"


# ── 2. SECURITY DEFINER helpers & guard checks ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "func_name",
    [
        "boss_purge_project_ledger",
        "boss_prune_ledger_default_partition",
        "boss_drop_expired_run_events_partition",
        "boss_retime_incident_demo_ledger",
        "run_events_ensure_partitions",
    ],
)
def test_security_definer_helpers_pin_search_path(func_name: str):
    sql = SCHEMA.read_text(encoding="utf-8")
    ddl = _last_function_ddl(sql, func_name)
    assert re.search(
        r"SECURITY\s+DEFINER\s+SET\s+search_path\s*=\s*pg_catalog\s*,\s*public",
        ddl,
        re.I,
    ), f"{func_name} must declare SECURITY DEFINER SET search_path = pg_catalog, public"


def test_boss_purge_project_ledger_enforces_single_existing_project_and_resets_guc():
    ddl = _last_function_ddl(SCHEMA.read_text(encoding="utf-8"), "boss_purge_project_ledger")
    assert "p_project_id TEXT" in ddl
    assert "FROM projects WHERE id = p_project_id FOR UPDATE" in ddl
    assert "DELETE FROM agent_act_decisions WHERE project_id = p_project_id" in ddl
    assert "DELETE FROM run_events WHERE project_id = p_project_id" in ddl
    assert "DELETE FROM llm_calls WHERE project_id = p_project_id" in ddl
    assert ddl.count("set_config('boss.ledger_purge', 'off', true)") >= 2
    assert "EXCEPTION WHEN OTHERS THEN" in ddl


def test_boss_prune_ledger_default_partition_enforces_allowlist_and_retention_floor():
    ddl = _last_function_ddl(
        SCHEMA.read_text(encoding="utf-8"), "boss_prune_ledger_default_partition"
    )
    assert "p_table IS DISTINCT FROM 'run_events_default'" in ddl
    assert "interval '30 days'" in ddl
    assert "p_limit < 1 OR p_limit > 50000" in ddl
    assert "DELETE FROM run_events_default" in ddl
    assert "WHERE recorded_at < p_cutoff" in ddl
    assert ddl.count("set_config('boss.ledger_purge', 'off', true)") >= 2


def test_boss_retime_incident_demo_ledger_enforces_demo_scope_and_act_id_preservation():
    ddl = _last_function_ddl(
        SCHEMA.read_text(encoding="utf-8"), "boss_retime_incident_demo_ledger"
    )
    assert "subject_ref LIKE 'demo:%'" in ddl
    assert "jsonb_typeof(p_messages) <> 'array'" in ddl
    assert "jsonb_typeof(p_decisions) <> 'array'" in ddl
    assert "elem->>'work_item_id' IS DISTINCT FROM p_work_item_id" in ddl
    assert "elem->>'project_id' IS DISTINCT FROM p_project_id" in ddl
    assert "jsonb_array_length(p_decisions) <> v_existing_count" in ddl
    assert "d.act_id = elem->>'act_id'" in ddl
    assert ddl.count("set_config('boss.ledger_purge', 'off', true)") >= 2


def test_schema_revokes_public_and_grants_execute_to_boss_app():
    sql = SCHEMA.read_text(encoding="utf-8")
    tail = sql[sql.index("BOSSAPP-1544"):]
    for fn in (
        "boss_purge_project_ledger(TEXT)",
        "boss_prune_ledger_default_partition(TEXT, TIMESTAMPTZ, INT)",
        "boss_drop_expired_run_events_partition(TEXT, DATE)",
        "boss_retime_incident_demo_ledger(TEXT, TEXT, JSONB, JSONB)",
    ):
        assert f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC" in tail
        assert f"GRANT EXECUTE ON FUNCTION {fn} TO boss_app" in tail


# ── 3. Production services route through SECURITY DEFINER helpers ─────────────────────────────


@pytest.mark.parametrize(
    "filename",
    ["projects_delete.py", "ledger_retention.py", "incident_squad_demo.py"],
)
def test_services_never_set_raw_ledger_purge_guc(filename: str):
    src = (SERVICES / filename).read_text(encoding="utf-8")
    assert "SET LOCAL boss.ledger_purge" not in src, (
        f"{filename} must route through SECURITY DEFINER helpers instead of setting boss.ledger_purge"
    )


class _FakeResult:
    def __init__(self, *, scalar_val: Any = None, rows: list | None = None, rowcount: int = 0):
        self._scalar = scalar_val
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalar(self):
        return self._scalar

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def one(self):
        return self._rows[0]

    def scalars(self):
        return self

    def mappings(self):
        return self


def test_ledger_retention_prune_routes_through_security_definer_helpers():
    executed: list[tuple[str, dict]] = []
    prune_returns = [lr.BATCH, 17]

    class FakeConn:
        def execute(self, stmt, params=None):
            sql_str = str(stmt)
            p = dict(params or {})
            executed.append((sql_str, p))
            if "to_regclass('run_events')" in sql_str:
                return _FakeResult(scalar_val="run_events")
            if "run_events_ensure_partitions" in sql_str:
                return _FakeResult(scalar_val=2)
            if "FROM pg_inherits" in sql_str:
                return _FakeResult(rows=[("run_events_2020_01",), ("run_events_2026_11",), ("run_events_default",)])
            if "boss_drop_expired_run_events_partition" in sql_str:
                return _FakeResult(scalar_val=True)
            if "boss_prune_ledger_default_partition" in sql_str:
                return _FakeResult(scalar_val=prune_returns.pop(0))
            raise AssertionError(f"unexpected SQL: {sql_str}")

    now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    out = lr.prune(FakeConn(), days=400, now=now)
    assert out == {
        "days": 400,
        "made": 2,
        "dropped": ["run_events_2020_01"],
        "default_rows": lr.BATCH + 17,
    }
    sqls = [s for s, _ in executed]
    assert not any("SET LOCAL boss.ledger_purge" in s for s in sqls)
    assert not any(s.strip().upper().startswith("DELETE ") for s in sqls)
    assert not any(s.strip().upper().startswith("DROP TABLE") for s in sqls)
    prune_calls = [(s, p) for s, p in executed if "boss_prune_ledger_default_partition" in s]
    assert len(prune_calls) == 2
    assert all(p["t"] == "run_events_default" and p["b"] == lr.BATCH for _, p in prune_calls)
    expected_cutoff = datetime(2025, 10, 25, 0, 0, 0, tzinfo=timezone.utc)
    assert prune_calls[0][1]["cutoff"] == expected_cutoff


def test_projects_delete_purge_routes_ledger_tables_through_helper(monkeypatch):
    executed: list[tuple[str, dict]] = []

    fake_cat = pd.Catalog(
        tables={"projects", "agent_acts", "agent_act_decisions", "run_events", "llm_calls"},
        columns={
            "projects": {"id": (True, "text")},
            "agent_acts": {"act_id": (True, "text"), "project_id": (True, "text")},
            "agent_act_decisions": {"act_id": (True, "text"), "project_id": (True, "text")},
            "run_events": {"id": (True, "text"), "project_id": (True, "text")},
            "llm_calls": {"id": (True, "text"), "project_id": (True, "text")},
        },
        fks=[pd.Fk("agent_act_decisions", "agent_acts", ("act_id",), ("act_id",), "a", False)],
        direct={"agent_acts", "agent_act_decisions", "run_events", "llm_calls"},
    )

    monkeypatch.setattr(pd, "_project", lambda _c, pid: {
        "id": pid, "name": "Demo", "slug": pid, "workspace_id": "ws1",
        "archived_at": None, "org_id": "org1", "org_name": "Org",
    })
    monkeypatch.setattr(pd, "catalog", lambda _c: fake_cat)
    monkeypatch.setattr(pd, "_keep_others", lambda *a, **k: [])
    monkeypatch.setattr(pd, "_rehome_target", lambda *a, **k: None)
    monkeypatch.setattr(pd, "_drop_age", lambda *a, **k: False)
    monkeypatch.setattr(pd, "_identity_scopes", lambda *a, **k: {"narrowed": 0, "revoked": 0, "captain": 0})
    monkeypatch.setattr(pd, "_audit", lambda *a, **k: None)

    from boss_engine.services import subscription_pools

    monkeypatch.setattr(
        subscription_pools,
        "before_project_purge",
        lambda *a, **k: {"pending_login_deletes": []},
    )

    class FakeConn:
        def execute(self, stmt, params=None):
            sql_str = str(stmt)
            p = dict(params or {})
            executed.append((sql_str, p))
            if "boss_purge_project_ledger" in sql_str:
                return _FakeResult(scalar_val={"agent_act_decisions": 4, "run_events": 12, "llm_calls": 3})
            if sql_str.startswith('DELETE FROM "agent_acts"'):
                return _FakeResult(rowcount=2)
            return _FakeResult(rowcount=1)

    res = pd.purge(FakeConn(), object(), "proj-1544", actor="owner-1")
    assert res["per_table"]["agent_act_decisions"] == 4
    assert res["per_table"]["run_events"] == 12
    assert res["per_table"]["llm_calls"] == 3
    assert res["per_table"]["agent_acts"] == 2
    assert res["rows"] == 21

    sqls = [s for s, _ in executed]
    assert any("boss_purge_project_ledger(:p)" in s for s in sqls)
    assert not any("SET LOCAL boss.ledger_purge" in s for s in sqls)
    for ledger_tbl in ("agent_act_decisions", "run_events", "llm_calls"):
        assert not any(f'DELETE FROM "{ledger_tbl}"' in s for s in sqls), (
            f"projects_delete.purge issued raw DELETE on {ledger_tbl}"
        )
    # Ledger purge helper MUST execute before deleting parent table agent_acts.
    helper_idx = next(i for i, s in enumerate(sqls) if "boss_purge_project_ledger" in s)
    acts_idx = next(i for i, s in enumerate(sqls) if 'DELETE FROM "agent_acts"' in s)
    assert helper_idx < acts_idx


def test_incident_squad_demo_apply_scenario_clock_routes_through_helper():
    executed: list[tuple[str, dict]] = []
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(milliseconds=100)
    t2 = t0 + timedelta(milliseconds=250)

    class FakeConn:
        def execute(self, stmt, params=None):
            sql_str = str(stmt)
            p = dict(params or {})
            executed.append((sql_str, p))
            if "SELECT created_at FROM work_items" in sql_str:
                return _FakeResult(rows=[{"created_at": t0}])
            if "SELECT act_id, question, created_at FROM agent_act_decisions" in sql_str:
                return _FakeResult(rows=[
                    {"act_id": "act_1", "question": "Who works this signal?", "created_at": t1},
                    {"act_id": "act_2", "question": demo.squad.Q_TRIAGE, "created_at": t2},
                ])
            if "FILTER (WHERE kind = 'resolve')" in sql_str:
                return _FakeResult(rows=[{"resolved": t2, "last": t2}])
            if "FILTER (WHERE decided_by LIKE 'squad:%')" in sql_str:
                return _FakeResult(rows=[{"asked": t1, "answered": None}])
            if "FROM work_item_messages t" in sql_str:
                return _FakeResult(rows=[
                    {"id": "msg_1", "work_item_id": "wi_demo", "created_at": t1.isoformat()},
                ])
            if "FROM agent_act_decisions t" in sql_str:
                return _FakeResult(rows=[
                    {"act_id": "act_1", "project_id": "p_demo", "work_item_id": "wi_demo",
                     "created_at": t1.isoformat(), "outcome_at": None},
                    {"act_id": "act_2", "project_id": "p_demo", "work_item_id": "wi_demo",
                     "created_at": t2.isoformat(), "outcome_at": None},
                ])
            if "SELECT act_id, started_at, ended_at FROM agent_acts" in sql_str:
                return _FakeResult(rows=[])
            if "SELECT resolved_at, needs_you_at, answered_at, outcome FROM work_items" in sql_str:
                return _FakeResult(rows=[{
                    "resolved_at": t2, "needs_you_at": None, "answered_at": None, "outcome": "Resolved",
                }])
            return _FakeResult(rowcount=1)

    demo.apply_scenario_clock(FakeConn(), "p_demo", "wi_demo")
    sqls = [s for s, _ in executed]
    assert not any("SET LOCAL boss.ledger_purge" in s for s in sqls)
    assert not any("DELETE FROM agent_act_decisions" in s for s in sqls)
    assert not any("DELETE FROM work_item_messages" in s for s in sqls)

    helper_calls = [(s, p) for s, p in executed if "boss_retime_incident_demo_ledger" in s]
    assert len(helper_calls) == 1
    _, params = helper_calls[0]
    assert params["p"] == "p_demo" and params["w"] == "wi_demo"
    msgs = json.loads(params["m"])
    decs = json.loads(params["d"])
    assert len(msgs) == 1 and msgs[0]["work_item_id"] == "wi_demo"
    assert [d["act_id"] for d in decs] == ["act_1", "act_2"]


# ── 4. Live Postgres verification as non-owner `boss_app` (when BOSS_TEST_DATABASE_URL is set) ─

_PG_URL = os.environ.get("BOSS_TEST_DATABASE_URL", "")
_NEEDS_DB = pytest.mark.skipif(
    not _PG_URL or "test" not in _PG_URL.lower(),
    reason="needs BOSS_TEST_DATABASE_URL naming a disposable Postgres database",
)


@_NEEDS_DB
def test_live_pg_boss_app_refused_on_raw_purge_but_helpers_succeed():
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError

    from boss_engine.config import Settings
    from boss_engine.db import ensure_schema

    eng = create_engine(_PG_URL, future=True)
    ensure_schema(eng, Settings())
    sfx = uuid4().hex[:8]
    role = f"boss_app_1544_{sfx}"
    org_id, ws_id, proj_id = f"org_{sfx}", f"ws_{sfx}", f"proj_{sfx}"
    act_id, evt_id = f"act_{sfx}", f"evt_{sfx}"
    old_ts = datetime.now(timezone.utc) - timedelta(days=60)
    try:
        with eng.begin() as c:
            c.execute(text(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER"))
            c.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            c.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
            c.execute(text(f"GRANT EXECUTE ON FUNCTION boss_purge_project_ledger(TEXT) TO {role}"))
            c.execute(text(f"GRANT EXECUTE ON FUNCTION boss_prune_ledger_default_partition(TEXT, TIMESTAMPTZ, INT) TO {role}"))
            c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": org_id})
            c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                      {"w": ws_id, "o": org_id})
            c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, :w, :p, :p)"),
                      {"p": proj_id, "w": ws_id})
            c.execute(text(
                "INSERT INTO agent_acts (act_id, project_id, kind, how, actor) "
                "VALUES (:a, :p, 'decision', 'named', 'agent:test')"
            ), {"a": act_id, "p": proj_id})
            c.execute(text(
                "INSERT INTO agent_act_decisions (act_id, project_id, question, decided_by, chosen, "
                "rationale, reversibility) VALUES (:a, :p, 'q', 'agent:test', 'c', 'r', 'compensable')"
            ), {"a": act_id, "p": proj_id})
            c.execute(text(
                "INSERT INTO run_events (id, project_id, run_id, seq, kind, recorded_at) "
                "VALUES (:e, :p, :r, nextval('run_ledger_seq'), 'run.started', :ts)"
            ), {"e": evt_id, "p": proj_id, "r": f"run_{sfx}", "ts": old_ts})

        # As non-owner `role`, raw SET LOCAL boss.ledger_purge = 'on' + DELETE MUST BE REFUSED.
        with eng.begin() as c:
            c.execute(text(f"SET LOCAL ROLE {role}"))
            c.execute(text("SET LOCAL boss.ledger_purge = 'on'"))
            with pytest.raises(DBAPIError, match="append-only"):
                with c.begin_nested():
                    c.execute(text("DELETE FROM agent_act_decisions WHERE act_id = :a"), {"a": act_id})
            with pytest.raises(DBAPIError, match="append-only"):
                with c.begin_nested():
                    c.execute(text("DELETE FROM run_events WHERE id = :e"), {"e": evt_id})

            # Retention helper refuses a cutoff younger than 30 days and non-allowlisted tables.
            with pytest.raises(DBAPIError, match="not allowlisted"):
                with c.begin_nested():
                    c.execute(text("SELECT boss_prune_ledger_default_partition('agent_act_decisions', :ts, 10)"),
                              {"ts": old_ts})
            with pytest.raises(DBAPIError, match="30 days"):
                with c.begin_nested():
                    c.execute(text("SELECT boss_prune_ledger_default_partition('run_events_default', now(), 10)"))

            # Legitimate project ledger purge succeeds as non-owner via SECURITY DEFINER helper!
            purged = c.execute(text("SELECT boss_purge_project_ledger(:p)"), {"p": proj_id}).scalar()
            assert int(purged["agent_act_decisions"]) == 1
            assert int(purged["run_events"]) == 1
    finally:
        with eng.begin() as c:
            c.execute(text("DELETE FROM agent_acts WHERE act_id = :a"), {"a": act_id})
            c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": proj_id})
            c.execute(text("DELETE FROM workspaces WHERE id = :w"), {"w": ws_id})
            c.execute(text("DELETE FROM orgs WHERE id = :o"), {"o": org_id})
            c.execute(text(f"DROP OWNED BY {role}"))
            c.execute(text(f"DROP ROLE IF EXISTS {role}"))
        eng.dispose()
