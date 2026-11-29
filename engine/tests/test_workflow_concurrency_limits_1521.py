"""Tests for BOSSAPP-1521: Concurrency limits per workflow and per key.

Covers:
1. Spec parsing & validation on workflow definitions and individual steps (preserving
   `for_each` integer concurrency).
2. Key template interpolation (`{{input.customer_id}}`, fallbacks, step/item context).
3. Exact acceptance test: limit 2 per key with 5 starts on one key -> 2 run, 3 queue with
   visible `concurrency_limit` waiting reason and start in FIFO order as slots free; a start
   on another key is not blocked.
4. Step-level concurrency limits: excess step executions wait with `concurrency_limit` and
   promote to `ready` in FIFO order as slots free, while other keys proceed immediately.
5. `list_workflow_concurrency_limits` aggregation and `GET /v1/workflows/concurrency-limits`
   route registration, ordering before `{definition_id}`, and `@permit(P.WORKFLOW_READ)` guard.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import workflow_concurrency as wc
from boss_engine.services import workflows

ROOT = Path(__file__).resolve().parents[2]


def _make_sqlite_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    with engine.begin() as c:
        c.connection.driver_connection.executescript(
            """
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
                status TEXT NOT NULL DEFAULT 'pending',
                input TEXT NOT NULL DEFAULT '{}',
                output TEXT NOT NULL DEFAULT '{}',
                binding_snapshot TEXT NOT NULL DEFAULT '{}',
                waiting_reason TEXT,
                waiting_detail TEXT NOT NULL DEFAULT '{}',
                concurrency_key TEXT,
                run_after TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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


def _insert_def_and_version(c, *, project_id: str, def_id: str, wf_key: str, name: str,
                            ver_id: str, spec: dict, version: int = 1, status: str = "published"):
    c.execute(
        text(
            "INSERT INTO workflow_definitions (id, project_id, workflow_key, name, namespace) "
            "VALUES (:id, :p, :k, :n, 'product')"
        ),
        {"id": def_id, "p": project_id, "k": wf_key, "n": name},
    )
    c.execute(
        text(
            "INSERT INTO workflow_versions (id, project_id, workflow_definition_id, version, status, spec) "
            "VALUES (:id, :p, :d, :v, :s, :spec)"
        ),
        {"id": ver_id, "p": project_id, "d": def_id, "v": version, "s": status,
         "spec": json.dumps(spec)},
    )


def _start_run_with_concurrency(c, *, project_id: str, run_id: str, def_id: str, ver_id: str,
                                wf_key: str, spec: dict, input_data: dict) -> dict:
    """Exercise the workflow-level start admission path against SQLite."""
    cfg = wc.workflow_concurrency_config(spec)
    assert cfg is not None
    scope_key = wc.workflow_scope_key(wf_key)
    resolved_key = wc.resolve_concurrency_key(
        cfg.key, default_key=wf_key, input_data=input_data
    )
    c.execute(
        text(
            "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, workflow_version_id, "
            "actor, status, input, concurrency_key) "
            "VALUES (:id, :p, :d, :v, 'ceo', 'validating', :inp, :ck)"
        ),
        {"id": run_id, "p": project_id, "d": def_id, "v": ver_id,
         "inp": json.dumps(input_data), "ck": resolved_key},
    )
    c.execute(
        text(
            "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, status) "
            "VALUES (:sid, :p, :r, :step_id, 'pending')"
        ),
        {"sid": f"step_{run_id}", "p": project_id, "r": run_id, "step_id": spec["entry_step"]},
    )
    slot = wc.acquire_workflow_slot(
        c,
        project_id=project_id,
        run_id=run_id,
        scope_key=scope_key,
        resolved_key=resolved_key,
        limit=cfg.limit,
        actor="ceo",
    )
    if slot["admitted"]:
        c.execute(
            text(
                "UPDATE workflow_runs SET status='running', waiting_reason=NULL, "
                "waiting_detail='{}', blocked_reason=NULL, advance_requested_at=CURRENT_TIMESTAMP "
                "WHERE id=:r"
            ),
            {"r": run_id},
        )
        c.execute(
            text("UPDATE workflow_step_runs SET status='ready' WHERE workflow_run_id=:r"),
            {"r": run_id},
        )
    else:
        c.execute(
            text(
                "UPDATE workflow_runs SET status='queued', waiting_reason=:wr, "
                "waiting_detail=:wd, blocked_reason=:msg WHERE id=:r"
            ),
            {"r": run_id, "wr": slot["waiting_reason"],
             "wd": json.dumps(slot["waiting_detail"]), "msg": slot["message"]},
        )
    return slot


# ── 1. Parsing, validation, and key interpolation ────────────────────────────────────────────

def test_parse_concurrency_config_valid_and_invalid():
    cfg, problems = wc.parse_concurrency_config({"limit": 2, "key": "{{input.customer_id}}"})
    assert problems == []
    assert cfg == wc.ConcurrencyConfig(limit=2, key="{{input.customer_id}}")
    assert cfg.to_dict() == {"limit": 2, "key": "{{input.customer_id}}"}

    cfg_nokey, problems = wc.parse_concurrency_config({"limit": 5})
    assert problems == []
    assert cfg_nokey == wc.ConcurrencyConfig(limit=5, key=None)
    assert cfg_nokey.to_dict() == {"limit": 5}

    for bad in (
        "not-an-object",
        {},
        {"limit": 0},
        {"limit": -3},
        {"limit": True},
        {"limit": 2.5},
        {"limit": wc.MAX_CONCURRENCY_LIMIT + 1},
        {"limit": 2, "key": 123},
        {"limit": 2, "key": "x" * (wc.MAX_KEY_LENGTH + 1)},
    ):
        parsed, errs = wc.parse_concurrency_config(bad)
        assert parsed is None and errs, f"expected error for {bad!r}"


def test_resolve_concurrency_key_interpolation_and_fallbacks():
    assert wc.resolve_concurrency_key(
        "customer:{{input.customer_id}}",
        default_key="wf_billing",
        input_data={"customer_id": "cust_42"},
    ) == "customer:cust_42"
    assert wc.resolve_concurrency_key(
        "{{input.tenant.region}}:{{context.env}}",
        default_key="wf_billing",
        input_data={"tenant": {"region": "us-east"}},
        context={"env": "prod"},
    ) == "us-east:prod"
    assert wc.resolve_concurrency_key(
        "{{item.account_id}}",
        default_key="step_sync",
        step_context={"item": {"account_id": "acct_9"}},
    ) == "acct_9"
    # Missing expression falls back to default_key so resolved key is never blank.
    assert wc.resolve_concurrency_key(
        "{{input.missing}}",
        default_key="wf_billing",
        input_data={},
    ) == "wf_billing"
    assert wc.resolve_concurrency_key(None, default_key="wf_billing") == "wf_billing"


def test_normalise_workflow_spec_validates_workflow_and_step_concurrency():
    spec = {
        "entry_step": "run_job",
        "concurrency": {"limit": 2, "key": "customer:{{input.customer_id}}"},
        "steps": [
            {
                "id": "run_job",
                "kind": "deterministic",
                "concurrency": {"limit": 1, "key": "{{input.customer_id}}"},
                "next": ["fan"],
            },
            {
                "id": "fan",
                "kind": "for_each",
                "items": "input.items",
                "body": "item_step",
                "concurrency": 4,  # intra-run for_each integer concurrency stays valid!
                "next": [],
            },
            {
                "id": "item_step",
                "kind": "deterministic",
                "next": [],
            },
        ],
    }
    normalized, problems = workflows.normalise_workflow_spec(spec, check_agents=False)
    assert problems == [], problems
    assert normalized["concurrency"] == {"limit": 2, "key": "customer:{{input.customer_id}}"}
    by_id = {s["id"]: s for s in normalized["steps"]}
    assert by_id["run_job"]["concurrency"] == {"limit": 1, "key": "{{input.customer_id}}"}
    assert by_id["fan"]["concurrency"] == 4

    bad_spec = {
        "entry_step": "s1",
        "concurrency": {"limit": 0},
        "steps": [{"id": "s1", "kind": "deterministic", "concurrency": {"limit": -1}, "next": []}],
    }
    _, bad_problems = workflows.normalise_workflow_spec(bad_spec, check_agents=False)
    fields = {(p["step_id"], p["field"]) for p in bad_problems}
    assert (None, "concurrency") in fields
    assert ("s1", "concurrency") in fields


# ── 2. Exact BOSSAPP-1521 acceptance test ────────────────────────────────────────────────────

def test_acceptance_limit_2_per_key_5_starts_queue_and_promote_fifo_without_blocking_other_key():
    """BOSSAPP-1521 acceptance:
    limit 2 per key with 5 starts on one key:
      - 2 run immediately
      - 3 queue with visible `concurrency_limit` waiting reason (never fail!)
      - another key is NOT blocked
      - as slots free, queued runs start in strict FIFO order.
    """
    eng = _make_sqlite_engine()
    project = "proj_1521"
    wf_key = "customer_onboarding"
    spec = {
        "entry_step": "onboard",
        "concurrency": {"limit": 2, "key": "customer:{{input.customer_id}}"},
        "steps": [{"id": "onboard", "kind": "capability", "next": []}],
    }
    activated: list[str] = []

    def _activate(conn, rid: str) -> None:
        activated.append(rid)
        conn.execute(
            text("UPDATE workflow_step_runs SET status='ready' WHERE workflow_run_id=:r"),
            {"r": rid},
        )

    with eng.begin() as c:
        _insert_def_and_version(
            c, project_id=project, def_id="wfd_1", wf_key=wf_key,
            name="Customer Onboarding", ver_id="wfv_1", spec=spec,
        )

        # Start 5 runs on customer:acme
        slots_acme = []
        for idx in range(1, 6):
            slot = _start_run_with_concurrency(
                c, project_id=project, run_id=f"wfr_acme_{idx}",
                def_id="wfd_1", ver_id="wfv_1", wf_key=wf_key, spec=spec,
                input_data={"customer_id": "acme"},
            )
            slots_acme.append(slot)

        # First 2 admitted, next 3 queued with visible waiting_reason
        assert [s["admitted"] for s in slots_acme] == [True, True, False, False, False]
        assert [s["queue_position"] for s in slots_acme] == [0, 0, 1, 2, 3]
        for queued_slot in slots_acme[2:]:
            assert queued_slot["waiting_reason"] == wc.WAITING_REASON_CONCURRENCY
            assert queued_slot["waiting_detail"]["limit"] == 2
            assert queued_slot["waiting_detail"]["concurrency_key"] == "customer:acme"
            assert "2 of 2 runs for customer:acme" in queued_slot["message"]

        # Start a run on a DIFFERENT key (customer:beta) — must NOT be blocked!
        slot_beta = _start_run_with_concurrency(
            c, project_id=project, run_id="wfr_beta_1",
            def_id="wfd_1", ver_id="wfv_1", wf_key=wf_key, spec=spec,
            input_data={"customer_id": "beta"},
        )
        assert slot_beta["admitted"] is True
        assert slot_beta["concurrency_key"] == "customer:beta"

        # Verify persisted run statuses & waiting_reason
        rows = {
            r["id"]: dict(r)
            for r in c.execute(
                text("SELECT id, status, waiting_reason, waiting_detail, concurrency_key FROM workflow_runs")
            ).mappings()
        }
        assert rows["wfr_acme_1"]["status"] == "running"
        assert rows["wfr_acme_2"]["status"] == "running"
        assert rows["wfr_beta_1"]["status"] == "running"
        for idx, pos in ((3, 1), (4, 2), (5, 3)):
            r = rows[f"wfr_acme_{idx}"]
            assert r["status"] == "queued"
            assert r["waiting_reason"] == "concurrency_limit"
            assert r["concurrency_key"] == "customer:acme"
            detail = json.loads(r["waiting_detail"])
            assert detail["queue_position"] == pos
            assert detail["limit"] == 2
            # Steps of queued runs must NOT be ready yet
            st = c.execute(
                text("SELECT status FROM workflow_step_runs WHERE workflow_run_id=:r"),
                {"r": f"wfr_acme_{idx}"},
            ).scalar()
            assert st == "pending"

        # Complete wfr_acme_1 -> wfr_acme_3 promotes (FIFO #1)
        c.execute(text("UPDATE workflow_runs SET status='completed' WHERE id='wfr_acme_1'"))
        admitted_1 = wc.release_workflow_slot(
            c, project_id=project, run_id="wfr_acme_1", activate_run_fn=_activate
        )
        assert admitted_1 == ["wfr_acme_3"]
        assert activated == ["wfr_acme_3"]
        r3 = c.execute(
            text("SELECT status, waiting_reason, blocked_reason, advance_requested_at "
                 "FROM workflow_runs WHERE id='wfr_acme_3'")
        ).mappings().one()
        assert r3["status"] == "running"
        assert r3["waiting_reason"] is None
        assert r3["blocked_reason"] is None
        assert r3["advance_requested_at"] is not None
        # Remaining queued positions refreshed: wfr_acme_4 -> #1, wfr_acme_5 -> #2
        d4 = json.loads(c.execute(
            text("SELECT waiting_detail FROM workflow_runs WHERE id='wfr_acme_4'")
        ).scalar())
        d5 = json.loads(c.execute(
            text("SELECT waiting_detail FROM workflow_runs WHERE id='wfr_acme_5'")
        ).scalar())
        assert d4["queue_position"] == 1
        assert d5["queue_position"] == 2

        # Fail/cancel wfr_acme_2 -> wfr_acme_4 promotes (FIFO #2)
        c.execute(text("UPDATE workflow_runs SET status='cancelled' WHERE id='wfr_acme_2'"))
        admitted_2 = wc.release_workflow_slot(
            c, project_id=project, run_id="wfr_acme_2", activate_run_fn=_activate
        )
        assert admitted_2 == ["wfr_acme_4"]

        # Complete wfr_acme_3 -> wfr_acme_5 promotes (FIFO #3)
        c.execute(text("UPDATE workflow_runs SET status='completed' WHERE id='wfr_acme_3'"))
        admitted_3 = wc.release_workflow_slot(
            c, project_id=project, run_id="wfr_acme_3", activate_run_fn=_activate
        )
        assert admitted_3 == ["wfr_acme_5"]
        assert activated == ["wfr_acme_3", "wfr_acme_4", "wfr_acme_5"]

        # Complete remaining runs -> active & queued drop to 0
        for rid in ("wfr_acme_4", "wfr_acme_5", "wfr_beta_1"):
            c.execute(text("UPDATE workflow_runs SET status='completed' WHERE id=:r"), {"r": rid})
            wc.release_workflow_slot(c, project_id=project, run_id=rid, activate_run_fn=_activate)

        summary = wc.list_workflow_concurrency_limits(c, project)
        assert summary["total_limits"] == 1
        assert summary["total_active"] == 0
        assert summary["total_queued"] == 0


# ── 3. Step-level concurrency limits ─────────────────────────────────────────────────────────

def test_step_level_concurrency_queues_and_promotes_fifo_without_blocking_other_keys():
    eng = _make_sqlite_engine()
    project = "proj_step_conc"
    wf_key = "deploy_pipeline"
    scope_key = wc.step_scope_key(wf_key, "deploy_prod")

    with eng.begin() as c:
        for i in range(1, 4):
            c.execute(
                text(
                    "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                    "workflow_version_id, status) VALUES (:r, :p, 'd1', 'v1', 'running')"
                ),
                {"r": f"wfr_{i}", "p": project},
            )
            c.execute(
                text(
                    "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, status) "
                    "VALUES (:sr, :p, :r, 'deploy_prod', 'ready')"
                ),
                {"sr": f"sr_{i}", "p": project, "r": f"wfr_{i}"},
            )
        # Another run targeting a different key ("staging")
        c.execute(
            text(
                "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                "workflow_version_id, status) VALUES ('wfr_stg', :p, 'd1', 'v1', 'running')"
            ),
            {"p": project},
        )
        c.execute(
            text(
                "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, status) "
                "VALUES ('sr_stg', :p, 'wfr_stg', 'deploy_prod', 'ready')"
            ),
            {"p": project},
        )

        # Limit 1 per key on deploy_prod
        s1 = wc.acquire_step_slot(
            c, project_id=project, run_id="wfr_1", step_run_id="sr_1",
            step_id="deploy_prod", scope_key=scope_key, resolved_key="prod", limit=1,
        )
        s2 = wc.acquire_step_slot(
            c, project_id=project, run_id="wfr_2", step_run_id="sr_2",
            step_id="deploy_prod", scope_key=scope_key, resolved_key="prod", limit=1,
        )
        s3 = wc.acquire_step_slot(
            c, project_id=project, run_id="wfr_3", step_run_id="sr_3",
            step_id="deploy_prod", scope_key=scope_key, resolved_key="prod", limit=1,
        )
        s_stg = wc.acquire_step_slot(
            c, project_id=project, run_id="wfr_stg", step_run_id="sr_stg",
            step_id="deploy_prod", scope_key=scope_key, resolved_key="staging", limit=1,
        )

        assert s1["admitted"] is True
        assert s2["admitted"] is False and s2["queue_position"] == 1
        assert s2["waiting_reason"] == "concurrency_limit"
        assert s2["waiting_detail"]["step_id"] == "deploy_prod"
        assert s3["admitted"] is False and s3["queue_position"] == 2
        assert s_stg["admitted"] is True  # different key not blocked

        # Park sr_2 and sr_3 as waiting (what claim_step writes)
        for sr_id, slot in (("sr_2", s2), ("sr_3", s3)):
            c.execute(
                text(
                    "UPDATE workflow_step_runs SET status='waiting', waiting_reason=:wr, "
                    "waiting_detail=:wd, concurrency_key='prod' WHERE id=:sr"
                ),
                {"sr": sr_id, "wr": slot["waiting_reason"],
                 "wd": json.dumps(slot["waiting_detail"])},
            )

        # Finish sr_1 -> sr_2 promoted to ready + active lease!
        promoted = wc.release_step_slot(c, project_id=project, step_run_id="sr_1")
        assert promoted == [{"run_id": "wfr_2", "step_run_id": "sr_2"}]
        sr2_row = c.execute(
            text("SELECT status, waiting_reason FROM workflow_step_runs WHERE id='sr_2'")
        ).mappings().one()
        assert sr2_row["status"] == "ready"
        assert sr2_row["waiting_reason"] is None
        assert c.execute(
            text("SELECT advance_requested_at FROM workflow_runs WHERE id='wfr_2'")
        ).scalar() is not None

        # Re-calling acquire_step_slot for promoted sr_2 at claim time is idempotent
        s2_claim = wc.acquire_step_slot(
            c, project_id=project, run_id="wfr_2", step_run_id="sr_2",
            step_id="deploy_prod", scope_key=scope_key, resolved_key="prod", limit=1,
        )
        assert s2_claim["admitted"] is True

        # Finish sr_2 -> sr_3 promoted!
        promoted_2 = wc.release_step_slot(c, project_id=project, step_run_id="sr_2")
        assert promoted_2 == [{"run_id": "wfr_3", "step_run_id": "sr_3"}]


# ── 4. Listing all limits & API surface ──────────────────────────────────────────────────────

def test_list_workflow_concurrency_limits_returns_workflow_and_step_limits_with_live_counts():
    eng = _make_sqlite_engine()
    project = "proj_limits_list"
    spec = {
        "entry_step": "deploy",
        "concurrency": {"limit": 3, "key": "org:{{input.org}}"},
        "steps": [
            {
                "id": "deploy",
                "kind": "capability",
                "concurrency": {"limit": 1, "key": "{{input.env}}"},
                "next": [],
            }
        ],
    }
    with eng.begin() as c:
        _insert_def_and_version(
            c, project_id=project, def_id="wfd_l", wf_key="release_flow",
            name="Release Flow", ver_id="wfv_l", spec=spec,
        )
        _start_run_with_concurrency(
            c, project_id=project, run_id="wfr_l1", def_id="wfd_l", ver_id="wfv_l",
            wf_key="release_flow", spec=spec, input_data={"org": "acme"},
        )
        wc.acquire_step_slot(
            c, project_id=project, run_id="wfr_l1", step_run_id="step_wfr_l1",
            step_id="deploy", scope_key=wc.step_scope_key("release_flow", "deploy"),
            resolved_key="prod", limit=1,
        )
        listing = wc.list_workflow_concurrency_limits(c, project)
        assert listing["project_id"] == project
        assert listing["total_limits"] == 2
        assert listing["total_active"] == 2
        assert listing["total_queued"] == 0
        by_scope = {item["scope_kind"]: item for item in listing["limits"]}
        assert by_scope["workflow"]["workflow_key"] == "release_flow"
        assert by_scope["workflow"]["limit"] == 3
        assert by_scope["workflow"]["key_expression"] == "org:{{input.org}}"
        assert by_scope["workflow"]["keys"] == [
            {"key": "org:acme", "active": 1, "queued": 0, "limit": 3}
        ]
        assert by_scope["step"]["step_id"] == "deploy"
        assert by_scope["step"]["limit"] == 1
        assert by_scope["step"]["active_count"] == 1


def test_api_route_exists_has_permit_decorator_and_precedes_definition_id_param():
    import sys

    api_root = str(ROOT / "apps/api")
    if api_root not in sys.path:
        sys.path.insert(0, api_root)
    from fastapi.routing import APIRoute

    from app import main as api_main

    paths = [r.path for r in api_main.app.routes if isinstance(r, APIRoute) and "GET" in (r.methods or ())]
    assert "/v1/workflows/concurrency-limits" in paths
    idx_static = paths.index("/v1/workflows/concurrency-limits")
    idx_param = paths.index("/v1/workflows/{definition_id}")
    assert idx_static < idx_param, "static /v1/workflows/concurrency-limits must precede {definition_id}"

    route = next(
        r for r in api_main.app.routes
        if isinstance(r, APIRoute) and r.path == "/v1/workflows/concurrency-limits"
    )
    policy = getattr(route.endpoint, "__boss_access__", None)
    assert policy is not None, "route must have explicit @permit decorator"
    assert str(getattr(policy, "permission", "")) == "workflow:read"


def test_schema_sql_contains_bossapp_1521_idempotent_ddl():
    schema = (ROOT / "db/schema.sql").read_text(encoding="utf-8")
    assert "BOSSAPP-1521" in schema
    for expected in (
        "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS waiting_reason TEXT;",
        "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS concurrency_key TEXT;",
        "CREATE TABLE IF NOT EXISTS workflow_concurrency_buckets",
        "CREATE TABLE IF NOT EXISTS workflow_concurrency_leases",
    ):
        assert expected in schema, expected
