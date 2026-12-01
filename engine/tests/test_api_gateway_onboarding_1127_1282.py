"""Comprehensive deterministic tests for BOSSAPP-1127 & BOSSAPP-1282.

Covers:
  1. Pack artifacts:
     - `rules/api-guidelines.yaml` loads all 20 explicit non-engineer-readable rules cleanly.
     - `schemas/tenant-config.schema.json` is a valid strict Draft 2020-12 JSON Schema.
     - `packages/specpack/workflows/api_gateway_onboarding.yaml` passes `workflows.normalise_workflow_spec`
       with 0 problems and contains no customer-branded strings.
  2. Deterministic validator & idempotent auto-fixer:
     - Rejects bad tenant YAML with exact rule IDs (missing auth, HTTP upstream, JWKS fail-open,
       raw PII logging, missing rate limit, etc.).
     - Autofix round-trip produces a valid schema-conforming config with 0 errors and a minimal diff.
     - Second autofix pass is strictly idempotent (`changed=False`, identical YAML bytes, empty diff).
     - Human-only security rules (`no-inlined-secrets`, `no-sensitive-paths-exposed`) are never
       silently fabricated or deleted.
  3. End-to-end governed onboarding pipeline:
     - Bad config GitHub event -> local validation -> rejection comment + minimal fix PR + Receipt.
     - Valid config GitHub event -> BudgetReservation -> staging ChangeSet + staging Receipt ->
       contract / JWKS fail-closed / PII redaction checks -> SINGLE production approval card
       (never double-asking!) -> human approval -> promoted ChangeSet (same bundle_sha256) with
       canonical `Receipt` (`dedupe_key`) and full audit event trail.
     - Duplicate GitHub event delivery & duplicate approval replay produce 0 duplicate deploys.
     - Failed staging check automatically rolls back staging with rollback ChangeSet & Receipt.
     - Agent/non-human actor is refused from approving production promotion.
  4. Guided Preview Readiness Evaluator (BOSSAPP-1282):
     - 4-day all-green J1-J9 streak -> `blocked` (`golden_journey_streak_short`).
     - 5-consecutive-day all-green J1-J9 streak -> `ready` with 0 blockers.
     - Regressing bug count per real run -> `blocked` (`bug_trend_regressing`) even with 5-day streak.
     - Cohort bounds (10-20 developers) and governance prerequisites enforced.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import jsonschema
import pytest

from boss_engine.services import api_gateway_onboarding as ago
from boss_engine.services import workflows
from boss_engine.services.golden_journeys import definitions as gj_defs
from boss_engine.services.private_infra import findings

TODAY = date(2026, 12, 1)

BAD_TENANT_YAML = """\
tenant: Lumen_Pay
owner: "Lumen Pay Platform Team"
contact: "platform@lumenpay.example"
tier: standard
data_classification: pii
logging:
  redact_pii: false
  log_raw_pii: true
routes:
  - path: /v1/payments
    description: "List merchant payments."
    methods: ["GET"]
    upstream: payments-core
  - path: /v1/payouts
    description: "Create merchant payouts."
    methods: ["POST"]
    upstream: payments-core
    auth:
      type: jwt
      issuer: "https://auth.lumenpay.example"
      audience: "northgate"
      scopes: ["payouts.write"]
      jwks_url: "http://auth.lumenpay.example/.well-known/jwks.json"
      jwks_fail_mode: open
    rate_limit:
      rps: 20
      burst: 40
    max_body_bytes: 524288
upstreams:
  payments-core:
    url: "http://payments-core.internal.example"
    timeout_ms: 2000
    health_check_path: /readyz
"""

VALID_TENANT_YAML = """\
schema_version: "1.0"
tenant: lumen-pay
owner: "Lumen Pay Platform Team"
contact: "platform@lumenpay.example"
tier: standard
data_classification: pii
pii_fields:
  - customer_email
  - card_last4
rate_limit:
  rps: 200
  burst: 400
logging:
  redact_pii: true
  log_raw_pii: false
  level: info
tls:
  min_version: "1.3"
  verify_cert: true
routes:
  - path: /v1/payments
    description: "List recent merchant payments."
    methods: ["GET"]
    upstream: payments-core
    max_body_bytes: 1048576
    rate_limit:
      rps: 50
      burst: 100
    auth:
      type: jwt
      issuer: "https://auth.lumenpay.example"
      audience: "northgate"
      scopes: ["payments.read"]
      jwks_url: "https://auth.lumenpay.example/.well-known/jwks.json"
      jwks_fail_mode: closed
    cors:
      allow_origins: ["https://dashboard.lumenpay.example"]
      allow_credentials: true
upstreams:
  payments-core:
    url: "https://payments-core.internal.example"
    timeout_ms: 2500
    health_check_path: /readyz
    tls:
      min_version: "1.2"
      verify_cert: true
"""


def _j1_j9_day(
    day: date,
    *,
    host: str = "laptop",
    red: tuple[str, ...] = (),
    mode: str = "real",
    source: str = "run",
) -> list[dict]:
    return [
        {
            "host": host,
            "day": day,
            "journey_id": jid,
            "status": "red" if jid in red else "green",
            "mode": mode,
            "source": source,
        }
        for jid in gj_defs.CORE_JOURNEY_IDS
    ]


# ── 1. Pack artifacts: 20 rules, strict JSON Schema, workflow spec, neutrality ───────────────

def test_guidelines_load_all_20_rules_with_required_fields():
    guide = ago.load_guidelines()
    rules = guide["rules"]
    assert guide["gateway"] == "Northgate API Gateway"
    assert len(rules) == 20
    codes = [r["code"] for r in rules]
    assert codes == [f"NG-{i:03d}" for i in range(1, 21)]
    expected_core_rules = {
        "auth-policy-required",
        "upstream-https-required",
        "jwks-fail-closed-required",
        "pii-redaction-required",
        "route-rate-limit-required",
        "no-inlined-secrets",
        "cors-no-wildcard-credentials",
        "no-sensitive-paths-exposed",
        "tls-min-version-1-2",
        "tenant-rate-limit-required",
    }
    assert expected_core_rules <= set(guide["rules_by_id"])


def test_tenant_schema_is_valid_strict_json_schema():
    schema = ago.load_tenant_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["additionalProperties"] is False
    assert schema["$defs"]["route"]["additionalProperties"] is False
    assert schema["$defs"]["upstream"]["additionalProperties"] is False
    assert schema["$defs"]["authPolicy"]["properties"]["jwks_fail_mode"]["const"] == "closed"
    assert schema["$defs"]["loggingPolicy"]["properties"]["log_raw_pii"]["const"] is False
    assert schema["$defs"]["loggingPolicy"]["properties"]["redact_pii"]["const"] is True


def test_workflow_spec_passes_normalise_workflow_spec_with_zero_problems():
    spec = ago.load_workflow_spec()
    assert spec["id"] == "api_gateway_onboarding"
    assert spec["entry_step"] == "validate_and_fix"
    normalised, problems = workflows.normalise_workflow_spec(spec)
    assert problems == [], f"Unexpected workflow validation problems: {problems}"
    by_id = {s["id"]: s for s in normalised["steps"]}
    assert by_id["deploy_staging"]["binding"]["capability"] == "config_deploy"
    assert by_id["staging_contract_checks"]["binding"]["capability"] == "contract_test"
    assert by_id["staging_contract_checks"]["on_error"] == "rollback_staging"
    assert by_id["promote_production"]["binding"]["capability"] == "promote_config"
    assert by_id["promote_production"]["approval"]["mode"] == "manual"


def test_product_artifacts_contain_no_customer_branding():
    repo_root = Path(__file__).resolve().parents[2]
    product_files = [
        ago.PACK_ROOT / "pack.yaml",
        ago.GUIDELINES_PATH,
        ago.SCHEMA_PATH,
        ago.WORKFLOW_PATH,
        repo_root / "engine" / "boss_engine" / "services" / "api_gateway_onboarding.py",
        repo_root / "docs" / "enterprise" / "GUIDED_PREVIEW_API_ONBOARDING.md",
    ]
    for fpath in product_files:
        text = fpath.read_text(encoding="utf-8")
        # The customer names live only as hashes (services/private_infra), never spelled here.
        assert "a customer name" not in findings(text), f"Customer branding found in {fpath}"


# ── 2. Validator & Idempotent Auto-Fixer ───────────────────────────────────────────────────

def test_bad_tenant_yaml_rejected_with_exact_rule_ids_and_autofix_roundtrip_is_valid_and_idempotent():
    before = ago.validate_tenant_config(BAD_TENANT_YAML, path="tenants/lumen-pay.yaml")
    assert before["valid"] is False
    assert before["rules_evaluated"] == 20
    assert before["error_count"] >= 5

    # Must report exact rule IDs for all five core security violations:
    # missing auth, HTTP upstream, JWKS fail-open, raw PII logging, missing rate limit.
    error_ids = set(before["error_rule_ids"])
    assert {
        "auth-policy-required",
        "upstream-https-required",
        "jwks-fail-closed-required",
        "pii-redaction-required",
        "route-rate-limit-required",
    } <= error_ids, error_ids
    for v in before["violations"]:
        assert v["rule_id"] and v["code"] and v["why"] and v["fix"]
        assert isinstance(v["line"], int) and v["line"] >= 1

    # Autofix round-trip produces a completely valid config with 0 errors.
    fix1 = ago.autofix_tenant_config(BAD_TENANT_YAML, path="tenants/lumen-pay.yaml")
    assert fix1["changed"] is True
    assert fix1["diff"].startswith("--- a/tenants/lumen-pay.yaml\n+++ b/tenants/lumen-pay.yaml\n")
    assert fix1["after_validation"]["valid"] is True, fix1["after_validation"]
    assert fix1["after_validation"]["error_count"] == 0
    assert fix1["after_validation"]["schema_errors"] == []
    assert fix1["pr_payload"]["branch"].startswith("boss/fix-lumen-pay-")
    assert fix1["pr_payload"]["remaining_error_count"] == 0

    # Round-trip idempotency: running autofix again makes zero changes and preserves exact bytes.
    fix2 = ago.autofix_tenant_config(fix1["fixed_yaml"], path="tenants/lumen-pay.yaml")
    assert fix2["changed"] is False
    assert fix2["diff"] == ""
    assert fix2["fixed_yaml"] == fix1["fixed_yaml"]
    assert fix2["after_validation"]["valid"] is True
    assert fix2["after_validation"]["error_count"] == 0


def test_human_reserved_security_rules_stay_open_after_autofix():
    yaml_with_secret_and_admin = """\
tenant: orbit-pay
owner: "Orbit Team"
contact: "ops@orbit.example"
rate_limit:
  rps: 100
  burst: 200
logging:
  redact_pii: true
  log_raw_pii: false
routes:
  - path: /v1/admin/tokens
    description: "Exposed admin route."
    methods: ["GET"]
    upstream: core
    max_body_bytes: 1048576
    rate_limit:
      rps: 10
      burst: 20
    auth:
      type: jwt
      issuer: "https://auth.orbit.example"
      jwks_url: "https://auth.orbit.example/.well-known/jwks.json"
      jwks_fail_mode: closed
      api_key: "sk_live_never_auto_fix_this_0001"
upstreams:
  core:
    url: "https://core.orbit.example"
    timeout_ms: 2000
    health_check_path: /readyz
"""
    res = ago.autofix_tenant_config(yaml_with_secret_and_admin, path="tenants/orbit-pay.yaml")
    remaining_ids = set(res["after_validation"]["error_rule_ids"])
    assert "no-inlined-secrets" in remaining_ids
    assert "no-sensitive-paths-exposed" in remaining_ids
    assert res["after_validation"]["valid"] is False
    assert "Requires human action" in res["pr_payload"]["body"]


# ── 3. End-to-End Governed Onboarding Pipeline ─────────────────────────────────────────────

def test_pipeline_rejects_bad_config_with_fix_pr_and_receipt():
    store = ago.OnboardingPipelineStore()
    out = ago.run_onboarding_pipeline(
        {
            "event_id": "evt_gh_bad_1",
            "repository": "northgate/tenants",
            "pr_number": 42,
            "commit_sha": "bad0001",
            "target_path": "tenants/lumen-pay.yaml",
            "tenant_yaml": BAD_TENANT_YAML,
            "actor": "github-intake",
        },
        store=store,
    )
    assert out["status"] == "rejected"
    assert out["staging_deploy"] is None
    assert out["approval_card"] is None
    assert out["pending_approvals_count"] == 0
    assert "auth-policy-required" in out["validation"]["error_rule_ids"]
    assert "REJECTED" in out["rejection_comment"]
    assert out["fix_pr"] is not None
    assert out["fix_pr"]["remaining_error_count"] == 0
    assert len(out["receipts"]) == 1
    assert out["receipts"][0]["dedupe_key"].startswith("receipt:reject:")
    event_types = [e["event_type"] for e in store.audit_events]
    assert "onboarding.validated" in event_types
    assert "onboarding.rejected" in event_types
    assert "onboarding.fix_pr.proposed" in event_types


def test_pipeline_valid_config_staging_checks_single_approval_promotion_and_dedupe():
    store = ago.OnboardingPipelineStore()
    good_event = {
        "event_id": "evt_gh_good_1",
        "repository": "northgate/tenants",
        "pr_number": 43,
        "commit_sha": "good0001",
        "target_path": "tenants/lumen-pay.yaml",
        "tenant_yaml": VALID_TENANT_YAML,
        "actor": "github-intake",
    }

    # 1. Valid config -> staging deploy + contract/JWKS-fail-closed/PII checks -> SINGLE approval card.
    staged = ago.run_onboarding_pipeline(good_event, store=store, budget_cents=25)
    assert staged["status"] == "awaiting_production_approval"
    assert staged["validation"]["valid"] is True
    assert staged["reservation"]["status"] == "reserved"
    assert staged["staging_deploy"]["status"] == "applied"
    assert staged["staging_deploy"]["rollback_plan"]
    assert staged["staging_checks"]["passed"] is True
    assert staged["staging_checks"]["contract_passed"] is True
    assert staged["staging_checks"]["jwks_fail_closed_passed"] is True
    assert staged["staging_checks"]["pii_redaction_passed"] is True
    assert staged["pending_approvals_count"] == 1
    assert len(store.staging_deploys) == 1
    assert len(store.production_deploys) == 0

    card = staged["approval_card"]
    assert card["environment"] == "production"
    assert card["approval_count_required"] == 1
    assert card["bundle_sha256"] == staged["staging_deploy"]["bundle_sha256"]

    # 2. Duplicate GitHub event delivery produces 0 duplicate deploys and 0 extra approval cards.
    dup = ago.run_onboarding_pipeline(
        {**good_event, "event_id": "evt_gh_good_1_retry"},
        store=store,
    )
    assert dup["deduplicated"] is True
    assert dup["duplicate_deploys"] == 0
    assert len(store.staging_deploys) == 1
    assert dup["pending_approvals_count"] == 1

    # 3. Non-human actor cannot approve production.
    with pytest.raises(PermissionError, match="human approver"):
        ago.approve_production_promotion(
            store,
            decision_id=card["decision_id"],
            approver="agent:release-bot",
            approved=True,
        )
    assert len(store.production_deploys) == 0

    # 4. Human approves ONCE -> production ChangeSet applied with canonical Receipt dedupe_key.
    promoted = ago.approve_production_promotion(
        store,
        decision_id=card["decision_id"],
        approver="jane.operator@northgate.example",
        approved=True,
    )
    assert promoted["status"] == "promoted"
    assert promoted["already_promoted"] is False
    assert promoted["pending_approvals_count"] == 0, "Must never double-ask for production approval"
    assert promoted["changeset"]["status"] == "applied"
    assert promoted["changeset"]["bundle_sha256"] == staged["staging_deploy"]["bundle_sha256"]
    assert promoted["receipt"]["dedupe_key"] == f"receipt:production:lumen-pay:{staged['bundle_sha256']}"
    assert store.reservations[staged["reservation"]["reservation_id"]]["status"] == "consumed"
    assert len(store.production_deploys) == 1

    # 5. Replaying approval or original event produces 0 duplicate production deploys.
    replay_approval = ago.approve_production_promotion(
        store,
        decision_id=card["decision_id"],
        approver="jane.operator@northgate.example",
        approved=True,
    )
    assert replay_approval["already_promoted"] is True
    assert replay_approval["duplicate_deploys"] == 0
    assert replay_approval["receipt"]["receipt_id"] == promoted["receipt"]["receipt_id"]
    assert len(store.production_deploys) == 1

    event_types = [e["event_type"] for e in store.audit_events]
    for expected_evt in (
        "onboarding.validated",
        "onboarding.staging.deployed",
        "onboarding.staging.verified",
        "onboarding.production.approval_requested",
        "onboarding.production.promoted",
    ):
        assert expected_evt in event_types


def test_pipeline_rolls_back_staging_when_jwks_or_contract_check_fails():
    store = ago.OnboardingPipelineStore()

    def failing_checker(_cfg):
        return {
            "passed": False,
            "total": 3,
            "passed_count": 2,
            "failed_count": 1,
            "contract_passed": True,
            "jwks_fail_closed_passed": False,
            "pii_redaction_passed": True,
            "cases": [{"suite": "jwks_fail_closed", "name": "jwks_outage", "passed": False}],
        }

    out = ago.run_onboarding_pipeline(
        {
            "event_id": "evt_gh_fail_stage",
            "repository": "northgate/tenants",
            "pr_number": 44,
            "commit_sha": "failstage01",
            "target_path": "tenants/lumen-pay.yaml",
            "tenant_yaml": VALID_TENANT_YAML,
            "actor": "github-intake",
        },
        store=store,
        staging_checker=failing_checker,
    )
    assert out["status"] == "rolled_back"
    assert out["staging_deploy"]["status"] == "rolled_back"
    assert out["rollback_changeset"]["status"] == "applied"
    assert out["production_changeset"] is None
    assert out["approval_card"] is None
    assert out["pending_approvals_count"] == 0
    assert any(r["effect_kind"] == "gateway_config_rollback_staging" for r in out["receipts"])
    assert any(e["event_type"] == "onboarding.staging.rolled_back" for e in store.audit_events)


# ── 4. Guided Preview Readiness Evaluator (BOSSAPP-1282) ───────────────────────────────────

def test_guided_preview_readiness_blocked_on_4_day_streak():
    jrows = []
    for offset in range(4):
        jrows.extend(_j1_j9_day(TODAY - timedelta(days=offset), host="laptop"))
    report = ago.evaluate_guided_preview_readiness(
        jrows,
        hosts=["laptop"],
        now=TODAY,
        cohort_size=15,
    )
    assert report["verdict"] == "blocked"
    assert report["ready"] is False
    assert report["streak_days"] == 4
    assert report["required_streak_days"] == 5
    assert "golden_journey_streak_short" in report["blocker_codes"]
    assert "bug_trend_regressing" not in report["blocker_codes"]


def test_guided_preview_readiness_ready_on_5_consecutive_all_green_days():
    jrows = []
    for offset in range(5):
        jrows.extend(_j1_j9_day(TODAY - timedelta(days=offset), host="laptop"))
        jrows.extend(_j1_j9_day(TODAY - timedelta(days=offset), host="boss-1"))

    # Improving / zero bug trend across real runs
    bug_runs = [
        {"day": TODAY - timedelta(days=4), "bugs_found": 2, "runs": 10, "mode": "real"},
        {"day": TODAY - timedelta(days=3), "bugs_found": 1, "runs": 10, "mode": "real"},
        {"day": TODAY - timedelta(days=2), "bugs_found": 0, "runs": 10, "mode": "real"},
        {"day": TODAY - timedelta(days=1), "bugs_found": 0, "runs": 10, "mode": "real"},
        {"day": TODAY, "bugs_found": 0, "runs": 10, "mode": "real"},
    ]
    report = ago.evaluate_guided_preview_readiness(
        jrows,
        bug_runs=bug_runs,
        hosts=["laptop", "boss-1"],
        now=TODAY,
        cohort_size=18,
    )
    assert report["verdict"] == "ready", report["blockers"]
    assert report["ready"] is True
    assert report["streak_days"] == 5
    assert report["blockers"] == []
    assert report["bug_trend"]["direction"] == "improving"
    assert report["golden_journeys"]["freeze_lifted"] is True
    assert report["golden_journeys"]["today_green_count"] == 9


def test_guided_preview_readiness_blocked_when_bug_trend_is_regressing():
    # Even with a 5-day green J1-J9 streak, a regressing bug count per real run must block readiness.
    jrows = []
    for offset in range(5):
        jrows.extend(_j1_j9_day(TODAY - timedelta(days=offset), host="laptop"))

    regressing_bugs = [
        {"day": TODAY - timedelta(days=4), "bugs_found": 0, "runs": 5, "mode": "real"},
        {"day": TODAY - timedelta(days=3), "bugs_found": 0, "runs": 5, "mode": "real"},
        {"day": TODAY - timedelta(days=2), "bugs_found": 1, "runs": 5, "mode": "real"},
        {"day": TODAY - timedelta(days=1), "bugs_found": 2, "runs": 5, "mode": "real"},
        {"day": TODAY, "bugs_found": 4, "runs": 5, "mode": "real"},
    ]
    report = ago.evaluate_guided_preview_readiness(
        jrows,
        bug_runs=regressing_bugs,
        hosts=["laptop"],
        now=TODAY,
        cohort_size=12,
    )
    assert report["verdict"] == "blocked"
    assert report["ready"] is False
    assert report["streak_days"] == 5
    assert report["bug_trend"]["direction"] == "regressing"
    assert report["bug_trend"]["recent_avg"] > report["bug_trend"]["earlier_avg"]
    assert "bug_trend_regressing" in report["blocker_codes"]
    assert "golden_journey_streak_short" not in report["blocker_codes"]


def test_guided_preview_readiness_enforces_cohort_bounds_and_prerequisites():
    jrows = []
    for offset in range(5):
        jrows.extend(_j1_j9_day(TODAY - timedelta(days=offset), host="laptop"))
    report = ago.evaluate_guided_preview_readiness(
        jrows,
        hosts=["laptop"],
        now=TODAY,
        cohort_size=25,
        pilot_checklist_complete=False,
        security_pack_approved=False,
        release_gates_passed=False,
    )
    assert report["verdict"] == "blocked"
    assert {
        "cohort_size_out_of_range",
        "pilot_checklist_incomplete",
        "security_pack_not_approved",
        "release_gates_failed",
    } <= set(report["blocker_codes"])
