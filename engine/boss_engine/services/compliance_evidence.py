"""Automated Enterprise Procurement & Assurance Evidence Pack engine (Wave 5, v1.3.1).

Deterministically introspects live repository artifacts to produce cryptographically
verifiable compliance mappings across:

1. **SOC 2 Type II** (AICPA Trust Services Criteria 2017, revised 2022)
2. **ISO/IEC 27001:2022** (Annex A Information Security Controls)
3. **NIST AI RMF 1.0** (Govern, Map, Measure, Manage)

Design invariants:
- Zero fabricated numbers: RBAC operation counts are computed directly from
  ``tests/identity/matrix.yaml``, and role/permission counts directly from
  ``packages/identity/catalogue.yaml``.
- Fail-closed evidence verification: every control links to concrete BOSS
  implementation modules, automated proof test suites, and enterprise docs. If any
  referenced file is missing on disk, the control is marked ``missing_evidence``
  and the pack fails verification.
- Deterministic output: no wall-clock timestamps are embedded, so repeated runs
  produce byte-identical JSON manifests, Markdown reports, and SHA-256 digests
  for CI drift detection (``scripts/generate_compliance_evidence_pack.py --check``).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

import yaml

SCHEMA_VERSION = "1.0.0"
TARGET_RELEASE = "v1.3.1"

DEFAULT_MARKDOWN_REL_PATH = "docs/enterprise/COMPLIANCE_SOC2_ISO_NIST.md"
DEFAULT_MANIFEST_REL_PATH = "docs/enterprise/compliance-evidence-manifest.json"
RBAC_MATRIX_REL_PATH = "tests/identity/matrix.yaml"
IDENTITY_CATALOGUE_REL_PATH = "packages/identity/catalogue.yaml"

FRAMEWORK_ORDER: tuple[str, ...] = (
    "soc2_type_ii",
    "iso_27001_2022",
    "nist_ai_rmf_1_0",
)

CERTIFICATION_DISCLAIMER = (
    "BOSS holds no third-party security certification (no SOC 2 Type II report and no "
    "ISO/IEC 27001 certificate). This living evidence pack verifies software-enforced "
    "controls, live RBAC operation coverage, and SHA-256 digests of on-disk automated "
    "proof suites so self-hosted operators can attach auditable software evidence inside "
    "their own compliance programs."
)


@dataclass(frozen=True)
class ControlSpec:
    """Declarative mapping from one framework control to live BOSS evidence."""

    control_id: str
    domain: str
    title: str
    owner: str
    boss_control_summary: str
    customer_responsibility: str
    implementation_modules: tuple[str, ...]
    proof_tests: tuple[str, ...]
    enterprise_docs: tuple[str, ...]
    related_controls: tuple[str, ...] = ()


@dataclass(frozen=True)
class FrameworkSpec:
    """Declarative specification for one enterprise compliance framework."""

    key: str
    name: str
    standard_version: str
    description: str
    controls: tuple[ControlSpec, ...]


def default_repo_root() -> Path:
    """Resolve the BOSS repository root from this module's location."""
    return Path(__file__).resolve().parents[3]


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest for bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Stream-hash a file on disk and return its lowercase SHA-256 hex digest."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_rel_path(rel_path: str) -> str:
    cleaned = rel_path.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise ValueError(f"Invalid repository-relative artifact path: {rel_path!r}")
    return cleaned


def verify_artifact(repo_root: Path, rel_path: str) -> dict[str, Any]:
    """Verify existence and SHA-256 digest of a single repo-relative file."""
    norm = _normalize_rel_path(rel_path)
    full_path = repo_root / norm
    if not full_path.is_file():
        return {
            "path": norm,
            "exists": False,
            "sha256": None,
            "bytes": 0,
        }
    return {
        "path": norm,
        "exists": True,
        "sha256": sha256_file(full_path),
        "bytes": full_path.stat().st_size,
    }


def inspect_rbac_matrix(repo_root: Path) -> dict[str, Any]:
    """Introspect ``tests/identity/matrix.yaml`` for exact live RBAC operation counts."""
    artifact = verify_artifact(repo_root, RBAC_MATRIX_REL_PATH)
    if not artifact["exists"]:
        return {
            "path": RBAC_MATRIX_REL_PATH,
            "exists": False,
            "sha256": None,
            "bytes": 0,
            "total": 0,
            "permit": 0,
            "public": 0,
            "authenticated": 0,
            "undeclared": 0,
            "deny_by_default_verified": False,
        }

    raw = yaml.safe_load((repo_root / RBAC_MATRIX_REL_PATH).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {
            "path": RBAC_MATRIX_REL_PATH,
            "exists": True,
            "sha256": artifact["sha256"],
            "bytes": artifact["bytes"],
            "total": 0,
            "permit": 0,
            "public": 0,
            "authenticated": 0,
            "undeclared": 0,
            "deny_by_default_verified": False,
        }

    permit_count = 0
    public_count = 0
    authenticated_count = 0
    undeclared_count = 0

    for _op, entry in raw.items():
        decl = ""
        if isinstance(entry, (list, tuple)) and entry:
            decl = str(entry[0]).strip()
        elif isinstance(entry, str):
            decl = entry.strip()

        if decl.startswith("permit "):
            permit_count += 1
        elif decl.startswith("public:"):
            public_count += 1
        elif (
            decl == "authenticated"
            or decl.startswith("authenticated:")
            or decl.startswith("authenticated ")
        ):
            authenticated_count += 1
        else:
            undeclared_count += 1

    total = len(raw)
    deny_by_default_verified = bool(
        total > 0
        and undeclared_count == 0
        and (permit_count + public_count + authenticated_count) == total
    )

    return {
        "path": RBAC_MATRIX_REL_PATH,
        "exists": True,
        "sha256": artifact["sha256"],
        "bytes": artifact["bytes"],
        "total": total,
        "permit": permit_count,
        "public": public_count,
        "authenticated": authenticated_count,
        "undeclared": undeclared_count,
        "deny_by_default_verified": deny_by_default_verified,
    }


def inspect_identity_catalogue(repo_root: Path) -> dict[str, Any]:
    """Introspect ``packages/identity/catalogue.yaml`` for exact role and permission counts."""
    artifact = verify_artifact(repo_root, IDENTITY_CATALOGUE_REL_PATH)
    if not artifact["exists"]:
        return {
            "path": IDENTITY_CATALOGUE_REL_PATH,
            "exists": False,
            "sha256": None,
            "bytes": 0,
            "version": None,
            "total_roles": 0,
            "human_roles": 0,
            "human_role_keys": [],
            "system_roles": 0,
            "system_role_keys": [],
            "mfa_required_roles": [],
            "system_principals": 0,
            "passport_presets": 0,
            "permission_categories": 0,
            "total_permissions": 0,
            "critical_permissions": 0,
            "step_up_permissions": 0,
            "delegable_permissions": 0,
            "system_only_permissions": 0,
        }

    raw = yaml.safe_load((repo_root / IDENTITY_CATALOGUE_REL_PATH).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raw = {}

    access_roles = raw.get("access_roles") or []
    human_roles = [r for r in access_roles if not r.get("system")]
    system_roles = [r for r in access_roles if r.get("system")]
    mfa_required_roles = [str(r["key"]) for r in human_roles if r.get("mfa_required")]

    categories = raw.get("categories") or []
    permissions = [p for cat in categories for p in (cat.get("permissions") or [])]

    critical_count = sum(1 for p in permissions if "critical" in (p.get("flags") or []))
    step_up_count = sum(
        1
        for p in permissions
        if "step_up" in (p.get("flags") or []) or "critical" in (p.get("flags") or [])
    )
    delegable_count = sum(1 for p in permissions if "delegable" in (p.get("flags") or []))
    system_only_count = sum(1 for p in permissions if "system_only" in (p.get("flags") or []))

    return {
        "path": IDENTITY_CATALOGUE_REL_PATH,
        "exists": True,
        "sha256": artifact["sha256"],
        "bytes": artifact["bytes"],
        "version": raw.get("version"),
        "total_roles": len(access_roles),
        "human_roles": len(human_roles),
        "human_role_keys": [str(r["key"]) for r in human_roles],
        "system_roles": len(system_roles),
        "system_role_keys": [str(r["key"]) for r in system_roles],
        "mfa_required_roles": mfa_required_roles,
        "system_principals": len(raw.get("system_principals") or []),
        "passport_presets": len(raw.get("passport_presets") or []),
        "permission_categories": len(categories),
        "total_permissions": len(permissions),
        "critical_permissions": critical_count,
        "step_up_permissions": step_up_count,
        "delegable_permissions": delegable_count,
        "system_only_permissions": system_only_count,
    }


# ---------------------------------------------------------------------------
# Canonical Enterprise Control Frameworks (v1.3.1)
# ---------------------------------------------------------------------------

SOC2_TYPE_II_SPEC = FrameworkSpec(
    key="soc2_type_ii",
    name="SOC 2 Type II",
    standard_version="AICPA Trust Services Criteria (2017, revised 2022)",
    description=(
        "Mapping of BOSS software-enforced access, change management, monitoring, "
        "incident response, resilience, and vendor controls to SOC 2 Common Criteria "
        "CC6.1–CC9.2."
    ),
    controls=(
        ControlSpec(
            control_id="CC6.1",
            domain="Logical and Physical Access Controls",
            title="Logical Access Security Software, Infrastructure, and Architectures",
            owner="BOSS",
            boss_control_summary=(
                "Enforces OIDC/SAML SSO with domain SSO lock, mandatory MFA (passkeys/TOTP) for "
                "owner/admin/auditor roles, argon2id password hashing, AES-256-GCM vaulted secrets, "
                "CMK envelope encryption for run data, non-owner runtime DB role (boss_app), and "
                "short-lived rotating vault-backed worker credentials."
            ),
            customer_responsibility=(
                "Connect corporate IdP, enforce domain SSO, protect host master.key/KMS credentials, "
                "and maintain host physical and OS-level security."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/authn.py",
                "engine/boss_engine/identity/sso_oidc.py",
                "engine/boss_engine/identity/sso_saml.py",
                "engine/boss_engine/identity/webauthn.py",
                "engine/boss_engine/identity/totp.py",
                "engine/boss_engine/identity/passwords.py",
                "engine/boss_engine/identity/vault.py",
                "engine/boss_engine/identity/run_data_keys.py",
                "engine/boss_engine/identity/signing_keys.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_authn_sso.py",
                "apps/api/tests/test_identity_sso_every_session_path.py",
                "apps/api/tests/test_identity_f3_authn_security.py",
                "engine/tests/test_identity_authn_unit.py",
                "engine/tests/test_identity_agents_vault_and_grants.py",
                "engine/tests/test_run_data_keys.py",
                "engine/tests/test_install_credentials_1536.py",
                "engine/tests/test_the_app_role_cannot_change_the_schema.py",
                "engine/tests/test_the_install_connects_as_the_app_role.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("IA-1", "IA-2", "IA-3", "IA-4", "DP-1", "DP-3", "DP-4"),
        ),
        ControlSpec(
            control_id="CC6.2",
            domain="Logical and Physical Access Controls",
            title="Prior to Issuing System Credentials and Granting Access",
            owner="Shared",
            boss_control_summary=(
                "Supports SCIM 2.0 user/group provisioning with Okta/Entra rehearsal, immediate "
                "session/grant revocation on deactivation, hashed expiring API keys scoped to "
                "creator privileges, human-owned service accounts, and human-sponsored agent passports."
            ),
            customer_responsibility=(
                "Operate joiner/mover/leaver workflows in the corporate IdP and conduct periodic "
                "user and service-account access reviews."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/scim.py",
                "engine/boss_engine/identity/api_keys.py",
                "engine/boss_engine/identity/service_accounts.py",
                "engine/boss_engine/identity/passports.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_authn_scim.py",
                "apps/api/tests/test_identity_authn_keys.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
                "engine/tests/test_a_rotating_credential_keeps_working.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
            ),
            related_controls=("IA-7", "IA-10", "IA-11", "IA-12"),
        ),
        ControlSpec(
            control_id="CC6.3",
            domain="Logical and Physical Access Controls",
            title="Role-Based Access and Least Privilege Authorization",
            owner="BOSS",
            boss_control_summary=(
                "Enforces deny-by-default RBAC across 5 human built-in roles, 5 fixed system roles, "
                "custom roles, and org/project scoping. Every API route and engine tool declares a "
                "typed permission checked at boot; agent run tokens intersect human, passport, and "
                "grant permissions with non-delegable critical permissions."
            ),
            customer_responsibility=(
                "Assign least-privilege roles to users and keep BOSS_AUTHZ_MODE=enforce enabled."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/authz.py",
                "engine/boss_engine/identity/roles.py",
                "engine/boss_engine/identity/bindings.py",
                "engine/boss_engine/identity/permissions_gen.py",
                "engine/boss_engine/identity/tokens.py",
                "engine/boss_engine/identity/delegation.py",
                "apps/api/app/identity_guard.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_authz_pdp.py",
                "apps/api/tests/test_identity_enforcement_point.py",
                "engine/tests/test_every_tool_declares_a_permission.py",
                "engine/tests/test_identity_agents_tokens.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
            ),
            related_controls=("IA-8", "IA-9", "IA-12"),
        ),
        ControlSpec(
            control_id="CC6.6",
            domain="Logical and Physical Access Controls",
            title="Logical Access Security Measures Against External Boundary Threats",
            owner="BOSS",
            boss_control_summary=(
                "Enforces sandbox egress allowlists refusing private/metadata targets, per-run-UID "
                "IPv4/IPv6 loopback isolation, SIEM SSRF/TLS destination guards, org-level MCP URL "
                "allowlists, SSH TOFU host-key verification, HMAC webhook authentication, and "
                "sign-in brute-force rate limiting."
            ),
            customer_responsibility=(
                "Front the console/API with TLS, configure BOSS_TRUSTED_PROXIES accurately, and "
                "maintain host-level firewalling for control-plane egress."
            ),
            implementation_modules=(
                "apps/egress/boss_egress/connect.py",
                "apps/egress/boss_egress/proxy.py",
                "scripts/sandbox/entrypoint.sh",
                "engine/boss_engine/services/sandbox_identity.py",
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/services/mcp_registry.py",
                "engine/boss_engine/services/ssh_host_adapter.py",
                "engine/boss_engine/services/workflow_webhooks.py",
                "engine/boss_engine/identity/signin.py",
            ),
            proof_tests=(
                "engine/tests/test_egress_enterprise_fence.py",
                "engine/tests/test_sandbox_loopback_isolation_1537.py",
                "engine/tests/test_sandbox_network_fence.py",
                "engine/tests/test_siem_forward_security_1531.py",
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
                "engine/tests/test_ssh_host_key_verification_1529.py",
                "apps/api/tests/test_identity_authn_signin.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
            ),
            related_controls=("IA-5", "NW-1", "NW-2", "NW-3", "NW-7"),
        ),
        ControlSpec(
            control_id="CC6.7",
            domain="Logical and Physical Access Controls",
            title="Restriction of Data Transmission, Movement, and Removal",
            owner="Shared",
            boss_control_summary=(
                "Enforces HTTPS outbound to model providers and external services, injects "
                "credentials exclusively at the egress/model proxy so sandboxes never hold keys, "
                "encrypts run payloads/traces at rest with CMK envelope keys, screens launch briefs "
                "via the personal-data gate, and redacts credentials from logs and exports."
            ),
            customer_responsibility=(
                "Terminate TLS on inbound console/API ingress, select compliant model provider "
                "regions, and keep sensitive personal data out of agent-accessible repositories."
            ),
            implementation_modules=(
                "engine/boss_engine/services/streaming_model_gateway.py",
                "engine/boss_engine/services/model_proxy.py",
                "engine/boss_engine/identity/egress_rules.py",
                "engine/boss_engine/services/personal_data_gate.py",
                "engine/boss_engine/identity/redaction.py",
                "engine/boss_engine/services/run_secret_redaction.py",
                "engine/boss_engine/identity/run_data_keys.py",
            ),
            proof_tests=(
                "engine/tests/test_an_agent_session_never_holds_the_model_key.py",
                "engine/tests/test_redaction_masks_every_credential.py",
                "engine/tests/test_run_secret_redaction_866.py",
                "apps/api/tests/test_no_secret_leaves_the_log.py",
                "engine/tests/test_trace_payloads_are_sealed.py",
                "engine/tests/test_no_sql_reads_an_encrypted_column.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
            ),
            related_controls=("DP-4", "DP-6", "DP-7", "DP-8", "LG-7", "NW-4"),
        ),
        ControlSpec(
            control_id="CC6.8",
            domain="Logical and Physical Access Controls",
            title="Prevention and Detection of Unauthorized or Malicious Software",
            owner="BOSS",
            boss_control_summary=(
                "Isolates agent runs under per-run sandbox UIDs and network fences (failing closed "
                "when isolation is unavailable), disables privileged host execution by default, "
                "quarantines unreviewed/schema-changed MCP servers, and screens untrusted tool "
                "results for prompt injection before writes."
            ),
            customer_responsibility=(
                "Keep sandbox isolation enabled, patch host OS/Docker runtimes, and review MCP "
                "servers before marking them approved."
            ),
            implementation_modules=(
                "engine/boss_engine/services/sandbox_identity.py",
                "scripts/sandbox/entrypoint.sh",
                "engine/boss_engine/services/tool_result_screen.py",
                "engine/boss_engine/services/low_trust.py",
                "engine/boss_engine/services/tool_policy_engine.py",
                "engine/boss_engine/services/mcp_registry.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_f1_sandbox_boundary.py",
                "engine/tests/test_sandbox_loopback_isolation_1537.py",
                "engine/tests/test_tool_result_screen.py",
                "engine/tests/test_tool_result_injection_rules.py",
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("IA-13", "NW-2", "NW-8", "SU-2", "SU-3"),
        ),
        ControlSpec(
            control_id="CC7.1",
            domain="System Operations",
            title="Detection and Monitoring of Configuration Changes and Vulnerabilities",
            owner="Shared",
            boss_control_summary=(
                "Provides automated security scan runners (Semgrep, osv-scanner, ZAP), strict "
                "dependency auditing, SBOM generation, automated multi-lens review panels with "
                "mutation testing, and the deterministic BOSS merge-gate runner."
            ),
            customer_responsibility=(
                "Enable the security toolchain for target repositories, track BOSS releases, and "
                "remediate detected vulnerabilities on host infrastructure."
            ),
            implementation_modules=(
                "engine/boss_engine/security_scan/runners.py",
                "engine/boss_engine/services/review_panel.py",
                "engine/boss_engine/services/mutation_gate.py",
                "engine/boss_engine/services/ci_gate.py",
                "scripts/boss_merge_gate.py",
                "scripts/sbom.sh",
                "scripts/deps_audit_strict.py",
            ),
            proof_tests=(
                "engine/tests/test_security_scan_engine.py",
                "engine/tests/test_deps_audit_strict.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
                "engine/tests/test_atboss_pr_review_loop_1546.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SBOM_AND_RELEASE_INTEGRITY.md",
                "docs/enterprise/VULNERABILITY_DISCLOSURE.md",
            ),
            related_controls=("CM-3", "CM-10", "OP-8", "SU-3"),
        ),
        ControlSpec(
            control_id="CC7.2",
            domain="System Operations",
            title="Monitoring of System Components for Anomalies",
            owner="BOSS",
            boss_control_summary=(
                "Maintains an append-only, HMAC-SHA-256 hash-chained security audit log with "
                "database triggers and owner-only ledger purge enforcement, tool-call and secret "
                "access audit logs, redacted activity exports, TLS/SSRF-guarded SIEM forwarding, "
                "and AI SRE overwatch telemetry."
            ),
            customer_responsibility=(
                "Forward security audit logs to an external SIEM or export off-host, configure "
                "host NTP time synchronization, and monitor alerts."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/audit.py",
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/services/ledger_retention.py",
                "engine/boss_engine/services/activity_retention.py",
                "engine/boss_engine/services/ai_sre_overwatch.py",
                "apps/api/app/routers/identity_admin.py",
                "apps/api/app/routers/activity.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_audit_log.py",
                "engine/tests/test_identity_audit_admin_api.py",
                "engine/tests/test_tool_call_audit.py",
                "engine/tests/test_secret_access_log_865.py",
                "engine/tests/test_ledger_purge_owner_only_1544.py",
                "engine/tests/test_siem_forward_1249.py",
                "engine/tests/test_siem_forward_security_1531.py",
                "engine/tests/test_ai_sre_overwatch.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("LG-1", "LG-2", "LG-3", "LG-4", "LG-5", "LG-8"),
        ),
        ControlSpec(
            control_id="CC7.3",
            domain="System Operations",
            title="Evaluation of Security Events to Determine Security Incidents",
            owner="Shared",
            boss_control_summary=(
                "Provides cryptographic audit-chain verification APIs, SIEM event forwarding, "
                "prompt-injection detection holds, and the AI SRE incident squad for automated "
                "alert triage, signal correlation, and root-cause evaluation."
            ),
            customer_responsibility=(
                "Define SIEM alerting thresholds, security escalation paths, and incident "
                "classification criteria."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/identity/audit.py",
                "engine/boss_engine/services/ai_sre.py",
                "engine/boss_engine/services/sre_incident_squad.py",
                "engine/boss_engine/services/tool_result_screen.py",
            ),
            proof_tests=(
                "engine/tests/test_siem_forward_1249.py",
                "engine/tests/test_siem_forward_security_1531.py",
                "engine/tests/test_sre_incident_squad_910.py",
                "engine/tests/test_ai_sre_kernel.py",
                "engine/tests/test_identity_audit_admin_api.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("LG-2", "LG-5", "SU-3"),
        ),
        ControlSpec(
            control_id="CC7.4",
            domain="System Operations",
            title="Response to Identified Security Incidents",
            owner="Shared",
            boss_control_summary=(
                "Enables structured AI SRE runbooks and postmortems, ITSM incident synchronization, "
                "instant cascading revocation of compromised users/passports/delegations, "
                "deployment rollback, and automatic self-fix health rollback."
            ),
            customer_responsibility=(
                "Execute organizational incident response plans, notify stakeholders, and test "
                "containment and recovery procedures."
            ),
            implementation_modules=(
                "engine/boss_engine/services/sre_incident_squad.py",
                "engine/boss_engine/services/sre_runbooks.py",
                "engine/boss_engine/services/sre_postmortem.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
                "engine/boss_engine/identity/delegation.py",
                "engine/boss_engine/services/self_fix_install.py",
                "engine/boss_engine/services/stack_deploy.py",
            ),
            proof_tests=(
                "engine/tests/test_sre_incident_squad_910.py",
                "engine/tests/test_sre_runbooks.py",
                "engine/tests/test_identity_agents_egress_and_cascade.py",
                "engine/tests/test_a_self_fix_that_breaks_health_is_rolled_back.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
                "docs/enterprise/SUPPORT_AND_SLA.md",
            ),
            related_controls=("CM-8", "CM-9", "IA-7", "IA-12"),
        ),
        ControlSpec(
            control_id="CC8.1",
            domain="Change Management",
            title="Authorization, Design, Testing, Approval, and Implementation of Changes",
            owner="BOSS",
            boss_control_summary=(
                "Enforces separation of duties (requesters cannot approve their own production, "
                "code, or spend changes), two-person Tier-3 approvals, human-only approval seats, "
                "independent GitHub merge authorization on exact HEAD SHA, CI workflow protection, "
                "production deploy approval gates, bounded self-fix install tickets, and merge-gate "
                "verification."
            ),
            customer_responsibility=(
                "Assign multiple approval seat holders to end single-person install waivers, "
                "enforce branch protection on the Git host, and configure non-prod autonomy policy."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/approvals.py",
                "engine/boss_engine/identity/approval_delegations.py",
                "engine/boss_engine/services/github_merges.py",
                "engine/boss_engine/services/pr_review_loop.py",
                "engine/boss_engine/services/ci_gate.py",
                "engine/boss_engine/services/autonomy_policy.py",
                "engine/boss_engine/services/deploy_policy.py",
                "engine/boss_engine/services/config_deploy.py",
                "engine/boss_engine/services/self_fix_install.py",
                "packages/specpack/policies/self_fix_paths.yaml",
                "scripts/boss_merge_gate.py",
            ),
            proof_tests=(
                "engine/tests/test_separation_of_duties.py",
                "apps/api/tests/test_identity_approval_seats.py",
                "apps/api/tests/test_github_merge_authorizations.py",
                "engine/tests/test_dev_autonomy_acts_and_logs.py",
                "engine/tests/test_no_self_fix_installs_without_an_approved_decision.py",
                "engine/tests/test_atboss_pr_review_loop_1546.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("CM-1", "CM-2", "CM-3", "CM-4", "CM-5", "CM-8", "CM-9"),
        ),
        ControlSpec(
            control_id="CC9.1",
            domain="Risk Mitigation",
            title="Identification and Mitigation of Business Disruption and Recovery Risks",
            owner="Shared",
            boss_control_summary=(
                "Mitigates operational and financial disruption via encrypted scheduled backups "
                "and restore scripts with held-restore safety, pre-work budget reservations that "
                "pause cleanly at cap, workflow concurrency/admission limits, graceful worker "
                "lease drain, and durable idempotent receipts."
            ),
            customer_responsibility=(
                "Replicate encrypted backups off-host, store backup encryption keys separately, "
                "test disaster recovery drills, and maintain organizational BCP/DR plans."
            ),
            implementation_modules=(
                "engine/boss_engine/services/backup_scheduler.py",
                "scripts/install/backup.sh",
                "scripts/install/restore.sh",
                "engine/boss_engine/services/budget.py",
                "engine/boss_engine/services/spend_limits.py",
                "engine/boss_engine/services/scoped_budgets.py",
                "engine/boss_engine/services/admission.py",
                "engine/boss_engine/services/durable_operations.py",
                "engine/boss_engine/services/receipts.py",
                "apps/worker/boss_worker/runner.py",
            ),
            proof_tests=(
                "scripts/tests/test_encrypted_backups_1530.py",
                "engine/tests/test_backup_scheduler.py",
                "apps/api/tests/test_govern_spend_and_limits_807.py",
                "engine/tests/test_scoped_budgets_863.py",
                "engine/tests/test_workflow_concurrency_limits_1521.py",
                "engine/tests/test_unknown_outcome_never_blind_retries.py",
                "engine/tests/test_run_data_keys_install_and_recovery.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SUPPORT_AND_SLA.md",
            ),
            related_controls=("OP-1", "OP-2", "OP-3", "OP-5", "OP-6"),
        ),
        ControlSpec(
            control_id="CC9.2",
            domain="Risk Mitigation",
            title="Assessment and Management of Risks Associated with Vendors and Partners",
            owner="Shared",
            boss_control_summary=(
                "Supports per-org/project model provider selection (including local models), "
                "gates third-party MCP servers behind URL allowlists and human review/quarantine, "
                "governs enterprise ITSM/IAM connectors, and ships SBOM + strict dependency "
                "auditing for BOSS dependencies."
            ),
            customer_responsibility=(
                "Perform vendor due diligence on chosen LLM providers, Git hosts, and MCP servers, "
                "and review data processing agreements."
            ),
            implementation_modules=(
                "engine/boss_engine/services/org_models.py",
                "engine/boss_engine/services/mcp_registry.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
                "engine/boss_engine/services/api_gateway_onboarding.py",
                "scripts/sbom.sh",
                "scripts/deps_audit_strict.py",
            ),
            proof_tests=(
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
                "engine/tests/test_api_gateway_onboarding_1127_1282.py",
                "engine/tests/test_deps_audit_strict.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SBOM_AND_RELEASE_INTEGRITY.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
                "docs/enterprise/GUIDED_PREVIEW_API_ONBOARDING.md",
            ),
            related_controls=("SU-1", "SU-2", "SU-4", "OP-8"),
        ),
    ),
)

ISO_27001_2022_SPEC = FrameworkSpec(
    key="iso_27001_2022",
    name="ISO/IEC 27001:2022",
    standard_version="ISO/IEC 27001:2022 Annex A",
    description=(
        "Mapping of BOSS software-enforced organizational and technological controls to "
        "ISO/IEC 27001:2022 Annex A controls A.5.15–A.8.32."
    ),
    controls=(
        ControlSpec(
            control_id="A.5.15",
            domain="Organizational Controls",
            title="Access Control",
            owner="BOSS",
            boss_control_summary=(
                "Implements deny-by-default RBAC with explicit permission declarations on every "
                "API route and tool, boot-time coverage enforcement, org/project binding scopes, "
                "and SSO/MFA policy controls."
            ),
            customer_responsibility=(
                "Maintain an access control policy and assign users to least-privilege roles."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/authz.py",
                "engine/boss_engine/identity/roles.py",
                "engine/boss_engine/identity/bindings.py",
                "engine/boss_engine/identity/permissions_gen.py",
                "apps/api/app/identity_guard.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_authz_pdp.py",
                "apps/api/tests/test_identity_enforcement_point.py",
                "engine/tests/test_every_tool_declares_a_permission.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("IA-8", "IA-9"),
        ),
        ControlSpec(
            control_id="A.5.18",
            domain="Organizational Controls",
            title="Access Rights",
            owner="Shared",
            boss_control_summary=(
                "Provides SCIM 2.0 provisioning/deprovisioning with Okta/Entra rehearsal, "
                "immediate cascading session/grant revocation on user disablement, role binding "
                "inspection, and explicit delegation revocation."
            ),
            customer_responsibility=(
                "Execute joiner/mover/leaver workflows in the IdP and conduct periodic access "
                "rights reviews."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/scim.py",
                "engine/boss_engine/identity/sessions.py",
                "engine/boss_engine/identity/delegation.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_authn_scim.py",
                "apps/api/tests/test_identity_authn_signin.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
                "engine/tests/test_identity_agents_egress_and_cascade.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
            ),
            related_controls=("IA-6", "IA-7", "IA-10"),
        ),
        ControlSpec(
            control_id="A.5.24",
            domain="Organizational Controls",
            title="Information Security Incident Management Planning and Preparation",
            owner="Shared",
            boss_control_summary=(
                "Provides the AI SRE incident squad, structured incident runbooks, Overwatch "
                "anomaly detection, automated postmortem generation, SIEM event forwarding, and "
                "ITSM Jira/ServiceNow ticket synchronization."
            ),
            customer_responsibility=(
                "Maintain formal incident response roles, escalation matrices, external "
                "notification procedures, and tabletop exercises."
            ),
            implementation_modules=(
                "engine/boss_engine/services/sre_incident_squad.py",
                "engine/boss_engine/services/sre_runbooks.py",
                "engine/boss_engine/services/sre_postmortem.py",
                "engine/boss_engine/services/ai_sre_overwatch.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
                "engine/boss_engine/identity/siem_forward.py",
            ),
            proof_tests=(
                "engine/tests/test_sre_incident_squad_910.py",
                "engine/tests/test_sre_runbooks.py",
                "engine/tests/test_ai_sre_overwatch.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
                "engine/tests/test_siem_forward_security_1531.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
                "docs/enterprise/VULNERABILITY_DISCLOSURE.md",
            ),
            related_controls=("LG-5", "OP-9"),
        ),
        ControlSpec(
            control_id="A.5.30",
            domain="Organizational Controls",
            title="ICT Readiness for Business Continuity",
            owner="Shared",
            boss_control_summary=(
                "Provides encrypted database/state backups with restore-hold safety, scheduled "
                "pg_dump snapshots, CMK recovery tooling, graceful worker drain on shutdown, "
                "resumable build steps, and durable idempotent operation receipts."
            ),
            customer_responsibility=(
                "Replicate encrypted backups off-host, define RTO/RPO objectives, and run "
                "periodic restore drills."
            ),
            implementation_modules=(
                "engine/boss_engine/services/backup_scheduler.py",
                "scripts/install/backup.sh",
                "scripts/install/restore.sh",
                "engine/boss_engine/identity/run_data_keys.py",
                "engine/boss_engine/services/durable_operations.py",
                "apps/worker/boss_worker/runner.py",
            ),
            proof_tests=(
                "scripts/tests/test_encrypted_backups_1530.py",
                "engine/tests/test_backup_scheduler.py",
                "engine/tests/test_run_data_keys_install_and_recovery.py",
                "engine/tests/test_resumable_build_steps_1515.py",
                "engine/tests/test_unknown_outcome_never_blind_retries.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SUPPORT_AND_SLA.md",
            ),
            related_controls=("OP-3", "OP-5", "OP-6"),
        ),
        ControlSpec(
            control_id="A.8.2",
            domain="Technological Controls",
            title="Privileged Access Rights",
            owner="BOSS",
            boss_control_summary=(
                "Requires MFA for owner/admin/auditor roles and step-up MFA for critical "
                "permissions, runs the application under a non-owner DB role (boss_app), restricts "
                "ledger purge to database owner via SECURITY DEFINER helpers, rotates vault-backed "
                "worker credentials, keeps run_on_host off by default, and prevents agents from "
                "holding provider keys or critical non-delegable permissions."
            ),
            customer_responsibility=(
                "Restrict host root/database-owner access and rotate external API keys."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/authn.py",
                "engine/boss_engine/identity/api_keys.py",
                "engine/boss_engine/identity/passports.py",
                "engine/boss_engine/identity/tokens.py",
                "engine/boss_engine/services/ledger_retention.py",
                "engine/boss_engine/services/model_proxy.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_f3_authn_security.py",
                "engine/tests/test_the_app_role_cannot_change_the_schema.py",
                "engine/tests/test_the_install_connects_as_the_app_role.py",
                "engine/tests/test_ledger_purge_owner_only_1544.py",
                "engine/tests/test_install_credentials_1536.py",
                "engine/tests/test_identity_agents_tokens.py",
                "engine/tests/test_an_agent_session_never_holds_the_model_key.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("IA-3", "IA-8", "IA-11", "IA-12", "IA-13", "NW-4"),
        ),
        ControlSpec(
            control_id="A.8.9",
            domain="Technological Controls",
            title="Configuration Management",
            owner="Shared",
            boss_control_summary=(
                "Governs safety, resource-plane, and self-fix protected-path configurations via "
                "versioned YAML policy packs, validates repository onboarding via API-gateway "
                "readiness packs, and enforces deterministic merge-gate configuration verification."
            ),
            customer_responsibility=(
                "Manage host OS, container daemon, and TLS reverse-proxy configuration baselines."
            ),
            implementation_modules=(
                "packages/specpack/policies/default_safety.yaml",
                "packages/specpack/policies/resource_plane_policy.yaml",
                "packages/specpack/policies/self_fix_paths.yaml",
                "engine/boss_engine/services/api_gateway_onboarding.py",
                "engine/boss_engine/services/config_deploy.py",
                "scripts/boss_merge_gate.py",
            ),
            proof_tests=(
                "engine/tests/test_api_gateway_onboarding_1127_1282.py",
                "engine/tests/test_no_self_fix_installs_without_an_approved_decision.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/GUIDED_PREVIEW_API_ONBOARDING.md",
            ),
            related_controls=("CM-8", "OP-7"),
        ),
        ControlSpec(
            control_id="A.8.15",
            domain="Technological Controls",
            title="Logging",
            owner="BOSS",
            boss_control_summary=(
                "Captures security events in an append-only, HMAC-SHA-256 hash-chained log with "
                "DB triggers, logs every tool call and secret access in append-only tables, "
                "restricts ledger purge to the DB owner, redacts credentials from exports, and "
                "preserves retention pruning checkpoints."
            ),
            customer_responsibility=(
                "Export or stream logs off-host and configure retention periods per policy."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/audit.py",
                "engine/boss_engine/identity/hygiene.py",
                "engine/boss_engine/identity/redaction.py",
                "engine/boss_engine/services/ledger_retention.py",
                "engine/boss_engine/services/activity_retention.py",
                "apps/api/app/routers/identity_admin.py",
                "apps/api/app/routers/activity.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_audit_log.py",
                "engine/tests/test_identity_audit_admin_api.py",
                "engine/tests/test_tool_call_audit.py",
                "engine/tests/test_secret_access_log_865.py",
                "engine/tests/test_ledger_purge_owner_only_1544.py",
                "apps/api/tests/test_no_secret_leaves_the_log.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("LG-1", "LG-2", "LG-3", "LG-4", "LG-7", "LG-8"),
        ),
        ControlSpec(
            control_id="A.8.16",
            domain="Technological Controls",
            title="Monitoring Activities",
            owner="Shared",
            boss_control_summary=(
                "Forwards hash-chained security events to external SIEM collectors with TLS and "
                "SSRF protection, monitors operational health via AI SRE Overwatch and incident "
                "squad workflows, and tracks spend/concurrency thresholds."
            ),
            customer_responsibility=(
                "Configure HTTPS SIEM and telemetry endpoints and actively monitor alerts."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/services/ai_sre_overwatch.py",
                "engine/boss_engine/services/sre_incident_squad.py",
                "engine/boss_engine/services/spend_limits.py",
            ),
            proof_tests=(
                "engine/tests/test_siem_forward_1249.py",
                "engine/tests/test_siem_forward_security_1531.py",
                "engine/tests/test_ai_sre_overwatch.py",
                "engine/tests/test_sre_incident_squad_910.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
            ),
            related_controls=("LG-5", "LG-6", "OP-1"),
        ),
        ControlSpec(
            control_id="A.8.20",
            domain="Technological Controls",
            title="Networks Security",
            owner="Shared",
            boss_control_summary=(
                "Enforces sandbox egress allowlists blocking private and cloud metadata targets, "
                "per-run-UID IPv4/IPv6 loopback isolation between concurrent runs and control-plane "
                "ports, SSH TOFU host-key verification, org-level MCP URL allowlists, and "
                "corporate proxy/custom CA support."
            ),
            customer_responsibility=(
                "Terminate TLS on inbound proxies, maintain host firewalls, and review egress "
                "allowlist additions."
            ),
            implementation_modules=(
                "apps/egress/boss_egress/connect.py",
                "apps/egress/boss_egress/proxy.py",
                "scripts/sandbox/entrypoint.sh",
                "engine/boss_engine/services/enterprise_network.py",
                "engine/boss_engine/services/ssh_host_adapter.py",
                "engine/boss_engine/services/mcp_registry.py",
            ),
            proof_tests=(
                "engine/tests/test_egress_enterprise_fence.py",
                "engine/tests/test_sandbox_loopback_isolation_1537.py",
                "engine/tests/test_sandbox_network_fence.py",
                "engine/tests/test_ssh_host_key_verification_1529.py",
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("NW-1", "NW-2", "NW-3", "NW-5", "NW-6", "DP-7"),
        ),
        ControlSpec(
            control_id="A.8.24",
            domain="Technological Controls",
            title="Use of Cryptography",
            owner="BOSS",
            boss_control_summary=(
                "Uses AES-256-GCM AAD-bound envelope encryption for the identity vault and CMK "
                "run-data encryption (sealing traces and build artifacts), rotating Ed25519 "
                "signing keys with overlap, argon2id password hashing, HMAC-SHA-256 audit chains "
                "and webhooks, and encrypted backup archives."
            ),
            customer_responsibility=(
                "Safeguard master.key / external KMS credentials separately from database and "
                "backup storage, and provide TLS on inbound ingress."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/vault.py",
                "engine/boss_engine/identity/run_data_keys.py",
                "engine/boss_engine/identity/signing_keys.py",
                "engine/boss_engine/identity/passwords.py",
                "engine/boss_engine/identity/audit.py",
                "engine/boss_engine/services/secret_backends.py",
                "scripts/install/backup.sh",
            ),
            proof_tests=(
                "engine/tests/test_identity_agents_vault_and_grants.py",
                "engine/tests/test_run_data_keys.py",
                "engine/tests/test_run_data_keys_install_and_recovery.py",
                "engine/tests/test_no_sql_reads_an_encrypted_column.py",
                "engine/tests/test_trace_payloads_are_sealed.py",
                "engine/tests/test_identity_agents_tokens.py",
                "engine/tests/test_identity_authn_unit.py",
                "scripts/tests/test_encrypted_backups_1530.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("DP-1", "DP-2", "DP-3", "DP-4", "DP-5", "DP-6", "IA-4"),
        ),
        ControlSpec(
            control_id="A.8.25",
            domain="Technological Controls",
            title="Secure Development Life Cycle",
            owner="Shared",
            boss_control_summary=(
                "Embeds automated code/security/consistency review panels, mutation testing of "
                "frozen tests, CI gate enforcement, Semgrep/osv-scanner/ZAP security scan "
                "runners, `@boss` PR review loops, SBOM generation, and the deterministic "
                "BOSS merge-gate runner."
            ),
            customer_responsibility=(
                "Provide repository CI checks, enable the security toolchain, and enforce Git "
                "host branch protection."
            ),
            implementation_modules=(
                "engine/boss_engine/services/review_panel.py",
                "engine/boss_engine/services/mutation_gate.py",
                "engine/boss_engine/services/ci_gate.py",
                "engine/boss_engine/services/pr_review_loop.py",
                "engine/boss_engine/security_scan/runners.py",
                "scripts/boss_merge_gate.py",
                "scripts/sbom.sh",
                "scripts/deps_audit_strict.py",
            ),
            proof_tests=(
                "engine/tests/test_security_scan_engine.py",
                "engine/tests/test_deps_audit_strict.py",
                "engine/tests/test_atboss_pr_review_loop_1546.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SBOM_AND_RELEASE_INTEGRITY.md",
            ),
            related_controls=("CM-3", "CM-10", "OP-8", "SU-4"),
        ),
        ControlSpec(
            control_id="A.8.32",
            domain="Technological Controls",
            title="Change Management",
            owner="BOSS",
            boss_control_summary=(
                "Enforces separation of duties, human-only approval seats with Tier-3 two-person "
                "sign-off, independent merge authorization bound to exact PR HEAD SHA, mandatory "
                "human review of `.github/workflows/` changes, production deploy approval with "
                "rollback, bounded self-fix install tickets, and durable idempotent receipts."
            ),
            customer_responsibility=(
                "Assign multiple approval seat holders, configure non-production autonomy modes, "
                "and review any break-glass or forced-merge events."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/approvals.py",
                "engine/boss_engine/services/github_merges.py",
                "engine/boss_engine/services/ci_gate.py",
                "engine/boss_engine/services/autonomy_policy.py",
                "engine/boss_engine/services/deploy_policy.py",
                "engine/boss_engine/services/stack_deploy.py",
                "engine/boss_engine/services/self_fix_install.py",
                "engine/boss_engine/services/durable_operations.py",
            ),
            proof_tests=(
                "engine/tests/test_separation_of_duties.py",
                "apps/api/tests/test_identity_approval_seats.py",
                "apps/api/tests/test_github_merge_authorizations.py",
                "engine/tests/test_dev_autonomy_acts_and_logs.py",
                "engine/tests/test_no_self_fix_installs_without_an_approved_decision.py",
                "engine/tests/test_a_self_fix_that_breaks_health_is_rolled_back.py",
                "engine/tests/test_unknown_outcome_never_blind_retries.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("CM-1", "CM-2", "CM-4", "CM-5", "CM-6", "CM-8", "CM-9", "OP-6"),
        ),
    ),
)

NIST_AI_RMF_1_0_SPEC = FrameworkSpec(
    key="nist_ai_rmf_1_0",
    name="NIST AI RMF 1.0",
    standard_version="NIST AI 100-1 (January 2023)",
    description=(
        "Mapping of BOSS autonomous agent governance, safety boundaries, evaluation, "
        "accountability, and operational risk management controls across NIST AI RMF 1.0 "
        "(GOVERN 1.1–1.5, MAP 1.1–5.1, MEASURE 2.1–2.11, MANAGE 1.1–4.1)."
    ),
    controls=(
        # ---- GOVERN 1.1 - 1.5 ----
        ControlSpec(
            control_id="GOVERN 1.1",
            domain="GOVERN",
            title="Legal and Regulatory Requirements Involving AI Are Understood and Documented",
            owner="Shared",
            boss_control_summary=(
                "Documents explicit software control boundaries, data flows, residual risks, "
                "CAIQ v4 answers, and machine-verifiable SOC 2 / ISO 27001 / NIST AI RMF evidence "
                "packs without overclaiming third-party certifications."
            ),
            customer_responsibility=(
                "Map sector-specific regulatory obligations (e.g. HIPAA, PCI, EU AI Act) to "
                "self-hosted BOSS deployment policies."
            ),
            implementation_modules=(
                "engine/boss_engine/services/compliance_evidence.py",
                "packages/specpack/policies/default_safety.yaml",
            ),
            proof_tests=(
                "engine/tests/test_identity_audit_log.py",
                "apps/api/tests/test_identity_enforcement_point.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("GRC-b", "GRC-c"),
        ),
        ControlSpec(
            control_id="GOVERN 1.2",
            domain="GOVERN",
            title="Trustworthy AI Characteristics Integrated into Policies and Processes",
            owner="BOSS",
            boss_control_summary=(
                "Encodes deterministic safety, resource-plane, autonomy, and tool policies as "
                "versioned specifications enforced by default across every API route, engine "
                "tool, and agent passport."
            ),
            customer_responsibility=(
                "Review policy defaults and tailor org/project safety settings to internal risk "
                "appetite."
            ),
            implementation_modules=(
                "packages/specpack/policies/default_safety.yaml",
                "packages/specpack/policies/resource_plane_policy.yaml",
                "engine/boss_engine/services/autonomy_policy.py",
                "engine/boss_engine/services/tool_policy_engine.py",
                "engine/boss_engine/identity/authz.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_authz_pdp.py",
                "engine/tests/test_every_tool_declares_a_permission.py",
                "engine/tests/test_dev_autonomy_acts_and_logs.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("IA-8", "IA-9", "CM-5", "CM-6"),
        ),
        ControlSpec(
            control_id="GOVERN 1.3",
            domain="GOVERN",
            title="Risk Management Activities Scaled to Risk Tolerance",
            owner="BOSS",
            boss_control_summary=(
                "Applies tiered human approval gates (Tier 1–3 with dual human sign-off for "
                "Tier 3), strict separation of duties, mandatory human approval on production "
                "and unknown targets, and configurable non-production autonomy modes."
            ),
            customer_responsibility=(
                "Assign independent approval seat holders and select appropriate non-production "
                "autonomy modes (`ask`, `act_capped`, or `act`)."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/approvals.py",
                "engine/boss_engine/services/autonomy_policy.py",
                "engine/boss_engine/services/deploy_policy.py",
                "engine/boss_engine/services/github_merges.py",
            ),
            proof_tests=(
                "engine/tests/test_separation_of_duties.py",
                "apps/api/tests/test_identity_approval_seats.py",
                "engine/tests/test_dev_autonomy_acts_and_logs.py",
                "apps/api/tests/test_github_merge_authorizations.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("CM-1", "CM-2", "CM-5", "CM-6"),
        ),
        ControlSpec(
            control_id="GOVERN 1.4",
            domain="GOVERN",
            title="Transparent Risk Management Processes, Outcomes, and Auditability",
            owner="BOSS",
            boss_control_summary=(
                "Records every AI decision, tool invocation, secret lease, and security event in "
                "append-only ledgers (hash-chained audit log, decision ledger, tool-call audit) "
                "with unified run inspection and owner-only purge protection."
            ),
            customer_responsibility=(
                "Retain exported audit trails and review high-risk decision records."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/audit.py",
                "engine/boss_engine/kernel/ledger.py",
                "apps/api/app/routers/run_inspector.py",
                "engine/boss_engine/services/ledger_retention.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_audit_log.py",
                "engine/tests/test_the_decision_ledger_is_append_only.py",
                "engine/tests/test_tool_call_audit.py",
                "engine/tests/test_ledger_purge_owner_only_1544.py",
                "engine/tests/test_workflows_sdk_and_inspector_1517.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
            ),
            related_controls=("LG-1", "LG-2", "LG-3"),
        ),
        ControlSpec(
            control_id="GOVERN 1.5",
            domain="GOVERN",
            title="Ongoing Monitoring and Periodic Review of AI Risk Controls",
            owner="Shared",
            boss_control_summary=(
                "Continuously verifies control drift via deterministic compliance-evidence "
                "checks, SIEM streaming, AI SRE Overwatch monitoring, and automated merge-gate "
                "validation on changes."
            ),
            customer_responsibility=(
                "Schedule periodic governance reviews and connect SIEM/alerting channels."
            ),
            implementation_modules=(
                "engine/boss_engine/services/compliance_evidence.py",
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/services/ai_sre_overwatch.py",
                "scripts/boss_merge_gate.py",
            ),
            proof_tests=(
                "engine/tests/test_siem_forward_security_1531.py",
                "engine/tests/test_ai_sre_overwatch.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("LG-5", "CM-3"),
        ),
        # ---- MAP 1.1 - 5.1 ----
        ControlSpec(
            control_id="MAP 1.1",
            domain="MAP",
            title="Intended Purposes, Context, and Human Sponsorship Are Documented",
            owner="Shared",
            boss_control_summary=(
                "Requires every autonomous agent to operate under a human-sponsored passport, "
                "scopes curated agency crew bundles to explicit roles/playbooks, and documents "
                "system trust boundaries and onboarding readiness."
            ),
            customer_responsibility=(
                "Approve intended business use cases and assign accountable human sponsors to "
                "every deployed agent crew."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/passports.py",
                "engine/boss_engine/services/agency_crews.py",
                "engine/boss_engine/services/api_gateway_onboarding.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_agents_tokens.py",
                "engine/tests/test_agency_crew_bundles_1548.py",
                "engine/tests/test_api_gateway_onboarding_1127_1282.py",
            ),
            enterprise_docs=(
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
                "docs/enterprise/GUIDED_PREVIEW_API_ONBOARDING.md",
            ),
            related_controls=("IA-12", "DSP-a"),
        ),
        ControlSpec(
            control_id="MAP 2.1",
            domain="MAP",
            title="Specific AI Tasks, Methods, and Capability Ceilings Are Defined",
            owner="BOSS",
            boss_control_summary=(
                "Defines typed workflow steps, explicit tool permission declarations, and "
                "passport capability ceilings so each agent role can invoke only declared "
                "delegable permissions within its consented grant."
            ),
            customer_responsibility=(
                "Review custom agent role ceilings and workflow definitions before production use."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/passports.py",
                "engine/boss_engine/identity/permissions_gen.py",
                "engine/boss_engine/identity/delegation.py",
                "engine/boss_engine/services/tool_policy_engine.py",
            ),
            proof_tests=(
                "engine/tests/test_every_tool_declares_a_permission.py",
                "engine/tests/test_identity_agents_tokens.py",
                "engine/tests/test_workflows_sdk_and_inspector_1517.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
            ),
            related_controls=("IA-9", "IA-12"),
        ),
        ControlSpec(
            control_id="MAP 3.1",
            domain="MAP",
            title="Intended AI Functionality, Economics, and Operational Bounds Examined",
            owner="Shared",
            boss_control_summary=(
                "Enforces explicit budget quotes, pre-execution spend reservations, scoped "
                "project/org caps, and guided onboarding previews so operators evaluate expected "
                "value and cost bounds before autonomous execution."
            ),
            customer_responsibility=(
                "Set organizational budget caps and evaluate ROI against approved use cases."
            ),
            implementation_modules=(
                "engine/boss_engine/services/budget.py",
                "engine/boss_engine/services/spend_limits.py",
                "engine/boss_engine/services/scoped_budgets.py",
                "engine/boss_engine/services/api_gateway_onboarding.py",
            ),
            proof_tests=(
                "apps/api/tests/test_govern_spend_and_limits_807.py",
                "engine/tests/test_scoped_budgets_863.py",
                "engine/tests/test_api_gateway_onboarding_1127_1282.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/GUIDED_PREVIEW_API_ONBOARDING.md",
            ),
            related_controls=("OP-1",),
        ),
        ControlSpec(
            control_id="MAP 4.1",
            domain="MAP",
            title="Third-Party AI, Data, and Software Component Risks Mapped",
            owner="Shared",
            boss_control_summary=(
                "Maps third-party model providers, MCP servers, ITSM/IAM connectors, and OSS "
                "dependencies via STRIDE threat modeling, per-org model provider configuration, "
                "MCP URL allowlists/review quarantine, and SBOM/dependency auditing."
            ),
            customer_responsibility=(
                "Assess chosen external LLM providers, review MCP server schemas, and monitor "
                "SBOM advisories."
            ),
            implementation_modules=(
                "engine/boss_engine/services/org_models.py",
                "engine/boss_engine/services/mcp_registry.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
                "scripts/sbom.sh",
                "scripts/deps_audit_strict.py",
            ),
            proof_tests=(
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
                "engine/tests/test_deps_audit_strict.py",
            ),
            enterprise_docs=(
                "docs/enterprise/THREAT_MODEL.md",
                "docs/enterprise/SBOM_AND_RELEASE_INTEGRITY.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
            ),
            related_controls=("SU-1", "SU-2", "SU-4", "OP-8"),
        ),
        ControlSpec(
            control_id="MAP 5.1",
            domain="MAP",
            title="Likelihood and Magnitude of Identified Impacts Assessed and Documented",
            owner="Shared",
            boss_control_summary=(
                "Maintains a living STRIDE threat model with explicit residual risk ratings, "
                "screens launch briefs for personal data exposure, and classifies untrusted tool "
                "outputs as low-trust for prompt-injection screening."
            ),
            customer_responsibility=(
                "Review documented residual risks against internal impact thresholds before "
                "deploying on sensitive repositories."
            ),
            implementation_modules=(
                "engine/boss_engine/services/personal_data_gate.py",
                "engine/boss_engine/services/low_trust.py",
                "engine/boss_engine/services/tool_result_screen.py",
            ),
            proof_tests=(
                "engine/tests/test_tool_result_screen.py",
                "engine/tests/test_tool_result_injection_rules.py",
            ),
            enterprise_docs=(
                "docs/enterprise/THREAT_MODEL.md",
                "docs/enterprise/CONTROLS.md",
            ),
            related_controls=("DP-8", "SU-3"),
        ),
        # ---- MEASURE 2.1 - 2.11 ----
        ControlSpec(
            control_id="MEASURE 2.1",
            domain="MEASURE",
            title="TEVV Test Sets, Metrics, and Evaluation Tools Documented",
            owner="BOSS",
            boss_control_summary=(
                "Provides deterministic evaluation harnesses, workflow SDK test fixtures, "
                "mutation-testing gates on frozen tests, and cryptographically fingerprinted "
                "security/governance proof suites."
            ),
            customer_responsibility=(
                "Maintain domain-specific acceptance tests and review evaluation baselines."
            ),
            implementation_modules=(
                "engine/boss_engine/services/eval_harness.py",
                "engine/boss_engine/services/mutation_gate.py",
                "engine/boss_engine/services/compliance_evidence.py",
            ),
            proof_tests=(
                "engine/tests/test_workflows_sdk_and_inspector_1517.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("CM-3", "AIS-b"),
        ),
        ControlSpec(
            control_id="MEASURE 2.5",
            domain="MEASURE",
            title="AI System Demonstrated to Be Valid and Reliable",
            owner="BOSS",
            boss_control_summary=(
                "Validates agent outputs before merge through multi-lens review panels, CI gate "
                "enforcement, `@boss` PR review loops, deterministic merge-gate runs, and "
                "idempotent receipt reconciliation for unknown external outcomes."
            ),
            customer_responsibility=(
                "Supply authoritative CI test suites for managed repositories."
            ),
            implementation_modules=(
                "engine/boss_engine/services/review_panel.py",
                "engine/boss_engine/services/ci_gate.py",
                "engine/boss_engine/services/pr_review_loop.py",
                "engine/boss_engine/services/durable_operations.py",
                "scripts/boss_merge_gate.py",
            ),
            proof_tests=(
                "engine/tests/test_atboss_pr_review_loop_1546.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
                "engine/tests/test_unknown_outcome_never_blind_retries.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
            ),
            related_controls=("CM-3", "OP-6"),
        ),
        ControlSpec(
            control_id="MEASURE 2.6",
            domain="MEASURE",
            title="AI System Evaluated Regularly for Safety Risks",
            owner="BOSS",
            boss_control_summary=(
                "Continuously verifies prompt-injection detection rules, per-run sandbox UID and "
                "loopback isolation, egress boundary refusal, and separation-of-duties invariants "
                "via automated regression tests."
            ),
            customer_responsibility=(
                "Consider enabling model-based prompt screening on untrusted repositories and "
                "running untrusted code in isolated microVM lanes."
            ),
            implementation_modules=(
                "engine/boss_engine/services/tool_result_screen.py",
                "engine/boss_engine/services/sandbox_identity.py",
                "scripts/sandbox/entrypoint.sh",
                "apps/egress/boss_egress/connect.py",
                "engine/boss_engine/identity/approvals.py",
            ),
            proof_tests=(
                "engine/tests/test_tool_result_screen.py",
                "engine/tests/test_tool_result_injection_rules.py",
                "engine/tests/test_identity_f1_sandbox_boundary.py",
                "engine/tests/test_sandbox_loopback_isolation_1537.py",
                "engine/tests/test_egress_enterprise_fence.py",
                "engine/tests/test_separation_of_duties.py",
            ),
            enterprise_docs=(
                "docs/enterprise/THREAT_MODEL.md",
                "docs/enterprise/CONTROLS.md",
            ),
            related_controls=("NW-2", "NW-3", "SU-3", "CM-1"),
        ),
        ControlSpec(
            control_id="MEASURE 2.7",
            domain="MEASURE",
            title="AI System Security and Resilience Evaluated and Documented",
            owner="BOSS",
            boss_control_summary=(
                "Tests security and resilience controls including Semgrep/osv-scanner/ZAP scans, "
                "SIEM SSRF guards, SSH TOFU verification, MCP URL allowlists, non-owner DB role "
                "confinement, rotating worker credentials, and encrypted backup/restore."
            ),
            customer_responsibility=(
                "Conduct independent penetration testing and periodic backup restore exercises."
            ),
            implementation_modules=(
                "engine/boss_engine/security_scan/runners.py",
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/services/ssh_host_adapter.py",
                "engine/boss_engine/services/mcp_registry.py",
                "scripts/install/backup.sh",
            ),
            proof_tests=(
                "engine/tests/test_security_scan_engine.py",
                "engine/tests/test_siem_forward_security_1531.py",
                "engine/tests/test_ssh_host_key_verification_1529.py",
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
                "engine/tests/test_the_app_role_cannot_change_the_schema.py",
                "engine/tests/test_install_credentials_1536.py",
                "scripts/tests/test_encrypted_backups_1530.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
                "docs/enterprise/SBOM_AND_RELEASE_INTEGRITY.md",
            ),
            related_controls=("CM-10", "LG-5", "OP-3"),
        ),
        ControlSpec(
            control_id="MEASURE 2.8",
            domain="MEASURE",
            title="Risks Associated with Transparency and Accountability Examined",
            owner="BOSS",
            boss_control_summary=(
                "Verifies tamper-evident HMAC hash chains on security audit logs, immutable "
                "tool-call/secret-access logs, owner-only ledger purge enforcement, and clean "
                "redacted audit/activity exports."
            ),
            customer_responsibility=(
                "Verify audit chains periodically and archive exports off-host."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/audit.py",
                "engine/boss_engine/services/ledger_retention.py",
                "apps/api/app/routers/identity_admin.py",
                "apps/api/app/routers/activity.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_audit_log.py",
                "engine/tests/test_identity_audit_admin_api.py",
                "engine/tests/test_tool_call_audit.py",
                "engine/tests/test_secret_access_log_865.py",
                "engine/tests/test_ledger_purge_owner_only_1544.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("LG-1", "LG-2", "LG-3", "LG-4"),
        ),
        ControlSpec(
            control_id="MEASURE 2.10",
            domain="MEASURE",
            title="Privacy Risks of the AI System Examined and Documented",
            owner="Shared",
            boss_control_summary=(
                "Redacts credentials across logs, exports, and run streams, seals run payloads "
                "and traces with CMK envelope encryption, screens launch briefs for personal "
                "data, and keeps all primary data on the customer's self-hosted installation."
            ),
            customer_responsibility=(
                "Avoid storing regulated PII in repositories read by agents, configure compliant "
                "model provider regions or local models, and manage data subject requests."
            ),
            implementation_modules=(
                "engine/boss_engine/services/personal_data_gate.py",
                "engine/boss_engine/identity/redaction.py",
                "engine/boss_engine/services/run_secret_redaction.py",
                "engine/boss_engine/identity/run_data_keys.py",
            ),
            proof_tests=(
                "engine/tests/test_redaction_masks_every_credential.py",
                "engine/tests/test_run_secret_redaction_866.py",
                "apps/api/tests/test_no_secret_leaves_the_log.py",
                "engine/tests/test_run_data_keys.py",
                "engine/tests/test_trace_payloads_are_sealed.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ARCHITECTURE_AND_DATA_FLOWS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("DP-4", "DP-8", "DP-10", "LG-7"),
        ),
        ControlSpec(
            control_id="MEASURE 2.11",
            domain="MEASURE",
            title="Decision Quality, Bounded Autonomy, and Human Oversight Evaluated",
            owner="BOSS",
            boss_control_summary=(
                "Evaluates autonomous proposals through multi-perspective review panels, enforces "
                "human-only approval seats (excluding API keys and agents), blocks delegation of "
                "critical/merge/deploy/budget approvals, and enforces strict permission ceilings."
            ),
            customer_responsibility=(
                "Review escalated decisions and maintain diverse human reviewers for critical "
                "approval seats."
            ),
            implementation_modules=(
                "engine/boss_engine/services/review_panel.py",
                "engine/boss_engine/identity/approvals.py",
                "engine/boss_engine/identity/approval_delegations.py",
                "engine/boss_engine/identity/tokens.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_approval_seats.py",
                "engine/tests/test_separation_of_duties.py",
                "engine/tests/test_identity_agents_tokens.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("CM-1", "CM-3", "IA-12", "IAM-i"),
        ),
        # ---- MANAGE 1.1 - 4.1 ----
        ControlSpec(
            control_id="MANAGE 1.1",
            domain="MANAGE",
            title="Determination of Whether AI System Achieves Intended Objectives",
            owner="Shared",
            boss_control_summary=(
                "Requires changes to satisfy automated CI/review/merge-gate verification and "
                "independent human merge authorization bound to exact commit SHA before shipping."
            ),
            customer_responsibility=(
                "Define repository acceptance criteria and review release outcomes."
            ),
            implementation_modules=(
                "engine/boss_engine/services/github_merges.py",
                "engine/boss_engine/services/ci_gate.py",
                "scripts/boss_merge_gate.py",
            ),
            proof_tests=(
                "apps/api/tests/test_github_merge_authorizations.py",
                "scripts/tests/test_boss_merge_gate_1547.py",
                "engine/tests/test_atboss_pr_review_loop_1546.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
            ),
            related_controls=("CM-2", "CM-3"),
        ),
        ControlSpec(
            control_id="MANAGE 1.3",
            domain="MANAGE",
            title="High-Priority AI Risk Responses Planned and Enforced",
            owner="BOSS",
            boss_control_summary=(
                "Enforces Tier-3 two-person approvals for high-impact changes, pauses work "
                "deterministically when budget reservations hit spend caps, and provides AI SRE "
                "incident squad runbooks for rapid high-severity remediation."
            ),
            customer_responsibility=(
                "Configure spend ceilings, Tier-3 approval seats, and on-call escalation paths."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/approvals.py",
                "engine/boss_engine/services/budget.py",
                "engine/boss_engine/services/spend_limits.py",
                "engine/boss_engine/services/sre_incident_squad.py",
                "engine/boss_engine/services/sre_runbooks.py",
            ),
            proof_tests=(
                "apps/api/tests/test_identity_approval_seats.py",
                "apps/api/tests/test_govern_spend_and_limits_807.py",
                "engine/tests/test_sre_incident_squad_910.py",
                "engine/tests/test_sre_runbooks.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SUPPORT_AND_SLA.md",
            ),
            related_controls=("CM-1", "OP-1"),
        ),
        ControlSpec(
            control_id="MANAGE 2.2",
            domain="MANAGE",
            title="Mechanisms to Sustain Value and Operational Continuity of Deployed AI",
            owner="Shared",
            boss_control_summary=(
                "Sustains reliable operation via workflow concurrency limits, resumable build "
                "steps, graceful worker lease drain, durable idempotent receipts, and encrypted "
                "backups with held-restore safety."
            ),
            customer_responsibility=(
                "Size host compute appropriately, replicate encrypted backups off-host, and "
                "schedule upgrades."
            ),
            implementation_modules=(
                "engine/boss_engine/services/admission.py",
                "engine/boss_engine/services/backup_scheduler.py",
                "engine/boss_engine/services/durable_operations.py",
                "apps/worker/boss_worker/runner.py",
                "scripts/install/backup.sh",
                "scripts/install/restore.sh",
            ),
            proof_tests=(
                "engine/tests/test_workflow_concurrency_limits_1521.py",
                "engine/tests/test_resumable_build_steps_1515.py",
                "engine/tests/test_unknown_outcome_never_blind_retries.py",
                "scripts/tests/test_encrypted_backups_1530.py",
                "engine/tests/test_backup_scheduler.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/SUPPORT_AND_SLA.md",
            ),
            related_controls=("OP-2", "OP-3", "OP-5", "OP-6"),
        ),
        ControlSpec(
            control_id="MANAGE 2.4",
            domain="MANAGE",
            title="Mechanisms to Supersede, Disengage, or Deactivate Misbehaving AI",
            owner="BOSS",
            boss_control_summary=(
                "Supports instant cascading revocation of agent passports and delegations, "
                "immediate SCIM user disablement, fail-closed refusal when sandbox isolation is "
                "missing, automatic health rollback of self-fixes, and deploy rollback."
            ),
            customer_responsibility=(
                "Exercise emergency kill/revocation procedures when anomalous behavior is observed."
            ),
            implementation_modules=(
                "engine/boss_engine/identity/passports.py",
                "engine/boss_engine/identity/delegation.py",
                "engine/boss_engine/identity/scim.py",
                "engine/boss_engine/services/self_fix_install.py",
                "engine/boss_engine/services/stack_deploy.py",
            ),
            proof_tests=(
                "engine/tests/test_identity_agents_egress_and_cascade.py",
                "apps/api/tests/test_identity_authn_scim.py",
                "engine/tests/test_identity_f1_sandbox_boundary.py",
                "engine/tests/test_a_self_fix_that_breaks_health_is_rolled_back.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/THREAT_MODEL.md",
            ),
            related_controls=("IA-7", "IA-12", "CM-8", "CM-9", "NW-2"),
        ),
        ControlSpec(
            control_id="MANAGE 3.1",
            domain="MANAGE",
            title="Third-Party AI Resource Risks Monitored and Controlled",
            owner="Shared",
            boss_control_summary=(
                "Controls third-party AI and tool integrations through org-level MCP URL "
                "allowlists, MCP caller authentication and review quarantine, credential-injecting "
                "egress/model proxies, per-org model provider controls, and governed ITSM/IAM "
                "connectors."
            ),
            customer_responsibility=(
                "Maintain approved vendor/MCP lists and monitor third-party provider advisories."
            ),
            implementation_modules=(
                "engine/boss_engine/services/mcp_registry.py",
                "engine/boss_engine/services/model_proxy.py",
                "engine/boss_engine/services/org_models.py",
                "engine/boss_engine/connectors/itsm_enterprise.py",
                "apps/egress/boss_egress/proxy.py",
            ),
            proof_tests=(
                "engine/tests/test_mcp_auth_and_allowlist_1532.py",
                "engine/tests/test_an_agent_session_never_holds_the_model_key.py",
                "engine/tests/test_itsm_iam_connectors_1549.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/ITSM_IAM_TURNKEY_CONNECTORS.md",
            ),
            related_controls=("SU-1", "SU-2", "NW-4"),
        ),
        ControlSpec(
            control_id="MANAGE 4.1",
            domain="MANAGE",
            title="Post-Deployment Monitoring and Operator Feedback Mechanisms",
            owner="Shared",
            boss_control_summary=(
                "Operates continuous post-deployment monitoring through AI SRE Overwatch, "
                "automated incident postmortems, SIEM security event forwarding, audit-log "
                "export/verification, and the live compliance-evidence API and CI drift checker."
            ),
            customer_responsibility=(
                "Review postmortems, SIEM alerts, and living compliance evidence reports on a "
                "regular operational cadence."
            ),
            implementation_modules=(
                "engine/boss_engine/services/ai_sre_overwatch.py",
                "engine/boss_engine/services/sre_postmortem.py",
                "engine/boss_engine/identity/siem_forward.py",
                "engine/boss_engine/services/compliance_evidence.py",
                "apps/api/app/routers/identity_admin.py",
            ),
            proof_tests=(
                "engine/tests/test_ai_sre_overwatch.py",
                "engine/tests/test_sre_incident_squad_910.py",
                "engine/tests/test_siem_forward_1249.py",
                "engine/tests/test_identity_audit_admin_api.py",
            ),
            enterprise_docs=(
                "docs/enterprise/CONTROLS.md",
                "docs/enterprise/QUESTIONNAIRE_CAIQ_V4.md",
            ),
            related_controls=("LG-2", "LG-5", "LG-6"),
        ),
    ),
)

DEFAULT_FRAMEWORKS: tuple[FrameworkSpec, ...] = (
    SOC2_TYPE_II_SPEC,
    ISO_27001_2022_SPEC,
    NIST_AI_RMF_1_0_SPEC,
)


# ---------------------------------------------------------------------------
# Manifest Generation & Verification
# ---------------------------------------------------------------------------


def build_compliance_manifest(
    repo_root: Optional[Path | str] = None,
    *,
    frameworks: Optional[Sequence[FrameworkSpec]] = None,
) -> dict[str, Any]:
    """Build the complete deterministic enterprise compliance evidence manifest.

    Fails closed: if any referenced implementation module, proof test file, or
    enterprise document is missing on disk — or if ``tests/identity/matrix.yaml``
    is missing or has any undeclared operation — ``all_verified`` becomes ``False``
    and ``overall_status`` becomes ``"missing_evidence"``.
    """
    root = Path(repo_root).resolve() if repo_root is not None else default_repo_root()
    framework_specs = tuple(frameworks) if frameworks is not None else DEFAULT_FRAMEWORKS

    rbac_matrix = inspect_rbac_matrix(root)
    identity_catalogue = inspect_identity_catalogue(root)

    # Deduplicated artifact verification cache keyed by repo-relative path
    artifact_cache: dict[str, dict[str, Any]] = {}
    artifact_kinds: dict[str, str] = {}

    def _get_artifact(rel_path: str, kind: str) -> dict[str, Any]:
        norm = _normalize_rel_path(rel_path)
        if norm not in artifact_cache:
            artifact_cache[norm] = verify_artifact(root, norm)
            artifact_kinds[norm] = kind
        return dict(artifact_cache[norm])

    # Register the two live introspection sources in the artifact index
    artifact_cache[RBAC_MATRIX_REL_PATH] = {
        "path": RBAC_MATRIX_REL_PATH,
        "exists": rbac_matrix["exists"],
        "sha256": rbac_matrix["sha256"],
        "bytes": rbac_matrix["bytes"],
    }
    artifact_kinds[RBAC_MATRIX_REL_PATH] = "rbac_matrix"

    artifact_cache[IDENTITY_CATALOGUE_REL_PATH] = {
        "path": IDENTITY_CATALOGUE_REL_PATH,
        "exists": identity_catalogue["exists"],
        "sha256": identity_catalogue["sha256"],
        "bytes": identity_catalogue["bytes"],
    }
    artifact_kinds[IDENTITY_CATALOGUE_REL_PATH] = "identity_catalogue"

    evaluated_frameworks: dict[str, dict[str, Any]] = {}
    framework_summaries: dict[str, dict[str, Any]] = {}

    total_controls = 0
    total_verified_controls = 0
    total_missing_controls = 0

    for fw in framework_specs:
        evaluated_controls: list[dict[str, Any]] = []
        fw_verified = 0
        fw_missing = 0

        for ctrl in fw.controls:
            impl_records = [_get_artifact(p, "implementation") for p in ctrl.implementation_modules]
            proof_records = [_get_artifact(p, "proof_test") for p in ctrl.proof_tests]
            doc_records = [_get_artifact(p, "enterprise_doc") for p in ctrl.enterprise_docs]

            missing_artifacts = sorted(
                {
                    rec["path"]
                    for rec in (*impl_records, *proof_records, *doc_records)
                    if not rec["exists"]
                }
            )

            has_required_evidence = (
                bool(impl_records)
                and bool(proof_records)
                and not missing_artifacts
            )
            status = "verified" if has_required_evidence else "missing_evidence"

            if status == "verified":
                fw_verified += 1
            else:
                fw_missing += 1

            evaluated_controls.append(
                {
                    "control_id": ctrl.control_id,
                    "domain": ctrl.domain,
                    "title": ctrl.title,
                    "owner": ctrl.owner,
                    "status": status,
                    "boss_control_summary": ctrl.boss_control_summary,
                    "customer_responsibility": ctrl.customer_responsibility,
                    "related_controls": list(ctrl.related_controls),
                    "implementation_modules": impl_records,
                    "proof_tests": proof_records,
                    "enterprise_docs": doc_records,
                    "missing_artifacts": missing_artifacts,
                }
            )

        fw_total = len(evaluated_controls)
        fw_coverage = round((fw_verified / fw_total) * 100.0, 2) if fw_total else 0.0
        fw_status = "verified" if (fw_total > 0 and fw_missing == 0) else "missing_evidence"

        fw_summary = {
            "key": fw.key,
            "name": fw.name,
            "standard_version": fw.standard_version,
            "total_controls": fw_total,
            "verified_controls": fw_verified,
            "missing_evidence_controls": fw_missing,
            "coverage_pct": fw_coverage,
            "status": fw_status,
        }
        framework_summaries[fw.key] = fw_summary
        evaluated_frameworks[fw.key] = {
            "key": fw.key,
            "name": fw.name,
            "standard_version": fw.standard_version,
            "description": fw.description,
            "summary": fw_summary,
            "controls": evaluated_controls,
        }

        total_controls += fw_total
        total_verified_controls += fw_verified
        total_missing_controls += fw_missing

    sorted_artifacts: dict[str, dict[str, Any]] = {}
    for path_key in sorted(artifact_cache.keys()):
        rec = dict(artifact_cache[path_key])
        rec["kind"] = artifact_kinds[path_key]
        sorted_artifacts[path_key] = rec

    unique_total = len(sorted_artifacts)
    unique_verified = sum(1 for rec in sorted_artifacts.values() if rec["exists"])
    unique_missing = unique_total - unique_verified
    unique_proof_tests = [
        rec for rec in sorted_artifacts.values() if rec["kind"] == "proof_test"
    ]
    unique_impls = [
        rec for rec in sorted_artifacts.values() if rec["kind"] == "implementation"
    ]
    unique_docs = [
        rec for rec in sorted_artifacts.values() if rec["kind"] == "enterprise_doc"
    ]

    all_verified = bool(
        rbac_matrix["deny_by_default_verified"]
        and identity_catalogue["exists"]
        and identity_catalogue["total_roles"] > 0
        and identity_catalogue["total_permissions"] > 0
        and total_controls > 0
        and total_missing_controls == 0
        and unique_missing == 0
    )
    overall_status = "verified" if all_verified else "missing_evidence"
    coverage_pct = round((total_verified_controls / total_controls) * 100.0, 2) if total_controls else 0.0

    summary = {
        "frameworks_total": len(evaluated_frameworks),
        "controls_total": total_controls,
        "controls_verified": total_verified_controls,
        "controls_missing_evidence": total_missing_controls,
        "coverage_pct": coverage_pct,
        "unique_artifacts_total": unique_total,
        "unique_artifacts_verified": unique_verified,
        "unique_artifacts_missing": unique_missing,
        "unique_proof_tests_total": len(unique_proof_tests),
        "unique_proof_tests_verified": sum(1 for r in unique_proof_tests if r["exists"]),
        "unique_implementation_modules_total": len(unique_impls),
        "unique_enterprise_docs_total": len(unique_docs),
    }

    fingerprint_payload = {
        "schema_version": SCHEMA_VERSION,
        "target_release": TARGET_RELEASE,
        "rbac_matrix": rbac_matrix,
        "identity_catalogue": identity_catalogue,
        "summary": summary,
        "framework_summaries": framework_summaries,
        "artifacts": sorted_artifacts,
    }
    evidence_fingerprint_sha256 = sha256_bytes(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "target_release": TARGET_RELEASE,
        "certification_disclaimer": CERTIFICATION_DISCLAIMER,
        "overall_status": overall_status,
        "all_verified": all_verified,
        "evidence_fingerprint_sha256": evidence_fingerprint_sha256,
        "summary": summary,
        "rbac_matrix": rbac_matrix,
        "identity_catalogue": identity_catalogue,
        "framework_summaries": framework_summaries,
        "frameworks": evaluated_frameworks,
        "artifacts": sorted_artifacts,
    }


def render_compliance_json(manifest: dict[str, Any]) -> str:
    """Serialize a compliance manifest deterministically to formatted JSON."""
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _format_artifact_list(records: Sequence[dict[str, Any]], *, show_hash: bool = False) -> str:
    parts: list[str] = []
    for rec in records:
        path = rec["path"]
        if not rec["exists"]:
            parts.append(f"`{path}` (**MISSING**)")
        elif show_hash and rec.get("sha256"):
            parts.append(f"`{path}` (`{rec['sha256'][:12]}`)")
        else:
            parts.append(f"`{path}`")
    return "<br>".join(parts) if parts else "—"


def render_compliance_markdown(manifest: dict[str, Any]) -> str:
    """Render a procurement-ready Markdown assurance report from a compliance manifest."""
    summary = manifest["summary"]
    rbac = manifest["rbac_matrix"]
    cat = manifest["identity_catalogue"]

    lines: list[str] = [
        "# Automated Enterprise Compliance & Assurance Evidence Pack",
        "",
        f"> **Target Release:** `{manifest['target_release']}` · "
        f"**Schema:** `{manifest['schema_version']}` · "
        f"**Overall Status:** `{manifest['overall_status']}` · "
        f"**Evidence Fingerprint (SHA-256):** `{manifest['evidence_fingerprint_sha256']}`",
        "",
        f"**Disclaimer:** {manifest['certification_disclaimer']}",
        "",
        "Generated deterministically from live repository artifacts by "
        "`scripts/generate_compliance_evidence_pack.py --write` and verified in CI via "
        "`scripts/generate_compliance_evidence_pack.py --check`. Machine-readable manifest: "
        "[compliance-evidence-manifest.json](compliance-evidence-manifest.json). "
        "Live API endpoint: `GET /v1/enterprise/compliance-evidence` (`assurance:read` at org scope).",
        "",
        "## Executive Framework Coverage Summary",
        "",
        "| Framework | Standard Version | Controls | Verified | Missing Evidence | Coverage | Status |",
        "|---|---|---:|---:|---:|---:|---|",
    ]

    for fw_key, fw_sum in manifest["framework_summaries"].items():
        _ = fw_key
        lines.append(
            f"| **{fw_sum['name']}** | {_md_escape(fw_sum['standard_version'])} | "
            f"{fw_sum['total_controls']} | {fw_sum['verified_controls']} | "
            f"{fw_sum['missing_evidence_controls']} | {fw_sum['coverage_pct']:.2f}% | "
            f"`{fw_sum['status']}` |"
        )

    lines.extend(
        [
            "",
            f"- **Total Mapped Controls:** {summary['controls_verified']}/{summary['controls_total']} "
            f"verified ({summary['coverage_pct']:.2f}%)",
            f"- **Unique Verified Artifacts on Disk:** {summary['unique_artifacts_verified']}/"
            f"{summary['unique_artifacts_total']} "
            f"({summary['unique_proof_tests_verified']} automated proof test suites, "
            f"{summary['unique_implementation_modules_total']} implementation modules, "
            f"{summary['unique_enterprise_docs_total']} enterprise assurance documents, "
            "plus live RBAC matrix & identity catalogue)",
            "",
            "## Live Identity & RBAC Assurance Telemetry",
            "",
            "Computed directly from committed repository truth (zero hand-edited counts):",
            "",
            "### RBAC Operation Matrix (`tests/identity/matrix.yaml`)",
            "",
            "| Metric | Live Value |",
            "|---|---|",
            f"| Matrix SHA-256 | `{rbac['sha256'] or 'MISSING'}` |",
            f"| Total HTTP Operations | **{rbac['total']}** |",
            f"| Permission-Gated (`permit`) | **{rbac['permit']}** |",
            f"| Explicitly Public (`public:*`) | **{rbac['public']}** |",
            f"| Session-Authenticated (`authenticated`) | **{rbac['authenticated']}** |",
            f"| Undeclared Operations | **{rbac['undeclared']}** |",
            f"| Deny-by-Default Verified | `{str(rbac['deny_by_default_verified']).lower()}` |",
            "",
            "### Identity Catalogue (`packages/identity/catalogue.yaml`)",
            "",
            "| Metric | Live Value |",
            "|---|---|",
            f"| Catalogue SHA-256 | `{cat['sha256'] or 'MISSING'}` |",
            f"| Built-in Access Roles (Total) | **{cat['total_roles']}** "
            f"({cat['human_roles']} human: `{', '.join(cat['human_role_keys'])}`; "
            f"{cat['system_roles']} system: `{', '.join(cat['system_role_keys'])}`) |",
            f"| MFA-Required Built-in Human Roles | `{', '.join(cat['mfa_required_roles'])}` |",
            f"| Fixed System Principals | **{cat['system_principals']}** |",
            f"| Agent Passport Ceiling Presets | **{cat['passport_presets']}** |",
            f"| Permission Categories | **{cat['permission_categories']}** |",
            f"| Total Typed Permissions | **{cat['total_permissions']}** |",
            f"| Critical Permissions (Non-Delegable) | **{cat['critical_permissions']}** |",
            f"| Step-Up MFA Permissions | **{cat['step_up_permissions']}** |",
            f"| Delegable Agent Permissions | **{cat['delegable_permissions']}** |",
            f"| System-Only Permissions | **{cat['system_only_permissions']}** |",
            "",
        ]
    )

    for idx, (_fw_key, fw_data) in enumerate(manifest["frameworks"].items(), start=1):
        lines.extend(
            [
                f"## {idx}. {fw_data['name']} ({fw_data['standard_version']})",
                "",
                fw_data["description"],
                "",
                "| Control | Domain | Owner | Status | BOSS Software Control & Customer Responsibility | Implementation Modules | Verified Proof Test Suites (SHA-256 prefix) |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for ctrl in fw_data["controls"]:
            desc = (
                f"**{_md_escape(ctrl['title'])}** — {_md_escape(ctrl['boss_control_summary'])} "
                f"*Customer:* {_md_escape(ctrl['customer_responsibility'])}"
            )
            impl_cell = _format_artifact_list(ctrl["implementation_modules"], show_hash=False)
            proof_cell = _format_artifact_list(ctrl["proof_tests"], show_hash=True)
            lines.append(
                f"| `{ctrl['control_id']}` | {_md_escape(ctrl['domain'])} | "
                f"{_md_escape(ctrl['owner'])} | `{ctrl['status']}` | {desc} | "
                f"{impl_cell} | {proof_cell} |"
            )
        lines.append("")

    lines.extend(
        [
            "## Cryptographic Evidence Register (SHA-256)",
            "",
            "Every proof test suite, enterprise control document, RBAC matrix, identity catalogue, "
            "and implementation module cited above is verified on disk:",
            "",
            "| Kind | Path | Status | Bytes | SHA-256 |",
            "|---|---|---|---:|---|",
        ]
    )

    for _path_key, rec in manifest["artifacts"].items():
        status_label = "verified" if rec["exists"] else "MISSING"
        digest = rec["sha256"] or "MISSING"
        lines.append(
            f"| `{rec['kind']}` | `{rec['path']}` | `{status_label}` | "
            f"{rec['bytes']} | `{digest}` |"
        )

    lines.extend(
        [
            "",
            "## Regeneration & CI Drift Detection",
            "",
            "```bash",
            "# Regenerate committed living compliance docs",
            "python scripts/generate_compliance_evidence_pack.py --write",
            "",
            "# Fail closed in CI if any proof file is missing or committed docs drifted",
            "python scripts/generate_compliance_evidence_pack.py --check",
            "```",
            "",
        ]
    )

    return "\n".join(lines)


def write_or_check_evidence_pack(
    repo_root: Optional[Path | str] = None,
    *,
    check: bool = False,
    markdown_rel_path: str = DEFAULT_MARKDOWN_REL_PATH,
    manifest_rel_path: str = DEFAULT_MANIFEST_REL_PATH,
    frameworks: Optional[Sequence[FrameworkSpec]] = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Generate and either write or verify the committed compliance evidence pack.

    Returns ``(ok, messages, manifest)``. Fails closed whenever ``all_verified`` is
    ``False`` (missing proof files or undeclared RBAC operations) or when ``check=True``
    and either committed artifact differs from freshly generated output.
    """
    root = Path(repo_root).resolve() if repo_root is not None else default_repo_root()
    manifest = build_compliance_manifest(root, frameworks=frameworks)
    rendered_json = render_compliance_json(manifest)
    rendered_md = render_compliance_markdown(manifest)

    messages: list[str] = []

    if not manifest["all_verified"]:
        if not manifest["rbac_matrix"]["deny_by_default_verified"]:
            messages.append(
                f"RBAC matrix verification failed: exists={manifest['rbac_matrix']['exists']} "
                f"total={manifest['rbac_matrix']['total']} "
                f"undeclared={manifest['rbac_matrix']['undeclared']}"
            )
        if not manifest["identity_catalogue"]["exists"]:
            messages.append(
                f"Identity catalogue missing: {IDENTITY_CATALOGUE_REL_PATH}"
            )
        missing_paths = [
            path for path, rec in manifest["artifacts"].items() if not rec["exists"]
        ]
        if missing_paths:
            messages.append(
                "Missing evidence artifacts on disk: " + ", ".join(missing_paths)
            )
        return False, messages, manifest

    md_path = root / _normalize_rel_path(markdown_rel_path)
    json_path = root / _normalize_rel_path(manifest_rel_path)

    if check:
        ok = True
        for label, target_path, expected in (
            ("Markdown report", md_path, rendered_md),
            ("JSON manifest", json_path, rendered_json),
        ):
            if not target_path.is_file():
                ok = False
                messages.append(f"{label} missing on disk: {target_path.relative_to(root)}")
                continue
            actual = target_path.read_text(encoding="utf-8")
            if actual != expected:
                ok = False
                messages.append(
                    f"{label} drift detected in {target_path.relative_to(root)}; "
                    "run `python scripts/generate_compliance_evidence_pack.py --write`."
                )
        if ok:
            messages.append(
                f"Compliance evidence pack verified with 0 drift "
                f"({manifest['summary']['controls_verified']}/{manifest['summary']['controls_total']} "
                f"controls across {manifest['summary']['frameworks_total']} frameworks; "
                f"fingerprint={manifest['evidence_fingerprint_sha256'][:16]})."
            )
        return ok, messages, manifest

    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(rendered_md, encoding="utf-8")
    json_path.write_text(rendered_json, encoding="utf-8")
    messages.append(f"Wrote {md_path.relative_to(root)}")
    messages.append(f"Wrote {json_path.relative_to(root)}")
    return True, messages, manifest
