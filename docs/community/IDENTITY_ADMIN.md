# Identity administration

This guide is for the Owners and Admins of a BOSS install. It covers the security audit log, identity posture, the identity policy, the move from shadow mode to enforcement, and the commands you run from the host shell. To upgrade an install that still uses the shared password, start with [Upgrade to named accounts](IDENTITY_UPGRADE.md).

## The security audit log

Every security-relevant change is recorded in the security audit log: sign-ins and failed sign-ins, sessions, MFA and passkeys, invitations, role and group changes, API keys, SSO and SCIM, agent delegations and tokens, policy changes, the claim, legacy credential use, and authorization denials.

Each event records who acted (the person, service account or agent, and the person an agent acted for), how they were authenticated, the IP address and user agent, what was changed, and the outcome. Nothing in the log is a secret (see [What is never logged](#what-is-never-logged)).

The log has three guarantees:

- **It is written with the change.** An event is written in the same database transaction as the change it describes. If the event cannot be written, the change does not happen.
- **It is append-only.** The database refuses to update or delete an event. The only deletion is the audited prune described below.
- **It is hash-chained.** Each event holds the SHA-256 of the previous one. A changed, removed or reordered event breaks the chain at that point, and verification names the first broken event.

There is no API that writes an event. Events come only from the code paths that make the change.

### Read, verify and export

In the console, open **Identity › Audit**. You can search free text (event, what it touched, a person's name, a grant, a token or a request id) and filter by person (an agent's events also show under the person it acted for), kind of actor, event type (`auth.*` matches a group), outcome, delegation and time.

Every API response carries an `X-Request-Id` header, and every event the request caused records the same id. Quote it when you report a problem, and search for it here.

| Action | Console | API | Who |
| --- | --- | --- | --- |
| Read the log | Identity › Audit | `GET /v1/identity/audit` | Owner, Admin, Auditor |
| Verify the chain | **Verify chain** | `POST /v1/identity/audit/verify` | Owner, Admin, Auditor (step-up) |
| Export | **Export** | `POST /v1/identity/audit/export` | Owner, Admin, Auditor (step-up) |
| Prune old events | **Prune** | `POST /v1/identity/audit/prune` | Owner (step-up) |

Verification and export are themselves recorded (`audit.verified`, `audit.exported`).

An export is a JSON bundle with every event in the range, oldest first, the result of verification, and the head of the chain (its last sequence number and hash). The bundle describes the hash, so you can re-verify it offline:

```text
hash = SHA-256(prev_hash || canonical_json(event))
canonical_json: the hashed fields, sorted keys, no whitespace, UTF-8, time as ISO-8601 UTC
```

Once a day, BOSS also writes the chain head into the activity log as an **anchor**. A chain cut short after an anchor no longer matches it.

### Retention and pruning

Events are kept for 400 days by default (`BOSS_IDENTITY_AUDIT_RETENTION_DAYS`, at least 30). Once a day BOSS prunes older events by itself, recorded as **BOSS** in the log. An Owner can prune sooner (**Prune** in Identity › Audit, step-up, or `boss identity audit prune --older-than-days N`), but never anything younger than 30 days.

A prune first writes an `audit.checkpoint` event holding the hash of the pruned range, then deletes the range in the same transaction, so the chain still verifies. A prune never deletes the record of the claim (`bootstrap.claimed`), the protection that stops the last Owner from being removed depends on it, or an earlier checkpoint.

### What is never logged

BOSS never writes these to its logs, error reports, HTTP access logs or the audit log:

- passwords, including one typed into the email field;
- authenticator codes and secrets, and recovery codes;
- session tokens, API keys (not even a prefix), run tokens and egress credentials;
- provider access and refresh tokens, OAuth codes and PKCE verifiers;
- SAML assertions and ID tokens;
- the vault master key and data keys.

One redaction filter enforces this. It is installed at the logging root of every BOSS process and removes credential headers (`Authorization`, `Cookie`, `X-Boss-CSRF`), every field named like a credential, every value shaped like a BOSS key or a JWT, the credential parameters of OAuth and SSO callback URLs, and the configured keys and passwords themselves. A failed sign-in for an unknown account stores the identifier only as an HMAC.

## The identity epoch

Any identity change (a person, a role, a binding, a group, a key, a grant, the policy) moves one number, the identity epoch, in the same transaction. The console reads it from `GET /v1/identity/me` (or `GET /v1/identity/epoch`) when it regains focus and every 30 seconds, and refreshes what you may do when it moves. `GET /v1/identity/epoch/stream` pushes it as server-sent events the moment a change commits.

## Posture

**Identity › Overview** shows the posture checks, each with a status and a link to its fix (`GET /v1/identity/posture`, or `boss identity posture`):

| Check | Red or amber when |
| --- | --- |
| MFA coverage | An Owner, Admin or Auditor has no passkey or authenticator app. |
| Stale API keys | A key has gone unused for 30 days or expires within 14. |
| Risky delegations | A delegation has no expiry or has been idle for 30 days. |
| Legacy credentials | The shared password, the shared API key, env API keys, classic GitHub tokens or the network bridge are still in use. Each shows its use count, last use and days left. |
| Orphans | A service account has no active owner, or an agent has no sponsor. |
| Audit chain | The chain was not verified in the last two days, or verification failed. |
| Public address | BOSS has no public address, so it sends no emailed links and offers no passkeys or SSO. |
| GitHub | Builds have no safe way to reach GitHub (see [GitHub for builds](#github-for-builds)). |

Legacy credentials are also listed on their own, with their cutoffs (`GET /v1/identity/legacy`).

## The identity policy

**Identity › Sign-in & SSO** edits the policy (`GET` and `PUT /v1/identity/policy`; changing it needs an Owner and step-up). Every change is recorded as `policy.changed` with the old and new values.

| Key | Default | Meaning |
| --- | --- | --- |
| `mfa_required_roles` | owner, admin, auditor | Roles whose holders must enrol MFA. |
| `session_idle_minutes` / `session_absolute_hours` | 720 / 168 | Session lifetimes. |
| `step_up_minutes` | 10 | How long a step-up stays fresh for critical and identity-administration actions. |
| `step_up_routine_minutes` | 720 | How long it stays fresh for routine work (merge, approve, letting your own agents act for you, editing a project, workflow or agent). Never shorter than `step_up_minutes`. |
| `password_min_length` | 12 | |
| `email_magic_link` / `email_code` | on | Email sign-in, effective only with SMTP. |
| `signup_enabled` / `signup_domains` | off / none | Self sign-up and its domain allow-list. |
| `public_origin` | unset | The console origin bound at claim (HTTPS only). |
| `key_default_days` / `key_max_days` | 90 / 365 | API key expiry. Owners get a reminder 14 and 3 days before a key expires (a banner, and an email with SMTP). |
| `key_auto_revoke_unused_days` | off | Revoke keys not used for this many days (counted from the last use, or from creation). Audited; the key's owner is emailed. |
| `delegation_default_days` / `delegation_max_days` | 30 / 90 | How long an agent may act for someone. |
| `legacy_cutoff_days` | 30 | Days after the claim at which the shared credentials stop working (0–30). It can only shorten the window; an Owner extends it once, by at most 30 days, per credential. |
| `network_bridge_enabled` | on | Off ends the network bridge at the claim. |
| `single_operator_waiver` | automatic | One-person approvals: on, one approver decides a tier-3 (production) card; off, it needs two different people. Automatic is on exactly while the org has one active person. See [one-person approvals](#one-person-approvals-for-pilots). |

A value outside its range, or a key that does not exist, is refused with `422`. A save applies only the fields that changed, so an automatic setting stays automatic. Two fields are not switches: `smtp` reports whether email is configured, and `network_mode` can only be turned **off** (Require sign-in); network trust is never turned back on (`409`). `github_require_user_repo_access` is automatic until an Owner sets it (on exactly when more than one person is active); setting it to `null` makes it automatic again.

### One-person approvals, for pilots

A tier-3 decision (production: a deploy, a merge or anything else BOSS marks tier 3) normally needs **two different people** to approve it. The first approval is recorded and the card stays pending until a second person approves. A pilot run by one or two people cannot always find a second person, and approving the same card twice from two accounts proves nothing.

**Identity › Seats** has the switch: **One person approves every tier** turns it on, **Require two people** turns it off again. It sets the policy key `single_operator_waiver` (`PUT /v1/identity/policy {"single_operator_waiver": true}` does the same). Changing it needs the `security_policy:manage` permission (an Owner), and every change is recorded in the security audit log as `policy.changed` with the old and new value.

- **On:** one approver decides every tier, tier 3 included. Production still asks: the card waits for that one person.
- **Off:** tier 3 needs two different people again.
- **Not set (automatic):** on exactly while the org has one active person, off as soon as a second person is active. Setting it to `null` makes it automatic again.

Use it for a pilot or a design-partner trial with few people. Turn it off (or leave it automatic) before more people join, so production changes go back to two people.

## From shadow mode to enforcement

Authorization is **enforced** by default. During an upgrade you can opt into **shadow mode** (`BOSS_AUTHZ_MODE=shadow`): every request is evaluated, and what would be refused is recorded but allowed. You then switch on enforcement one group of routes (a *router*) at a time, as each one shows it refuses nothing it should allow. While anything is not enforced, the *Access control* check in identity posture is red.

| Setting | Values | Effect |
| --- | --- | --- |
| `BOSS_AUTHZ_MODE` | `off`, `shadow`, `enforce` (default) | The mode for every router. |
| `BOSS_AUTHZ_ROUTER_MODES` | for example `setup=enforce,github=enforce` | Per-router overrides during the rollout. |
| `BOSS_AUTHZ_COVERAGE` | `warn`, `fail` | `fail` stops the API from starting while any route lacks a declared permission. It is the default under `enforce`. |

The identity routes themselves are always enforced, whatever the mode, unless the mode is `off`.

**The shadow report** (Identity › Overview, `GET /v1/identity/shadow-report`, or `shadow-report` from the shell) lists every router with:

- its current mode, its number of operations and any undeclared ones;
- what would have been refused in the last 7 days, by reason and by kind of caller, with the top routes;
- whether it is **ready to enforce**, and if not, why not.

A router is ready when all its routes are declared, shadow mode has run for 7 days, and every would-refusal in those 7 days is explained. To explain one, an Owner records why refusing it is correct, for example *"anonymous probes are meant to be refused"*. Explanations are audited (`POST /v1/identity/shadow-report/explain`).

The report ends with the exact `BOSS_AUTHZ_ROUTER_MODES` value that enforces every ready router. Set it in `.env` and restart the API. When every router is enforced, set `BOSS_AUTHZ_MODE=enforce` instead. Every change of mode is recorded as `authz.mode_changed`.

To step back, move a router to `shadow` in `BOSS_AUTHZ_ROUTER_MODES`, or set `BOSS_AUTHZ_MODE=off` for all of them.

Shadow refusals are counted, not logged one by one. The audit log gets one `authz.shadow_deny` event per new route, reason and kind of caller each day.

## GitHub for builds

Under `BOSS_AUTHZ_MODE=enforce` a build's sandbox holds no GitHub credential: boss-egress adds one to each git and API request and applies every rule (the run's branch only, no merges, no admin endpoints). **Setup › GitHub access** says which credential that is and sets it up. Posture check `github` shows the same answer.

| Way | What egress uses | How to set it up |
| --- | --- | --- |
| **GitHub App** (recommended) | A token per build, for that build's repositories and permissions only, revoked when the build ends. | **Create GitHub App**: BOSS posts an App manifest (contents and pull requests write; checks, statuses, metadata, issues and actions read; never administration or workflows). GitHub sends you back; the App's private key and client secret go into the vault. Then **Install on GitHub** and pick the repositories, or **Pick installation**. In **Repository**, **Use the GitHub App** lists the repositories it can reach; no token is pasted. |
| **As me** | The person's own GitHub connection (My account › Agents for me), only for runs whose grant says "act as me on GitHub". | Each person connects their own account. |
| **Fine-grained token** (less safe) | The token, from the vault, only for the repositories it was given. It is long-lived and acts as whoever made it. | Paste it in **Repository**; it is kept as the org's connection for the repositories you pick. |

**Moving `BOSS_GITHUB_TOKEN`.** An install that still sets `BOSS_GITHUB_TOKEN` shows **Move it into the vault** (API: `POST /v1/identity/github/token/migrate-env`). The token becomes the org's connection for the bound repositories; under enforce, the API and worker stop reading the variable at once and at every later start. Remove it from `.env` when convenient.

BOSS's own GitHub writes for a build (opening its pull request) use an App token for that one repository, bound to the build and revoked when it ends; outside a build such a token is revoked after 10 minutes.

## Host credentials: what a reference may name, and where it may be sent

A **host credential** is a credential the whole install holds rather than one project:

- a provider key or token in the API's environment (`OPENAI_API_KEY`, `BOSS_GITHUB_TOKEN`, `DIGITALOCEAN_TOKEN`, `BOSS_AWS_*` …);
- a secret reference scoped to the organisation or a workspace, which every project there can use;
- the organisation's GitHub connection: its GitHub App tokens and its fine-grained token.

A key or token a person stores for **their own project's** integration is not a host credential. It goes to the URL they chose for that integration.

### Which environment variables a reference may name

An `env:` reference (and a tracker's `credential_ref: env:NAME` or `secret:NAME`) may name only:

- the provider credentials BOSS knows: the model keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`, `MISTRAL_API_KEY`), the trackers' tokens (`PLANE_API_KEY`, `JIRA_API_TOKEN`, `LINEAR_API_KEY`, `AZURE_DEVOPS_PAT`, `ASANA_ACCESS_TOKEN`), GitHub's (`BOSS_GITHUB_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`, any `*_GITHUB_TOKEN`), and the cloud ones (`DIGITALOCEAN_TOKEN`, `CLOUDFLARE_API_TOKEN`, and the `BOSS_AWS_`, `BOSS_AZURE_`, `BOSS_GCP_`, `BOSS_DIGITALOCEAN_`, `BOSS_CLOUDFLARE_`, `BOSS_OVH_`, `BOSS_SUPABASE_`, `BOSS_HETZNER_`, `BOSS_LINODE_`, `BOSS_VULTR_` and `BOSS_SSH_` families);
- names the operator adds in **`BOSS_SECRET_REF_ENV_ALLOW`** on the API and worker: comma-separated, with `PREFIX*` for a family.

```bash
BOSS_SECRET_REF_ENV_ALLOW=ACME_SENTRY_TOKEN,ACME_INTERNAL_*
```

It can never name one of BOSS's own secrets, whatever the allowlist says: the database URL and password, the master key, BOSS's API keys, the session, CSRF and egress secrets, and the vault tokens. A `local_runner` (file) reference can never read under `/proc`, `/sys`, `/dev` or `/etc`, BOSS's identity directory, a `.env` file or the master-key file. Only the operator, on the host, can change the allowlist.

**Who may name one.** These all need `integration:manage` **for the organisation** (an Owner or an org Admin): creating an `env:` reference, creating a reference scoped to the organisation or a workspace, and changing the provider or metadata of such a reference. A project Admin gets `403` and stores a secret for the project instead.

### Where a host credential may be sent

A host credential is sent only to its own provider, over HTTPS:

| Provider | Endpoints |
| --- | --- |
| GitHub | `api.github.com`, `github.com`, `uploads.github.com`, `codeload.github.com`, `api.githubcopilot.com` (GitHub's MCP server) |
| OpenAI, Anthropic, OpenRouter, Groq, DeepSeek, xAI, Mistral | `api.openai.com`, `api.anthropic.com`, `openrouter.ai`, `api.groq.com`, `api.deepseek.com`, `api.x.ai`, `api.mistral.ai` |
| Google (Gemini) | `generativelanguage.googleapis.com` |
| Plane, Jira, Linear, Azure DevOps, Asana | `api.plane.so`, `app.plane.so`; `*.atlassian.net`, `api.atlassian.com`, `mcp.atlassian.com`; `api.linear.app`, `mcp.linear.app`; `dev.azure.com`, `*.visualstudio.com`; `app.asana.com` |
| Clouds | DigitalOcean `api.digitalocean.com`, `inference.do-ai.run`; Cloudflare `api.cloudflare.com`; AWS `*.amazonaws.com`; Azure `management.azure.com`, `*.azure.com`, `*.windows.net`; GCP `*.googleapis.com`; and the API hosts of OVH, Supabase, Hetzner, Linode and Vultr |

It may also go to the endpoints the **operator** configured for that provider on the host. These are taken with whatever scheme the operator gave, so a self-hosted service on plain `http` inside your network works:

| Provider | Host settings that add an endpoint |
| --- | --- |
| GitHub | `BOSS_GITHUB_API_URL`, `BOSS_GITHUB_WEB_URL`, `BOSS_GITHUB_GIT_URL`, `GITHUB_API_URL` |
| OpenAI-compatible | `OPENAI_BASE_URL` (or `OPENAI_API_BASE`) |
| Anthropic, OpenRouter, Groq, DeepSeek, Gemini, xAI, Mistral | `ANTHROPIC_BASE_URL`, `OPENROUTER_BASE_URL`, `GROQ_BASE_URL`, `DEEPSEEK_BASE_URL`, `GEMINI_BASE_URL`, `XAI_BASE_URL`, `MISTRAL_BASE_URL` |
| Plane, Jira | `PLANE_BASE_URL` (or `PLANE_API_URL`, `PLANE_PROJECT_URL`), `JIRA_BASE_URL` |
| DigitalOcean inference | `BOSS_DO_INFERENCE_BASE_URL` |
| Any provider | **`BOSS_CREDENTIAL_HOSTS`** |

`BOSS_CREDENTIAL_HOSTS` lists extra hosts per provider, as `provider=host1|host2;provider2=host`. A `*.` prefix matches every subdomain. The provider names are the ones in the table above, in lower case (`github`, `openai`, `plane`, `jira`, `linear`, `aws` …). A variable you added in `BOSS_SECRET_REF_ENV_ALLOW` is its own provider, named after the variable in lower case.

```bash
BOSS_CREDENTIAL_HOSTS=github=ghe.example.com;linear=linear-proxy.corp.example;acme_sentry_token=sentry.corp.example
```

**A request that names both a token's variable and its URL** — a telemetry source's `bearer_env` (or `token_env`, `api_key_env`, `app_key_env`) with its `base_url`, a Kubernetes graph walk's `bearer_env` with its API server — is held to the same rule before anything is sent. BOSS's own secrets (`DATABASE_URL`, the master key, BOSS's API keys) are never sent. `DD_API_KEY`, `DD_APP_KEY` and `PAGERDUTY_TOKEN` go only to Datadog's and PagerDuty's own hosts. Any other variable goes only to a host listed here, under the connector's name or the variable's:

```bash
BOSS_CREDENTIAL_HOSTS=grafana=grafana.corp.example;prometheus=prometheus;kubernetes=k8s-api.corp.example;LOKI_TOKEN=loki.corp.example
```

**An org-scoped reference** can carry its own hosts. An Owner or org Admin sets `metadata.allowed_hosts` on it, for example `{"allowed_hosts": ["llm-gateway.example.com"]}`. Those hosts must be reached over HTTPS.

**BOSS's own sandbox service** (`BOSS_SANDBOX_AGENT_URL`, for microVM builds) receives a build's model key and git token in its request by design. Every host credential may go to that exact host and port.

**How it is enforced.** Every request the API, worker and egress send passes one check before a byte leaves. That covers urllib, `requests`, `boto3` and anything else built on `http.client`, and `httpx` (and so the OpenAI SDK). It also covers BOSS's identity fetcher, SMTP logins and the preview websocket proxy. The check looks for any host credential in the request's URL, headers or body (including a decoded `Basic` header). It refuses the request when the destination is not one of that credential's endpoints. If the same value is set in two variables (an OpenRouter key also set as `OPENAI_API_KEY`), it may go wherever either one allows. The trackers also check by name before they build a request.

A refusal sends nothing and is never retried. It names the credential and the host, never the value:

```text
The host credential OPENAI_API_KEY belongs to openai and is sent only to api.openai.com; refusing to
send it to llm.example.net. A custom URL needs a credential stored for that integration (a project
secret), or the operator lists the host in BOSS_CREDENTIAL_HOSTS.
```

A tracker test shows this as its connection error. A model turn shows it as the turn's reason, and the turn is not retried.

**Webhooks** never sign with a provider's credential. A webhook secret that names one (`env:BOSS_GITHUB_TOKEN`) is refused. Give each webhook a secret of its own.

### GitHub Enterprise

Point BOSS at your GitHub Enterprise Server on the host, then restart the API, worker and egress:

```bash
BOSS_GITHUB_API_URL=https://ghe.example.com/api/v3
BOSS_GITHUB_WEB_URL=https://ghe.example.com
BOSS_GITHUB_GIT_URL=https://ghe.example.com
```

These make `ghe.example.com` a GitHub endpoint for every GitHub credential: the org's App tokens, the org token, `BOSS_GITHUB_TOKEN` and a connection's `*_GITHUB_TOKEN`. Suppose a project's GitHub connection has your Enterprise host as its **API base URL** and uses one of those env tokens. It needs the same host set here, or in `BOSS_CREDENTIAL_HOSTS=github=ghe.example.com`. A token pasted for that one connection needs nothing.

### Self-hosted trackers

| Tracker | What to set on the host |
| --- | --- |
| Plane (self-hosted) | `PLANE_BASE_URL=https://plane.example.com` (or `http://…` inside your network), with `PLANE_API_KEY`. |
| Jira Server or Data Center | `JIRA_BASE_URL=https://jira.example.com`, with `JIRA_API_TOKEN`. Jira Cloud (`*.atlassian.net`) needs nothing. |
| Any other host | `BOSS_CREDENTIAL_HOSTS=plane=plane.internal` (or `jira=…`, `linear=…`). |

These settings matter only when the tracker uses the host's token: the tracker's own variable, or `credential_ref: env:…`. A token someone pastes for the tracker in the console, or a project secret, goes to the URL they gave and needs nothing on the host. A refused connection shows as **not connected**, and testing it gives the reason.

**Limits.** The check does not inspect programs that BOSS starts as separate processes: git, the Claude and Codex command-line agents, and a build's own code. Those programs get credentials only through egress and the filtered agent environment (below). The check also does not inspect streamed or compressed request bodies, or bodies over 4 MB; credentials travel in headers, and the trackers' by-name check applies whatever the body. Code in BOSS that writes to a socket itself (SMTP, the identity fetcher, the preview websocket proxy) runs the same check, and a test fails on any new socket writer or HTTP library that does not.

## Job sinks set up before rc6

An event subscription that queues a job is a *job sink* (`sink_kind: job`). It now needs the permission of the job kind it queues when it is set up, re-pointed or re-enabled. A job sink created before rc6 was never checked, so after the upgrade **it is held**:

- for each event it matches, the dispatch result marks it `held: true`, with the reason;
- the API logs `event_dispatch.job_sink_held`;
- no job is queued.

BOSS's own default subscriptions are not held.

To start one again, re-save it as someone who holds `integration:manage` and the kind's permission (for example an Admin of the project):

```bash
curl -X PATCH "$BOSS_URL/v1/event-subscriptions/<id>" \
  -H "Authorization: Bearer <your key>" -H "Content-Type: application/json" \
  -d '{"project_id": "<project>", "enabled": true}'
```

`GET /v1/event-subscriptions?project_id=<project>` lists the subscriptions. A sink whose kind BOSS does not know stays held. In shadow or off mode nothing is held.

## PRD approval under enforcement

A meeting's PRD is approved automatically only when `BOSS_MEETING_PRD_AUTO_APPROVE` says so. Left unset, it follows `BOSS_AUTHZ_MODE`: **off under `enforce`** (the default), and on under `shadow` or `off`. So on an enforced install, a drafted PRD waits for a person who may approve it before it becomes a build. An Owner who wants the panel's PRD to go straight to a build sets `BOSS_MEETING_PRD_AUTO_APPROVE=true` in `.env` and restarts the API and worker. An automatic approval is still written and resolved as `auto_approval` in the audit trail.

The same setting controls a direct-change delivery workflow's `spec_review` shortcut. With automatic approval enabled, a direct change without a PRD records that review as `not_applicable`. With the setting disabled, or if the runner cannot read it, the step retains manual review. A settings-read failure also records a warning in the API or worker log. Builds adopted from a meeting or approval decision keep their existing decision checks.

## Passing environment variables to a build's agent

A build's agent gets a filtered environment: anything shaped like a secret (`*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*API_KEY*` …) is removed, and a fixed list of names can never pass. To let an extra, non-secret variable through (a test harness's stub URL, a feature flag the agent's tools read), name it in `BOSS_AGENT_ENV_ALLOW`, comma-separated, on the API and worker:

```bash
BOSS_AGENT_ENV_ALLOW=BOSS_E2E_MODEL_STUB_URL,BOSS_E2E_FAKES_URL
```

It cannot reopen the never-pass list, and previews strip these names again. It is for test and integration environments; do not use it to hand a build a credential (connect the credential instead, so egress holds it).

## A passkey that stops working ("counter regressed")

A device-bound passkey whose signature counter goes backwards looks like a cloned key, so BOSS refuses it, flags it in the person's passkey list and records `passkey.counter_regressed`. A synced passkey (iCloud, Google, 1Password) is flagged but still accepted. Restoring a device from a backup, or a test harness that re-creates a virtual authenticator without its counter, causes the same thing.

**The person** signs in with another factor (password with their authenticator app, or a recovery code), opens **My account › Security**, removes the flagged passkey and adds it again.

**When they have no other factor**, an Admin (or another Owner, for an Owner) opens **Identity › People ›** the person **› Reset MFA** (`user:reset_mfa`, step-up). That removes every second factor and recovery code and gives a one-time link; the person signs in and enrols again. If the person is the only Owner, run `recover-owner` from the host shell (below).

## Host-shell commands

These commands run on the machine where BOSS runs, against its database. No console page, API route or MCP tool can run them. Use the `boss` command:

```bash
boss identity claim-status
```

This checks whether the install has an Owner. Choose another command from the table below when needed. It runs the identity CLI inside the api container as the `boss` user. Without the `boss` command, from the install directory:

```bash
docker compose -f scripts/install/community-compose.yml --env-file .env exec -u boss api \
  python -m boss_engine.identity.cli claim-status
```

Always pass `-u boss`: the api container starts as root (to fence the build sandbox), and files written as root can break the `boss` user later.

| Command | What it does |
| --- | --- |
| `setup-link` | A new link to claim this BOSS, valid once for one hour. Only while the install has no Owner. |
| `host-key` | Issues a new key for the host tools (service account **Host tools**) and keeps it in `.env` as `BOSS_HOST_API_KEY`. The old one stops. With `boss identity` it is never printed. |
| `recover-owner --email E` | Makes a locked-out person an active Owner again and assumes the account was compromised: removes their authenticator app, passkeys and recovery codes, ends all their sessions, revokes all their personal API keys, and prints a single-use link valid for 15 minutes. It says what it ended, and `owner.recovered_by_host` records the counts. Under Enforce SSO this link is the Owner's break-glass, like their passkey; an Admin's reset link is refused for an SSO domain. |
| `legacy status` | Lists every legacy credential with its principal, use count, last use and cutoff. |
| `legacy retire --path network_mode` | Ends a legacy credential now: `network_mode`, `shared_password` or `console_api_key`. |
| `audit verify` | Verifies the hash chain and records the result. |
| `audit export --out FILE` | Writes the export bundle to a file. |
| `audit prune [--older-than-days N]` | Prunes with a checkpoint (default: the retention setting). |
| `shadow-report [--json]` | Prints the per-router shadow report. |
| `posture` | Prints the posture checks. |
| `claim-status` | One line: `unclaimed`, or when the install was claimed and when the shared credentials stop. `boss doctor` prints it. |
| `mcp-key --project P [--permission X]` | Issues one project's MCP key. Prints it, so `boss identity` refuses it: use `make mcp-setup`, which keeps it in `.env`. |
| `egress-key [--revoke-others]` | Issues the egress service's key. Prints it; run it with the `docker compose … exec -u boss` form. |
| `migrate` | Re-runs the mapping of legacy members, keys, grants and SCIM data. It runs by itself at startup, and running it again changes nothing that is already mapped. |

### What the host tools' key can do without step-up

`BOSS_HOST_API_KEY` (the **Host tools** service account) is a bearer key, and a key cannot do a step-up. It holds what the old shared `BOSS_API_KEY` could do, and that includes permissions a person must step up for, such as `org:delete`, `host:exec`, `sandbox:exec`, `secret:manage`, `kms_key:manage`, `decision:approve`, `changeset:approve`, `activity:prune` and `deployment:production`. The key uses them without step-up. This is by design: it is minted only from the host shell, kept only in `.env` (mode 0600), and stored by BOSS only as a hash.

Two limits always hold:

- It can never use the identity-administration permissions or `approval_rule:manage`. Those always need a person who stepped up.
- It is never passed into an agent's environment, even if `BOSS_AGENT_ENV_ALLOW` names it. The same goes for `BOSS_MCP_API_KEY` and any other `BOSS_*API_KEY`.

Treat the key like the machine's root password. If it may have leaked, run `boss identity host-key` to replace it; the old key stops at once.

A personal or service-account key that is restricted to some projects keeps any org-wide permissions its owner holds. The project list narrows only the project-scoped permissions.

## Unattended agents: a service account and long runs

A scheduler, a CI pipeline or a script that starts BOSS work with no person at the keyboard uses a
**service account**. The account's key only *asks* for work; the agents that do the work act under
a delegation grant, never under the key itself.

### Set it up, step by step

1. **Create the account.** Identity › Service accounts › **New service account**. Give it a
   **Name** (for example `ci-deployer`), **What it's for**, at least one **Owner** (the people who
   rotate and revoke its keys) and an **Access role**. API: `POST /v1/identity/service-accounts`
   with `name`, `description`, `owner_principal_ids`; bind more roles with
   `POST /v1/identity/role-bindings` (`subject_type: "principal"`, `subject_id`, `role_id`).
   Needs `service_account:manage`.
2. **Create its key.** On the account, **Create key**: a **Key name**, a **Preset** (Read-only,
   MCP client, CI deploy) or Custom scopes, optional **Projects** and **Allowed networks**
   (CIDRs), and **Expires**. A key never holds more than the account holds, or than you hold.
   API: `POST /v1/identity/service-accounts/{id}/keys` (`name`, `scopes`, `project_ids`, `cidrs`,
   `expires_in_days`). The key (`boss_sak_…`) is shown **once** ("Copy your new key now"); BOSS
   keeps only its hash. Put it in your scheduler's secret store and send it as
   `Authorization: Bearer <key>`.
3. **Give the agents their authority.** The work the key starts runs as agents, and an agent run
   needs a delegation grant: a person's standing grant (My account › **Agents acting for me**, or
   `POST /v1/identity/me/delegations` with no expiry or a long one), or, for always-on squad
   builds, the project's Captain authority, which BOSS keeps for every project. A service account
   is never the subject of an agent's token itself: runs are minted on behalf of the grant's
   person (or autonomously for an agent Passport marked autonomous), and every permission is
   that person's live access ∩ the agent's ceiling ∩ the grant.
4. **Rotate before expiry.** **Rotate key** with an overlap (**Old key keeps working for**
   0, 1 h, 24 h or 7 d), or `POST /v1/identity/service-accounts/{id}/keys/{key_id}/rotate`.
   A key with no expiry is flagged in Posture. Revoke with `…/keys/{key_id}/revoke`, or disable
   the whole account with `POST /v1/identity/service-accounts/{id}/disable`.

### How a long run keeps its access

Run tokens live 5 minutes and are bound to the run's DPoP key. The run supervisor renews every
live run's tokens at 4 minutes (two thirds of the lifetime), so a build can run for hours:

- each renewal re-checks everything live (the person, the grant, every agent in the chain) and is
  never longer than the grant, or than a child run's parent;
- the token it replaces is revoked at once (renewal is single-use and rate-limited per run);
- each renewal is a `token.issued` lineage event naming the token it renewed, so the audit log
  walks unbroken from a run's first token to its current one;
- a refused renewal (grant revoked, person disabled, parent run ended) stops the run, and an
  ended run's tokens cannot be renewed.

`engine/tests/test_a_long_run_outlives_its_token_lifetime.py` proves this with a 60-second
lifetime over six lifetimes. A microVM run's key is held by its host agent, which rotates the
run's tokens itself on the same schedule.

### Workload identity: what is supported now

- **Supported:** BOSS's own short-lived, key-bound identities for its workloads. Every agent run
  gets DPoP-bound run tokens (above); agent hosts and their VMs get X.509 certificates from the
  install's fleet CA with SPIFFE IDs (`spiffe://<trust domain>/host/<id>`, 24 h, renewed at two
  thirds); deployed apps get per-replica certificates the same way. Git access goes through the
  egress proxy with GitHub App installation tokens minted per run, so no run holds a GitHub token.
- **Supported, static:** cloud credentials for BOSS's own resource plane are an access key pair,
  optionally exchanged for an assumed role (`BOSS_AWS_ROLE_ARN`, STS AssumeRole).
- **Not supported yet:** signing in to BOSS's API with a cloud or CI workload token in place of a
  service-account key (GitHub Actions OIDC, AWS IAM roles for service accounts / web identity,
  Azure managed identity, GCP workload identity federation, Kubernetes service-account tokens).
  The provider catalog lists the GitHub Actions OIDC issuer for people's sign-in only, and the
  resource plane's cloud workload-identity slots are marked *planned*. Until then, use a
  service-account key with an expiry, a network restriction and an overlap rotation.

## Next steps

- [Upgrade to named accounts](IDENTITY_UPGRADE.md), for the claim and the 30-day window.
- [People and access](PEOPLE_AND_ACCESS.md) and [Sign-in setup](SIGN_IN_SETUP.md).
- [Sign in to Mission Control](CONSOLE_AUTH.md), for reaching the console and its TLS requirements.
