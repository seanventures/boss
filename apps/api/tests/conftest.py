# NO TEST TOUCHES THE REAL HOME (engine/boss_engine/dev/test_home.py; 2026-12-03 a test run
# deleted real backups from ~/boss-backups): a temporary HOME for the session and for each test,
# and a guard that fails the run on any path under the real home's BOSS entries. FIRST, before
# anything reads HOME.
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_REPO_ROOT = _Path(__file__).resolve().parents[3]
if str(_REPO_ROOT / "engine") not in _sys.path:
    _sys.path.insert(0, str(_REPO_ROOT / "engine"))
from boss_engine.dev import test_home as _test_home  # noqa: E402

_test_home.activate(_REPO_ROOT)
from boss_engine.dev.test_home import *  # noqa: E402,F401,F403

import os

os.environ["BOSS_EDITION"] = "community"
# The product ships BOSS_AUTHZ_MODE=enforce (H2). This suite's pre-identity tests drive the API
# with the legacy keys and claimed actors, so they run the guard in shadow, EXPLICITLY, as an
# upgrading install would; every identity test enforces per request (IdentityWorld.acting_as).
os.environ.setdefault("BOSS_AUTHZ_MODE", "shadow")
# DEV AUTONOMY decides a card on a thread once its producer commits (autonomy_gate). A test that
# raises a card and reads it back must not race that thread; the tests of autonomy itself call
# autonomy_gate.decide / sweep directly, and turn this on where they test the thread.
os.environ.setdefault("BOSS_AUTONOMY_IMMEDIATE", "0")
# TRANSPORT AUTH IS ON BY DEFAULT (security audit C-02). The unit suites drive the API in process
# with claimed actors and the identity guard, as they always have, so they opt out EXPLICITLY; the
# tests of transport auth turn it on per test, and the e2e stacks run with it on.
os.environ.setdefault("BOSS_REQUIRE_API_AUTH", "false")
# The suite runs as a development install (a laptop). Unset, BOSS would read its public URL from
# the database (production.resolve_install); the resolver tests unset this where they test that.
os.environ.setdefault("BOSS_INSTALL_TIER", "dev")
# Identity needs a PERSISTENT server key and refuses to run without one (F3/L2). Tests get a fixed,
# test-only key (never a real one) unless the run names its own.
os.environ.setdefault("BOSS_IDENTITY_SERVER_KEY", "dGVzdC1vbmx5LWlkZW50aXR5LXNlcnZlci1rZXktLS0tLS0tLS0tLS0tLS0=")

# The test suites name their own credential variables (BOSS_TEST_*, BOSS_E2E_*): the operator's
# extension of the secret-reference env allowlist (services/env_refs.py), as an install would.
os.environ.setdefault("BOSS_SECRET_REF_ENV_ALLOW", "BOSS_TEST_*,BOSS_E2E_*")

# A RUNAWAY QUERY FAILS FAST (BOSSAPP-1144). A test-helper catalog join ran for minutes on the
# shared bench DB and spilled 6-11 GB of temp files. libpq reads PGOPTIONS for every connection
# this process opens that does not name its own `options`; the private-schema URL carries the
# same timeout in its own `options` (schema_confinement.with_search_path).
os.environ.setdefault("PGOPTIONS", "-c statement_timeout=60000")

# CONFINE THIS RUN BEFORE ANYTHING READS DATABASE_URL.
#
# The application builds its own engine when `apps.api.app.main` is imported, a few lines
# below. Anything that rewrites DATABASE_URL in a fixture is already too late: the app would
# be working in `public` while the tests worked in their own schema, and half the suite fails
# on data the other half cannot see.
#
# So the schema is created here, at import time, and DATABASE_URL is rewritten before the app
# is imported. From this point on, every engine anyone builds — the suite's, the app's, a
# service's — lands in a schema that exists only for this run and is dropped when it ends.
#
# This is what makes the reset in `clean_tables` safe: it can only ever name tables in here.
from apps.api.tests.db_guard import assert_safe_to_wipe as _assert_safe_to_wipe  # noqa: E402
from apps.api.tests.schema_confinement import confine_to_private_schema  # noqa: E402
from boss_engine.dev.test_databases import guard_test_url, session_start  # noqa: E402

_BASE_DATABASE_URL = os.environ.get("DATABASE_URL", "")
if _BASE_DATABASE_URL:
    _assert_safe_to_wipe(_BASE_DATABASE_URL)
    # AND NOT INSIDE THE LIVE INSTALL'S SERVER (BOSSAPP-1152). db_guard accepts any name with
    # "test"/"ci"/"tmp" in it; on the install's server (its loopback BOSS_POSTGRES_PORT, or
    # BOSS_DATABASE_URL) only boss_test*/boss_scratch* is allowed, so e.g. localhost:5432/ci_x is
    # refused here. The separate test Postgres is `db-test`; the refusal says how to start it.
    guard_test_url(variable="DATABASE_URL")
    _TEST_SCHEMA = confine_to_private_schema(_BASE_DATABASE_URL)
else:
    _TEST_SCHEMA = None


def pytest_sessionstart(session):
    """Storage hygiene first (BOSSAPP-1162): drop stamped throwaways past their TTL — never an
    unstamped name — and warn when the server's lock table is too small for a schema this size,
    the failure that left 146 schemas behind. Best effort; a line each when there is news."""
    if _TEST_SCHEMA is None:
        return
    for line in session_start(_BASE_DATABASE_URL):
        print(line)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from apps.api.app.bootstrap import seed
from apps.api.app.config import get_settings
from apps.api.app.main import app
from apps.api.app import main as api_main
from apps.api.app.services.entitlements import EntitlementBrokerService
from apps.api.app.services.agent_studio import AgentStudioService
from apps.api.app.services.event_dispatch import invalidate_subscription_cache
from apps.api.app.services.members import MemberDirectoryService
from apps.api.app.services.skill_registry import seed_system_skills
from apps.api.app.services.specpack import SpecPackService
from apps.api.app.services.toolchain_registry import ToolchainRegistryService

# Keep the test app on the Community route surface during import and seeding.
# A project made in a test is seeded whole in the request (no worker runs the `project.seed`
# job here); test_creating_a_project_is_fast.py asks for the background split itself.
os.environ.setdefault("BOSS_PROJECT_SEED_IN_BACKGROUND", "0")
os.environ["BOSS_EDITION"] = "community"
get_settings.cache_clear()
api_main.settings.boss_edition = "community"

# The identity admin router starts the shadow-report flusher unless PYTEST_CURRENT_TEST is set,
# and it is not while conftest imports the app: a 60 s background thread then wrote audit events
# and policy.extra behind every test (the h2 claim deadlock flake). Tests flush explicitly.
from boss_engine.identity import shadow_report as _shadow_report  # noqa: E402

_shadow_report.stop_flusher()


@pytest.fixture(scope="session")
def database_url() -> str:
    # Already guarded and confined at import time; returned here for the fixtures that want it.
    return os.environ["DATABASE_URL"]


@pytest.fixture(scope="session")
def engine(database_url: str):
    """An engine on the schema this run owns. Confinement already happened at import time."""
    eng = create_engine(database_url, future=True)
    if _TEST_SCHEMA:
        from boss_engine.db import ensure_schema

        ensure_schema(eng)
    return eng


@pytest.fixture(scope="session", autouse=True)
def seeded_database(engine):
    get_settings.cache_clear()
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        pytest.skip("Postgres is not available for API tests.")
    seed()
    # A non-default, non-boss-platform project for tests that exercise behavior across project
    # boundaries (e.g. the wake tick fix, which must sweep every live project, not just the
    # worker's own default one). Mirrors apps/api/tests/infra_seed.py's `_ensure_project`.
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO orgs (id, name) VALUES ('org_northpeak_bank_b', 'Northpeak Bank B') "
            "ON CONFLICT DO NOTHING"))
        connection.execute(text(
            "INSERT INTO workspaces (id, org_id, name) VALUES "
            "('ws_northpeak_bank_b', 'org_northpeak_bank_b', 'Northpeak Bank B') "
            "ON CONFLICT DO NOTHING"))
        connection.execute(text(
            "INSERT INTO projects (id, workspace_id, name, slug) VALUES "
            "('northpeak-bank-b', 'ws_northpeak_bank_b', 'Northpeak Bank B', 'northpeak-bank-b') "
            "ON CONFLICT DO NOTHING"))
    yield


@pytest.fixture(autouse=True)
def clean_tables(engine):
    settings = get_settings()
    entitlements = EntitlementBrokerService(settings)
    members = MemberDirectoryService(settings)
    specpack = SpecPackService(settings)
    with engine.begin() as connection:
        # The decision ledger is append-only by trigger; a reset says it is purging, as a
        # retention job would (services/ambient/ledger.py).
        connection.execute(text("SET LOCAL boss.ledger_purge = 'on'"))
        # Delete only tables inside this run's confined schema, in child-to-parent order.
        # Missing tables in partial Community schemas are skipped.
        for tbl in [
            "api_idempotency_keys",
            # What a step's recovery agent recorded for BOSS's developers (step_recovery).
            "boss_recommendations",
            # Run scorecards, experiments, person feedback, Improve BOSS (client and collector).
            "run_scorecards",
            # The model router: its policy, its route records and OpenRouter's catalogue.
            "model_routes",
            "model_routing_policies",
            "subscription_accounts",
            "provider_model_catalog",
            "experiment_assignments",
            "experiments",
            # AP-P3: deployments, triggers, bots, the system-services registry.
            "agent_trigger_fires",
            "agent_triggers",
            "agent_deployment_history",
            "agent_deployments",
            "system_services",
            # AP-P4: run traces and the evaluation loop's data.
            "dataset_experiment_results",
            "dataset_experiments",
            "dataset_examples",
            "datasets",
            "feedback",
            "online_evaluator_weeks",
            "trace_payloads",
            "trace_spans",
            "person_feedback",
            "person_prompt_state",
            "telemetry_sends",
            "telemetry_batches",
            "tm_heartbeats",
            "tm_batches",
            "tm_shares",
            "tm_rollups",
            "tm_installs",
            # The one agent model's grant and the seed's memory of operator removals: a removal
            # recorded by one test must not stop the next test's seed from granting.
            "role_mcp_servers",
            "seed_exclusions",
            # Which Agency template each agent is (BOSSAPP-1564): one test's link or unlink
            # must not decide the next test's mapping.
            "agent_template_links",
            # The plan's reporting lines: one test's plan leaked into the next test's tree.
            "org_assignments",
            "metatron_watch_ticks",
            "metatron_memories",
            "metatron_goals",
            "focused_agent_ticks",
            "focused_agents",
            "agent_process_steps",
            "agent_process_runs",
            "agent_process_templates",
            "agent_group_member_runs",
            "agent_key_leases",
            "agent_key_grants",
            "agent_key_entries",
            "oncall_pages",
            "oncall_policies",
            "oncall_schedules",
            "sre_runbook_approvals_used",
            "sre_runbook_runs",
            "sre_runbooks",
            "release_board_items",
            "release_plans",
            "wp_dependencies",
            "wp_roadmap_items",
            "wp_modules",
            "wp_cycles",
            "wp_initiatives",
            "kg_eval_snapshots",
            "worker_autoscaling_history",
            "worker_autoscaling_policies",
            "token_budget_policies",
            "preview_sandboxes",
            "agent_group_runs",
            "agent_group_versions",
            "agent_group_specs",
            "capability_resolutions",
            "integration_connections",
            "integration_definitions",
            "verification_runs",
            "verification_policies",
            "ownership_transitions",
            "surface_ownerships",
            "claim_verifications",
            "assurance_evidence",
            "assurance_claims",
            "assurance_policy_snapshots",
            "assurance_cases",
            "closed_question_matches",
            "settled_conclusions",
            "regression_signals",
            "ground_truth_observations",
            "ground_truth_metric_definitions",
            "delivery_presence_events",
            "delivery_status_channels",
            "delivery_bot_identities",
            # AI SRE reliability pipeline + knowledge graph + learning loop (child → parent)
            "sre_postmortems",
            "incident_evidence",
            "reliability_policies",
            # Autonomous agents (services/ambient): the board, the ledger's decision detail
            # (1:1 with its act), signals and the autonomy/envelope settings.
            "work_item_messages",
            "work_item_links",
            "agent_act_decisions",
            "signals",
            "signal_adapter_cursors",
            "ambient_autonomy",
            "ambient_autonomy_changes",
            "ambient_settings",
            # Agent World: the signed-work ledger (self-referencing, no FK out; one DELETE).
            "agent_acts",
            "llm_calls",
            "remediations",
            "anomaly_signals",
            "incidents",
            "telemetry_sources",
            "learning_examples",
            "kg_embeddings",
            "kg_edges",
            "kg_nodes",
            "workflow_compensation_runs",
            "workflow_migrations",
            "workflow_step_runs",
            "workflow_runs",
            "workflow_mappings",
            # A version's provenance (BOSSAPP-1572) cascades from it; deleted first all the same.
            "workflow_version_provenance",
            "workflow_versions",
            # A designed workflow's draft row (BOSSAPP-1571) holds an FK onto its definition.
            "workflow_design_drafts",
            "workflow_definitions",
            "a2a_acknowledgements",
            "a2a_transport_attempts",
            "a2a_deliveries",
            "a2a_outbox",
            "a2a_envelopes",
            "a2a_subscriptions",
            "a2a_channels",
            "panel_dissent",
            "panel_findings",
            "agent_studio_runs",
            "panel_runs",
            "panel_version_members",
            "panel_versions",
            "panel_definitions",
            "agent_test_runs",
            "agent_versions",
            "agent_definitions",
            "agent_chat_turns",
            "agent_messages",
            "agent_threads",
            "cloud_worker_enrollments",
            "license_entitlements",
            "terraform_exports",
            "deployment_promotions",
            "deployment_rollouts",
            "resource_receipts",
            "provider_slo_evaluations",
            "provider_slo_definitions",
            "provider_usage_events",
            "worker_instances",
            "scale_plans",
            "worker_pools",
            # Health samples hold an FK onto deployment_targets and were missing from this
            # list, so a single test that observed a target left rows that made the
            # `deployment_targets` delete below fail — poisoning every subsequent test in the
            # session with a ForeignKeyViolation.
            "deployment_health_samples",
            # Stack deployments reference targets, hosts, changesets and decisions.
            "stack_deployments",
            "deployment_runs",
            "changeset_operations",
            "changesets",
            "deployment_environment_policies",
            "cost_anomalies",
            "cost_events",
            "commitments",
            "drift_reports",
            "provider_health",
            "reconciliation_runs",
            "resource_topology_edges",
            "external_resources",
            "deployment_targets",
            "billing_accounts",
            "capabilities",
            "provider_accounts",
            "github_repository_ref_states",
            "github_repository_observations",
            "github_reconciliation_runs",
            "github_reconciliation_signals",
            "github_merge_authorizations",
            "github_resolution_plans",
            "github_conflict_sets",
            "github_code_sync_runs",
            "github_branch_leases",
            "github_branch_snapshots",
            "github_branch_policies",
            # Multi-repo apps: change sets and their PRs/checks, run grants, components, layouts
            # and the org registry (before the bindings their components point at).
            "cross_repo_checks",
            "change_set_prs",
            "repo_change_sets",
            "repo_run_grants",
            "app_components",
            "repo_layouts",
            "github_repos",
            "github_repository_bindings",
            "github_connections",
            "model_gateway_invocations",
            "model_gateway_leases",
            # Hosts reference their key via secret_refs, so they must go first. Added with the
            # deployment-fleet work and never listed here, which is the same omission as
            # deployment_health_samples above.
            "server_setups",
            "app_watches",
            "deployment_hosts",
            "secret_material",
            "secret_refs",
            "resource_policies",
            "capacity_receipts",
            "entitlement_sources",
            # The org's models (org_models) and embedding slot: one test's org choice must not
            # become every later test's.
            "org_settings",
            "skill_invocations",
            "cost_receipts",
            "session_budget_holds",
            "budget_reservations",
            "budget_allocations",
            "health_snapshots",
            "chaos_runs",
            "commitment_reconciliations",
            "canary_runs",
            "eval_runs",
            "project_skills",
            "toolchain_candidates",
            "toolchain_import_runs",
            "toolchain_sources",
            "quality_gates",
            "feedback_messages",
            "feedback_threads",
            "app_previews",
            "improvement_trials",
            "improvement_programs",
            "qa_benchmark_evaluations",
            "code_task_runs",
            "meeting_runs",
            "ack_state",
            "inbox_messages",
            "outbox_messages",
            "self_improvement_proposals",
            "role_reviews",
            "autonomy_changes",
            "agent_module_install_records",
            "agent_module_installs",
            "break_glass_grants",
            "project_members",
            "org_members",
            "infra_resources",
            "infra_platform_resources",
            "infra_plans",
            "feature_catalog",
            "event_subscriptions",
            "inbound_webhooks",
            "webhook_deliveries",
            "webhook_endpoints",
            "receipts",
            "deadletter_remediations",
            "deadletters",
            "routing_logs",
            "meetings",
            "plans",
            "policy_records",
            "departments",
            "artifacts",
            "decisions",
            "jobs",
            "work_tracker_bindings",
            "work_tracker_providers",
            "resource_allocations",
            "resource_quotas",
            "work_items",
            "tasks",
        ]:
            if connection.execute(
                text("SELECT to_regclass(:table_name)"), {"table_name": tbl}
            ).scalar_one() is not None:
                connection.execute(text(f"DELETE FROM {tbl}"))
        specpack.install_pack(
            connection,
            settings.default_project_id,
            settings.core_pack_id,
            "test-reset",
        )
        specpack.install_default_agent_modules(
            connection,
            settings.default_project_id,
            "test-reset",
        )
        entitlements.seed_default_sources(
            connection,
            settings.default_project_id,
            "test-reset",
        )
        seed_system_skills(
            connection,
            settings.default_project_id,
            entitlements.list_skills(),
            "test-reset",
        )
        ToolchainRegistryService(settings).seed_sources(
            connection,
            settings.default_project_id,
            "test-reset",
        )
        members.seed_default_members(
            connection,
            settings.default_project_id,
            "test-reset",
        )
        AgentStudioService(settings).seed_catalog(
            connection,
            settings.default_project_id,
            "test-reset",
        )
        from apps.api.app.services.work_orchestration import WorkOrchestrationService

        WorkOrchestrationService(settings).seed_defaults(
            connection,
            settings.default_project_id,
            "test-reset",
        )
        connection.execute(
            text(
                """
                UPDATE roles
                SET trust_score = 50,
                    successful_runs = 0,
                    policy_violation_count = 0,
                    duplicate_effect_attempt_count = 0,
                    hidden_failure_count = 0,
                    low_quality_output_count = 0,
                    scope_violation_count = 0,
                    last_reviewed_at = NULL,
                    last_violation_at = NULL
                WHERE project_id = :project_id
                """
            ),
            {"project_id": settings.default_project_id},
        )
        connection.execute(
            text(
                """
                UPDATE budget_policies
                SET daily_cap_usd_micros = :daily_cap,
                    monthly_cap_usd_micros = :monthly_cap,
                    burst_cap_usd_micros_per_min = :burst_cap,
                    max_concurrent_jobs = 3,
                    max_workers_total = 2,
                    allowed_model_tiers = '["gpt-5.2-codex"]'::jsonb,
                    soft_cap_pct = 0.70,
                    auto_lite_mode_pct = 0.85,
                    freeze_provisioning_pct = 0.90,
                    freeze_tier2_pct = 0.95
                WHERE scope_type = 'project' AND scope_id = :project_id
                """
            ),
            {
                "project_id": settings.default_project_id,
                "daily_cap": settings.daily_cap_usd_micros,
                "monthly_cap": settings.monthly_cap_usd_micros,
                # Keep the general matrix independent from the production burst
                # limiter. Tests that exercise burst denial set their own cap.
                "burst_cap": 100_000_000,
            },
        )
        try:
            connection.execute(text("DELETE FROM events"))
        except Exception:
            pass
    invalidate_subscription_cache()
    # Ensure rate limiter (P2 high-cost) uses generous limit + cleared for normal tests.
    # Specific rate limit test will override to low value temporarily.
    api_main.configure_rate_limiter_for_testing(1000)
    api_main.reset_rate_limiter_hits()
    yield


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _no_real_cli_model_catalog(monkeypatch):
    """Stand in for what each coding CLI reports about its models; never run the real ones.

    The settings API asks each CLI which models the signed-in account has. On a machine with
    a signed-in Codex or Claude the tests would otherwise see that account. Test data only.
    """
    from boss_engine.services import cli_harness

    reported = {"claude_code": ("opus", "sonnet", "fable", "haiku"),
                "codex": ("gpt-5.2-codex", "o3")}
    monkeypatch.setattr(cli_harness, "_read_model_catalog",
                        lambda spec: reported.get(spec.name, ()))
    monkeypatch.setattr(cli_harness, "_catalog_cache", {})


@pytest.fixture(autouse=True)
def _no_real_recovery_model(monkeypatch):
    """A failed step's recovery agent (step_recovery) never calls a real model in a test. It gets
    a SCRIPTED model that answers with BOSS's own triage (handed to it as `boss_triage`), so the
    runner's executors are exercised as a model would drive them. With no model at all the agent
    does nothing and asks a person — a test about that makes `routed_adapter` raise."""
    import json

    from boss_engine.services import step_recovery

    class _TriageFollowingModel:
        def create_chat_completion(self, messages, tools=None, **_k):
            body = str(messages[1]["content"])
            at = body.index('"boss_triage":') + len('"boss_triage":')
            triage, _ = json.JSONDecoder().raw_decode(body[at:].lstrip())
            choice = {k: v for k, v in triage.items() if k != "suggests"}
            choice.update({"action": triage.get("suggests"), "confidence": 0.9})
            return {"content": json.dumps(choice, default=str)}, {"model": "scripted-triage"}

    def scripted(*_a, **_k):
        model = _TriageFollowingModel()
        return model, model

    monkeypatch.setattr(step_recovery, "routed_adapter", scripted)


@pytest.fixture(autouse=True)
def _fresh_model_router():
    """The model router caches snapshots and classifications per process; a test's project
    must not inherit another test's mode or policy (docs/product/MODEL_ROUTER.md)."""
    from boss_engine.services.model_router import store
    from boss_engine.services.model_router.classifier import CLASSIFIER

    from boss_engine.services.model_router import accounts, breaker

    store.invalidate()
    CLASSIFIER.clear()
    accounts.reset_caches()
    breaker.reset()
    yield
    store.invalidate()
    accounts.reset_caches()
    breaker.reset()


#: Test modules that still hand raw (untagged) placeholder tokens to GitHub senders. A RATCHET:
#: the list only shrinks (test_the_untagged_token_ratchet_only_shrinks). Every other test runs in
#: strict mode, where an untagged GitHub credential reaching a send point is a hard error
#: (identity/github_urls.UntaggedGitHubCredential, BOSSAPP-1286): a source that forgot to tag
#: fails a test, never a customer.
UNTAGGED_TOKEN_LEGACY_FILE = "_untagged_token_legacy.txt"


def _untagged_legacy(here) -> set[str]:
    from pathlib import Path

    path = Path(here).with_name(UNTAGGED_TOKEN_LEGACY_FILE)
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")}


@pytest.fixture(autouse=True)
def _github_credentials_strict(request, monkeypatch):
    from pathlib import Path

    if Path(str(request.node.fspath)).name not in _untagged_legacy(__file__):
        monkeypatch.setenv("BOSS_GITHUB_CREDENTIALS_STRICT", "1")


@pytest.fixture(autouse=True)
def _fresh_github_token_reuse():
    """A control-plane token minted against one test's fake GitHub is never handed to the next
    test's (github_setup reuses an unscoped token per repository for half its life)."""
    from boss_engine.identity import github_setup

    github_setup.forget_reusable_tokens()
    yield
    github_setup.forget_reusable_tokens()


@pytest.fixture(autouse=True)
def _fresh_command_center_read_cache():
    """The Command Center read keeps step outputs and specs per row version; a test that
    rebuilds rows under the same ids starts from nothing."""
    from boss_engine.services import command_center

    command_center.forget_read_cache()
    yield


@pytest.fixture(autouse=True)
def _loopback_test_servers_allowed(monkeypatch):
    """THE SSRF GUARD (services/outbound_guard.py, audit C-03) refuses loopback MCP servers unless
    an operator allowed them. The suites run their fake servers on 127.0.0.1, so loopback (only)
    is allowed here, EXPLICITLY; the guard's own tests turn it back off."""
    from boss_engine.services import outbound_guard

    monkeypatch.setattr(outbound_guard, "TEST_LOOPBACK_ALLOWED", True)
