"""Tests for Workflows-as-Code SDK, Local Test Harness, Unified Run Inspector & CLI (BOSSAPP-1517).

Proves:
(a) A new workflow authored in one Python file compiles & validates against
    ``boss_engine.services.workflows.normalise_workflow_spec``.
(b) Bidirectional YAML / canonical spec round-trip parity (code <-> spec <-> YAML).
(c) ``WorkflowTestHarness`` executes steps, hooks/waits (pause & resume + payload
    schema check + expiry), approval gates, retries with backoff, error paths,
    receipts, cost micro-dollars, and optional DB persistence — with zero replay
    of completed steps on resume.
(d) ``run_inspector.inspect_run`` and ``GET /v1/runs/{run_id}/inspect`` (guarded
    by ``P.WORKFLOW_RUN_READ`` + project scope) normalize workflow, build, meeting,
    and deploy runs into one unified timeline shape with strict tenant isolation.
(e) ``scripts/install/boss_runs.py inspect`` renders all 4 run kinds cleanly in
    human text and ``--json`` modes.
"""
from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import io
import json
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from apps.api.app.routers import run_inspector as run_inspector_router_mod
from boss_engine.identity import P, access_of
from boss_engine.services import run_inspector
from boss_engine.services.workflows import WorkflowValidationError, normalise_workflow_spec
from boss_engine.workflows_sdk import (
    StepContext,
    StepResult,
    WorkflowTestHarness,
    approval_step,
    concurrency,
    condition_step,
    from_spec,
    from_yaml,
    hook_step,
    step,
    timer_step,
    typed_decision_step,
    workflow,
)
from boss_engine.workflows_sdk.examples import governed_release_train

REPO = Path(__file__).resolve().parents[2]
TOKEN = "boss_pat_test_1517_not_real"


def _cli():
    spec = importlib.util.spec_from_file_location("boss_runs_1517", REPO / "scripts/install/boss_runs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_inspector_sqlite_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE workflow_runs ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workflow_definition_id TEXT,"
            "  workflow_version_id TEXT, actor TEXT, status TEXT NOT NULL, input TEXT DEFAULT '{}',"
            "  output TEXT DEFAULT '{}', context TEXT DEFAULT '{}', blocked_reason TEXT, error TEXT,"
            "  created_at TEXT, completed_at TEXT, updated_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE workflow_step_runs ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workflow_run_id TEXT NOT NULL,"
            "  step_id TEXT NOT NULL, step_kind TEXT NOT NULL, iteration INTEGER DEFAULT 0,"
            "  status TEXT NOT NULL, output TEXT DEFAULT '{}', binding_snapshot TEXT DEFAULT '{}',"
            "  attempt INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3, decision_id TEXT,"
            "  last_error TEXT, started_at TEXT, completed_at TEXT, created_at TEXT, updated_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE workflow_step_output_chunks ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workflow_run_id TEXT NOT NULL,"
            "  step_id TEXT NOT NULL, attempt INTEGER NOT NULL, seq INTEGER NOT NULL,"
            "  stream TEXT NOT NULL, content TEXT NOT NULL, writer_provenance TEXT NOT NULL,"
            "  writer_principal TEXT NOT NULL, created_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE run_hooks ("
            "  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, step_run_id TEXT,"
            "  project_id TEXT NOT NULL, purpose TEXT DEFAULT 'hook', caller_policy TEXT NOT NULL,"
            "  status TEXT NOT NULL, received_by TEXT, received_at TEXT, expires_at TEXT, created_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE decisions ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, status TEXT NOT NULL,"
            "  title TEXT, prompt TEXT, decided_by TEXT, created_at TEXT, decided_at TEXT, updated_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE code_task_runs ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, task_id TEXT, status TEXT NOT NULL,"
            "  phase TEXT NOT NULL, title TEXT NOT NULL, state TEXT DEFAULT '{}', usage TEXT DEFAULT '{}',"
            "  pull_request_url TEXT, decision_id TEXT, error TEXT, created_at TEXT, updated_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE build_recorded_steps ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, run_id TEXT NOT NULL,"
            "  step_name TEXT NOT NULL, step_index INTEGER NOT NULL, attempt INTEGER NOT NULL,"
            "  status TEXT NOT NULL, result TEXT DEFAULT '{}', checkpoint TEXT DEFAULT '{}',"
            "  worker_id TEXT, started_at TEXT, completed_at TEXT, error TEXT, created_at TEXT, updated_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE meeting_runs ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, task_id TEXT, status TEXT NOT NULL,"
            "  phase TEXT NOT NULL, directive TEXT NOT NULL, role_keys TEXT DEFAULT '[]',"
            "  state TEXT DEFAULT '{}', usage TEXT DEFAULT '{}', meeting_id TEXT, minutes_artifact_id TEXT,"
            "  decision_id TEXT, error TEXT, created_at TEXT, updated_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE deployment_runs ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, deployment_target_id TEXT,"
            "  changeset_id TEXT, decision_id TEXT, app_name TEXT NOT NULL, environment TEXT NOT NULL,"
            "  repo TEXT, target_kind TEXT, target_ref TEXT, commit_ref TEXT, status TEXT NOT NULL,"
            "  release_packet TEXT DEFAULT '{}', health_check_results TEXT DEFAULT '[]',"
            "  rollback_plan TEXT DEFAULT '[]', release_receipt_ids TEXT DEFAULT '[]',"
            "  created_by TEXT, created_at TEXT, updated_at TEXT, started_at TEXT, finished_at TEXT, failure_reason TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE receipts ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, dedupe_key TEXT NOT NULL,"
            "  effect_kind TEXT NOT NULL, effect_scope TEXT DEFAULT '{}', status TEXT NOT NULL,"
            "  provider_ref TEXT, created_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE resource_receipts ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, dedupe_key TEXT NOT NULL,"
            "  provider TEXT NOT NULL, action TEXT NOT NULL, resource_type TEXT, resource_ref TEXT,"
            "  status TEXT NOT NULL, provider_ref TEXT, created_at TEXT"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE cost_events ("
            "  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, task_id TEXT, provider TEXT,"
            "  category TEXT, amount_usd_micros INTEGER NOT NULL, source_ref TEXT,"
            "  receipt_id TEXT, metadata TEXT DEFAULT '{}', created_at TEXT"
            ")"
        ))
    return engine


def _seed_all_four_runs(engine, *, project_id: str = "proj_1") -> dict[str, str]:
    ids = {
        "workflow": "wfr_inspect_1",
        "build": "crun_inspect_1",
        "meeting": "mrun_inspect_1",
        "deploy": "deprun_inspect_1",
    }
    with engine.begin() as conn:
        # 1. Workflow run with retry, hook wait, output chunk provenance, receipt, and cost
        conn.execute(text(
            "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, actor, status, context, created_at, updated_at) "
            "VALUES (:id, :pid, 'wfd_rel', 'alice', 'waiting', :ctx, '2026-11-29T10:00:00Z', '2026-11-29T10:02:00Z')"
        ), {"id": ids["workflow"], "pid": project_id, "ctx": json.dumps({"title": "Release Train"})})
        conn.execute(text(
            "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, step_kind, status, output, attempt, max_attempts, started_at, completed_at, created_at, updated_at) "
            "VALUES ('wfsr_1', :pid, :rid, 'prepare_release', 'task', 'succeeded', :out, 2, 3, '2026-11-29T10:00:01Z', '2026-11-29T10:00:15Z', '2026-11-29T10:00:01Z', '2026-11-29T10:00:15Z')"
        ), {"pid": project_id, "rid": ids["workflow"], "out": json.dumps({"summary": "Bundle built", "cost_usd_micros": 12_500})})
        conn.execute(text(
            "INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, step_kind, status, output, attempt, max_attempts, started_at, created_at, updated_at) "
            "VALUES ('wfsr_2', :pid, :rid, 'wait_for_ci', 'hook', 'waiting', '{}', 0, 3, '2026-11-29T10:00:16Z', '2026-11-29T10:00:16Z', '2026-11-29T10:00:16Z')"
        ), {"pid": project_id, "rid": ids["workflow"]})
        conn.execute(text(
            "INSERT INTO workflow_step_output_chunks (id, project_id, workflow_run_id, step_id, attempt, seq, stream, content, writer_provenance, writer_principal, created_at) "
            "VALUES ('chk_1', :pid, :rid, 'prepare_release', 2, 1, 'stdout', 'Bundle ready', 'agent:release:step:prepare_release#2', 'agent:release', '2026-11-29T10:00:10Z')"
        ), {"pid": project_id, "rid": ids["workflow"]})
        conn.execute(text(
            "INSERT INTO run_hooks (id, run_id, step_run_id, project_id, purpose, caller_policy, status, expires_at, created_at) "
            "VALUES ('hook_ci_1', :rid, 'wfsr_2', :pid, 'hook', :pol, 'open', '2026-11-29T11:00:00Z', '2026-11-29T10:00:16Z')"
        ), {"rid": ids["workflow"], "pid": project_id, "pol": json.dumps({"policy": "github", "repository": "acme/web"})})
        conn.execute(text(
            "INSERT INTO receipts (id, project_id, dedupe_key, effect_kind, effect_scope, status, provider_ref, created_at) "
            "VALUES ('rcpt_wf_1', :pid, :dk, 'release.bundle', :scope, 'succeeded', 'sha:abc123', '2026-11-29T10:00:14Z')"
        ), {"pid": project_id, "dk": f"wf:{ids['workflow']}:bundle", "scope": json.dumps({"run_id": ids["workflow"]})})

        # 2. Build run with multi-attempt recorded steps (write retried once) and cost
        conn.execute(text(
            "INSERT INTO code_task_runs (id, project_id, task_id, status, phase, title, usage, pull_request_url, created_at, updated_at) "
            "VALUES (:id, :pid, 'tsk_b1', 'completed', 'done', 'Implement OAuth login', :usage, 'https://github.com/acme/web/pull/42', '2026-11-29T09:00:00Z', '2026-11-29T09:05:00Z')"
        ), {"id": ids["build"], "pid": project_id, "usage": json.dumps({"cost_usd_micros": 85_000, "model": "claude"})})
        conn.execute(text(
            "INSERT INTO build_recorded_steps (id, project_id, run_id, step_name, step_index, attempt, status, result, worker_id, started_at, completed_at, created_at, updated_at) "
            "VALUES ('brs_1', :pid, :rid, 'workspace', 0, 1, 'completed', :res, 'worker-a', '2026-11-29T09:00:01Z', '2026-11-29T09:00:20Z', '2026-11-29T09:00:01Z', '2026-11-29T09:00:20Z')"
        ), {"pid": project_id, "rid": ids["build"], "res": json.dumps({"summary": "Sandbox ready"})})
        conn.execute(text(
            "INSERT INTO build_recorded_steps (id, project_id, run_id, step_name, step_index, attempt, status, result, worker_id, started_at, completed_at, error, created_at, updated_at) "
            "VALUES ('brs_2', :pid, :rid, 'write', 3, 1, 'failed', '{}', 'worker-a', '2026-11-29T09:01:00Z', '2026-11-29T09:01:30Z', 'Transient lint error', '2026-11-29T09:01:00Z', '2026-11-29T09:01:30Z')"
        ), {"pid": project_id, "rid": ids["build"]})
        conn.execute(text(
            "INSERT INTO build_recorded_steps (id, project_id, run_id, step_name, step_index, attempt, status, result, worker_id, started_at, completed_at, created_at, updated_at) "
            "VALUES ('brs_3', :pid, :rid, 'write', 3, 2, 'completed', :res, 'worker-b', '2026-11-29T09:02:00Z', '2026-11-29T09:03:00Z', '2026-11-29T09:02:00Z', '2026-11-29T09:03:00Z')"
        ), {"pid": project_id, "rid": ids["build"], "res": json.dumps({"summary": "Wrote OAuth flow", "cost_usd_micros": 55_000})})
        conn.execute(text(
            "INSERT INTO receipts (id, project_id, dedupe_key, effect_kind, effect_scope, status, provider_ref, created_at) "
            "VALUES ('rcpt_pr_42', :pid, :dk, 'github.pr.create', :scope, 'succeeded', 'PR#42', '2026-11-29T09:04:50Z')"
        ), {"pid": project_id, "dk": f"build:{ids['build']}:pr", "scope": json.dumps({"run_id": ids["build"]})})

        # 3. Meeting run with panel phases and pending PRD approval decision
        conn.execute(text(
            "INSERT INTO decisions (id, project_id, status, title, created_at) "
            "VALUES ('dec_mtg_1', :pid, 'pending', 'Approve Q4 Architecture PRD', '2026-11-29T08:30:00Z')"
        ), {"pid": project_id})
        conn.execute(text(
            "INSERT INTO meeting_runs (id, project_id, status, phase, directive, role_keys, state, usage, decision_id, created_at, updated_at) "
            "VALUES (:id, :pid, 'completed', 'done', 'Design Q4 Billing Architecture', :roles, :state, :usage, 'dec_mtg_1', '2026-11-29T08:00:00Z', '2026-11-29T08:30:00Z')"
        ), {
            "id": ids["meeting"],
            "pid": project_id,
            "roles": json.dumps(["cto", "pm", "security"]),
            "state": json.dumps({
                "research": {"summary": "Analyzed Stripe webhook latency"},
                "round1": {"summary": "3 panelists submitted positions"},
                "synthesis": {"summary": "Converged on idempotent ledger"},
                "prd_markdown": "# Q4 Billing PRD",
            }),
            "usage": json.dumps({"cost_usd_micros": 31_000}),
        })

        # 4. Deploy run with approval decision, health checks, and resource receipt
        conn.execute(text(
            "INSERT INTO decisions (id, project_id, status, title, decided_by, created_at, decided_at) "
            "VALUES ('dec_dep_1', :pid, 'approved', 'Approve prod deploy', 'sean', '2026-11-29T11:00:00Z', '2026-11-29T11:01:00Z')"
        ), {"pid": project_id})
        conn.execute(text(
            "INSERT INTO deployment_runs (id, project_id, decision_id, app_name, environment, repo, target_kind, target_ref, commit_ref, status, release_packet, health_check_results, release_receipt_ids, created_by, created_at, updated_at, started_at, finished_at) "
            "VALUES (:id, :pid, 'dec_dep_1', 'billing-api', 'production', 'acme/billing', 'k8s', 'prod-us-east', 'abc1234', 'succeeded', :pkt, :hc, :rcpts, 'release-mgr', '2026-11-29T11:00:00Z', '2026-11-29T11:04:00Z', '2026-11-29T11:01:05Z', '2026-11-29T11:04:00Z')"
        ), {
            "id": ids["deploy"],
            "pid": project_id,
            "pkt": json.dumps({"summary": "Release v2.4.1", "cost_usd_micros": 4_500}),
            "hc": json.dumps([{"check": "http_200", "ok": True}]),
            "rcpts": json.dumps(["rrcpt_dep_1"]),
        })
        conn.execute(text(
            "INSERT INTO resource_receipts (id, project_id, dedupe_key, provider, action, resource_type, resource_ref, status, provider_ref, created_at) "
            "VALUES ('rrcpt_dep_1', :pid, :dk, 'k8s', 'rollout', 'deployment', 'prod-us-east', 'succeeded', 'rev-42', '2026-11-29T11:03:00Z')"
        ), {"pid": project_id, "dk": f"deploy:{ids['deploy']}:rollout"})
    return ids


# ── (a) Workflows-as-Code SDK compilation & canonical validation ─────────────────────────────


def test_single_file_workflow_compiles_and_validates_against_normalise_workflow_spec():
    assert governed_release_train.key == "governed_release_train"
    assert governed_release_train.validate(check_agents=False) == []

    spec = governed_release_train.to_spec(check_agents=False, require_gate_question=True)
    normalised, problems = normalise_workflow_spec(
        spec, check_agents=False, require_gate_question=True
    )
    assert problems == []
    assert normalised == spec

    assert spec["entry_step"] == "prepare_release"
    assert spec["concurrency"] == {"limit": 2, "key": "repo:{{input.repository}}"}
    by_id = {s["id"]: s for s in spec["steps"]}
    assert set(by_id) == {
        "prepare_release",
        "classify_risk",
        "wait_for_ci",
        "route_risk",
        "release_approval",
        "deploy_release",
        "notify_failure",
    }
    assert by_id["classify_risk"]["kind"] == "capability"
    assert by_id["classify_risk"]["binding"]["typed_decision"]["min_confidence"] == 0.85
    assert by_id["wait_for_ci"]["kind"] == "hook"
    assert by_id["wait_for_ci"]["caller"] == {"policy": "hmac", "secret": "ci_webhook_secret"}
    assert by_id["release_approval"]["kind"] == "decision"
    assert by_id["deploy_release"]["concurrency"] == {"limit": 1, "key": "env:{{input.environment}}"}


def test_sdk_rejects_invalid_workflow_specs_and_bad_concurrency():
    with pytest.raises(WorkflowValidationError):
        concurrency(limit=0)

    @workflow(key="broken_wf")
    def broken_wf():
        @step(id="start", next=["does_not_exist"])
        def start(ctx: StepContext):
            return {"ok": True}

    problems = broken_wf.validate(check_agents=False)
    assert problems
    with pytest.raises(WorkflowValidationError) as exc_info:
        broken_wf.to_spec(check_agents=False)
    assert exc_info.value.problems


# ── (b) Bidirectional YAML / Spec round-trip parity ──────────────────────────────────────────


def test_bidirectional_yaml_and_spec_round_trip_parity():
    original_spec = governed_release_train.to_spec(check_agents=False)
    yaml_text = governed_release_train.to_yaml(check_agents=False)

    imported_from_yaml = from_yaml(yaml_text, key="governed_release_train", check_agents=False)
    assert imported_from_yaml.to_spec(check_agents=False) == original_spec
    assert imported_from_yaml.to_yaml(check_agents=False) == yaml_text

    # Also verify Studio layout metadata round-trips losslessly.
    studio_spec = {
        **original_spec,
        "layout": {"prepare_release": {"x": 120, "y": 80}},
    }
    imported_studio = from_spec(studio_spec, check_agents=False)
    assert imported_studio.to_spec(check_agents=False)["layout"] == {
        "prepare_release": {"x": 120, "y": 80}
    }
    assert from_yaml(imported_studio.to_yaml(check_agents=False), check_agents=False).to_spec(
        check_agents=False
    ) == imported_studio.to_spec(check_agents=False)


# ── (c) WorkflowTestHarness: retries, hooks, approvals, costs, no replay, DB mode ────────────


def test_harness_executes_retries_hooks_approvals_costs_without_replaying_completed_steps():
    prepare_calls = 0

    def flaky_prepare(ctx: StepContext) -> StepResult:
        nonlocal prepare_calls
        prepare_calls += 1
        if ctx.attempt == 1:
            raise RuntimeError("transient artifact store timeout")
        return StepResult(
            output={"bundle_id": "rel_1234", "sha": ctx.input["sha"], "summary": "Bundle ready"},
            cost_usd_micros=2_000,
            receipts=({"dedupe_key": "prepare:acme/app:1234", "effect_kind": "release.bundle"},),
            writer_provenance=f"agent:release:step:prepare_release#{ctx.attempt}",
        )

    harness = WorkflowTestHarness(
        governed_release_train,
        handlers={"prepare_release": flaky_prepare},
        typed_decisions={
            "classify_risk": {"answer": "high", "confidence": 0.94, "cost_usd_micros": 800}
        },
        project_id="proj_harness",
    )

    # 1. Run until CI hook pause
    paused_hook = harness.run(
        {"repository": "acme/app", "sha": "1234abcd", "environment": "production"}
    )
    assert paused_hook.status == "waiting"
    assert paused_hook.waiting_step_id == "wait_for_ci"
    assert paused_hook.waiting_kind == "hook"
    assert paused_hook.steps["prepare_release"].retries == 1
    assert paused_hook.steps["prepare_release"].attempts[0].backoff_seconds == 5
    assert paused_hook.steps["prepare_release"].attempts[1].status == "succeeded"
    assert prepare_calls == 2

    # Invalid hook payload is refused against the hook's payload_schema
    with pytest.raises(ValueError, match="conclusion"):
        harness.resume_hook("wait_for_ci", {"conclusion": "invalid_state", "sha": "1234abcd"})

    # 2. Deliver valid hook payload -> routes via condition to release_approval gate
    paused_approval = harness.resume_hook(
        "wait_for_ci",
        {"conclusion": "success", "sha": "1234abcd", "checks_passed": 48},
        actor="github-actions",
        delivery_id="deliv_1",
    )
    assert paused_approval.status == "waiting"
    assert paused_approval.waiting_step_id == "release_approval"
    assert paused_approval.waiting_kind == "approval"
    # Zero replay: prepare_release was NOT re-executed
    assert prepare_calls == 2

    # 3. Approve gate -> deploy_release executes and run completes
    done = harness.resume_approval(
        "release_approval", decision="approved", actor="vp-eng", note="LGTM"
    )
    assert done.status == "completed"
    assert prepare_calls == 2
    assert harness.call_counts["deploy_release"] == 1
    assert done.outputs["deploy_release"]["status"] == "deployed"
    assert done.cost_usd_micros == 2_000 + 800 + 4_200
    assert len(done.receipts) == 2

    # Inspector payload matches unified shape
    inspected = done.to_inspector_payload()
    assert inspected["run_kind"] == "workflow"
    assert inspected["cost_usd_micros"] == 7_000
    assert inspected["summary"]["total_retries"] == 1
    assert inspected["summary"]["active_waits"] == 0
    assert len(inspected["waits"]) == 2


def test_harness_error_path_hook_default_expiry_and_db_persistence():
    @workflow(key="error_and_expiry")
    def error_and_expiry():
        @step(id="fragile", max_attempts=2, on_error="recover")
        def fragile(ctx: StepContext):
            raise RuntimeError("hard crash")

        @step(id="recover", next=["wait_ext"])
        def recover(ctx: StepContext):
            return {"recovered": True, "cost_usd_micros": 500}

        hook_step(
            "wait_ext",
            caller={"policy": "person"},
            on_expiry="default",
            default_payload={"approved": False, "source": "timeout_default"},
            next=["cooldown"],
        )

        timer_step("cooldown", wait_seconds=30)

    engine = _make_inspector_sqlite_engine()
    with engine.begin() as conn:
        harness = WorkflowTestHarness(
            error_and_expiry,
            connection=conn,
            project_id="proj_db",
            run_id="wfr_harness_db_1",
        )
        paused = harness.run({})
        assert paused.status == "waiting"
        assert paused.steps["fragile"].status == "failed"
        assert paused.steps["recover"].status == "succeeded"

        finished = harness.expire_hook("wait_ext")
        assert finished.status == "completed"
        assert finished.outputs["wait_ext"]["source"] == "timeout_default"
        assert finished.outputs["cooldown"]["waited_seconds"] == 30

        # Verify DB-persisted harness run is directly inspectable by run_inspector
        projected = run_inspector.inspect_run(conn, "wfr_harness_db_1", project_id="proj_db")
        assert projected["run_id"] == "wfr_harness_db_1"
        assert projected["run_kind"] == "workflow"
        assert projected["status"] == "completed"
        assert projected["cost_usd_micros"] == 500


# ── (d) Unified Run Inspector backend + FastAPI route + identity guard ───────────────────────


def test_run_inspector_normalizes_all_four_run_kinds_into_one_unified_schema():
    engine = _make_inspector_sqlite_engine()
    ids = _seed_all_four_runs(engine, project_id="proj_1")

    required_top_keys = {
        "run_id",
        "project_id",
        "run_kind",
        "title",
        "status",
        "started_at",
        "completed_at",
        "duration_ms",
        "cost_usd_micros",
        "steps",
        "waits",
        "receipts",
        "summary",
    }
    required_step_keys = {
        "step_id",
        "step_name",
        "kind",
        "status",
        "attempt",
        "max_attempts",
        "retries",
        "attempts",
        "waits",
        "provenance",
        "output_preview",
        "cost_usd_micros",
        "started_at",
        "completed_at",
        "duration_ms",
        "error",
    }

    with engine.begin() as conn:
        results = {}
        for kind, rid in ids.items():
            payload = run_inspector.inspect_run(conn, rid, project_id="proj_1")
            assert required_top_keys.issubset(payload.keys())
            assert payload["run_id"] == rid
            assert payload["run_kind"] == kind
            assert payload["steps"]
            for st in payload["steps"]:
                assert required_step_keys.issubset(st.keys())
            results[kind] = payload

        # Workflow specifics: retry + hook wait + provenance + receipt + cost
        wf = results["workflow"]
        assert wf["cost_usd_micros"] == 12_500
        assert wf["steps"][0]["retries"] == 1
        assert wf["steps"][0]["provenance"] == "agent:release:step:prepare_release#2"
        assert wf["waits"][0]["wait_kind"] == "hook"
        assert wf["waits"][0]["status"] == "waiting"
        assert wf["receipts"][0]["receipt_id"] == "rcpt_wf_1"

        # Build specifics: multi-attempt write step grouped with retry + cost + PR receipt
        bld = results["build"]
        assert bld["cost_usd_micros"] == 85_000
        write_step = next(s for s in bld["steps"] if s["step_id"] == "write")
        assert write_step["retries"] == 1
        assert len(write_step["attempts"]) == 2
        assert write_step["attempts"][0]["status"] == "failed"
        assert write_step["attempts"][1]["status"] == "succeeded"
        assert bld["receipts"][0]["receipt_id"] == "rcpt_pr_42"

        # Meeting specifics: canonical meeting phases + pending PRD approval wait + cost
        mtg = results["meeting"]
        assert mtg["cost_usd_micros"] == 31_000
        assert [s["step_id"] for s in mtg["steps"]] == list(run_inspector.MEETING_PHASES)
        assert mtg["waits"][0]["wait_kind"] == "approval"
        assert mtg["waits"][0]["status"] == "waiting"

        # Deploy specifics: prepare -> approval -> apply -> health_check + resource receipt
        dep = results["deploy"]
        assert dep["cost_usd_micros"] == 4_500
        assert [s["step_id"] for s in dep["steps"]] == ["prepare", "approval", "apply", "health_check"]
        assert dep["waits"][0]["status"] == "approved"
        assert dep["receipts"][0]["receipt_id"] == "rrcpt_dep_1"

        # Strict tenant isolation: wrong project must raise RunNotFoundError
        with pytest.raises(run_inspector.RunNotFoundError):
            run_inspector.inspect_run(conn, ids["build"], project_id="proj_other")


def test_run_inspector_api_route_permission_and_responses(monkeypatch):
    # Verify @permit declaration on the router handler
    route = next(
        r for r in run_inspector_router_mod.router.routes
        if isinstance(r, APIRoute) and r.path == "/v1/runs/{run_id}/inspect"
    )
    access = access_of(route.endpoint)
    assert access is not None
    assert access.permission == P.WORKFLOW_RUN_READ

    engine = _make_inspector_sqlite_engine()
    ids = _seed_all_four_runs(engine, project_id="proj_1")

    @contextmanager
    def _fake_begin(_eng):
        with engine.begin() as conn:
            yield conn

    monkeypatch.setattr(run_inspector_router_mod, "get_engine", lambda: engine)
    monkeypatch.setattr(run_inspector_router_mod, "begin", _fake_begin)

    app = FastAPI()
    app.include_router(run_inspector_router_mod.router)
    client = TestClient(app)

    for kind, rid in ids.items():
        resp = client.get(f"/v1/runs/{rid}/inspect", params={"project_id": "proj_1"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["run_id"] == rid
        assert body["run_kind"] == kind

    # Tenant isolation -> 404
    missing = client.get(f"/v1/runs/{ids['deploy']}/inspect", params={"project_id": "proj_other"})
    assert missing.status_code == 404

    # Invalid run_kind -> 422
    bad_kind = client.get(
        f"/v1/runs/{ids['build']}/inspect",
        params={"project_id": "proj_1", "run_kind": "spaceship"},
    )
    assert bad_kind.status_code == 422


# ── (e) CLI `boss runs inspect <run_id>` for all 4 run kinds ─────────────────────────────────


def test_boss_runs_cli_inspect_renders_all_four_run_kinds_cleanly(monkeypatch, capsys):
    engine = _make_inspector_sqlite_engine()
    ids = _seed_all_four_runs(engine, project_id="proj_1")
    with engine.begin() as conn:
        payloads = {
            rid: run_inspector.inspect_run(conn, rid, project_id="proj_1")
            for rid in ids.values()
        }

    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlparse(self.path)
            seen.append({
                "path": url.path,
                "query": parse_qs(url.query),
                "auth": self.headers.get("Authorization"),
            })
            # /v1/runs/<run_id>/inspect
            parts = [p for p in url.path.split("/") if p]
            rid = parts[2] if len(parts) >= 4 else ""
            payload = payloads.get(rid)
            code = 200 if payload is not None else 404
            data = json.dumps(payload or {"detail": "not found"}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cli = _cli()
        monkeypatch.setenv("BOSS_RUNS_API", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("BOSS_RUNS_PROJECT", "proj_1")

        # Human-readable rendering for all 4 run kinds
        for kind, rid in ids.items():
            code = cli.main(["inspect", rid], stdin=io.StringIO(TOKEN + "\n"))
            out = capsys.readouterr()
            assert code == 0
            assert f"[{kind}]" in out.out
            assert rid in out.out
            assert "Steps:" in out.out
            assert "Cost:" in out.out
            assert TOKEN not in out.out and TOKEN not in out.err

        # Verify retries, waits, receipts appear in text output
        code = cli.main(["inspect", ids["workflow"]], stdin=io.StringIO(TOKEN + "\n"))
        wf_out = capsys.readouterr().out
        assert code == 0
        assert "retries=1" in wf_out
        assert "Waits:" in wf_out
        assert "Receipts:" in wf_out

        # --json mode prints exact API JSON
        code = cli.main(["inspect", ids["build"], "--kind", "build", "--json"], stdin=io.StringIO(TOKEN + "\n"))
        json_out = capsys.readouterr()
        assert code == 0
        parsed = json.loads(json_out.out)
        assert parsed["run_id"] == ids["build"]
        assert parsed["run_kind"] == "build"
        assert parsed["cost_usd_micros"] == 85_000
        assert all(req["auth"] == f"Bearer {TOKEN}" for req in seen)
    finally:
        server.shutdown()
