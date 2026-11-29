# Controls map: SOC 2 and ISO 27001:2022

**BOSS holds no certification.** It has no SOC 2 report and no ISO 27001 certificate, and the
vendor organisation is not certified either. This page maps the controls the **software**
enforces to the SOC 2 Trust Services Criteria (2017, revised points of focus 2022) and ISO/IEC
27001:2022 Annex A, so a customer can use them as evidence inside **their own** control
environment. Because BOSS is self-hosted, many criteria are the customer's; those are marked
**Customer** with what the customer must do.

Legend for "Owner": **BOSS** = the software enforces it by default; **BOSS (configure)** = the
software provides it, the customer must switch it on or set it; **Customer** = outside the
software; **Shared** = both.

Paths: `identity/…`, `services/…` are under `engine/boss_engine/`; `AT/` = `apps/api/tests/`,
`ET/` = `engine/tests/`; "compose" = `scripts/install/community-compose.yml`. Checked on
`v1.0-rc10.39`. Residual risks `R#` are in [THREAT_MODEL.md](THREAT_MODEL.md).

## 1. Identity and access

| # | Control | Owner | Evidence (code / test / route) | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| IA-1 | Unique identities for people; SSO via OIDC and SAML 2.0 | BOSS (configure) | identity/sso_oidc.py, identity/sso_saml.py; AT/test_identity_authn_sso.py | CC6.1, CC6.2 | A.5.16, A.8.5 | Connect the IdP; manage IdP accounts |
| IA-2 | Require SSO for a domain (password sign-in refused) | BOSS (configure) | identity/signin.py:556-557, :648-655; AT/test_identity_sso_every_session_path.py | CC6.1 | A.8.5 | Enable for corporate domains |
| IA-3 | MFA required for owner, admin, auditor by default; passkeys (UV required) and TOTP | BOSS | identity/policy.py:19; identity/authn.py:386-389; identity/webauthn.py:154-155; identity/totp.py:3-7; AT/test_identity_f3_authn_security.py::test_h1_password_only_session_of_an_mfa_required_admin_is_enrolment_only | CC6.1 | A.8.5 | Extend `mfa_required_roles` if wanted |
| IA-4 | Password storage argon2id; min length 12 | BOSS | identity/passwords.py:1-7, :37-41, :51; ET/test_identity_authn_unit.py::test_hashes_are_phc_argon2id_with_the_profile_parameters | CC6.1 | A.5.17, A.8.5 | — |
| IA-5 | Brute-force protection (rate limits, progressive delay, soft lock) | BOSS | identity/signin.py:45-50, :522-534; AT/test_identity_authn_signin.py::test_a1_stuffing_from_one_ip_is_429_with_retry_after | CC6.1, CC6.6 | A.8.5 | Set `BOSS_TRUSTED_PROXIES` correctly behind a proxy (compose:505) |
| IA-6 | Session security: `__Host-` cookie, Secure, HttpOnly, SameSite=Lax; idle 12 h, absolute 7 d; revocation on next request; password change revokes other sessions | BOSS | identity/sessions.py:243-254; identity/policy.py:20-21; AT/test_identity_authn_signin.py::test_sessions_expire_idle_and_absolute_and_logout_ends_them, ::test_a18_a_password_change_revokes_every_other_session | CC6.1 | A.8.5 | — |
| IA-7 | Provisioning and de-provisioning via SCIM 2.0; deactivation ends sessions at once; SCIM cannot grant roles | BOSS (configure) | identity/scim.py:39, :86, :313, :338-345; AT/test_identity_authn_scim.py::test_scim_active_false_disables_with_the_cascade_and_true_reenables | CC6.2, CC6.3 | A.5.16, A.5.18 | Joiner/mover/leaver process in the IdP |
| IA-8 | Role-based access: five built-in roles, custom roles, org or project scope, deny by default | BOSS | identity/permissions_gen.py:452; identity/roles.py:210, :240, :256-257; identity/bindings.py:128, :213; identity/authz.py:619-640; AT/test_identity_authz_pdp.py::test_nothing_bound_is_nothing_held_deny_by_default | CC6.1, CC6.3 | A.5.15, A.5.18, A.8.2, A.8.3 | Assign least-privilege roles |
| IA-9 | Every route and tool declares a permission; app refuses to boot otherwise | BOSS | apps/api/app/identity_guard.py:690-694; engine/boss_engine/config.py:540, :545; AT/test_identity_enforcement_point.py::test_every_route_is_declared; ET/test_every_tool_declares_a_permission.py | CC6.1, CC8.1 | A.8.3 | Keep `BOSS_AUTHZ_MODE=enforce` |
| IA-10 | Access reviews | Customer | Bindings and roles are listed in the console (People and access) | CC6.2, CC6.3 | A.5.18 | Review access periodically; BOSS does not schedule reviews |
| IA-11 | Machine credentials issued in the console: API keys hashed, shown once, scoped ≤ owner, expiry required (default 90 d, max 365), optional CIDR; service accounts need a human owner. **Not** true of the install's own env keys (`BOSS_API_KEY`, `BOSS_WORKER_API_KEY`), which are plaintext in `.env` (R27) | BOSS | identity/api_keys.py:1-8, :135-145, :210-220, :244; identity/service_accounts.py:1-6; AT/test_identity_authn_keys.py::test_expiry_defaults_to_90_days_and_never_exceeds_the_policy_max | CC6.1, CC6.2 | A.5.17, A.8.2 | Rotate keys; revoke unused; restrict `.env` to admins |
| IA-12 | Agent (non-human) identity: passports with a human sponsor; short DPoP-bound run tokens with intersected permissions | BOSS | identity/passports.py:1-14; identity/tokens.py:1-14; identity/delegation.py:43-44; ET/test_identity_agents_tokens.py::test_a49_the_token_service_never_mints_a_non_delegable_permission | CC6.1, CC6.3 | A.5.16, A.8.2 | — |
| IA-13 | Privileged host access (`run_on_host`) off by default, confirmation required | BOSS | engine/boss_engine/tools/builtin.py:10083-10200; engine/boss_engine/config.py:1053 | CC6.1, CC6.8 | A.8.2, A.8.18 | Keep off unless needed (R16) |

## 2. Change management and the software delivery lifecycle

These are the controls BOSS applies to **work its agents do** on the customer's repositories.

| # | Control | Owner | Evidence | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| CM-1 | Human approval with seats; keys and agents cannot approve; two people for tier 3 | BOSS | identity/approvals.py:34, :180-193, :279-333; AT/test_identity_approval_seats.py::test_3_an_api_key_or_an_agent_run_cannot_approve, ::test_4_tier_3_needs_two_distinct_people | CC8.1, CC5.1 | A.5.3, A.8.32 | Assign seats; add a second person so the one-person waiver ends (identity/approvals.py:108-115) |
| CM-2 | Merge needs an approver independent of the change's creator, on the exact head | BOSS | services/github_merges.py:291-306, :1264-1288; AT/test_github_merge_authorizations.py::test_governed_merge_requires_independent_authorization_and_receipts | CC8.1 | A.5.3, A.8.32 | Branch protection on the customer's Git host as well |
| CM-3 | Automated review before merge: review/security/consistency seats, mutation testing of frozen tests, CI gate (failure or timeout blocks; a person can force a merge past failed CI with a note) | BOSS | services/review_panel.py:1-24; services/mutation_gate.py:1-17; services/ci_gate.py:1-31, :22-23 | CC8.1, CC7.1 | A.8.25, A.8.28, A.8.29 | Provide CI; a repo without CI passes as `no_ci` (R12); review forced merges |
| CM-4 | Changes to CI workflows (`.github/workflows/`) always need a person and static checks | BOSS | services/ci_gate.py:1-31 (`refuse_approval`) | CC8.1 | A.8.32 | — |
| CM-5 | Production deploys and config promotion ask a person; unknown targets treated as production | Shared | services/autonomy_policy.py:46-50; services/config_deploy.py:708-713, :1075; services/deploy_policy.py:62-72; ET/test_dev_autonomy_acts_and_logs.py::test_production_and_unknown_targets_still_ask | CC8.1 | A.8.31, A.8.32 | A production environment policy cannot skip approval (R9 resolved); set `BOSS_INSTALL_TIER` |
| CM-6 | Non-production autonomy is configurable (`act`, `act_capped`, `ask`) | BOSS (configure) | services/autonomy_policy.py:7-13; ET/test_dev_autonomy_acts_and_logs.py::test_a_project_that_says_ask_in_development_keeps_its_cards | CC8.1 | A.8.32 | Choose `dev: ask` if every merge needs a person (R7) |
| CM-7 | Separation of development, test and production targets | Shared | services/production.py:416-438; deploy environments and policies (services/deploy_policy.py) | CC8.1 | A.8.31 | Keep production targets separate |
| CM-8 | Self-modification bounded: protected paths, signed single-use install tickets, rollback | BOSS | packages/specpack/policies/self_fix_paths.yaml:15-72; services/self_fix_install.py:12-25; ET/test_no_self_fix_installs_without_an_approved_decision.py | CC8.1 | A.8.32 | `BOSS_SELF_FIX=off` or org switch to disable; on dev installs self-fix auto-approves (R7) |
| CM-9 | Rollback of deploys | BOSS | services/stack_deploy.py:2479-2481; services/config_deploy.py:836-840 | CC8.1, A1.3 | A.8.32 | — |
| CM-10 | Security testing of built apps (Semgrep, osv-scanner, ZAP) | BOSS (configure) | engine/boss_engine/security_scan/runners.py:1-9, :168-186, :259-293; docs/community/TOOLCHAINS.md:13 | CC7.1 | A.8.8, A.8.29 | Enable the `security` toolchain (off by default, R14) |

## 3. Logging, monitoring and audit

| # | Control | Owner | Evidence | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| LG-1 | Security event log: append-only (DB trigger), hash-chained (HMAC-SHA-256 under a vaulted per-org key), written with the change. Tamper-evident against people without the database owner's password or control-plane access. The application's database role (`boss_app`) can read and append only; it cannot disable or drop the triggers, but the API holds the chain key. Forward to a SIEM, or export off-host, for integrity against a compromised host (R26) | BOSS | identity/audit.py:233, :290, :443, :598; db/schema.sql:8899-8925; ET/test_identity_audit_log.py::test_a74_the_log_is_append_only, ::test_a75_a_tampered_chain_reports_its_first_break | CC7.2, CC4.1 | A.8.15 | Forward to a SIEM (LG-5) or export off-host regularly (LG-2) |
| LG-2 | Audit export and chain verification | BOSS | `POST /v1/identity/audit/export`, `POST /v1/identity/audit/verify` (apps/api/app/routers/identity_admin.py:105-122); ET/test_identity_audit_admin_api.py | CC7.2, CC4.1 | A.8.15 | Export and retain off-host |
| LG-3 | Tool-call audit (DB trigger refuses update/delete); secret access log (append-only trigger). The application's database role (`boss_app`) cannot drop or disable the triggers; the database owner could (R26) | BOSS | db/schema.sql:12063-12080, :13971-13982; ET/test_tool_call_audit.py::test_update_and_delete_are_rejected; ET/test_secret_access_log_865.py::test_the_log_is_append_only | CC7.2 | A.8.15, A.5.33 | As LG-1 |
| LG-4 | Activity export (CSV/NDJSON), redacted | BOSS | `GET /v1/activity/export` (apps/api/app/routers/activity.py:386-388); AT/test_no_secret_leaves_the_log.py::test_exports_are_clean | CC7.2 | A.8.15 | — |
| LG-5 | SIEM forwarding of security events | BOSS (configure) | identity/siem_forward.py:1-46; ET/test_siem_forward_1249.py::test_forwarding_does_not_rewrite_the_hash_chain | CC7.2, CC7.3 | A.8.15, A.8.16 | Configure an `https` destination (R22); monitor and alert in the SIEM |
| LG-6 | Telemetry (OTLP, Sentry) to the customer's collector | BOSS (configure) | services/self_telemetry.py:4-5; compose:466-470 | CC7.2 | A.8.16 | Configure; off by default |
| LG-7 | Secrets redacted from logs, exports and run output | BOSS | identity/redaction.py:1-23; services/run_secret_redaction.py:1-25; AT/test_no_secret_leaves_the_log.py; ET/test_redaction_masks_every_credential.py | CC6.1, C1.1 | A.8.11, A.8.15 | — |
| LG-8 | Log retention: security events 400 d (min 30), run ledger 400 d, activity 30 d | BOSS (configure) | engine/boss_engine/config.py:1930-1931; identity/hygiene.py:29, :154-158; services/ledger_retention.py:27-29; services/activity_retention.py:28, :43-49; ET/test_identity_audit_log.py::test_a78_prune_writes_a_checkpoint_keeps_the_claim_and_the_chain_still_verifies | CC7.2, C1.2 | A.5.33, A.8.15 | Set to meet the customer's policy |
| LG-9 | Time synchronisation | Customer | — | CC7.2 | A.8.17 | NTP on the host |

## 4. Data protection and cryptography

| # | Control | Owner | Evidence | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| DP-1 | Identity vault: AES-256-GCM envelope encryption, AAD-bound, only `vault.py` decrypts; master key file 0600 | BOSS | identity/vault.py:9-16, :257-264, :338, :351; ET/test_identity_agents_vault_and_grants.py::test_a_secret_round_trips_and_the_database_holds_no_plaintext, ::test_r9_only_vault_py_decrypts | CC6.1, C1.1 | A.8.24 | Protect and back up `master.key` separately from data (R20) |
| DP-2 | Secret references in the DB (AES-GCM under `BOSS_KMS_MASTER_KEY`) or external backends (Infisical, HashiCorp Vault) | BOSS (configure) | services/secret_backends.py:86-898, :671; install.sh:896 | CC6.1, C1.1 | A.8.24 | Use an external backend if required; keep the key out of the DB (R21) |
| DP-3 | Signing keys Ed25519, vaulted, rotated every 30 days with overlap | BOSS | identity/signing_keys.py:27, :99, :122; ET/test_identity_agents_tokens.py::test_the_previous_key_verifies_during_the_overlap_and_fails_after | CC6.1 | A.8.24 | — |
| DP-4 | Run payloads encrypted at rest | **Not provided** | db/schema.sql:4580-4583 (plaintext JSONB) | C1.1 | A.8.24 | Disk encryption on the host (R1; BOSSAPP-1522 in progress) |
| DP-5 | Customer-managed key / external KMS for the master key; documented master-key rotation | **Not provided** | Master key is a file (identity/vault.py:215, :240) | CC6.1 | A.8.24 | BOSSAPP-1522 |
| DP-6 | Encryption in transit to external services (TLS to providers, GitHub, connectors) | BOSS | Provider adapters use https endpoints (services/streaming_model_gateway.py:256-267); installer downloads `--proto '=https'` (scripts/install/bootstrap.sh:46, :67) | CC6.7 | A.8.24, A.5.14 | — |
| DP-7 | Encryption in transit to the console/API | Customer | docs/community/hostname.md:3, :33-87 | CC6.7 | A.8.24, A.8.20 | Run a TLS proxy (R13) |
| DP-8 | Data minimisation to model providers: the personal-data gate checks the launch brief only (code, context and tool results sent later are not checked); content masking is opt-in | BOSS (configure) | services/personal_data_gate.py:1-7; services/factory_launch.py:451; services/redaction.py:1-6 | C1.1, P (privacy) | A.5.34, A.8.11 | Keep personal data out of repositories and tickets agents read; choose providers/regions whose terms fit the data; local model option |
| DP-9 | Data retention and disposal | Shared | LG-8; receipts have no prune (engine/boss_engine/config.py:868-871); no purge for step payloads | C1.2 | A.8.10 | Define retention; delete via database for data with no built-in purge |
| DP-10 | Data residency | Customer | Self-hosted; data stays on the host (ARCHITECTURE_AND_DATA_FLOWS.md §5); model calls go where the customer configures | C1.1 | A.5.34 | Choose host and provider regions |

## 5. Network and isolation

| # | Control | Owner | Evidence | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| NW-1 | All published ports on loopback by default | BOSS | compose:111, :755, :757, :1517 | CC6.6 | A.8.20, A.8.22 | Only widen `BOSS_API_BIND`/`BOSS_PREVIEW_BIND` behind TLS |
| NW-2 | Per-run sandbox user and network fence (on by default in the stock install): per-uid **outbound** isolation to the internet. It does not isolate runs from each other on loopback: all of 127.0.0.0/8 is accepted, so a run can likely reach other runs' and control-plane loopback listeners; only preview ports are fenced (R28) | BOSS | services/sandbox_identity.py:51-59; scripts/sandbox/entrypoint.sh:120-140; ET/test_identity_f1_sandbox_boundary.py::test_required_isolation_refuses_the_build_rather_than_run_it_unisolated; ET/test_sandbox_network_fence.py | CC6.6, CC6.8 | A.8.22, A.8.23 | Do not override `BOSS_SANDBOX_ISOLATION`/`BOSS_SANDBOX_NETWORK` (R4); run untrusted repositories on a separate install or the microVM lane |
| NW-3 | Egress allowlist for sandboxes; private and metadata targets refused | BOSS | apps/egress/boss_egress/connect.py:52-106, :323-337; ET/test_egress_enterprise_fence.py | CC6.6 | A.8.20, A.8.23 | Review `BOSS_EGRESS_CONNECT_ALLOW` additions |
| NW-4 | Credential injection: sandboxes never hold provider keys, logins or GitHub tokens | BOSS | services/model_proxy.py:15-26; apps/egress/boss_egress/proxy.py:8-17, :656-660; identity/egress_rules.py:1-13; ET/test_an_agent_session_never_holds_the_model_key.py | CC6.1, CC6.6 | A.8.2, A.8.24 | — |
| NW-5 | Corporate proxy and TLS-inspection CA | BOSS (configure) | services/enterprise_network.py; docs/community/ENTERPRISE_NETWORK.md | CC6.6 | A.8.20 | Set `BOSS_UPSTREAM_PROXY`, `BOSS_EXTRA_CA_FILE` |
| NW-6 | Host-level egress control for control-plane processes; network segmentation | Customer | Not fenced by BOSS (R6) | CC6.6 | A.8.20, A.8.22 | Firewall the host |
| NW-7 | Inbound webhook authentication (HMAC-SHA256, 300 s window, dedupe) | BOSS | services/workflow_webhooks.py:79, :113-124, :548-561 | CC6.6 | A.8.26 | Rotate webhook secrets |
| NW-8 | Stronger isolation (microVM) | BOSS (configure) | Frozen by default (engine/boss_engine/config.py:1837-1839); docs/infra/MICROVM_ENABLE.md | CC6.8 | A.8.22 | Opt in (R3) |

## 6. Operations, availability and resilience

| # | Control | Owner | Evidence | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| OP-1 | Spend limits and budgets (reserve before work, pause at cap) | BOSS | services/budget.py:1256, :1439, :2076; services/spend_limits.py:1-12, :45; services/scoped_budgets.py:1-12; AT/test_govern_spend_and_limits_807.py::test_pause_asks_a_person_as_before | CC5.2, A1.1 | A.5.1 (supports), A.8.6 | Set caps |
| OP-2 | Capacity: worker slots, admission control | BOSS | apps/worker/boss_worker/main.py:751-772; services/admission.py | A1.1 | A.8.6 | Size the host |
| OP-3 | Scheduled database backups (hourly `pg_dump`, 0600) and full backup/restore scripts; restored stack starts held | Shared | services/backup_scheduler.py:1-24, :278; scripts/install/backup.sh; scripts/install/restore.sh; docs/community/RESTORED_STATE_HOLD.md:3-5 | A1.2, A1.3 | A.8.13 | Copy backups off-host, encrypt them, keep keys apart (R20); test restores |
| OP-4 | High availability / failover | **Not provided** | Single host (R2) | A1.1, A1.2 | A.8.14 | BOSSAPP-1524 (design); customer VM-level HA/snapshots meanwhile |
| OP-5 | Graceful drain on shutdown (lease shortened so jobs are reclaimed) | BOSS | apps/worker/boss_worker/runner.py:13-22 | A1.2 | A.8.14 | — |
| OP-6 | Durable operations: receipts with dedupe keys, unknown-outcome reconciliation | BOSS | services/durable_operations.py:50-89; services/receipts.py | PI1.2, PI1.4 | A.8.32 | — |
| OP-7 | Host hardening, patching, malware protection | Customer | — | CC6.8, CC7.1 | A.8.7, A.8.8, A.8.9 | Patch OS and Docker; upgrade BOSS releases |
| OP-8 | Vulnerability management of BOSS itself | Shared | [SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md); scripts/sbom.sh; scripts/deps_audit_strict.py (not in CI) | CC7.1 | A.8.8 | Track releases; generate the SBOM on the host |
| OP-9 | Vulnerability disclosure | BOSS project | [SECURITY.md](../../SECURITY.md); [VULNERABILITY_DISCLOSURE.md](VULNERABILITY_DISCLOSURE.md) | CC2.3 | A.5.5, A.5.6 | — |

## 7. Supplier and AI-specific

| # | Control | Owner | Evidence | SOC 2 | ISO 27001:2022 | Customer responsibility |
|---|---|---|---|---|---|---|
| SU-1 | Model provider choice per org/project; local model option | BOSS (configure) | services/org_models.py:1-25; docs/community/MODEL_CONNECTIONS.md | CC9.2 | A.5.19, A.5.20, A.5.23 | Supplier assessment of the chosen provider; contract terms on data use |
| SU-2 | Third-party MCP servers and plugins gated (unreviewed = person-only, quarantine on schema change, plugins approved by checksum) | BOSS | services/mcp_registry.py:836-857; services/tool_policy_engine.py:37-38; docs/community/plugin-security.md:8-36 | CC9.2 | A.5.19, A.5.21 | Review servers before marking them reviewed (R19) |
| SU-3 | Prompt-injection screening of tool results in BOSS's agent loop, ticket, intake and MCP paths (not inside code-agent CLIs in the sandbox); write held after a hit | BOSS | services/tool_result_screen.py:1-21, :281; services/low_trust.py:3-5 | CC7.1 | A.8.7 (analogous) | Consider `model` screen mode (R11) |
| SU-4 | Dependency pinning of BOSS's own build | BOSS | Dockerfile.community (digests, checksums, lockfiles) | CC8.1, CC9.2 | A.8.30 (supports), A.5.21 | — |

## 8. Organisational criteria that are the customer's

These criteria are about the organisation operating the system, not the software. BOSS gives no
evidence for them: CC1.x (control environment), CC2.1-CC2.2 (internal communication), CC3.x
(risk assessment), CC4.2, CC5.3, CC9.1 (business continuity); ISO A.5.1-A.5.2, A.5.4,
A.5.7-A.5.13, A.5.24-A.5.30 (incident management and continuity), A.5.31-A.5.32, A.5.35-A.5.37,
A.6.x (people controls), A.7.x (physical controls). Physical security of the host (A.7) and HR
screening (A.6.1) are entirely the customer's.
