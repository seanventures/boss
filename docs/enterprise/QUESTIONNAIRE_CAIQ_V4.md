# Security questionnaire answers (CAIQ v4 structure)

Pre-filled answers organised by the 17 domains of the Cloud Security Alliance's Consensus
Assessments Initiative Questionnaire v4 (Cloud Controls Matrix v4). Use them to fill a buyer's
CAIQ, SIG Lite or in-house questionnaire.

**How to read this**

- The row IDs (`AIS-a`, `AIS-b` …) are this pack's own. Questions are paraphrased by topic, not
  copied from the CSA spreadsheet; match them to the official question IDs by topic.
- BOSS is **self-hosted software, not a cloud service**. In CAIQ terms the customer is both the
  "cloud service provider" (they operate it) and the customer. "Owner" says who answers:
  **BOSS** (the software does it), **Vendor** (the BOSS project as an organisation),
  **Customer** (the operator of the install), or **Shared**.
- Answers: **Yes**, **Partial**, **No**, **N/A**, or **Not provided** (no evidence exists; do not
  claim it). Every Yes or Partial has a reference.
- Shorthand: `identity/…`, `services/…` = `engine/boss_engine/…`; `AT/` = `apps/api/tests/`;
  `ET/` = `engine/tests/`; "compose" = `scripts/install/community-compose.yml`; `IA-1`, `R1` etc.
  refer to [CONTROLS.md](CONTROLS.md) and [THREAT_MODEL.md](THREAT_MODEL.md). Checked on
  `v1.0-rc10.39`.

**Certifications:** none. No SOC 2 report, ISO 27001 certificate, PCI DSS AOC, HIPAA attestation,
CSA STAR registration or penetration-test letter exists for BOSS or for the vendor.

---

## A&A — Audit and assurance

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| A&A-a | Independent audits or certifications (SOC 2, ISO 27001) | No | Vendor | Not provided. None held. |
| A&A-b | Independent penetration test | No | Vendor | Not provided. Operator decision on scope and timing ([SUPPORT_AND_SLA.md](SUPPORT_AND_SLA.md)). |
| A&A-c | Can the customer audit the system? | Yes | Customer | Source code is Apache-2.0 (LICENSE); the customer runs it and has full access to logs and database. |
| A&A-d | Audit evidence export | Yes | BOSS | Audit export and verify routes (LG-2). |

## AIS — Application and interface security

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| AIS-a | Secure development process / SDLC | Partial | Vendor | CI runs tests on every PR (.github/workflows/ci.yml); merges go through PR review on GitHub. No written SDLC policy is published. No SAST/dependency scanning in BOSS's own CI (R14). |
| AIS-b | Application security testing | Partial | Vendor | Large automated test suite including security tests (e.g. AT/test_identity_authn_sso.py, AT/test_identity_authn_signin.py, ET/test_egress_enterprise_fence.py). No DAST/pentest of BOSS (A&A-b). |
| AIS-c | Authorisation enforced on every API | Yes | BOSS | IA-9: every route declares a permission; boot refused otherwise. |
| AIS-d | Input validation / injection defence | Partial | BOSS | Pydantic request models (apps/api/app/main.py); SAML DOCTYPE/ENTITY refused (identity/sso_saml.py:129); prompt-injection screen for agent tool results (services/tool_result_screen.py). No independent verification. |
| AIS-e | API authentication | Yes | BOSS | Sessions, scoped expiring API keys, DPoP-bound run tokens (IA-6, IA-11, IA-12). |
| AIS-f | Security of the software supply chain for BOSS | Partial | Vendor | Digest-pinned base images, checksummed toolchains, lockfiles; tags unsigned, no published checksums ([SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md)). |

## BCR — Business continuity and operational resilience

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| BCR-a | Backups | Yes | Shared | Hourly `pg_dump` (services/backup_scheduler.py:1-24); scripts/install/backup.sh and restore.sh. Customer copies off-host. |
| BCR-b | Backups encrypted | No | Shared | Not provided by BOSS; archives are unencrypted and include keys (R20). Customer encrypts the backup storage. |
| BCR-c | Restore tested | Partial | Shared | Restore script and held-restore safety (docs/community/RESTORED_STATE_HOLD.md:3-5). Customer must test restores. |
| BCR-d | High availability / failover | No | — | Not provided. Single host (R2); BOSSAPP-1524 design in review. |
| BCR-e | Business continuity plan, RTO/RPO | N/A | Customer | Customer's plan. Default scheduled dumps run every 60 minutes (compose:735-736) into a volume on the same host, so a host loss is only recoverable from copies the customer moves off-host. |

## CCC — Change control and configuration management

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| CCC-a | Changes to BOSS releases controlled | Partial | Vendor | Releases are tagged with notes (docs/community/RELEASE_NOTES_v1.0-rc*.md); CI on PRs. Tags unsigned. |
| CCC-b | Changes agents make to customer code are approved and reviewed | Yes | BOSS | CM-1 to CM-4. Outside production agents may merge without a person by default; configurable (CM-6, R7). |
| CCC-c | Production changes need approval | Yes | Shared | Always (CM-5): no environment policy skips the card for a production deploy; the one exception is an expiring, audited break-glass grant (R9 resolved). |
| CCC-d | Rollback | Yes | BOSS | CM-9. |
| CCC-e | Configuration baselines / drift | Partial | BOSS | Install configuration in `.env` and compose; `boss doctor` checks the install (scripts/install/boss.sh:35). No formal baseline tooling. |
| CCC-f | Upgrades | Yes | Customer | scripts/install/upgrade.sh, rollback.sh; customer schedules them. |

## CEK — Cryptography, encryption and key management

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| CEK-a | Encryption at rest of secrets | Partial | Shared | Vault and secret store are encrypted (DP-1, DP-2). The install's own credentials — `BOSS_API_KEY`, `BOSS_WORKER_API_KEY`, the database password, provider API keys — are plaintext in `.env` and container environments (R27). |
| CEK-b | Encryption at rest of all customer data | No | Customer | Not provided by BOSS for run payloads (R1; BOSSAPP-1522 in progress). Customer uses disk encryption. |
| CEK-c | Encryption in transit | Partial | Shared | Outbound TLS to providers (DP-6). Console/API TLS by the customer's proxy (DP-7); no TLS to Postgres (R13). |
| CEK-d | Customer-managed keys / external KMS | Partial | Customer | Customer holds the master key file on their host. External KMS: not provided (DP-5). Secret values can live in HashiCorp Vault or Infisical (DP-2). |
| CEK-e | Key rotation | Partial | BOSS | Signing keys every 30 days (DP-3). Master-key rotation: not provided/documented. |
| CEK-f | Algorithms | Yes | BOSS | AES-256-GCM, argon2id, Ed25519/EdDSA, HMAC-SHA-256 (identity/vault.py:9-16; identity/passwords.py:1-7; identity/signing_keys.py:27; identity/audit.py:233). |

## DCS — Datacenter security

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| DCS-a | Physical security of where BOSS runs | N/A | Customer | Self-hosted; the customer's data centre or cloud account. |
| DCS-b | Secure disposal of media | N/A | Customer | — |

## DSP — Data security and privacy lifecycle

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| DSP-a | Data inventory / data flows documented | Yes | Vendor | [ARCHITECTURE_AND_DATA_FLOWS.md](ARCHITECTURE_AND_DATA_FLOWS.md) §4-5. |
| DSP-b | What data is sent to third parties | Yes | Vendor | Model providers, GitHub, connectors the customer adds; nothing to the vendor by default (ARCHITECTURE_AND_DATA_FLOWS.md §4). |
| DSP-c | Data residency | Yes | Customer | Self-hosted; model provider region is the customer's choice (DP-10). |
| DSP-d | Retention and deletion | Partial | Shared | Configurable retention for logs and ledger (LG-8); no purge for step payloads; receipts kept (DP-9). |
| DSP-e | Personal data minimisation | Partial | Shared | The personal-data gate (regex) checks the launch brief only; code, context and tool results sent to a model later are not checked; masking is opt-in (DP-8, R11). |
| DSP-f | Data subject requests | N/A | Customer | Customer's process; BOSS stores user identity data (email, name) in Postgres. |
| DSP-g | Sub-processors | N/A | Customer | The vendor processes no customer data. The customer's chosen model provider and Git host are the customer's sub-processors. |

## GRC — Governance, risk and compliance

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| GRC-a | Information security policy and programme | Not provided | Vendor | No published ISMS or security policy set for the vendor. |
| GRC-b | Risk assessment of the product | Partial | Vendor | [THREAT_MODEL.md](THREAT_MODEL.md) with residual risks. |
| GRC-c | Governance controls for AI agents | Yes | BOSS | Approvals, spend caps, tool policy, review gates (CONTROLS.md §2, OP-1, SU-2, SU-3). |

## HRS — Human resources

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| HRS-a | Background checks, training, NDAs for vendor staff | Not provided | Vendor | Not described. By design vendor staff have no access to a self-hosted install. |
| HRS-b | Customer staff | N/A | Customer | — |

## IAM — Identity and access management

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| IAM-a | SSO (SAML/OIDC) | Yes | BOSS | IA-1. |
| IAM-b | MFA | Yes | BOSS | IA-3 (required for privileged roles by default). |
| IAM-c | Password policy and storage | Yes | BOSS | IA-4, IA-5. |
| IAM-d | Unique user IDs, no shared accounts | Partial | BOSS | Yes for new installs; a legacy shared console password remains valid 30 days after claim on older installs (R10). |
| IAM-e | Least privilege / RBAC | Yes | BOSS | IA-8. |
| IAM-f | Provisioning and de-provisioning | Yes | Shared | IA-7 (SCIM). |
| IAM-g | Access reviews | N/A | Customer | Customer process; BOSS lists roles and bindings (IA-10). |
| IAM-h | Segregation of duties | Yes | BOSS | Two-person tier 3; the requester never approves their own production, code or money change (R8 resolved); a single-person install may self-approve, and that and break-glass are audited. |
| IAM-i | Privileged access management | Partial | BOSS | MFA for admins; `run_on_host` off by default (IA-13); approval delegations cannot cover merges, deploys, budget or security changes (identity/approval_delegations.py:275). |
| IAM-j | Machine / service identities | Yes | BOSS | IA-11, IA-12. |
| IAM-k | Session management | Yes | BOSS | IA-6. |

## IPY — Interoperability and portability

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| IPY-a | Export of customer data | Yes | BOSS | Audit and activity export (LG-2, LG-4); full database under customer control; install-to-install portability bundles (services/portability.py). |
| IPY-b | Open formats / APIs | Yes | BOSS | OpenAPI spec (api/openapi.yaml); MCP server (docs/community/MCP.md). |

## IVS — Infrastructure and virtualisation security

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| IVS-a | Network segmentation | Partial | Shared | Loopback-only ports (NW-1); sandbox fence (NW-2); flat compose network, control plane not fenced (R6). |
| IVS-b | Egress filtering | Partial | BOSS | Sandboxes: allowlist (NW-3). Control-plane processes: customer (NW-6). |
| IVS-c | Workload isolation | Partial | BOSS | Per-run Unix user, shared kernel (R3); loopback is not isolated between concurrent runs (R28); microVM opt-in (NW-8). |
| IVS-d | Multi-tenancy isolation | N/A | — | One organisation per install (R23). |
| IVS-e | Host hardening | N/A | Customer | OP-7. |

## LOG — Logging and monitoring

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| LOG-a | Security events logged | Yes | BOSS | LG-1, LG-3. |
| LOG-b | Log integrity / tamper evidence | Partial | Shared | Tamper-evident against people without the database owner's password or control-plane access. The application's database role reads and appends only and cannot disable the triggers; the API holds the chain key. Forward to a SIEM, or export off-host, for integrity against a compromised host (LG-1, R26). |
| LOG-c | Forward to SIEM | Yes | BOSS (configure) | LG-5. |
| LOG-d | Log retention | Yes | BOSS (configure) | LG-8. |
| LOG-e | Secrets kept out of logs | Yes | BOSS | LG-7. |
| LOG-f | Monitoring and alerting | Partial | Shared | App alerts and system doctor (services/app_alerts.py, services/system_doctor.py); security alerting in the customer's SIEM. |
| LOG-g | Clock synchronisation | N/A | Customer | LG-9. |

## SEF — Security incident management, e-discovery and forensics

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| SEF-a | Vendor incident response for product vulnerabilities | Partial | Vendor | [VULNERABILITY_DISCLOSURE.md](VULNERABILITY_DISCLOSURE.md); no committed response times yet (operator decision). |
| SEF-b | Customer notification of vulnerabilities | Not provided | Vendor | No advisory channel published yet (operator decision). |
| SEF-c | Forensic evidence available | Yes | BOSS | Audit log, tool-call audit, receipts, run events under customer control (LG-1 to LG-4). |
| SEF-d | Customer incident response plan | N/A | Customer | — |

## STA — Supply chain management, transparency and accountability

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| STA-a | SBOM available | Partial | Vendor | scripts/sbom.sh generates one (full with syft, declared pins without); not yet attached to releases ([SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md)). |
| STA-b | Signed releases / images | No | Vendor | Not provided. Tags unsigned; images built on the customer's host. |
| STA-c | Third-party components licensed and tracked | Yes | Vendor | THIRD-PARTY-NOTICES.md; lockfiles. |
| STA-d | Third-party integrations controlled | Yes | BOSS | SU-1, SU-2. |
| STA-e | Shared responsibility documented | Yes | Vendor | [CONTROLS.md](CONTROLS.md) "Customer responsibility" column. |

## TVM — Threat and vulnerability management

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| TVM-a | Dependency vulnerability scanning of BOSS | No | Vendor | Not provided in CI; a scoring script exists but is not wired (scripts/deps_audit_strict.py; R14). |
| TVM-b | Patch / release cadence for security fixes | Partial | Vendor | Fixes land on `main` and the latest release (SECURITY.md). No committed timelines. |
| TVM-c | Penetration testing | No | Vendor | Not provided (A&A-b). |
| TVM-d | Malware protection | N/A | Customer | Host-level. |
| TVM-e | Scanning of code that agents produce | Partial | BOSS (configure) | Semgrep, osv-scanner, ZAP available, off by default (CM-10). |

## UEM — Universal endpoint management

| ID | Question (topic) | Answer | Owner | Evidence / note |
|---|---|---|---|---|
| UEM-a | Endpoint management | N/A | Customer | BOSS has no endpoint agent; access is through a browser, CLI or MCP client. |

---

## Answers that commonly need an operator decision before sending

1. Certifications and pentest (A&A-a, A&A-b, TVM-c): currently "No".
2. Vulnerability response times and advisory channel (SEF-a, SEF-b).
3. Support tiers and SLA ([SUPPORT_AND_SLA.md](SUPPORT_AND_SLA.md)).
4. Whether to describe the vendor's own information-security programme (GRC-a, HRS-a).
