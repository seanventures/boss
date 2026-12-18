"""Tests for BOSSAPP-1539: Workflow advancer restart safety, multi-process reclaim windows,
and durable `advance_requested_at`.

Covers:
1. Restart reclaims ≠ lost transactions: 3 consecutive restart reclaims on a long step do NOT
   fail the step or increment `transactions_lost`, AND step success resets `transactions_lost`.
2. Multi-process reclaim race windows closed:
   - Window 1 (claim commit -> _execute row lock): live advancer's fresh `executing_heartbeat_at`
     / live `workflow_advancers` row prevents a peer's `reclaim_dead` from stealing the step.
   - Window 2 (attempt rollback -> hand-back, even after a long step): live advancer's active
     `workflow_advancers` heartbeat prevents a peer's `reclaim_dead` from stealing the step.
   - Graceful `stop()` or stale heartbeat allows immediate reclaim by a peer.
   - Cancelled / closed parent run: `reclaim_dead` and `_hand_back` NEVER set a step back to
     `ready`; they cancel it cleanly instead.
3. Durable `advance_requested_at` flag (ONE_RUN_ENGINE §4.2):
   - Survives missed in-memory NOTIFYs; `pending_advance_runs` & `poll_pending_advances` wake
     pending runs in oldest-first order.
   - `advance()` clears `advance_requested_at` only when no newer request landed mid-pass, and
     re-wakes if a newer request arrived during the pass.
4. Schema DDL verification for BOSSAPP-1539 columns, tables, indexes, and triggers.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from sqlalchemy import create_engine, text

from boss_engine.db import TransactionLost
from boss_engine.services import workflow_advancer as wa
from boss_engine.services import workflow_capability_runner as runner

ROOT = Path(__file__).resolve().parents[2]


def _make_sqlite_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    with engine.begin() as c:
        c.connection.driver_connection.executescript(
            """
            CREATE TABLE projects (
                id TEXT PRIMARY KEY,
                archived_at TEXT
            );
            CREATE TABLE workflow_definitions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                workflow_key TEXT NOT NULL,
                name TEXT NOT NULL,
                namespace TEXT NOT NULL DEFAULT 'product'
            );
            CREATE TABLE workflow_versions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                workflow_definition_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'published',
                spec TEXT NOT NULL
            );
            CREATE TABLE workflow_runs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                workflow_definition_id TEXT NOT NULL,
                workflow_version_id TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT 'tester',
                status TEXT NOT NULL DEFAULT 'running',
                input TEXT NOT NULL DEFAULT '{}',
                context TEXT NOT NULL DEFAULT '{}',
                waiting_reason TEXT,
                waiting_detail TEXT NOT NULL DEFAULT '{}',
                concurrency_key TEXT,
                blocked_reason TEXT,
                advance_requested_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE workflow_step_runs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                workflow_run_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                step_kind TEXT NOT NULL DEFAULT 'capability',
                iteration INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ready',
                input TEXT NOT NULL DEFAULT '{}',
                output TEXT NOT NULL DEFAULT '{}',
                binding_snapshot TEXT NOT NULL DEFAULT '{}',
                attempt INTEGER NOT NULL DEFAULT 1,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                lease_owner TEXT,
                lease_expires_at TEXT,
                heartbeat_at TEXT,
                executing_owner TEXT,
                executing_heartbeat_at TEXT,
                attempt_timeout_at TEXT,
                waiting_reason TEXT,
                waiting_detail TEXT NOT NULL DEFAULT '{}',
                concurrency_key TEXT,
                run_after TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                completed_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE workflow_advancers (
                worker_id TEXT PRIMARY KEY,
                hostname TEXT,
                pid INTEGER,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                heartbeat_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                stopped_at TEXT
            );
            CREATE TABLE workflow_concurrency_buckets (
                project_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                resolved_key TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (project_id, scope_key, resolved_key)
            );
            CREATE TABLE workflow_concurrency_leases (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                scope_kind TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                resolved_key TEXT NOT NULL,
                holder_run_id TEXT NOT NULL,
                holder_step_run_id TEXT,
                limit_value INTEGER NOT NULL,
                status TEXT NOT NULL,
                queued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                admitted_at TEXT,
                released_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
    return engine


def _seed_run_and_step(c, *, project_id: str = "p1", run_id: str = "wfr_1",
                       step_run_id: str = "sr_1", run_status: str = "running",
                       step_status: str = "leased", lease_owner: str = "advancer-old-1-aaaa1111",
                       executing_owner: str | None = None,
                       executing_heartbeat_at: str | None = None,
                       attempt: int = 1,
                       advance_requested_at: str | None = None):
    c.execute(
        text("INSERT OR IGNORE INTO projects (id, archived_at) VALUES (:p, NULL)"),
        {"p": project_id},
    )
    c.execute(
        text(
            "INSERT OR IGNORE INTO workflow_definitions (id, project_id, workflow_key, name, namespace) "
            "VALUES ('d1', :p, 'long_model', 'Long Model', 'product')"
        ),
        {"p": project_id},
    )
    c.execute(
        text(
            "INSERT OR IGNORE INTO workflow_versions (id, project_id, workflow_definition_id, version, spec) "
            "VALUES ('v1', :p, 'd1', 1, :spec)"
        ),
        {"p": project_id,
         "spec": json.dumps({"entry_step": "think", "steps": [{"id": "think", "kind": "capability", "next": []}]})},
    )
    c.execute(
        text(
            "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, workflow_version_id, "
            "status, advance_requested_at) VALUES (:r, :p, 'd1', 'v1', :rs, :ara)"
        ),
        {"r": run_id, "p": project_id, "rs": run_status, "ara": advance_requested_at},
    )
    c.execute(
        text(
            "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, status, "
            "attempt, lease_owner, executing_owner, executing_heartbeat_at) "
            "VALUES (:sr, :p, :r, 'think', :ss, :att, :lo, :eo, :eh)"
        ),
        {"sr": step_run_id, "p": project_id, "r": run_id, "ss": step_status, "att": attempt,
         "lo": lease_owner, "eo": executing_owner, "eh": executing_heartbeat_at},
    )


# ── 1. Restart reclaims ≠ lost transactions & success resets counter ─────────────────────────

def test_three_restart_reclaims_do_not_fail_step_or_increment_lost_transactions():
    """BOSSAPP-1539: a long model step interrupted by 3 upgrades must NOT fail non-retryably
    or inflate `transactions_lost`."""
    eng = _make_sqlite_engine()
    with eng.begin() as c:
        _seed_run_and_step(c, lease_owner="advancer-upgrade-1-aaaa0001", attempt=1)

    for upgrade in range(1, 5):
        new_owner = f"advancer-upgrade-{upgrade + 1}-bbbb000{upgrade}"
        adv = wa.Advancer(eng, ctx_factory=lambda: None, worker_id=new_owner, listen=False)
        reclaimed = adv.reclaim_dead()
        assert reclaimed == ["wfr_1"], f"upgrade {upgrade} should reclaim dead owner's step"

        with eng.begin() as c:
            row = c.execute(
                text(
                    "SELECT status, attempt, lease_owner, executing_owner, binding_snapshot "
                    "FROM workflow_step_runs WHERE id = 'sr_1'"
                )
            ).mappings().one()
            assert row["status"] == "ready"
            assert row["attempt"] == 0
            assert row["lease_owner"] is None
            assert row["executing_owner"] is None
            snap = json.loads(row["binding_snapshot"])
            assert runner.LOST_TRANSACTION_KEY not in snap, f"restart reclaim polluted counter: {snap}"
            # Durable advance_requested_at was stamped on reclaim
            assert c.execute(
                text("SELECT advance_requested_at FROM workflow_runs WHERE id = 'wfr_1'")
            ).scalar() is not None
            # Simulate next upgrade claiming the step and getting SIGKILLed again
            c.execute(
                text(
                    "UPDATE workflow_step_runs SET status = 'leased', attempt = 1, "
                    "lease_owner = :w, executing_owner = NULL, executing_heartbeat_at = NULL "
                    "WHERE id = 'sr_1'"
                ),
                {"w": new_owner},
            )


def test_count_lost_transaction_ignores_restart_and_reset_clears_counter_on_success():
    eng = _make_sqlite_engine()
    with eng.begin() as c:
        _seed_run_and_step(c, step_status="ready", lease_owner=None, attempt=0)

    lost = TransactionLost(RuntimeError("session terminated"))

    # restart_reclaim=True never increments the counter
    for _ in range(5):
        assert runner._count_lost_transaction(
            eng.begin, project_id="p1", worker_id="advancer-w1",
            step_run_id="sr_1", lost=lost, restart_reclaim=True,
        ) is None

    with eng.connect() as c:
        snap = json.loads(c.execute(
            text("SELECT binding_snapshot FROM workflow_step_runs WHERE id = 'sr_1'")
        ).scalar())
        assert snap.get(runner.LOST_TRANSACTION_KEY, 0) == 0

    # Two genuine lost transactions increment to 2 (below limit of 3)
    assert runner._count_lost_transaction(
        eng.begin, project_id="p1", worker_id="advancer-w1", step_run_id="sr_1", lost=lost
    ) is None
    assert runner._count_lost_transaction(
        eng.begin, project_id="p1", worker_id="advancer-w1", step_run_id="sr_1", lost=lost
    ) is None
    with eng.connect() as c:
        snap = json.loads(c.execute(
            text("SELECT binding_snapshot FROM workflow_step_runs WHERE id = 'sr_1'")
        ).scalar())
        assert snap[runner.LOST_TRANSACTION_KEY] == 2

    # Step succeeds -> reset_lost_transactions clears the counter back to 0!
    with eng.begin() as c:
        runner.reset_lost_transactions(c, "sr_1")
    with eng.connect() as c:
        snap = json.loads(c.execute(
            text("SELECT binding_snapshot FROM workflow_step_runs WHERE id = 'sr_1'")
        ).scalar())
        assert runner.LOST_TRANSACTION_KEY not in snap


# ── 2. Multi-process reclaim race windows & cancelled-run safety ─────────────────────────────

def test_reclaim_dead_never_steals_step_in_claim_to_execute_or_rollback_to_handback_windows():
    """BOSSAPP-1539:
    - Window 1 (claim commit -> _execute row lock): fresh `executing_heartbeat_at` + live
      `workflow_advancers` row blocks peer reclaim.
    - Window 2 (attempt rollback -> hand-back after a long step): even when
      `executing_heartbeat_at` is old, a live peer in `workflow_advancers` blocks reclaim.
    - Once the peer stops gracefully (`stop()`), peer reclaim succeeds immediately.
    """
    eng = _make_sqlite_engine()
    adv_a = wa.Advancer(eng, ctx_factory=lambda: None, worker_id="advancer-procA-1-1111aaaa", listen=False)
    adv_b = wa.Advancer(eng, ctx_factory=lambda: None, worker_id="advancer-procB-2-2222bbbb", listen=False)
    adv_a._register_advancer()
    adv_b._register_advancer()

    # Window 1: Advancer A just claimed sr_1 (fresh executing_heartbeat_at, no row lock held yet)
    with eng.begin() as c:
        _seed_run_and_step(
            c,
            step_status="leased",
            lease_owner=adv_a.worker_id,
            executing_owner=adv_a.worker_id,
            executing_heartbeat_at=c.execute(text("SELECT CURRENT_TIMESTAMP")).scalar(),
        )
    assert adv_b.reclaim_dead() == []
    with eng.connect() as c:
        row = c.execute(
            text("SELECT status, lease_owner FROM workflow_step_runs WHERE id = 'sr_1'")
        ).mappings().one()
        assert row["status"] == "leased" and row["lease_owner"] == adv_a.worker_id

    # Window 2: Long step — executing_heartbeat_at is 10 minutes old, transaction rolled back,
    # BUT Advancer A is still alive (fresh heartbeat in workflow_advancers)
    with eng.begin() as c:
        c.execute(
            text(
                "UPDATE workflow_step_runs "
                "SET executing_heartbeat_at = datetime('now', '-600 seconds') "
                "WHERE id = 'sr_1'"
            )
        )
    adv_a._heartbeat_advancer()
    assert adv_b.reclaim_dead() == []

    # Graceful shutdown of Advancer A marks stopped_at & clears executing_heartbeat_at ->
    # Advancer B immediately reclaims sr_1!
    adv_a._deregister_advancer()
    assert adv_b.reclaim_dead() == ["wfr_1"]
    with eng.connect() as c:
        row = c.execute(
            text("SELECT status, lease_owner FROM workflow_step_runs WHERE id = 'sr_1'")
        ).mappings().one()
        assert row["status"] == "ready" and row["lease_owner"] is None


def test_reclaim_dead_and_hand_back_never_return_step_to_ready_under_cancelled_run():
    """BOSSAPP-1539: a step whose parent run is `cancelled` must end `cancelled`, NEVER `ready`."""
    eng = _make_sqlite_engine()
    with eng.begin() as c:
        _seed_run_and_step(
            c, run_id="wfr_canc_reclaim", step_run_id="sr_canc_1",
            run_status="cancelled", step_status="leased",
            lease_owner="advancer-dead-9-dead9999",
        )
        _seed_run_and_step(
            c, run_id="wfr_canc_hb", step_run_id="sr_canc_2",
            run_status="cancelled", step_status="leased",
            lease_owner="advancer-live-1-live1111",
        )

    adv = wa.Advancer(eng, ctx_factory=lambda: None, worker_id="advancer-live-1-live1111", listen=False)

    # reclaim_dead must cancel sr_canc_1 and NOT wake wfr_canc_reclaim
    reclaimed_active = adv.reclaim_dead()
    assert "wfr_canc_reclaim" not in reclaimed_active
    assert adv.stats["reclaimed_cancelled"] == 1
    with eng.connect() as c:
        row1 = c.execute(
            text("SELECT status, lease_owner, executing_owner FROM workflow_step_runs WHERE id = 'sr_canc_1'")
        ).mappings().one()
        assert row1["status"] == "cancelled"
        assert row1["lease_owner"] is None
        assert row1["executing_owner"] is None

    # _hand_back must also cancel sr_canc_2 instead of setting it back to ready!
    adv._hand_back({"id": "sr_canc_2", "attempt": 1})
    with eng.connect() as c:
        row2 = c.execute(
            text("SELECT status, lease_owner FROM workflow_step_runs WHERE id = 'sr_canc_2'")
        ).mappings().one()
        assert row2["status"] == "cancelled"
        assert row2["lease_owner"] is None


# ── 3. Durable advance_requested_at source of truth ──────────────────────────────────────────

def test_durable_advance_requested_at_drives_pending_advances_and_preserves_midpass_requests(monkeypatch):
    """BOSSAPP-1539: `advance_requested_at` survives missed in-memory NOTIFYs, orders pending
    runs oldest-first, clears only when no newer request landed during the pass, and re-wakes
    if a newer request arrived mid-pass."""
    eng = _make_sqlite_engine()
    with eng.begin() as c:
        _seed_run_and_step(
            c, run_id="wfr_older", step_run_id="sr_older",
            step_status="ready", lease_owner=None, attempt=0,
            advance_requested_at="2026-11-29 10:00:00",
        )
        _seed_run_and_step(
            c, run_id="wfr_newer", step_run_id="sr_newer",
            step_status="ready", lease_owner=None, attempt=0,
            advance_requested_at="2026-11-29 10:05:00",
        )
        _seed_run_and_step(
            c, run_id="wfr_idle", step_run_id="sr_idle",
            step_status="waiting", lease_owner=None, attempt=0,
            advance_requested_at=None,
        )

    adv = wa.Advancer(eng, ctx_factory=lambda: None, listen=False)

    # Without any NOTIFY or wake() call, durable column finds both pending runs in FIFO order
    assert adv.pending_advance_runs() == ["wfr_older", "wfr_newer"]
    woken = adv.poll_pending_advances()
    assert woken == ["wfr_older", "wfr_newer"]
    assert adv.stats["durable_wakes"] == 2

    # Case A: Normal pass with no newer request clears advance_requested_at
    monkeypatch.setattr(runner, "_advance_one_run", lambda *a, **kw: None)
    adv.advance("wfr_older", "durable_advance")
    with eng.connect() as c:
        assert c.execute(
            text("SELECT advance_requested_at FROM workflow_runs WHERE id = 'wfr_older'")
        ).scalar() is None

    # Case B: A newer request lands DURING the pass -> advance_requested_at stays set & re-wakes!
    wakes_recorded: list[tuple[str, str]] = []
    orig_wake = adv.wake
    monkeypatch.setattr(adv, "wake", lambda r, cause="event", **kw: (wakes_recorded.append((r, cause)), orig_wake(r, cause, **kw)))

    def _bump_midpass(conn, *args, **kwargs):
        conn.execute(
            text("UPDATE workflow_runs SET advance_requested_at = '2026-11-29 10:06:00' WHERE id = 'wfr_newer'")
        )

    monkeypatch.setattr(runner, "_advance_one_run", _bump_midpass)
    adv.advance("wfr_newer", "durable_advance")
    with eng.connect() as c:
        assert c.execute(
            text("SELECT advance_requested_at FROM workflow_runs WHERE id = 'wfr_newer'")
        ).scalar() == "2026-11-29 10:06:00"
    assert ("wfr_newer", "durable_advance") in wakes_recorded

    # request_advance helper stamps advance_requested_at on wfr_idle
    with eng.begin() as c:
        wa.request_advance(c, "wfr_idle")
    assert "wfr_idle" in adv.pending_advance_runs()


def test_schema_sql_contains_bossapp_1539_idempotent_ddl():
    schema = (ROOT / "db/schema.sql").read_text(encoding="utf-8")
    assert "BOSSAPP-1539" in schema
    for expected in (
        "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS advance_requested_at TIMESTAMPTZ;",
        "CREATE INDEX IF NOT EXISTS idx_workflow_runs_advance_requested",
        "ALTER TABLE workflow_step_runs ADD COLUMN IF NOT EXISTS executing_owner TEXT;",
        "ALTER TABLE workflow_step_runs ADD COLUMN IF NOT EXISTS executing_heartbeat_at TIMESTAMPTZ;",
        "CREATE TABLE IF NOT EXISTS workflow_advancers",
        "SET advance_requested_at = clock_timestamp()",
    ):
        assert expected in schema, expected


def test_advancer_locked_before_expiry_still_enforces_real_attempt_deadline(monkeypatch):
    from datetime import timedelta
    from unittest.mock import Mock
    import pytest
    from boss_engine.services import workflows

    now = workflows.now_utc()
    row = {"status": "leased", "lease_owner": "worker", "lease_expires_at": now - timedelta(seconds=10),
           "attempt_timeout_at": now - timedelta(seconds=1)}
    c = Mock()
    c.execute.return_value.mappings.return_value.first.return_value = row
    args = dict(project_id="p", step_run_id="s", worker_id="worker", output={}, evidence=[])
    with pytest.raises(workflows.WorkflowLeaseError, match="expired"):
        workflows.complete_step(c, **args)
    monkeypatch.setattr(workflows, "_time_out_attempt", lambda c, row: {"status": "timed_out"})
    assert workflows.complete_step(c, locked_lease_at=now-timedelta(seconds=20), **args) == {"status": "timed_out"}
    row["lease_owner"] = "other"
    with pytest.raises(workflows.WorkflowLeaseError, match="not leased"):
        workflows.complete_step(c, locked_lease_at=now-timedelta(seconds=20), **args)
