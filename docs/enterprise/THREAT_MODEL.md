# Threat model

STRIDE over the six flows a reviewer asks about: sign-in, an agent build, an approval, a deploy,
a self-fix, and MCP. Each threat lists the mitigation BOSS enforces with `file:line` and a test
where one exists, and anything left open goes to the **residual risks** table at the end, stated
plainly. Checked against `main` at `v1.0-rc10.39`.

Paths: `identity/…` and `services/…` are under `engine/boss_engine/`; `AT/` is `apps/api/tests/`,
`ET/` is `engine/tests/`; "compose" is `scripts/install/community-compose.yml`. Components and
trust boundaries (B1-B7) are in [ARCHITECTURE_AND_DATA_FLOWS.md](ARCHITECTURE_AND_DATA_FLOWS.md).

**Assumptions** (the customer's side, see [CONTROLS.md](CONTROLS.md)): the host OS and Docker are
patched and only admins can reach them; a TLS proxy fronts the API; host disks are encrypted;
`.env`, the identity volume and backups are readable only by admins.

**Attackers considered:** an outside attacker on the network; a signed-in person exceeding their
role; malicious or prompt-injected content reaching an agent (repository files, tickets, web
pages, tool results); a compromised third-party MCP server or plugin; an agent that misbehaves.

---

## 1. Sign-in (B1)

| STRIDE | Threat | Mitigation | Evidence |
|---|---|---|---|
| S | Credential stuffing, password guessing | argon2id (m=64 MiB, t=3, p=1), min length 12; 20/min and 200/h per IP, progressive delay, soft lock per source that spares the owner's familiar devices | identity/passwords.py:1-7, :37-41; identity/signin.py:45-50, :522-534; AT/test_identity_authn_signin.py::test_a1_stuffing_from_one_ip_is_429_with_retry_after; AT/test_identity_f3_authn_security.py::test_l2_an_attackers_failures_never_lock_the_victim_out |
| S | Forged SSO assertion / token | OIDC: PKCE S256, 32-byte state and nonce bound to a pre-auth cookie, asymmetric algorithms only, issuer and audience checked. SAML: DOCTYPE/ENTITY refused, signature checked against configured certs only, audience/destination/expiry checked, assertion-ID replay cache, IdP-initiated off by default | identity/sso_oidc.py:4-12, :51-52, :337-338, :657-658; identity/sso_saml.py:3-9, :129, :163-172, :218-245, :286-302; AT/test_identity_authn_sso.py::test_a62_unsigned_confused_or_forged_id_tokens_are_refused, ::test_a66_xml_signature_wrapping_variants_are_rejected, ::test_a67_a_replayed_assertion_id_is_rejected |
| S | Stolen password alone is enough for an admin | MFA (passkey or TOTP) required for owner/admin/auditor by default; a password-only session of such a person can only enrol MFA. Require-SSO per domain refuses password sign-in | identity/policy.py:19; identity/authn.py:386-389; identity/signin.py:556-557, :648-655; AT/test_identity_f3_authn_security.py::test_h1_password_only_session_of_an_mfa_required_admin_is_enrolment_only |
| T | Session fixation / CSRF | Cookie `__Host-boss_session`, Secure, HttpOnly, SameSite=Lax; unsafe methods need matching Origin, Sec-Fetch-Site same-origin, and `X-Boss-CSRF` = HMAC(session) | identity/sessions.py:243-254; identity/authn.py:178-215; AT/test_identity_authn_signin.py::test_a19_cookies_are_host_prefixed_secure_httponly_lax, ::test_a8_csrf_cross_site_origin_and_missing_header_are_refused |
| R | A person denies signing in or changing access | Security events in an append-only, hash-chained log | identity/audit.py:290, :598; db/schema.sql:8899-8925; ET/test_identity_audit_log.py::test_a74_the_log_is_append_only |
| I | Token theft from the database | Session tokens and API keys stored as SHA-256 only; TOTP secrets in the vault | identity/sessions.py; identity/api_keys.py:1-8; identity/totp.py:3-7 |
| D | Lockout of the real owner by an attacker | Soft lock is per source, not per account | identity/signin.py:522-534 (test above) |
| E | A leaver keeps access | SCIM `active=false` revokes every session at once and cascades delegations; SCIM cannot assign roles; session revocation applies on the next request | identity/scim.py:39, :86, :313, :338-345; AT/test_identity_authn_scim.py::test_scim_can_never_assign_access_roles; AT/test_identity_authn_signin.py::test_j6_revoking_a_session_signs_that_browser_out_at_its_next_request |
| E | Route without a permission check | Every route and tool must declare a permission; the app refuses to boot otherwise (`BOSS_AUTHZ_COVERAGE=fail`); decisions are deny-by-default (`BOSS_AUTHZ_MODE=enforce`) | apps/api/app/identity_guard.py:690-694; engine/boss_engine/config.py:540, :545; identity/authz.py:619-640; AT/test_identity_enforcement_point.py::test_every_route_is_declared; ET/test_every_tool_declares_a_permission.py::test_a_tool_without_a_permission_cannot_be_built |

Open items: R10 (legacy shared console password), R13 (no TLS inside BOSS).

## 2. Agent build (B4, B5, B6)

| STRIDE | Threat | Mitigation | Evidence |
|---|---|---|---|
| S | Agent impersonates a person or another run | Agents act under passports with a human sponsor; run tokens are EdDSA, DPoP-bound, 300 s, one audience, permission = person ∩ ceilings ∩ grant ∩ task | identity/passports.py:1-14; identity/tokens.py:1-14; identity/delegation.py:43-44; identity/dpop.py:29-30, :111-120; ET/test_identity_agents_tokens.py::test_a41_no_dpop_proof_and_a_proof_by_another_key_are_401, ::test_a48_an_empty_intersection_is_refused_never_the_requested_scope |
| T | A stale or duplicate worker overwrites a run | Lease fencing: every write is conditioned on the owner token; a stale lease is refused | services/run_fencing.py:18-29, :198; ET/test_fencing_epochs_reject_stale_commits.py::test_a_stale_executor_cannot_take_the_run_back_or_write_to_it |
| T | Agent output merged without review | Review panel (review, security, consistency seats), mutation gate on frozen tests, CI gate (failure or timeout blocks); changes to `.github/workflows/` always need a person | services/review_panel.py:1-24; services/mutation_gate.py:1-17; services/ci_gate.py:1-31 |
| I | Agent reads secrets | Sandbox runs as a per-run Unix uid; environment is deny-by-default (master keys, DB URL, API keys, cloud keys never passed); no provider key or subscription login enters the sandbox — only run tokens for the loopback model proxy, MCP gateway and egress proxy | services/sandbox_identity.py:51-59, :225-237, :258-264; services/agent_env.py:76-100; services/model_proxy.py:16-24; ET/test_identity_f1_sandbox_boundary.py::test_a51_the_sandbox_user_reaches_no_secret; ET/test_subscription_logins_stay_out_of_the_sandbox.py::test_seeding_a_run_copies_no_login |
| I | Exfiltration of code or secrets to an attacker host | Network fence on sandbox uids; CONNECT allowlist; private/metadata targets refused; GitHub only via the injecting proxy with deny-by-default request rules | scripts/sandbox/entrypoint.sh:31, :122-140; apps/egress/boss_egress/connect.py:52-106, :323-337; identity/egress_rules.py:1-13; ET/test_sandbox_network_fence.py; ET/test_egress_enterprise_fence.py |
| I | Personal data sent to a model | Personal-data gate blocks card numbers (Luhn) and national IDs, asks on email/phone, before budget reservation | services/personal_data_gate.py:1-8, :70 |
| E | Prompt injection in tool results drives a write | Tool-result screen (patterns by default) marks results untrusted and holds the next write-class call for a person; marked outside text is not forwarded to external providers or write tools | services/tool_result_screen.py:1-21, :281; services/low_trust.py:1-9; engine/boss_engine/config.py:1284; ET/test_tool_result_injection_rules.py::test_an_injection_hidden_in_base64_is_decoded_and_caught |
| E | Tool or skill used beyond policy | Tool policy engine: ordered allow/ask/deny/rate-limit; tier ≥2 never auto-allow; changed-schema tools quarantined | services/tool_policy_engine.py:13-45, :351; services/mcp_registry.py:504-520 |
| E | Sandbox escape to the control plane | Per-run uid via a setuid helper with `no_new_privs`, bounded uid pool; kills every process of the uid at run end. Shares the host kernel (not a VM) | scripts/sandbox/boss-sandbox-exec.c:1-26; services/sandbox_identity.py:20; ET/test_identity_f1_sandbox_boundary.py::test_every_process_of_a_run_starts_as_the_runs_own_uid |
| D | Runaway cost | Budget governor quote → reserve → consume, scoped budgets (org, project, role, workflow), month caps with pause by default | services/budget.py:1256, :1439, :2076; services/scoped_budgets.py:1-12; services/spend_limits.py:1-12; ET/test_scoped_budgets_863.py::test_reserve_refuses_past_any_matching_hard_cap |

Open items: R1, R3, R4, R5, R6, R11, R12, R14, R15.

## 3. Approval

| STRIDE | Threat | Mitigation | Evidence |
|---|---|---|---|
| S | An API key or agent approves as a person | Approvals need a human session holding the tier's seat; keys and agents get 403 `human_session_required`. Exception: an explicit approval delegation to a service-account key, never for merges to main, deploys, budget, identity/security/settings or release cards, max 90 days | identity/approvals.py:180-193, :279-333; identity/approval_delegations.py:76, :275; AT/test_identity_approval_seats.py::test_3_an_api_key_or_an_agent_run_cannot_approve; AT/test_identity_approval_delegations.py::test_main_merge_deploy_budget_and_governance_cards_are_403_always |
| T | Content changes after approval | Earlier approvals are voided when the content hash changes; a merge is re-checked against the exact head at apply | identity/approvals.py:302-332; services/github_merges.py:1264-1288; AT/test_github_merge_authorizations.py::test_merge_blocks_when_exact_head_changes_before_apply |
| E | One person pushes a high-risk change alone | Tier 3 needs two distinct people (waived automatically only while the org has exactly one active person); a merge needs an approver other than the change's creator | identity/approvals.py:34, :108-115, :319; services/github_merges.py:302-306; AT/test_identity_approval_seats.py::test_4_tier_3_needs_two_distinct_people, ::test_4_the_waiver_is_automatic_only_with_one_active_person |
| R | Who approved is disputed | Decision, approver and time are recorded; security events hash-chained; exportable and verifiable | identity/audit.py:598, :795; apps/api/app/routers/identity_admin.py:105-122; ET/test_identity_audit_log.py::test_a75_a_tampered_chain_reports_its_first_break |
| D | A gate waits forever | Gate timeouts: block (default), escalate, or approve — approve is forced to block when the gate requires a person | services/workflow_capability_runner.py:9740, :9777-9781; ET/test_workflow_capability_runner.py::test_an_overdue_gate_that_escalates_says_so_once |

Open items: R7 (dev autonomy approves), R8 (general requester ≠ approver not enforced).

## 4. Deploy

| STRIDE | Threat | Mitigation | Evidence |
|---|---|---|---|
| E | Agent deploys to production unasked | Autonomy policy `prod: ask`, unknown target treated as production; a config deploy to production always waits for a person; no environment policy row means ask | services/autonomy_policy.py:46-50; services/config_deploy.py:708-713, :1075; services/deploy_policy.py:62-72; ET/test_dev_autonomy_acts_and_logs.py::test_production_and_unknown_targets_still_ask; ET/test_config_is_deployed_through_a_governed_changeset.py::test_a_config_deploy_straight_to_production_waits_for_a_person; ET/test_one_approval_per_deploy.py::test_no_policy_means_ask |
| T | One approval reused for another deploy | A gate's approval is claimed once (by constraint) and bound to the bundle hash | services/deploy_policy.py:124, :300-340 |
| R | A deploy that skipped its card is untraceable | Event `deployment.approved_without_asking` with the policy, who set it and when | services/deploy_policy.py:344-354 |
| T | Man-in-the-middle on a deploy host | Governed deploys pin the host key (`StrictHostKeyChecking=yes`, `accept-new` on first use). The microVM host plane uses a pinned CA, 24 h client certs and per-call signed requests | services/host_key_pin.py:1-20, :54-60; docs/infra/HOST_API.md:68-123 |
| E | Arbitrary command on a host | `run_on_host` is off (`BOSS_AGENT_HOST_SHELL=false`), not in Community, needs `host:exec`, an operator confirmation, and the project's own hosts; autonomy never answers it | engine/boss_engine/tools/builtin.py:10083-10200, :11061-11069; engine/boss_engine/config.py:1053; services/autonomy_gate.py:621-624 |
| D | A bad deploy stays up | Rollback paths; production is restored only on a person's answer | services/stack_deploy.py:2479-2481; services/config_deploy.py:836-840 |

Open items: R9 (production environment policy can skip the card for stack/host deploys), R16
(`run_on_host` host key), R17 (global SSH key fallback).

## 5. Self-fix (BOSS changing its own code)

| STRIDE | Threat | Mitigation | Evidence |
|---|---|---|---|
| T | Self-fix weakens security code | A path policy forbids identity, decisions, CI gate, self-fix, recovery, mutation gates, budgets, sandbox, egress, policies, database, installer, Dockerfiles, lockfiles, requirements, compose, `.github/`, test config; tier-3 paths and host effects need two people; diff ≤ 300 lines | packages/specpack/policies/self_fix_paths.yaml:15-72, :113-114; services/self_fix_policy.py:9-11; engine/boss_engine/config.py:1384-1397; ET/test_a_self_fix_never_touches_a_protected_path.py; ET/test_a_self_fix_never_weakens_a_test.py |
| S/T | An unapproved or altered fix is installed | Install needs a signed, single-use EdDSA ticket (1 h) for exactly the approved fix; the host self-installer verifies it; rollback to `:prev` on a failed health check | services/self_fix_install.py:12-25; ET/test_no_self_fix_installs_without_an_approved_decision.py::test_a_ticket_is_used_once, ::test_a_ticket_that_is_not_exactly_the_approved_fix_is_refused |
| E | Self-fix loops or overspends | Per-cause attempt cap (2), per-fix and monthly budgets, read-only agent ceiling for the diagnosing agent; `BOSS_SELF_FIX=off` overrides all | services/self_fix.py:12-41, :59-66; engine/boss_engine/config.py:1384-1397 |

Open items: R7 (on a development install a tier-2 self-fix is approved by dev autonomy).

## 6. MCP and plugins

| STRIDE | Threat | Mitigation | Evidence |
|---|---|---|---|
| S | Unauthenticated MCP client | API-backed MCP sessions use a project-pinned service-account key; the HTTP transport needs a bearer off loopback, and writes need the token plus `--allow-writes`; kg-mcp needs a bearer the installer generates | docs/community/MCP.md:5-8, :22-27, :75-98; compose:1219; install.sh:889 |
| E | MCP tool bypasses permissions | Every tool declares a catalogue permission; a tool without one cannot be built | ET/test_every_tool_declares_a_permission.py::test_every_declared_tool_names_a_catalogue_permission |
| T | Third-party MCP server changes behaviour | Unreviewed servers are person-only; a changed tool schema is quarantined and asks; upstream sign-in resolved at call time, never held by the harness | services/mcp_registry.py:836-857; services/tool_policy_engine.py:37-38; services/mcp_gateway.py:19-23 |
| E | Malicious plugin | Community plugins off by default and approved by checksum; verified plugins pinned to a lock file; non-builtin plugins run out of process with an empty environment and deny-by-default permissions | docs/community/plugin-security.md:8-36 |

Open items: R18 (engine-only MCP has local database authority; bundled tool servers have no
caller auth), R19 (no MCP server URL allowlist).

---

## Residual risks

Stated as they are on `v1.0-rc10.39`. "Ticket" is the tracking item where one exists.

| # | Risk | Why it matters | Evidence | Status / mitigation available today |
|---|---|---|---|---|
| R1 | **Run payloads are not encrypted at rest.** Step inputs/outputs, agent transcripts, run events, trace spans and app logs are plaintext JSONB/TEXT (redacted for known secrets). | A database or backup copy exposes code excerpts and business data an agent handled. | db/schema.sql:4232, :4580-4583, :12124, :12241, :12276 | BOSSAPP-1522 (customer-managed key, rotation) **in progress**. Today: disk encryption and DB access control (customer). |
| R2 | **Single host, no HA.** One Compose project; at most 4 worker slots. A host failure stops all work. | Availability; RTO depends on restore from backup. | apps/worker/boss_worker/main.py:751; docs/community/FEATURES.md:187 | BOSSAPP-1524 (HA control plane, Kubernetes chart) **design in review**. Restore starts held (docs/community/RESTORED_STATE_HOLD.md:3-5). |
| R3 | **Builds share the host kernel.** The default sandbox is a per-run Unix user inside the api/worker container, not a VM. A kernel exploit reaches the container root and the API's environment. | Strength of isolation for untrusted repository code. | engine/boss_engine/config.py:1819, :1837-1839; docs/community/ENGINE_SANDBOX.md:71-73 | **MicroVM isolation is opt-in** and frozen by default (`BOSS_MICROVM_CLAIMS_FROZEN=true`); enable plan docs/infra/MICROVM_ENABLE.md. Optional seccomp/AppArmor inner sandbox (services/engine_inner_sandbox.py). |
| R4 | **Isolation can fall back outside the stock install.** The code default for `BOSS_SANDBOX_ISOLATION` is `auto`; without the helper a build runs as the control plane's uid with a warning. `BOSS_SANDBOX_NETWORK=off` removes the fence. | A non-standard deployment can be weaker than the docs suggest. | services/sandbox_identity.py:45, :69-71, :455-461; scripts/sandbox/entrypoint.sh:216; ET/test_identity_f1_sandbox_boundary.py::test_auto_without_a_helper_runs_unisolated_and_says_so | The stock compose sets `required` (compose:653, :911, :1432). Customer: do not override. |
| R5 | **The fence is unverified on some platforms**: Docker Desktop for Mac; cannot fence on rootless Docker, gVisor and some WSL2/VPS kernels. | Dev laptops and unusual hosts. | docs/community/SANDBOX.md:76, :94 | Use a Linux VM for shared installs. |
| R6 | **Control-plane processes are not egress-fenced**, and the compose network is flat (no internal networks). | A compromised api/worker can reach anything the host can. | scripts/sandbox/entrypoint.sh:31, :140; compose (no `networks:` key) | Customer host egress controls. |
| R7 | **Outside production, agents act without a person by default**: merges, deploys, the PRD gate, and (on a development install) a tier-2 self-fix install, recorded as `autonomy:dev:<agent>`. Tier 3 and merges with failing checks always wait. | A customer who classifies an install as "development" gets less human review than "approval" language suggests. | services/autonomy_policy.py:47-50; services/autonomy_gate.py:22-33, :219, :497-505; engine/boss_engine/config.py:1093-1096; services/self_fix_install.py:256-260 | Set the autonomy policy to `dev: ask` (ET/test_dev_autonomy_acts_and_logs.py::test_a_project_that_says_ask_in_development_keeps_its_cards); set `BOSS_INSTALL_TIER` explicitly (services/production.py:416-438). Note: the docstring at self_fix_install.py:10 overstates this. |
| R8 | **Requester ≠ approver is enforced for merges only.** `require_approval` checks the seat, human session and two distinct tier-3 approvers, not that the requester is someone else. | Separation of duties for tier-1/2 decisions rests on role assignment. | identity/approvals.py:279-333; services/github_merges.py:302-306 | Use tier 3 / two-person rules for sensitive actions. Follow-up ticket recommended. |
| R9 | **A production environment policy can skip the per-deploy card** for stack and host deploys (`requires_approval=false`, settable by `policy:manage`). Config deploys to production are protected; stack/host have no equivalent test. | A policy change by one admin removes the human from production deploys. | services/deploy_policy.py:82-113, :337-340; services/stack_deploy.py:2476-2478; services/governed_host_deploy.py:510-512; apps/api/app/main.py:22940-22941 | The skip is recorded (`deployment.approved_without_asking`). Follow-up ticket recommended: refuse `requires_approval=false` for production, with a test. |
| R10 | **Legacy shared console password** still signs in as Operator for 30 days after the claim. | A shared secret without individual accountability. | identity/signin.py:510-512; identity/policy.py:55 | Fresh claims have none (AT/test_a_fresh_claim_has_no_shared_password.py). |
| R11 | **Prompt-injection screening is pattern-based by default; personal-data detection is regex only.** | Novel injections and unusual data formats pass. | engine/boss_engine/config.py:1284; services/personal_data_gate.py:3 | A model-based screen mode exists (services/tool_result_screen.py:1-21); writes after a hit still need a person. |
| R12 | **Policies that pass when nothing matches**: skill policy with no matching rule allows; a repository with no CI passes the CI gate (`no_ci`). | Governance depends on configuration. | services/skill_policy.py:14-16; services/ci_gate.py:24-30 | Configure explicit deny rules and CI. |
| R13 | **No TLS inside BOSS**: the API and console serve HTTP; api/worker → Postgres has no TLS. | Relies on a same-host deployment and the operator's TLS proxy. | docs/community/hostname.md:3; compose:444 | Customer: TLS proxy, keep ports on loopback (the default). |
| R14 | **Supply-chain scanning of customer apps is opt-in** and not a merge gate; BOSS's own CI has no dependency or SAST scan. | Vulnerable dependencies can ship. | docs/community/TOOLCHAINS.md:13; engine/boss_engine/security_scan/runners.py:54-58; .github/workflows/ci.yml | See [SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md) gaps. |
| R15 | **Model-proxy run token lives ~75 minutes**, not seconds. | A leaked token is usable for the build's duration, model paths only. | services/model_proxy.py:101-102, :610-616; engine/boss_engine/config.py:1575-1576 | Bound to loopback and model paths. |
| R16 | **`run_on_host` does not pin host keys** (`StrictHostKeyChecking=no` outside a pin). | MITM on first or every connection for that tool. | services/host_key_pin.py:56-57; engine/boss_engine/tools/builtin.py:10174 | Tool is off by default and not in Community. Follow-up ticket recommended. |
| R17 | **Global SSH key fallback** for deploy hosts, possibly as key material in `.env`. | One key reaches every host. | services/deploy_service.py:212-240; engine/boss_engine/config.py:480-482 | Use per-host `key_secret_ref` in a secret backend. |
| R18 | **Engine-only MCP sessions have local database authority**; the bundled `mcp-tools` servers have no caller authentication (reachable only on the compose network, not from sandboxes). | A process on the compose network can call them. | docs/community/MCP.md:5-8; tools/mcp_tools_mux.py:70; scripts/sandbox/entrypoint.sh:35 | Use API-backed MCP sessions for clients. |
| R19 | **No URL allowlist for third-party MCP servers**; container-runtime plugin isolation is still planned. | Depends on review of each server. | services/mcp_registry.py:836-857; docs/community/plugin-security.md:36 | Unreviewed servers are person-only. |
| R20 | **Backups are not encrypted and keep keys next to data**: `backup.sh` archives `.env` (holds `BOSS_KMS_MASTER_KEY`), the identity volume (holds `master.key`) and the database together; S3 upload sets no server-side encryption. | A stolen backup decrypts the vault and secret store. | scripts/install/backup.sh:22-23, :212, :335; services/backup_scheduler.py:216-223 | Customer: encrypt the backup volume / bucket and restrict it. Follow-up ticket recommended (encrypt archives, separate keys). |
| R21 | **Secret-reference store can hold its key in the same database** when `BOSS_KMS_MASTER_KEY` is unset, and binds no associated data. | A DB copy alone would decrypt those secrets. | services/secret_backends.py:671, :743-756, :885-890 | The installer always writes the key (install.sh:896); health shows `key_mode=auto_provisioned` if not. |
| R22 | **SIEM forwarding allows plain `http` and has no private-address guard.** | Security events could go unencrypted to a mistyped host. | identity/siem_forward.py:24-25, :37-46, :108 | Customer: use an `https` destination. |
| R23 | **One organisation per install.** | Business units that must be isolated need separate installs. | docs/community/FEATURES.md:20, :40 | — |
| R24 | **Release integrity**: tags unsigned, no published checksums, CI actions pinned to tags, one optional image unpinned. | Supply-chain assurance of the install itself. | [SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md) | Pin by commit SHA at install (install.sh:939-941). |
| R25 | **No independent penetration test** has been performed. | Claims here are code-review evidence, not adversarial testing. | — | Operator decision ([SUPPORT_AND_SLA.md](SUPPORT_AND_SLA.md)). |
