"""Cross-Org Isolation Penetration Suite (BOSSAPP-1523).

Proves via a generated multi-principal x multi-plane penetration matrix that a
user, agent, service account, or loopback token in Org A gets 0 leakage into
Org B across all 8 isolation planes:

  1. API & data/project/run queries
  2. Per-org CMK secret encryption/decryption & key rotation (AAD org binding)
  3. Per-org SSO/SCIM IdP bindings
  4. Per-org MCP URL allowlists
  5. Per-org budget/quota walls
  6. Loopback & agent principal token scope enforcement
  7. Cross-org super-admin deny-by-default & audited break-glass
  8. Single-org install idempotent migration + db/schema.sql RLS & balance checks
"""
from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from boss_engine.identity.declarations import Permit, access_of
from boss_engine.identity.permissions_gen import P
from boss_engine.identity.principal import (
    AuthContext,
    AuthMethod,
    Principal,
    PrincipalKind,
    PrincipalStatus,
)
from boss_engine.services.multi_org_isolation import (
    CrossOrgAccessDeniedError,
    CrossOrgDecryptError,
    IdpBindingViolationError,
    LoopbackScopeViolationError,
    McpAllowlistViolationError,
    OrgBudgetExceededError,
    OrgKeyring,
    SuperAdminAuditRequiredError,
    TenantIsolationEngine,
    migrate_single_org_install,
    run_penetration_verification_matrix,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_SQL_PATH = ROOT / "db" / "schema.sql"


def _load_merge_gate_module() -> Any:
    gate_path = ROOT / "scripts" / "boss_merge_gate.py"
    spec = importlib.util.spec_from_file_location("boss_merge_gate_1523", gate_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_seeded_engine() -> TenantIsolationEngine:
    engine = TenantIsolationEngine()
    engine.register_org(
        "org_a",
        daily_budget_ceiling_micros=2_000_000,
        monthly_budget_ceiling_micros=10_000_000,
    )
    engine.register_org(
        "org_b",
        daily_budget_ceiling_micros=2_000_000,
        monthly_budget_ceiling_micros=10_000_000,
    )
    engine.register_project("org_a", "proj_a1", name="Alpha One")
    engine.register_project("org_a", "proj_a2", name="Alpha Two")
    engine.register_project("org_b", "proj_b1", name="Beta One")
    engine.register_project("org_b", "proj_b2", name="Beta Two")
    engine.register_run("org_a", "proj_a1", "run_a1", status="running", payload={"org": "a"})
    engine.register_run("org_b", "proj_b1", "run_b1", status="running", payload={"org": "b"})
    engine.store_secret("org_a", "org_a", "db_password", b"alpha-secret-password")
    engine.store_secret("org_b", "org_b", "db_password", b"beta-secret-password")
    engine.bind_idp(
        "org_a",
        "idp_org_a",
        issuer="https://idp.alpha.example.com",
        protocol="oidc",
        allowed_domains=("alpha.example.com",),
    )
    engine.bind_idp(
        "org_b",
        "idp_org_b",
        issuer="https://idp.beta.example.com",
        protocol="oidc",
        allowed_domains=("beta.example.com",),
    )
    engine.set_mcp_allowlist("org_a", ["https://mcp.alpha.internal/*"], mode="enforce")
    engine.set_mcp_allowlist("org_b", ["https://mcp.beta.internal/*"], mode="enforce")
    return engine


# ---------------------------------------------------------------------------
# Generated Cross-Org Penetration Matrix (Principal x Plane)
# ---------------------------------------------------------------------------

PRINCIPAL_ACTORS = (
    ("usr_alpha_ceo", "user"),
    ("agt_alpha_coder", "agent"),
    ("sva_alpha_ci", "service_account"),
    ("loopback_alpha_worker", "loopback_token"),
)


@pytest.mark.parametrize(("actor_id", "actor_kind"), PRINCIPAL_ACTORS)
def test_generated_matrix_zero_leakage_across_all_planes(actor_id: str, actor_kind: str) -> None:
    """Every principal kind in Org A gets 0 leakage into Org B across every plane."""
    engine = _make_seeded_engine()

    # 1. Data / Projects / Runs
    a_projects = engine.query_projects("org_a", actor=actor_id)
    assert len(a_projects) == 2
    assert all(p["org_id"] == "org_a" for p in a_projects)
    assert not any(p["project_id"].startswith("proj_b") for p in a_projects)

    a_runs = engine.query_runs("org_a", actor=actor_id)
    assert len(a_runs) == 1
    assert all(r["org_id"] == "org_a" for r in a_runs)

    with pytest.raises(CrossOrgAccessDeniedError):
        engine.query_projects("org_a", target_org_id="org_b", actor=actor_id)
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.get_project("org_a", "proj_b1", actor=actor_id)
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.query_runs("org_a", target_org_id="org_b", actor=actor_id)
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.get_run("org_a", "run_b1", actor=actor_id)

    # 2. Secrets & CMK
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.read_secret("org_a", "org_b", "db_password", actor=actor_id)
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.store_secret("org_a", "org_b", "injected", b"pwned", actor=actor_id)

    # 3. SSO / SCIM IdP binding
    with pytest.raises(IdpBindingViolationError):
        engine.verify_idp_token_mint("idp_org_a", "org_b", subject=actor_id, roles=["owner"])

    # 4. MCP URL allowlist
    with pytest.raises(McpAllowlistViolationError):
        engine.check_mcp_url_allowed("org_a", "https://mcp.beta.internal/tools")
    with pytest.raises(McpAllowlistViolationError):
        engine.check_mcp_url_allowed("org_b", "https://mcp.alpha.internal/tools")

    # 5. Budget wall
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.reserve_budget("org_a", "org_b", 500, dedupe_key=f"steal:{actor_id}")

    # 6. Scoped / loopback token
    token_a = engine.issue_scoped_token(
        "org_a",
        actor_id,
        principal_kind=actor_kind,
        allowed_projects=("proj_a1",),
        is_loopback=(actor_kind == "loopback_token"),
    )
    claims = engine.verify_scoped_token(token_a, target_org_id="org_a", target_project_id="proj_a1")
    assert claims["org_id"] == "org_a"
    with pytest.raises(LoopbackScopeViolationError):
        engine.verify_scoped_token(token_a, target_org_id="org_b", target_project_id="proj_b1")


# ---------------------------------------------------------------------------
# Plane 1: API & Data / Project / Run Confinement Details
# ---------------------------------------------------------------------------


def test_project_and_run_cross_org_registration_refused() -> None:
    engine = _make_seeded_engine()
    with pytest.raises(CrossOrgAccessDeniedError) as exc_info:
        engine.register_project("org_b", "proj_a1", name="Hijack Attempt")
    assert exc_info.value.code == "project_org_conflict"

    with pytest.raises(CrossOrgAccessDeniedError) as exc_info:
        engine.register_run("org_b", "proj_a1", "run_cross", status="queued")
    assert exc_info.value.code == "project_org_mismatch"

    with pytest.raises(CrossOrgAccessDeniedError):
        engine.query_runs("org_a", project_id="proj_b1")


# ---------------------------------------------------------------------------
# Plane 2: Per-Org CMK Key Envelope Isolation & Rotation
# ---------------------------------------------------------------------------


def test_cmk_per_org_keys_and_aad_binding_refuse_cross_org_decrypt() -> None:
    keyring = OrgKeyring()
    ref_a, gen_a = keyring.ensure_org_key("org_a")
    ref_b, gen_b = keyring.ensure_org_key("org_b")
    assert ref_a != ref_b
    assert gen_a == 1 and gen_b == 1
    assert keyring.key_fingerprint("org_a") != keyring.key_fingerprint("org_b")

    secret_bytes = b"super-confidential-org-a-token"
    env_a = keyring.seal("org_a", secret_bytes, resource_scope="secret", extra_aad=b"stripe_key")
    assert keyring.unseal("org_a", env_a, resource_scope="secret", extra_aad=b"stripe_key") == secret_bytes

    # Direct cross-org unseal refused on envelope org_id mismatch
    with pytest.raises(CrossOrgDecryptError) as exc_env:
        keyring.unseal("org_b", env_a, resource_scope="secret", extra_aad=b"stripe_key")
    assert exc_env.value.code == "cross_org_envelope_mismatch"

    # Forged envelope rewriting org_id & key_ref to Org B still fails AES-GCM AAD & key check
    forged_env = replace(env_a, org_id="org_b", key_ref=ref_b)
    with pytest.raises(CrossOrgDecryptError) as exc_forged:
        keyring.unseal("org_b", forged_env, resource_scope="secret", extra_aad=b"stripe_key")
    assert exc_forged.value.code == "aead_authentication_failed"

    # Raw blob + nonce access under Org B fails even when passing Org A's key_ref
    with pytest.raises(CrossOrgDecryptError) as exc_raw:
        keyring.unseal_raw(
            "org_b",
            nonce=env_a.nonce_bytes,
            ciphertext=env_a.ciphertext_bytes,
            generation=env_a.generation,
            key_ref=env_a.key_ref,
            resource_scope="secret",
            extra_aad=b"stripe_key",
        )
    assert exc_raw.value.code == "aead_authentication_failed"

    # Even if two orgs were maliciously initialized with identical raw master bytes,
    # domain-separated DEK derivation + org_id AAD binding STILL blocks cross-org decrypt!
    shared_raw = b"\x42" * 32
    same_seed_ring = OrgKeyring()
    same_seed_ring.ensure_org_key("org_a", initial_material=shared_raw)
    same_seed_ring.ensure_org_key("org_b", initial_material=shared_raw)
    assert same_seed_ring.key_fingerprint("org_a") != same_seed_ring.key_fingerprint("org_b")
    env_same = same_seed_ring.seal("org_a", b"aad-bound-secret")
    with pytest.raises(CrossOrgDecryptError):
        same_seed_ring.unseal_raw(
            "org_b",
            nonce=env_same.nonce_bytes,
            ciphertext=env_same.ciphertext_bytes,
            generation=1,
            key_ref=env_same.key_ref,
            resource_scope="secret",
        )


def test_cmk_key_generation_rotation_and_rewrap_isolated_per_org() -> None:
    engine = _make_seeded_engine()
    env_gen1 = engine.store_secret("org_a", "org_a", "jwt_signing", b"gen1-secret")
    assert env_gen1.generation == 1

    # Rotate Org A twice; Org B remains untouched at generation 1
    pol_a2 = engine.rotate_org_cmk("org_a", actor="usr_a_admin")
    assert pol_a2.cmk_generation == 2
    assert engine.get_policy("org_b").cmk_generation == 1

    # Pre-rotation secret remains readable by Org A
    assert engine.read_secret("org_a", "org_a", "jwt_signing") == b"gen1-secret"

    # Re-wrap migrates envelope onto generation 2
    env_gen2 = engine.keyring.rewrap("org_a", env_gen1, extra_aad=b"jwt_signing")
    assert env_gen2.generation == 2
    assert env_gen2.ciphertext_b64 != env_gen1.ciphertext_b64
    assert (
        engine.keyring.unseal("org_a", env_gen2, extra_aad=b"jwt_signing") == b"gen1-secret"
    )
    # Org B still cannot decrypt gen 2 ciphertext
    with pytest.raises(CrossOrgDecryptError):
        engine.keyring.unseal("org_b", env_gen2, extra_aad=b"jwt_signing")


# ---------------------------------------------------------------------------
# Plane 3: Per-Org SSO / SCIM IdP Bindings
# ---------------------------------------------------------------------------


def test_idp_bindings_exclusively_bound_per_org() -> None:
    engine = _make_seeded_engine()

    # Org A IdP succeeds for Org A with matching issuer & domain
    ok = engine.verify_idp_token_mint(
        "idp_org_a",
        "org_a",
        issuer="https://idp.alpha.example.com",
        subject="alice@alpha.example.com",
        email="alice@alpha.example.com",
        roles=["admin"],
    )
    assert ok["allowed"] is True
    assert ok["org_id"] == "org_a"

    # Org A IdP cannot mint tokens/roles for Org B
    with pytest.raises(IdpBindingViolationError) as exc_cross:
        engine.verify_idp_token_mint(
            "idp_org_a",
            "org_b",
            issuer="https://idp.alpha.example.com",
            subject="alice@alpha.example.com",
            roles=["owner"],
        )
    assert exc_cross.value.code == "idp_cross_org_mint_refused"

    # Re-binding Org A's IdP ID or issuer to Org B is rejected
    with pytest.raises(IdpBindingViolationError) as exc_rebind:
        engine.bind_idp("org_b", "idp_org_a", issuer="https://other.example.com")
    assert exc_rebind.value.code == "idp_binding_org_conflict"

    with pytest.raises(IdpBindingViolationError) as exc_issuer:
        engine.bind_idp("org_b", "idp_org_b_2", issuer="https://idp.alpha.example.com")
    assert exc_issuer.value.code == "idp_issuer_org_conflict"

    # Disallowed email domain for Org A is refused
    with pytest.raises(IdpBindingViolationError) as exc_domain:
        engine.verify_idp_token_mint(
            "idp_org_a",
            "org_a",
            email="attacker@beta.example.com",
        )
    assert exc_domain.value.code == "idp_domain_refused"


# ---------------------------------------------------------------------------
# Plane 4: Per-Org MCP URL Allowlists
# ---------------------------------------------------------------------------


def test_mcp_url_allowlists_never_bleed_across_orgs() -> None:
    engine = _make_seeded_engine()

    assert engine.check_mcp_url_allowed("org_a", "https://mcp.alpha.internal/v1/tools")["allowed"]
    assert engine.check_mcp_url_allowed("org_b", "https://mcp.beta.internal/v1/tools")["allowed"]

    with pytest.raises(McpAllowlistViolationError):
        engine.check_mcp_url_allowed("org_b", "https://mcp.alpha.internal/v1/tools")
    with pytest.raises(McpAllowlistViolationError):
        engine.check_mcp_url_allowed("org_a", "https://mcp.beta.internal/v1/tools")

    # Switching Org A to audit mode never weakens Org B's enforce mode
    engine.set_mcp_allowlist("org_a", ["https://mcp.alpha.internal/*"], mode="audit")
    audit_res = engine.check_mcp_url_allowed("org_a", "https://unlisted.example.com/mcp")
    assert audit_res["allowed"] is True
    assert audit_res["audit_warning"] is True

    with pytest.raises(McpAllowlistViolationError):
        engine.check_mcp_url_allowed("org_b", "https://unlisted.example.com/mcp")


# ---------------------------------------------------------------------------
# Plane 5: Per-Org Budget & Quota Walls
# ---------------------------------------------------------------------------


def test_budget_walls_isolate_spend_exhaustion_and_block_cross_org_draws() -> None:
    engine = _make_seeded_engine()

    # Org A exhausts 100% of its daily budget (2_000_000 micros)
    r1 = engine.reserve_budget("org_a", "org_a", 1_500_000, dedupe_key="job:a:1")
    # Dedupe idempotency: repeating same key returns the exact reservation
    r1_dup = engine.reserve_budget("org_a", "org_a", 1_500_000, dedupe_key="job:a:1")
    assert r1_dup.reservation_id == r1.reservation_id
    engine.consume_budget("org_a", r1.reservation_id)

    r2 = engine.reserve_budget("org_a", "org_a", 500_000, dedupe_key="job:a:2")
    engine.consume_budget("org_a", r2.reservation_id)

    with pytest.raises(OrgBudgetExceededError) as exc_exceeded:
        engine.reserve_budget("org_a", "org_a", 1, dedupe_key="job:a:3")
    assert exc_exceeded.value.code == "org_daily_budget_exceeded"

    # Org A cannot draw from Org B's budget
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.reserve_budget("org_a", "org_b", 100_000, dedupe_key="job:a:steal")

    # Org B is 100% unaffected by Org A's exhaustion
    rb = engine.reserve_budget("org_b", "org_b", 1_200_000, dedupe_key="job:b:1")
    assert rb.status == "reserved"
    assert engine.budget_status("org_b")["daily_remaining_micros"] == 800_000

    # Org A cannot consume or release Org B's reservation
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.consume_budget("org_a", rb.reservation_id)
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.release_budget("org_a", rb.reservation_id)

    # Org B releasing its own reservation restores remaining quota
    engine.release_budget("org_b", rb.reservation_id)
    assert engine.budget_status("org_b")["daily_remaining_micros"] == 2_000_000


# ---------------------------------------------------------------------------
# Plane 6: Loopback & Agent Principal Scope Enforcement
# ---------------------------------------------------------------------------


def test_loopback_and_agent_token_scope_enforcement() -> None:
    engine = _make_seeded_engine()

    # Cannot even mint an Org A token bound to an Org B project
    with pytest.raises(LoopbackScopeViolationError):
        engine.issue_scoped_token(
            "org_a", "agt_a", allowed_projects=("proj_b1",), is_loopback=True
        )

    loopback_tok = engine.issue_scoped_token(
        "org_a",
        "agt_loopback_a",
        principal_kind="agent",
        allowed_projects=("proj_a1",),
        is_loopback=True,
        ttl_seconds=60,
    )
    verified = engine.verify_scoped_token(
        loopback_tok, target_org_id="org_a", target_project_id="proj_a1"
    )
    assert verified["is_loopback"] is True
    assert verified["org_id"] == "org_a"

    # Refused on Org B
    with pytest.raises(LoopbackScopeViolationError) as exc_org:
        engine.verify_scoped_token(
            loopback_tok, target_org_id="org_b", target_project_id="proj_b1"
        )
    assert exc_org.value.code == "token_cross_org_refused"

    # Refused on an out-of-scope project within Org A
    with pytest.raises(LoopbackScopeViolationError) as exc_proj:
        engine.verify_scoped_token(
            loopback_tok, target_org_id="org_a", target_project_id="proj_a2"
        )
    assert exc_proj.value.code == "token_project_scope_refused"

    # Tampered signature refused
    body_part, _, sig_part = loopback_tok.partition(".")
    tampered = f"{body_part}.AAAA{sig_part[4:]}"
    with pytest.raises(LoopbackScopeViolationError) as exc_sig:
        engine.verify_scoped_token(tampered, target_org_id="org_a")
    assert exc_sig.value.code == "invalid_token_signature"


# ---------------------------------------------------------------------------
# Plane 7: Cross-Org Super-Admin Break-Glass (Denied by Default, Audited Only)
# ---------------------------------------------------------------------------


def test_super_admin_denied_without_reason_and_allowed_only_with_audit() -> None:
    engine = _make_seeded_engine()

    # Denied with empty reason
    with pytest.raises(SuperAdminAuditRequiredError) as exc_no_reason:
        engine.get_project(
            "org_a",
            "proj_b1",
            actor="sys_super_admin",
            is_super_admin=True,
            super_admin_reason="   ",
            super_admin_audit_id="saa_manual",
        )
    assert exc_no_reason.value.code == "super_admin_reason_required"

    # Denied with reason but missing audit_id
    with pytest.raises(SuperAdminAuditRequiredError) as exc_no_audit:
        engine.get_project(
            "org_a",
            "proj_b1",
            actor="sys_super_admin",
            is_super_admin=True,
            super_admin_reason="Emergency debugging",
            super_admin_audit_id="",
        )
    assert exc_no_audit.value.code == "super_admin_audit_id_required"

    # Opening break-glass with empty reason is refused
    with pytest.raises(SuperAdminAuditRequiredError):
        engine.open_super_admin_break_glass(
            actor="sys_super_admin",
            actor_org_id="org_a",
            target_org_id="org_b",
            reason="",
        )

    # Zero audit entries written during rejected attempts
    assert engine.list_super_admin_audit() == []

    # Valid audited break-glass opens access strictly for target_org_id="org_b"
    audit_rec = engine.open_super_admin_break_glass(
        actor="sys_super_admin",
        actor_org_id="org_a",
        target_org_id="org_b",
        reason="SEV-1 billing reconciliation",
        ticket_ref="INC-9001",
        justification="Approved by VP Security",
        action="read_project",
        resource_type="project",
        resource_id="proj_b1",
    )
    proj_b = engine.get_project(
        "org_a",
        "proj_b1",
        actor="sys_super_admin",
        is_super_admin=True,
        super_admin_reason=audit_rec.reason,
        super_admin_audit_id=audit_rec.audit_id,
    )
    assert proj_b["project_id"] == "proj_b1"
    assert proj_b["org_id"] == "org_b"

    # Audit record scoped to org_b CANNOT be replayed against a third org (org_c)
    engine.register_org("org_c")
    engine.register_project("org_c", "proj_c1")
    with pytest.raises(SuperAdminAuditRequiredError) as exc_mismatch:
        engine.get_project(
            "org_a",
            "proj_c1",
            actor="sys_super_admin",
            is_super_admin=True,
            super_admin_reason=audit_rec.reason,
            super_admin_audit_id=audit_rec.audit_id,
        )
    assert exc_mismatch.value.code == "super_admin_audit_org_mismatch"

    # Audit trail records immutable break-glass metadata
    rows = engine.list_super_admin_audit(target_org_id="org_b")
    assert len(rows) == 1
    assert rows[0].audit_id == audit_rec.audit_id
    assert rows[0].reason == "SEV-1 billing reconciliation"
    assert rows[0].ticket_ref == "INC-9001"

    # Postgres RLS session GUC helper emits exact boss.current_org_id & boss.super_admin_audit_id
    normal_gucs = engine.rls_session_sql_settings("org_a")
    assert normal_gucs == {"boss.current_org_id": "org_a", "boss.super_admin_audit_id": ""}
    bg_gucs = engine.rls_session_sql_settings("org_b", super_admin_audit_id=audit_rec.audit_id)
    assert bg_gucs == {
        "boss.current_org_id": "org_b",
        "boss.super_admin_audit_id": audit_rec.audit_id,
    }


# ---------------------------------------------------------------------------
# Plane 8: Single-Org Idempotent Migration & db/schema.sql RLS Balance Check
# ---------------------------------------------------------------------------


def test_single_org_install_idempotent_migration_preserves_state_with_receipt() -> None:
    engine = TenantIsolationEngine()
    first = migrate_single_org_install(
        engine,
        "org_default",
        existing_projects=("proj_core", "proj_billing"),
        existing_identities=("usr_founder", "agt_chief"),
        daily_budget_ceiling_micros=5_000_000,
        monthly_budget_ceiling_micros=50_000_000,
    )
    assert first.status == "applied"
    assert first.receipt_id.startswith("rcpt_")
    assert first.dedupe_key.startswith("multi_org_migration:")
    assert first.migrated_projects == ("proj_core", "proj_billing")
    assert first.migrated_identities == ("usr_founder", "agt_chief")
    assert first.policy.status == "enforced"

    # Second run is 100% idempotent — replays same receipt & dedupe_key without duplicating rows
    second = migrate_single_org_install(
        engine,
        "org_default",
        existing_projects=("proj_core", "proj_billing"),
        existing_identities=("usr_founder", "agt_chief"),
    )
    assert second.status == "replayed"
    assert second.receipt_id == first.receipt_id
    assert second.dedupe_key == first.dedupe_key
    assert len(engine.query_projects("org_default")) == 2
    assert len(engine.list_identities("org_default")) == 2

    # Adding a brand-new second org after migration stays 100% isolated from migrated default org
    engine.register_org("org_second")
    engine.register_project("org_second", "proj_second_1")
    assert [p["project_id"] for p in engine.query_projects("org_second")] == ["proj_second_1"]
    with pytest.raises(CrossOrgAccessDeniedError):
        engine.get_project("org_second", "proj_core")


def test_schema_sql_contains_bossapp_1523_rls_helpers_and_is_balanced() -> None:
    sql_text = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    gate = _load_merge_gate_module()
    report = gate.lint_schema_sql(sql_text)
    assert report.ok, f"db/schema.sql lint failed: {report.errors}"

    required_fragments = (
        "BOSSAPP-1523",
        "CREATE TABLE IF NOT EXISTS org_isolation_policies",
        "CREATE TABLE IF NOT EXISTS org_super_admin_audit",
        "CREATE TRIGGER org_super_admin_audit_append_only",
        "CREATE OR REPLACE FUNCTION boss_current_org_id()",
        "NULLIF(current_setting('boss.current_org_id', true), '')",
        "CREATE OR REPLACE FUNCTION boss_org_rls_allows(row_org_id TEXT)",
        "current_setting('boss.super_admin_audit_id', true)",
        "ALTER TABLE org_isolation_policies ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE org_super_admin_audit ENABLE ROW LEVEL SECURITY",
        "CREATE POLICY org_isolation_policies_tenant_isolation",
        "CREATE POLICY org_super_admin_audit_tenant_isolation",
    )
    for fragment in required_fragments:
        assert fragment in sql_text, f"Missing expected SQL fragment in db/schema.sql: {fragment}"


# ---------------------------------------------------------------------------
# API Router Declarations, Penetration Proof Endpoint, and Cross-Org HTTP Guard
# ---------------------------------------------------------------------------


def test_multi_org_router_declarations_and_penetration_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.app.routers import multi_org as multi_org_router_mod

    # 1. Verify exact @permit declarations on all 3 endpoints
    get_access = access_of(multi_org_router_mod.get_org_isolation_policy)
    assert isinstance(get_access, Permit)
    assert get_access.permission == P.ORG_READ
    assert get_access.scope.describe() == "org"

    put_access = access_of(multi_org_router_mod.put_org_isolation_policy)
    assert isinstance(put_access, Permit)
    assert put_access.permission == P.ORG_UPDATE
    assert put_access.scope.describe() == "org"

    verify_access = access_of(multi_org_router_mod.post_verify_multi_org_penetration)
    assert isinstance(verify_access, Permit)
    assert verify_access.permission == P.ASSURANCE_READ
    assert verify_access.scope.describe() == "org"
    assert verify_access.readonly_post is True

    # 2. Verify on-demand penetration verification endpoint returns 0 leakage & all checks passed
    mini_app = FastAPI()
    mini_app.include_router(multi_org_router_mod.router)
    client = TestClient(mini_app)

    resp = client.post("/v1/orgs/isolation/verify-penetration", json={"org_a": "org_1", "org_b": "org_2"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["passed"] is True
    assert body["leakage_count"] == 0
    assert body["checks_failed"] == 0
    assert body["checks_total"] == 8
    assert body["checks_passed"] == 8

    # Identical org_a == org_b rejected with 422
    bad_resp = client.post(
        "/v1/orgs/isolation/verify-penetration", json={"org_a": "org_same", "org_b": "org_same"}
    )
    assert bad_resp.status_code == 422

    # 3. Verify HTTP boundary blocks Org A principal from reading/writing Org B isolation policy
    ctx_org_a = AuthContext(
        principal=Principal(
            id="usr_alpha",
            kind=PrincipalKind.USER,
            org_id="org_a",
            status=PrincipalStatus.ACTIVE,
            display_name="Alpha Admin",
        ),
        method=AuthMethod.SESSION,
    )
    monkeypatch.setattr(multi_org_router_mod, "_request_auth", lambda _req: ctx_org_a)

    cross_get = client.get("/v1/orgs/org_b/isolation-policy")
    assert cross_get.status_code == 403
    assert cross_get.json()["detail"]["error"] == "cross_org_access_denied"

    cross_put = client.put(
        "/v1/orgs/org_b/isolation-policy",
        json={"mcp_allowlist_mode": "disabled"},
    )
    assert cross_put.status_code == 403
    assert cross_put.json()["detail"]["error"] == "cross_org_access_denied"


def test_run_penetration_verification_matrix_direct() -> None:
    report = run_penetration_verification_matrix()
    assert report["passed"] is True
    assert report["leakage_count"] == 0
    assert report["checks_total"] == 8
    assert report["checks_passed"] == 8
    assert report["checks_failed"] == 0
    expected_ids = {
        "api_data_projects_runs",
        "cmk_aead_secret_isolation",
        "sso_scim_idp_isolation",
        "mcp_url_allowlist_isolation",
        "budget_quota_wall_isolation",
        "loopback_agent_token_scope",
        "super_admin_audited_break_glass",
        "single_org_idempotent_migration",
    }
    assert {entry["id"] for entry in report["matrix"]} == expected_ids
    assert all(entry["passed"] and entry["leakage"] == 0 for entry in report["matrix"])
