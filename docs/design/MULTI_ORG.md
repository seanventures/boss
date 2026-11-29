# Several organisations per install, with hard separation

**Ticket:** BOSSAPP-1523 (epic BOSSAPP-1507).
**Status:** approved by the operator 2026-11-29. Section 11 records the operator's decisions. Nothing in it is built yet.
**Date:** 28 November 2026. Code references are to `origin/main` at `87aeab7f1` (re-checked 29 November 2026 after #392-#396 merged).
**Abbreviations:** S = `engine/boss_engine/services`, ID = `engine/boss_engine/identity`, API = `apps/api/app/main.py`.

---

## 1. Recommendation

**Make the organisation the tenant boundary, keep one shared schema, and enforce it twice: in the application (as today) and in Postgres with row-level security (new). Prove it with a generated isolation matrix test that runs on every change.**

1. **Org is the boundary for everything:** identity, data, secrets, budgets, audit, agents and hosts. A project belongs to exactly one org (it already does, through `workspaces.org_id`, db/schema.sql:11-20).
2. **Every tenant table carries `org_id`**, filled by the database from the row's project on insert, so no caller can forget it.
3. **Row-level security on every tenant table**, keyed by a per-transaction setting `app.org_id` that the request or job sets. Unset means no rows (fail closed). The application connects as a new non-owner role so the policies actually apply.
4. **Schema-per-org is rejected** (section 7): 640 tables, boot-time schema application, cross-org operations and retention would all multiply.
5. **One login, memberships per org** (operator decision). A person has one login (email, password, passkeys, MFA) and a membership in each org they belong to. A session always acts in exactly one org at a time. Per-org OIDC and SAML (one SAML endpoint per org), per-org SCIM tokens, per-org "Require SSO".
6. **Per-org secrets key:** the install master key wraps one key-encryption key per org, and every ciphertext is bound to its org.
7. **Cross-org super-admin is break-glass:** time-boxed, with a reason, read-only by default, visible to the org's admins, and written into the target org's audit chain.
8. **Existing single-org installs migrate in place** with no change for their users: their org is the one they already have.
9. **Off until the install administrator turns it on.** Several organisations is a Community capability behind the setting `BOSS_MULTI_ORG`, default off (section 3.8). Only the install administrator creates organisations.

Most of the groundwork was laid on purpose. Decision D24 (docs/product/IDENTITY.md:1764) says "one org per install in v1, with org-scoped tables ready for more", every principal already has one org (ID/principal.py:57), `permit` already denies another org's object as not found (ID/authz.py:639), the audit chain is already per org (ID/audit.py:1, :154), and a cross-org route test already exists (apps/api/tests/test_identity_authz_matrix.py:100). What is missing is mostly the data layer and the install-wide pieces listed in section 2.

---

## 2. What we have today

### 2.1 Already org-aware

| Area | Evidence |
|---|---|
| Org → workspace → project hierarchy | `orgs` (db/schema.sql:5), `workspaces.org_id` (:11-13), `projects.workspace_id` (:18-20); project's org is a join, e.g. ID/authz.py:318, :329 |
| Principals have one org | `identity_principals.org_id` (schema :8210), `Principal.org_id` (ID/principal.py:57) |
| Route authorisation | `permit()` (ID/declarations.py:149); another org's scope is `NOT_FOUND` (ID/authz.py:639); project-in-org check (`_project_in_org`, authz.py:324); `scope.resolve` refuses an object from another org (ID/scope.py:205-206) |
| Run tokens | `boss_org` claim (`RunTokenClaims.org_id`, ID/principal.py:185; set at ID/tokens.py:243, :473) |
| OIDC/SAML providers stored per org | `identity_providers.org_id` (schema :8253), OIDC `Provider.org_id` (ID/sso_oidc.py:164); BOSS's own OIDC provider is keyed by org slug (`/oidc/{org_slug}/...`) |
| SCIM | scoped to the caller's org throughout (ID/scim.py:154, :224-226, :262, :269) |
| Audit | one hash chain per org with its own chain key and an advisory lock per org (ID/audit.py:1, :247-278, :476); `verify_chain(org_id)` (:598); SIEM destinations per org (ID/siem_forward.py:49) |
| Budgets | `org` is a scoped-budget scope (S/scoped_budgets.py:59, :179-180; `scoped_budget_policies.org_id`, schema :14055) |
| Agent host fleet | `agent_hosts.org_id` (schema :14908), `agent_replicas`, `vm_images`, `director_nodes`; S/run_plane.py:309-342 reads `agent_replicas.org_id` |
| Org export | S/portability.py:1-30 exports a project or an org bundle (org level: model settings only) |

### 2.2 What breaks with a second org

| Gap | Evidence | Fix (section) |
|---|---|---|
| **No database enforcement.** No `ROW LEVEL SECURITY` or `CREATE POLICY` anywhere; one missed `WHERE project_id` in one of thousands of queries leaks. | grep over db/schema.sql | §3 |
| **Most tables have no `org_id`.** Of 640 tables: 77 carry `org_id`, 439 only `project_id`, 120 neither. Runtime tables `jobs` (:944), `events` (:2708), `workflow_runs` (:4558), `run_events` (:12138), `llm_calls` (:4206), `secret_refs` (:1122), `deployment_hosts` (:6929), `roles` (:85) are project-only. | schema | §3.1 |
| **The app connects as the database owner.** The `api` and `worker` services use the `boss` user, which is `POSTGRES_USER` and so the owner and a superuser (scripts/install/community-compose.yml:106, :444, :851). Superusers bypass RLS. | compose | §3.2 |
| **"The first org" is hard-coded at sign-in.** `default_org_id(db)` returns the first org created ("One org per install in v1 (D24)", ID/authn_support.py:320-323), used by signin.py:522, :585, :771, email_signin.py:120-376 and claim.py:56-527; tools fall back to `settings.default_org_id` (config.py:806; tools/registry.py:675, tools/builtin.py:196). | | §4.1 |
| **Login and membership are one row.** `identity_users` is keyed by `principal_id` (schema :8227), and a principal has one org, so a person can belong to only one org; email is unique across the install (`identity_users_email`, :8238). | | §4.2 |
| **"Require SSO" is checked across all orgs**: signin.py:426-428 and :654 select `identity_providers WHERE enforce_sso AND :d = ANY(domains)` with no org filter. Org B could force SSO on org A's domain. | | §4.3 |
| **One SAML ACS endpoint per install** (`/saml/v2/acs`, ID/sso_saml.py:74-75). | | §4.3 |
| **One secrets key hierarchy, not bound to org.** One master key (ID/vault.py:10); the AAD binds item, owner, provider and kind but not org (vault.py:91-97; app secrets do, :501); `identity_vault_keks` (:8681), `secret_material` (:7032) and `secret_versions` (:13968) have no tenant column. | | §5 |
| **Install-wide identity tables**: `identity_users` (:8227), `identity_service_accounts` (:8472), `identity_api_credentials` (:8480), `identity_agent_passports` (:8503), `identity_signing_keys` (:8733); org comes only through `principal_id`. | | §3.1, §4 |
| **Install-wide CAs**: `fleet_ca` (:15009), `agent_ca` (:15697). | | §6 |
| **Audit outside the chain has no tenant**: `tool_call_audit` (:12069). | | §3.1 |
| **Kit and project agents are project-only** (S/kit.py has no `org_id`). That is fine for separation (projects are in one org) but there is no org-level catalogue. | | §6 |

---

## 3. Data separation: shared schema with row-level security

### 3.1 Every table is classified

A committed file, `db/tenancy.yaml`, lists every table in db/schema.sql in exactly one class. A schema test fails on any table that is missing from it.

| Class | Meaning | Examples |
|---|---|---|
| `org` | Belongs to one org. Has `org_id NOT NULL`, RLS enabled and forced. | every project table, `jobs`, `events`, `run_events`, `workflow_*`, `llm_calls`, `secret_refs`, `secret_material`, `identity_principals` and `identity_users` (the per-org membership), `identity_service_accounts`, `identity_api_credentials`, `identity_agent_passports`, `identity_vault_keks`, `tool_call_audit`, `agent_checkpoints`, `deployment_hosts`, `backups` of one org |
| `install` | Belongs to the install, not to any org. No RLS; readable only by the system role, the sign-in path and instance admins. | the new `identity_accounts` login table and its passkeys, TOTP and SSO links (§4.2), `system_state` (:4154), `identity_instance_admins` (:14042), install signing keys, schema migrations, the install CA root |
| `shared_catalogue` | Read-only reference data the same for every org. | model price tables, shipped workflow catalogue, shipped packs |

**`org_id` is filled by the database.** For the 439 project-only tables a `BEFORE INSERT` trigger sets `NEW.org_id` from `projects → workspaces` when it is null, and refuses a mismatch when the caller set it. Existing rows are backfilled in batches (§8). Child tables with neither column (for example `agent_checkpoints`, keyed by run) get `org_id` copied from their parent row the same way. Denormalising costs one `TEXT` column per row and lets every policy be a single equality, with an index on `(org_id, ...)` where the table is large.

### 3.2 Database roles

| Role | Used by | RLS |
|---|---|---|
| `boss_owner` | schema application at boot, migrations, backups | owns the tables; never used to serve requests |
| `boss_app` | API, worker, MCP and KG services | `NOSUPERUSER NOBYPASSRLS`; every `org` table has `ENABLE` and `FORCE ROW LEVEL SECURITY` |
| `boss_system` | the few cross-org loops listed in §3.4 | a policy that allows all orgs only when `app.cross_org = 'on'` is also set, and every such transaction is logged |

The installer creates `boss_app` and `boss_system`, and the compose `DATABASE_URL` moves from the owner to `boss_app`; `BOSS_OWNER_DATABASE_URL` is used only for schema application.

### 3.3 The policy and where `app.org_id` is set

```sql
ALTER TABLE jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY org_isolation ON jobs
  USING      (org_id = NULLIF(current_setting('app.org_id', true), ''))
  WITH CHECK (org_id = NULLIF(current_setting('app.org_id', true), ''));
CREATE POLICY system_cross_org ON jobs TO boss_system
  USING (current_setting('app.cross_org', true) = 'on');
```

`current_setting('app.org_id', true)` returns NULL when the setting was never defined on that connection. Once a pooled connection has run `SET LOCAL app.org_id` in some earlier transaction, it returns an **empty string** instead, because the setting reverts to its session default. `NULLIF(..., '')` makes both cases NULL. `org_id = NULL` is never true, so an unset org sees and writes nothing (fail closed). A test checks this on a reused pooled connection, not only on a fresh one.

Where the setting comes from:

- **Requests.** The auth middleware (API:2265, :2507) resolves the principal and sets a context variable `current_org`. `db.py` already runs a hook on every transaction begin (`_on_begin`, engine/boss_engine/db.py:1044, installed at :1104-1111; today it only applies background limits). It gains `SET LOCAL app.org_id = :org` from that context variable. `SET LOCAL` dies with the transaction, so a pooled connection never carries one request's org into the next.
- **Gaps the hook alone misses** (each fixed, then guarded by a test):
  - **Autocommit connections.** `_on_begin` returns early on autocommit connections (db.py:1053), and an autocommit statement has no transaction for `SET LOCAL` to live in. Autocommit callers to `org` tables either move into a transaction or use `set_config('app.org_id', :org, false)` around the statement and reset it after. A lint lists every autocommit use.
  - **Raw psycopg connections** opened outside the SQLAlchemy pool: the event-stream listener (S/event_stream.py), the identity change feed (ID/change_feed.py), the jobs long-poll listener (S/worker_longpoll.py), intake and the chat outbox. Listeners read only NOTIFY payloads and run as `boss_system`. Any query they make goes through the pool with an org set.
  - **Threads.** Context variables do not follow work into `threading.Thread` or a `ThreadPoolExecutor` (meeting seats, review seats, model fan-out) unless the work is submitted through `contextvars.copy_context().run`. A small `submit_with_context` helper replaces direct `submit` calls, and a lint over `ThreadPoolExecutor`/`Thread(` in S/ enforces it.
- **Jobs.** `jobs` gains `org_id`; the worker sets `current_org` from the claimed job before it executes it. Calls from the worker back into the API carry the job's lease token, which already names the job and so the org.
- **Run tokens and MCP.** The `boss_org` claim sets `current_org`.
- **Scheduled sweeps** iterate orgs and run each org's pass with that org set (§3.4).

The application checks in `permit` (authz.py:639) stay. RLS is the second wall: if a query forgets its filter, the database returns nothing from another org instead of leaking it.

### 3.4 Work that legitimately spans orgs

A short, enumerated list runs as `boss_system` with `app.cross_org = 'on'`, each call site named in a test so the list cannot grow silently:

- the job claim query (S/jobs.py:651-725), which picks the next job of any org and then switches to that job's org;
- the event and NOTIFY hub (S/event_stream.py), which already authorises each event per subscriber;
- retention and partition maintenance (S/ledger_retention.py, S/telemetry_retention.py, S/activity_retention.py);
- host admission and the capacity steward (S/admission.py, S/capacity_steward.py), which count capacity across the install;
- install health, backups and the system doctor's install checks;
- the super-admin break-glass session (§4.5).

Everything else, including Shepherd, schedules and the system doctor's project checks, runs once per org with that org set.

### 3.5 Things that are not tables

| Item | Separation |
|---|---|
| Files on disk (workspaces, previews, artifacts, transcripts) | path prefix `<root>/<org_id>/<project_id>/...`; the sandbox mounts only its own run's directory |
| NOTIFY payloads and SSE | payloads carry `org_id`; the hub drops events for other orgs before the existing per-event check |
| In-process caches | every cache key includes `org_id` (enforced by a lint over cache decorators) |
| Metrics and logs | `org` label on BOSS metrics; the activity log is an `org` table |
| Knowledge graph and vector data | `org` tables like the rest; embeddings never shared |
| Redis agent bus streams | stream names prefixed by org |

### 3.6 Fair use between orgs

Separation is also about one org not starving another. Admission (S/admission.py:645) gains a per-org share: an org may hold at most `max(1, slots × org_weight)` heavy slots while another org is waiting. Budgets are per org already (§5.2).


### 3.7 Holes that row-level security does not close by itself

| Hole | Evidence | Fix |
|---|---|---|
| **Views run as their owner**, so they bypass the RLS of the tables under them: `app_alert_rule_changes` (schema :5601), `agent_decisions` (:11179), `run_ledger` (:12511), `inbox_items` (:14409), `counted_health_samples` (:16741) | schema | `CREATE VIEW ... WITH (security_invoker = true)` (Postgres 15+), so the caller's policies apply. A schema test fails on any view without it. |
| **SECURITY DEFINER functions** run as their owner: the three audit functions owned by `boss_audit_owner` (schema :8980, :9041, :9067) | schema | Review each one so it takes the org from `app.org_id`, never from an argument the caller controls, and refuses a chain append for another org. A test calls each one with a mismatched org. |
| **Direct partition queries** skip the parent's policies (`run_events_default`, monthly partitions of `run_events` and `events`) | `run_events_ensure_partitions` (schema :12178) | `run_events_ensure_partitions` creates every partition with ENABLE/FORCE RLS and the same policy. The app role gets no grant on partitions directly. A test queries each partition as `boss_app`. |
| **New tables forget RLS** | | `ALTER DEFAULT PRIVILEGES` for `boss_app`, plus the classification test (§3.1). An `org` table without a policy fails CI. |
| **Vector search (pgvector ANN)**: an RLS filter applied after an approximate index scan returns fewer than *k* results, so recall drops silently for small orgs | knowledge embeddings | Partition or index embeddings by `org_id`, or use filtered/iterative index scans, and always include `org_id` in the query. A recall test runs with a large and a small org side by side. |
| **Apache AGE graph tables** (knowledge graph): label tables are created by AGE, not by our schema | S/knowledge/ | Every label table gets the `org_id` property column and the policy when AGE creates it, through a hook in our graph-create path. Graph queries always bind the org. Covered by the matrix. |
| **Shared agent CLI homes.** `~/.claude`, `~/.codex` and their `projects/` transcripts and login state live on one shared volume (scripts/install/community-compose.yml:758-797) and are read by S/live_activity.py:25 | | Per-org CLI homes (`<cli_home_root>/<org_id>/`), mounted per run. Transcripts reach the console only through run streams (ONE_RUN_ENGINE.md §3.12), never by reading the shared directory. Subscription logins are per org (operator decision, §5.5). **This must land before a second org is created.** |
| **Hook tokens** (ONE_RUN_ENGINE.md §3.4) are looked up install-wide on a public route | | Tokens are unique per project and stored hashed. The public route answers the same way (202, same timing) for an unknown token, another org's token and an expired token, so it reveals nothing. |


### 3.8 Settings: Community, off until enabled

Everything here is Community. Two settings control it:

| Setting | Default | On | Off | Requires |
|---|---|---|---|---|
| `BOSS_DB_ROW_SECURITY` | `shadow` in the release that adds it, then `enforce` | `enforce`: RLS policies apply to `boss_app`. `shadow`: policies are created, and a missing `app.org_id` is logged, not refused. | not offered once `BOSS_MULTI_ORG` is on | the `boss_app` role and the separate migrate step (§8 step 4) |
| `BOSS_MULTI_ORG` (also shown in Govern › Organisations, stored in `system_state`) | **off** | The install administrator can create, suspend and delete organisations. Members see an org switcher. Sign-in resolves the org (§4.1). | Exactly one org, as today. Turning it off is refused while more than one active org exists. | `BOSS_DB_ROW_SECURITY=enforce`; per-org CLI homes (§5.5); the isolation matrix green for the running version. The console checks these and names any that are missing before it lets the setting turn on. |

Turning `BOSS_MULTI_ORG` on changes nothing for existing users until a second org is created.
---

## 4. Identity

### 4.1 Finding the org at sign-in

`default_org_id` is replaced by `resolve_org(request)`:

1. the org's sign-in URL, `/{org_slug}/sign-in` (the slug already exists for BOSS's OIDC provider);
2. otherwise the email's domain, if exactly one org has verified that domain;
3. otherwise, on a single-org install, the only org (so today's installs keep their sign-in page);
4. otherwise, after the login, the account's memberships decide: one membership means that org; several mean the org last used, with the switcher one click away.

Tools and services that fall back to `settings.default_org_id` (tools/registry.py:675, tools/builtin.py:196) read `current_org` instead and refuse when it is unset.

### 4.2 One login, a membership in each org

**Decision (operator, 2026-11-29): one login with memberships per organisation.**

- **Login (install level).** A new `identity_accounts` table holds what proves who a person is: email (unique across the install, as today), password hash, passkeys (`identity_webauthn_credentials`, schema :8291), TOTP (:8284) and SSO or social links (`identity_user_identities`). These move from the per-principal rows to the account.
- **Membership (org level).** Today's `identity_principals` (kind `user`) plus `identity_users` become the membership: one principal per (account, org), with that org's roles, groups, project access, status and MFA requirement. `identity_users` gains `account_id`; `UNIQUE (account_id, org_id)`.
- **A session acts in one org.** The session row holds the account and the **active principal**. Every request, token and database transaction uses the active principal's org (`app.org_id`), so RLS and `permit` see a single org.
  - Switching org in the console rotates the session cookie, re-checks the target org's sign-in policy and writes a `session.org_switched` event into both orgs' audit chains.
  - Sign-in policy means: if that org requires SSO, the session must have signed in through that org's IdP; if that org requires MFA, the session must have done MFA.
- **Everything that acts without a person stays in one org:** API keys, service accounts, agent passports, run tokens (`boss_org`) and SCIM tokens. A token minted in org A is refused in org B even if the same person is a member of both.
- **SCIM** provisions and deprovisions memberships in its own org only. Removing the last membership disables the account unless it is an install administrator.
- **Visibility.** An org's admins see their members, not the person's other memberships.

This keeps the rule "a credential from org A can do nothing in org B" true, while a person who works for two organisations signs in once.

### 4.3 SSO and SCIM per org

- OIDC: providers are already per org; the callback carries the org slug in the `state`, verified on return.
- SAML: one ACS per org, `/saml/v2/{org_slug}/acs`, with the org's own SP entity id and certificate; the install-wide `/saml/v2/acs` (ID/sso_saml.py:74-75) stays as an alias for the first org on upgrade.
- "Require SSO for a domain": the query at signin.py:426-428 and :654 gains `AND org_id = :org`; and a domain can be *claimed* (verified by DNS TXT) by only one org, so no org can force SSO on another org's domain.
- SCIM: already scoped by the token's principal (ID/scim.py:154); SCIM tokens become `org` rows like every credential.

### 4.4 Org admins

The existing org roles apply unchanged inside an org ("Owner", `users.is_owner`; roles at ID/roles.py:24). An org admin manages that org's members, SSO, SCIM, budgets, agents, hosts and audit export, and nothing outside it.

### 4.5 Cross-org super-admin

Install operators are `identity_instance_admins` (ID/instance_admin.py:1-20). They manage orgs (create, suspend, delete, quotas) without seeing org data. To look inside an org they open a **break-glass session**:

- names the org, a reason and a duration (default 1 hour, maximum 8);
- is read-only unless the org's owner approved write access through a decision;
- shows a banner to the super-admin and an entry on the org's audit page while it is open;
- every action is written to **the target org's** hash chain (ID/audit.py) and to an install-level chain, with the session id.

A super-admin session sets `app.org_id` to the target org; it never uses `app.cross_org`.

---

## 5. Secrets, budgets and audit

### 5.1 Secrets

- **Key hierarchy:** install master key (file or external KMS, per the epic's "run data encrypted at rest with a customer-managed key" ticket) → one **org KEK** per org (`identity_vault_keks` gains `org_id`) → per-row data keys, as today (ID/vault.py:12). Deleting an org destroys its KEK, which makes its remaining ciphertext unreadable (crypto-shredding).
- **AAD includes `org_id`** for every vault item (vault.py:91-97), so a ciphertext copied into another org's row fails to decrypt.
- **Secret backends per org.** Each org can point at its own backend (Infisical project, Vault path) through `secret_backends` configuration rows that become `org` rows; the database backend's `__boss_master_key__` entry (S/secret_backends.py:836) becomes install-only.
- Secret access log (S/secret_access_log.py) and redaction unchanged, now per org.

### 5.2 Budgets

- The `org` scope of scoped budgets (S/scoped_budgets.py:59) becomes the org's hard monthly cap, set by the super-admin (quota) and lowered, never raised, by the org admin.
- Project month caps (S/spend_limits.py) stay inside it.
- Model subscriptions and provider keys (`subscription_pools` already has `org_id`, schema :13927) are per org; an org never spends another org's subscription.
- The old `budget_policies` (:2461) gains `org_id` with the rest.

### 5.3 Audit

- Already one chain per org. `tool_call_audit` and the KG audit gain `org_id`; governance events stay in the org chain.
- SIEM forwarding per org (exists, ID/siem_forward.py:49).
- Audit export per org; super-admin actions appear in it (§4.5).


### 5.4 Org deletion, backups, residency and logs

- **Deletion is row deletion plus key destruction, not only crypto-shredding.** Crypto-shredding the org KEK covers vault ciphertext only. Run data, transcripts, events and embeddings are plaintext rows and files. Deleting an org therefore:
  1. suspends it;
  2. destroys its KEK;
  3. deletes its rows table by table (batched, through the classification);
  4. deletes its files (`<root>/<org_id>/`) and its object-store prefix;
  5. writes a deletion receipt into the install chain.
- **Backups.** Install backups contain every org. The design adds a **per-org export and restore** (extending S/portability.py from settings to full data). Backups are retained for a fixed window, documented so that "deleted" is honest: an org's rows remain in install backups until those backups expire. An org that needs its own backup schedule gets one through the per-org export.
- **Residency.** One install is one location. An org that needs data in another region gets its own install (§7, federation).
- **Logs.** The activity log and audit export are per org. Container logs and metrics are install-level and readable only by instance admins. They carry `org_id` labels and never payloads.


### 5.5 CLI subscription logins are per org

Decision (operator, 2026-11-29): a Claude or Codex subscription login is never shared between orgs. How:

- **Where a login lives.** Each login gets its own CLI home, `<cli_home_root>/<org_id>/<login_id>/` (`~/.claude`, `~/.codex` and their `projects/` inside it). The directory is created and owned by BOSS and is never mounted for another org's run. Today all builds share one home on the shared volume (scripts/install/community-compose.yml:758-797).
- **Who signs in.** An org admin adds a login in that org's Govern › Models through the existing device sign-in flow (S/subscription_sign_in.py). The login is recorded in that org's `subscription_pools` row (`org_id` already exists, schema :13927), and its token refresh runs for that home only.
- **Which run uses it.** A build in org A mounts only org A's home for the login the router picked. The subscription lane in the install-wide model slots (S/model_call_slots.py, #392) is keyed by login, for example `anthropic:subscription:<login_id>`. One org's usage limit or 429 therefore never backs off another org's calls.
- **Transcripts** reach the console only through run streams (ONE_RUN_ENGINE.md §3.12). Nothing reads another org's home.
- An org with no login of its own uses API keys (its own SecretRefs) or has no subscription engine. It never falls back to another org's login.
---

## 6. Agents and hosts

- **Agents** (roles, project agents, kit, skills, MCP servers) are project rows, so they are separated by their project's org. An org-level catalogue (agents and skills an org admin publishes to all its projects) is an `org` table. Shipped defaults are `shared_catalogue`.
- **Deployment hosts** (`deployment_hosts`, project-scoped) and **agent hosts** (`agent_hosts`, already org-scoped) are never shared between orgs by default. A host enrolled by org A refuses work tagged with org B: the run plane's claim filters on `agent_replicas.org_id` (S/run_plane.py:309-342) and host enrolment certificates name the org.
- **Certificate authorities:** the install root (`fleet_ca`, `agent_ca`) stays install-level and signs one **intermediate per org**; a host certificate chains to its org's intermediate, so a host from org A cannot authenticate as org B's.
- **Shared build machines are allowed** (operator decision). The BOSS host's sandbox and microVMs, and any build host the install administrator enrols as shared, run work for several orgs. **Spend and capacity are tracked per org**: model spend by org in the ledger and budgets (§5.2), and heavy slots held per org in admission (§3.6, shown in Govern). It is shared compute but not shared data: workspaces are per org on disk (§3.5), the egress fence is per run, and the per-org share in admission (§3.6) limits starvation. An org that needs dedicated compute enrols its own hosts.

---

## 7. Alternatives considered

| Option | Why not |
|---|---|
| **Schema per org** | 640 tables per org; the schema is applied at every boot (db/schema.sql is generated and run as one file), so N orgs means N applications and N times the boot time; `search_path` mistakes on a pooled connection are a leak just as a missing `WHERE` is; cross-org work (job claim, retention, admission) would need a union over N schemas; partition maintenance per schema. Isolation is not stronger in practice than forced RLS with a non-owner role. |
| **Database per org** | Strongest isolation, but N Postgres databases per install, N connection pools per API process (the memory budget on a 16 GB laptop does not allow it), and the job queue cannot span them. Offered instead as "one install per org" for customers who need it: that already works today. |
| **Application checks only (no RLS)** | That is today. It depends on every one of thousands of queries being correct forever. The matrix test catches routes, not every query inside a route. |
| **A separate login per org** (one principal and one set of passkeys per org) | Simplest boundary, but a person in two orgs signs in twice and manages two sets of passkeys. Not chosen: the operator chose one login with memberships (§4.2). A session acting in one active org at a time keeps the boundary. |
| **Multi-install federation** (one BOSS per org, a console that lists them) | Hard separation for free, but no shared capacity, no super-admin, and N upgrades. Kept as the recommendation for regulated customers. |

---

## 8. Migration of single-org installs, in small steps

Each step ships alone and changes nothing for a single-org install's users.

1. **Classification and test.** `db/tenancy.yaml` plus a schema test that every table is classified. No runtime change.
2. **Add `org_id`** to every `org` table, nullable, with the fill-from-project trigger; backfill in batches of 10,000 rows from a background job, idempotent and resumable; then `NOT NULL`. On a one-org install every row gets the same org.
3. **Set `app.org_id` everywhere** (middleware, job claim, run tokens, sweeps) and log, but do not enforce: a shadow check in test runs asserts every transaction that touches an `org` table has it set.
4. **Roles and a separate migrate step.** Today the API applies the schema at boot (`ensure_schema`, engine/boss_engine/db.py:642-705), so it must hold owner credentials, and owner credentials bypass RLS. Schema application moves into a separate `migrate` one-shot container (the same one the HA design runs as a Helm hook, HA_CONTROL_PLANE.md §4.1). It is the only holder of `BOSS_OWNER_DATABASE_URL`. The installer and upgrade create `boss_app` and `boss_system` with default privileges, and API, worker, MCP and KG switch to `boss_app`. Rollback is switching the URL back.
5. **RLS on, table group by table group** (identity, then jobs and runs, then the rest), each behind the upgrade's verification and the isolation matrix.
6. **Identity changes:** `identity_accounts` created from today's `identity_users` (one account per existing user; nothing changes for them); `resolve_org` and the active-org session; per-org SAML ACS (old path kept as an alias); the "Require SSO" org filter; domain claims.
7. **Secrets:** per-org KEK and AAD with `org_id`; existing items are re-wrapped under the one org's KEK by a background job (data keys re-wrapped, data not re-encrypted).
8. **`BOSS_MULTI_ORG` becomes available** (default off, §3.8). Only when the install administrator turns it on can organisations be created, by the install administrator only. Until then an install has exactly one org, as today.

An upgraded single-org install ends with the same org id (`org_boss` or whatever it was created with, config.py:806, bootstrap.py:596-607), the same sign-in URL, the same users and the same data.

---

## 9. Isolation matrix test (generated)

The ticket's acceptance: *a user, agent or token in org A cannot read or act on anything in org B through any API, MCP tool or console page.* Four layers, all generated from the code so nothing new can slip past:

1. **Every route.** Extend apps/api/tests/identity_matrix.py, which already enumerates every route through `identity_guard.route_inventory` (apps/api/app/identity_guard.py:669; 2,466 operations in tests/identity/matrix.yaml), and the existing cross-org test (`test_r3_another_orgs_object_is_404`, apps/api/tests/test_identity_authz_matrix.py:100). Two orgs are populated by one fixture factory with one object of every kind. For every operation × every principal kind (person per role, **a person who is a member of both orgs but whose active org is A**, service account, API key, agent run token, SCIM token, super-admin without break-glass), an org-A caller on an org-B object gets 404 and **no row changes in org B** (row counts and an `updated_at` checksum per table before and after).
2. **Every MCP tool.** The MCP/API parity matrix (docs/community/mcp-api-capability-matrix.json, generated by scripts/audit_mcp_api_parity.py) maps each tool to its routes; the test calls each tool with an org-A token and org-B ids.
3. **Every table, view, partition and function, at the database.** As `boss_app` with `app.org_id = A`: `SELECT` from each `org` table, each view and each partition returns no org-B rows; each SECURITY DEFINER function refuses org B; an `INSERT`/`UPDATE` naming org B is refused; with `app.org_id` unset nothing is visible. A schema test fails if any `org` table lacks `FORCE ROW LEVEL SECURITY` or the policy.
4. **Console pages.** A generated list of console routes (apps/web/app) is crawled as an org-A user with org-B ids in the URL; every page shows "not found" and the network log shows no org-B data.

Plus the non-table items: an org-A SSE subscriber receives no org-B event; workspace paths of org B are not mountable by an org-A run; an org-A host certificate is refused for an org-B run.

The matrix runs in CI on every change to routes, tools or schema, and in the release gate.

---

## 10. Risks

| Risk | Mitigation |
|---|---|
| A missed `app.org_id` makes a feature show nothing after RLS is on | Shadow phase (step 3) finds every path first; fail-closed is the safe failure. |
| RLS cost on hot queries | Single-column equality policies with `(org_id, ...)` indexes on large tables; measure the latency budget script before and after each group. |
| Backfill locks on big tables | Batched updates from a background job, no long transactions (the 300 s idle-in-transaction limit applies). |
| Cross-org list grows quietly | Each `boss_system` call site is named in a test. |
| Super-admin misuse | Break-glass only, read-only by default, visible to the org, in its chain. |
| A shared BOSS host leaks through the filesystem or a process | Per-org paths, per-run mounts, the egress fence; dedicated hosts for orgs that need them. |
| Identity regression for today's users | Single-org fallback in `resolve_org`; old SAML path kept as an alias; walk every sign-in path in a browser before release. |

---

## 11. Operator decisions (2026-11-29)

1. **People in several orgs:** one login with memberships per organisation (§4.2).
2. **Shared compute:** organisations may share the build machines, with spend and capacity tracked per org (§3.6, §6).
3. **Who creates orgs:** only the install administrator (§4.5).
4. **Super-admin write access:** only with the org owner's approval per break-glass session (recommendation accepted).
5. **Sharing between orgs:** through export and import bundles (S/portability.py) only (recommendation accepted).
6. **Edition:** everything is Community. Multi-org is controlled by `BOSS_MULTI_ORG`, off until the install administrator enables it (§3.8).
7. **Deletion, backup and restore:** per-org guarantees as designed in §5.4.
8. **CLI subscription logins:** per org, never shared (§5.5).
