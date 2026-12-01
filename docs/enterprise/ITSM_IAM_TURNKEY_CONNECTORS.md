# Enterprise ITSM & IAM Turnkey Connectors (BOSSAPP-1549)

Operator guide for deploying, hardening, and rehearsing BOSS's bidirectional enterprise ITSM
connectors (**Jira Cloud / Data Center**, **ServiceNow Change Management**) and turnkey enterprise
IAM integrations (**Okta**, **Microsoft Entra ID** OIDC + SCIM 2.0).

---

## 1. Security & Governance Invariants

Every connector in `engine/boss_engine/connectors/itsm_enterprise.py` and
`engine/boss_engine/identity/iam_rehearsal.py` enforces BOSS's core safety boundaries:

- **Policy-guarded HTTP boundary (`PolicyGuardedHttpClient`)**: Strictly enforces `https://`,
  blocks cloud metadata endpoints (`169.254.169.254`, `metadata.google.internal`, `fd00:ec2::254`,
  `100.100.100.200`), blocks loopback/RFC 1918/link-local/CGNAT/ULA/IPv4-mapped IPv6 literals,
  pins DNS resolution against rebinding, and enforces optional `allowed_hosts`.
- **Zero hardcoded credentials**: Connectors accept a BOSS `SecretRef` with a secret resolver or
  an injected runtime token provider; secrets are never logged or returned in receipts/audit events.
- **Canonical idempotent `Receipt`s**: Every external write is keyed by a deterministic
  `dedupe_key` scoped to `org_id`. Duplicate calls return the cached receipt (`replayed=true`)
  with zero duplicate outbound writes.
- **Tenant (`org_id`) confinement**: Cross-org requests and webhooks are refused fail-closed and
  recorded in the audit trail.

---

## 2. Bidirectional Jira Cloud & Jira Data Center Connector

Module: `engine/boss_engine/connectors/itsm_enterprise.py` (`JiraEnterpriseAdapter`)  
API Route: `POST /v1/itsm/jira/sync` — requires `@permit(P.WORK_ITEM_MANAGE, scope=Scope.project(body="project_id"))`

### Deployment Modes

| Mode | REST API | Authentication | Comment / Description Format |
|---|---|---|---|
| `cloud` | `/rest/api/3` | HTTP Basic (`email:api_token` via `SecretRef`) | Atlassian Document Format (ADF) |
| `datacenter` | `/rest/api/2` | Personal Access Token (`Authorization: Bearer <pat>`) | Plain text / Jira markup |

### Bidirectional Sync Behavior

1. **Inbound Jira Webhook -> BOSS Work Item**:
   - Verifies `X-Hub-Signature: sha256=<hmac-sha256>` or `X-Boss-Webhook-Token` fail-closed.
   - Normalizes Cloud ADF or Data Center plain-text descriptions to Markdown.
   - Dedupe key: `itsm:jira:inbound_webhook:<org_id>:<issue_key>:<delivery_or_hash>`.
2. **Outbound BOSS Run Status & Evidence -> Jira**:
   - Posts run status, PR link, and executed evidence summary as a Jira comment (ADF for Cloud,
     text for Data Center), optionally attaches a Jira Remote Link for the PR, and transitions
     the issue by target status name or BOSS status category (`todo`, `doing`, `done`).
   - Dedupe key: `itsm:jira:sync_run_status:<org_id>:<issue_key>:<version_or_hash>`.

---

## 3. ServiceNow Change Request (`CHG...`) <-> BOSS `ChangeSet`

Module: `engine/boss_engine/connectors/itsm_enterprise.py` (`ServiceNowChangeAdapter`)  
API Route: `POST /v1/itsm/servicenow/changesets/sync` — requires `@permit(P.DEPLOYMENT_CREATE, scope=Scope.project(body="project_id"))`

### Lifecycle State Mapping

| BOSS `ChangeSet` State | Direction | ServiceNow CR Action / State | Dedupe Key |
|---|---|---|---|
| `proposed` | BOSS -> ServiceNow | `POST /api/now/table/change_request` (`state=-4` Assess or `-3` Authorize; attaches risk, `backout_plan`, `u_target_environment`, `correlation_id=changeset_id`) | `itsm:servicenow:create_cr:<org>:<changeset_id>:proposed` |
| `approved` / `rejected` | ServiceNow -> BOSS | Verified HMAC webhook (`webhook-signature` Standard Webhooks or `x-boss-signature`, ±300s replay window, org-scope & optional `authorized_approvers` check) transitions BOSS ChangeSet/decision | `itsm:servicenow:approval_webhook:<org>:<changeset_id>:<decision>` |
| `applied` | BOSS -> ServiceNow | `PATCH /api/now/table/change_request/{sys_id}` (`state=3` Closed, `close_code=successful`, implementation receipt ID + SHA-256 audit digest) | `itsm:servicenow:close_cr:<org>:<changeset_id>:applied` |
| `rolled_back` | BOSS -> ServiceNow | `PATCH /api/now/table/change_request/{sys_id}` (`state=3` Closed, `close_code=unsuccessful`, implementation receipt ID + rollback notes + audit digest) | `itsm:servicenow:close_cr:<org>:<changeset_id>:rolled_back` |

### Fail-Closed Guardrails

- Production or destructive `ChangeSet` proposals **must** include a non-empty `rollback_plan`.
- Inbound approval/rejection webhooks with missing/bad signatures, expired timestamps, missing
  or mismatched `org_id`, missing/unauthorized `approver`, or illegal transitions are refused
  fail-closed with zero state mutation.
- A `ChangeSet` cannot be closed as `applied` unless it has transitioned to `approved`.

---

## 4. Okta & Microsoft Entra ID (OIDC + SCIM 2.0)

Module: `engine/boss_engine/identity/iam_rehearsal.py` (`rehearse_okta_oidc_scim`, `rehearse_entra_oidc_scim`)  
API Route: `POST /v1/identity/iam/rehearse` — requires `@permit(P.IDENTITY_PROVIDER_MANAGE, scope=Scope.org())`  
Runtime foundations: `engine/boss_engine/identity/sso_oidc.py`, `engine/boss_engine/identity/scim.py`

### Canonical Group-to-BOSS-Role Mapping

| IdP Group Name | BOSS Built-in Role | Notes |
|---|---|---|
| `BOSS-Owners` | `owner` | Full org administration & owner controls |
| `BOSS-Admins` | `admin` | Org & project administration |
| `BOSS-Operators` | `operator` | Deployments, runs, and day-2 operations |
| `BOSS-Auditors` | `auditor` | Read-only audit, compliance, and evidence inspection |
| `BOSS-Viewers` | `viewer` | Read-only workspace visibility |
| *(any unmapped group or unknown Entra GUID)* | *(none)* | **Fail-closed** — zero privilege escalation |

### Okta Turnkey Setup

1. Configure an OIDC Web Application in Okta pointing at
   `https://<boss-origin>/v1/auth/sso/{provider_id}/callback`.
2. Use the Okta org issuer (`https://<org>.okta.com`) or custom authorization server
   (`https://<org>.okta.com/oauth2/default`) — never the `-admin` console host.
3. Configure the `groups` claim (or org `groups` scope) and enable SCIM 2.0 provisioning
   pointing at `https://<boss-origin>/scim/v2` with a `boss_scim_...` Bearer token.
4. Push groups `BOSS-Owners`, `BOSS-Admins`, `BOSS-Operators`, `BOSS-Auditors`, `BOSS-Viewers`.
   SCIM payloads attempting to inject `roles` or `entitlements` directly are rejected (`HTTP 400`).

### Microsoft Entra ID Turnkey Setup

1. Register an Enterprise Application in Microsoft Entra ID (single-tenant).
2. Pin the issuer strictly to `https://login.microsoftonline.com/<tenant-guid>/v2.0`
   (multi-tenant `common`/`organizations` issuers and mismatched `tid` claims are refused).
3. Emit `oid`, `preferred_username`, `tid`, and `groups` (Object ID GUIDs) in the ID token, and
   configure `group_guid_map` (or SCIM `externalId` sync) mapping each Entra Group GUID to its
   canonical `BOSS-*` group name.
4. Enable Entra SCIM 2.0 provisioning to `https://<boss-origin>/scim/v2`. Setting `active: false`
   via SCIM `PATCH /Users/{id}` immediately revokes all BOSS role bindings and active sessions.

---

## 5. Rehearsal & Verification Commands

### Run via API

```bash
curl -X POST https://<boss-origin>/v1/identity/iam/rehearse \
  -H "Authorization: Bearer <admin-token>" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "both",
    "org_id": "org_enterprise_prod",
    "okta_issuer": "https://acme.okta.com/oauth2/default",
    "entra_tenant_id": "11111111-2222-3333-4444-555555555555"
  }'
```

### Run Deterministic Test Suite Locally

```bash
PYTHONPATH=".:engine" pytest -v engine/tests/test_itsm_iam_connectors_1549.py
```

### Verify Identity Authorization Matrix Coverage

```bash
PYTHONPATH=".:engine" python -m apps.api.tests.identity_matrix
```
