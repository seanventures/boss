# BOSS data flows

What data moves between BOSS components and out of the install, how it is protected, where the
control lives in code, and what the customer can switch off. Checked against the code on `main`
at the end of December 2026. Components and ports are in [ARCHITECTURE.md](ARCHITECTURE.md).

"compose" means [scripts/install/community-compose.yml](../../scripts/install/community-compose.yml)
(`compose:<line>`); "config" means [engine/boss_engine/config.py](../../engine/boss_engine/config.py).
Everything here describes the Docker Compose install unless a row says Helm.

## Summary: what leaves the install

| Leaves by default once you connect it | Leaves only when you turn it on | Leaves without a connection step |
|---|---|---|
| Prompts and code context to the model provider you connect | Slack, Mattermost, SMTP sends | Dependency names and versions to `api.osv.dev` (Discovery dossier; sandbox security scan) |
| Clones, branches, PRs to the Git host you connect | SIEM forwarding, OTLP traces, Sentry errors | Web-search queries to Exa's hosted MCP endpoint when an agent uses web search (no key needed) |
| Ticket reads/writes to the tracker you connect | "Improve BOSS" heartbeat (needs a collector URL) | The coding CLIs' own vendor traffic (e.g. `statsig.anthropic.com` is allowlisted) |
| Typed decisions to the hosted decision service, once its key is set | Backup upload to S3 | Package downloads from public registries during builds; console font requests from the browser to Google Fonts |
| | Self-fix sent upstream as a public pull request (person-initiated) | Installer and upgrade: clone of the public repository, base images, OS and language packages |

No code path was found that sends usage data to the BOSS project by default. There is no
built-in telemetry collector URL (`BOSS_TELEMETRY_URL` is empty, compose:547) and no update
check. `POSTHOG_*` and `UMAMI_*` analytics settings exist in config (lines 198-202) but no code reads
them. One thing does reach a third party from every console session: the console's stylesheets
load Google Fonts from the browser (section 5).

## 1. People, console and API traffic

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| Browser | `web` :3000 (via operator TLS proxy) | Console pages, the person's session cookie | TLS only if the operator fronts it; BOSS listens on `127.0.0.1` plain HTTP | compose:1773; [docs/community/hostname.md](../community/hostname.md) | Don't start the `web` profile |
| `web` | `api` :8000 | API calls carrying the person's identity cookies and CSRF headers only; strips headers that could name a principal; sets one trusted `X-Forwarded-For` hop | Compose network, plain HTTP | [apps/web/app/v1/[...path]/route.ts](../../apps/web/app/v1/%5B...path%5D/route.ts) (`forwardHeaders`, `speaksFor`) | — |
| CLI, MCP clients, CI | `api` :8000 | API requests with an API key or run token | TLS via operator proxy; API keys stored hashed | [engine/boss_engine/identity/authn.py](../../engine/boss_engine/identity/authn.py) `_authenticate`; [identity/api_keys.py](../../engine/boss_engine/identity/api_keys.py) | Revoke keys; keep `BOSS_API_BIND` on loopback |
| `worker` | `api` :8000 | Job leases, results | Short-lived vault-minted worker credential (1 h TTL) | compose:595-596; [services/worker_credentials.py](../../engine/boss_engine/services/worker_credentials.py) | — |
| Browser | `api` preview origin :3001 | A running app preview | Capability URL; cookies and credentials stripped | [apps/api/app/preview_origin.py](../../apps/api/app/preview_origin.py); compose:864 | Keep `BOSS_PREVIEW_BIND` on loopback |
| `api`, `worker`, `egress`, `model-gateway`, `kg-mcp` | `db` :5432 | All state | Compose network, **no TLS**; per-role passwords from `.env` | compose:474, :1023, :1439, :1502; [engine/boss_engine/db_roles.py](../../engine/boss_engine/db_roles.py) | — |
| Helm: API / worker pods | External Postgres | All state | `sslMode: require` (values.yaml) or `verify-full` (values-ha.yaml) | [deploy/helm/boss/values.yaml](../../deploy/helm/boss/values.yaml) `externalPostgres` | Set `verify-full` |

Weaker than it looks:
- The pre-claim bootstrap `BOSS_API_KEY` is generated into `.env` by `install.sh` and is
  Owner-equivalent until the first Owner claims; after the claim it loses identity writes, and it
  stops working at the 30-day cutoff ([identity/legacy.py](../../engine/boss_engine/identity/legacy.py)).
  It is still passed into the `web` container (compose:1753).
- Grafana (`127.0.0.1:3300`) has anonymous Viewer access with no login (compose:361). Anyone who
  can reach that port, or a proxy in front of it, sees every project's dashboards.

## 2. Repository source (Git hosts)

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| Sandbox (git, `gh`) | `egress` :8090 → GitHub / GHES | Clone, fetch, push of the run's repositories; REST calls | Sandbox holds a per-run `boss_egr_` credential; egress strips inbound credentials and injects a per-run GitHub App installation token scoped to the run's repos and permissions (grant ∩ passport ceiling ∩ step needs); one `identity_egress_log` row per request (method, path template, status, bytes; never a body or token) | [apps/egress/boss_egress/proxy.py](../../apps/egress/boss_egress/proxy.py) (module docstring); [identity/egress_rules.py](../../engine/boss_engine/identity/egress_rules.py); [identity/github_app.py](../../engine/boss_engine/identity/github_app.py) | Don't connect a repository |
| Rules on that path | — | — | Deny by default: run repos only; no admin endpoints; **no merge**; pushes only to `refs/heads/boss/<run>-*`; no force-push or ref deletion; no `.github/workflows/` changes without `workflows: write` | [identity/egress_rules.py](../../engine/boss_engine/identity/egress_rules.py) | — |
| Sandbox | GitHub via the CONNECT proxy | — | Refused: `github.com`, `*.github.com`, `*.githubusercontent.com` and configured GHES hosts are never tunnelled | [apps/egress/boss_egress/connect.py](../../apps/egress/boss_egress/connect.py) `NEVER` | — |
| Sandbox | `egress` → Bitbucket, GitLab | Same git and REST traffic | **Install-wide credential** (`BOSS_BITBUCKET_TOKEN` or username + app password; `BOSS_GITLAB_TOKEN`) injected by egress; repositories re-checked against the registry per request, but the token is not down-scoped per run | proxy.py `bitbucket_credential`, `gitlab_credential`; compose:1524-1531, :1550-1552 | Don't configure them |
| `api` / `worker` | GitHub / GHES API | PR creation, checks, comments, reviews, merges a person approved | HTTPS from the control plane (not fenced); App token or `BOSS_GITHUB_TOKEN` | [services/github_adapter.py](../../engine/boss_engine/services/github_adapter.py); [identity/github_urls.py](../../engine/boss_engine/identity/github_urls.py) `api_base` | BOSS merging is off by default (`BOSS_ENABLE_SANDBOX_MERGE=false`, compose:793) |
| GitHub / Bitbucket / GitLab / Azure DevOps / Plane | `api` `/v1/webhooks/*` | Repository and ticket events | Public routes, each bound to a signature verifier | [apps/api/app/identity_verifiers.py](../../apps/api/app/identity_verifiers.py); [apps/api/app/main.py](../../apps/api/app/main.py) `/v1/webhooks/github` etc. | Don't configure the webhook |
| Host folder `.boss/import` | `api` | Local code to import | Read-only bind mount; the only host folder Import reads | compose:897 | Leave the folder empty |

Local projects keep their only copy in the `boss_community_repos` volume until published
(compose:895).

## 3. Model calls

### Which component calls which provider

| Source | Destination | Data sent | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| Agent CLI in a sandbox (Claude Code, Codex, Grok Build, Aider, Agent SDK) | Loopback model proxy in the same container → provider | Prompts, the code and files the agent reads, tool results, the agent's conversation | Session holds a `boss_mdl_` run token, never the key or subscription login; proxy allows only the provider's model paths to a fixed upstream, strips inbound credentials, injects the real one; token TTL 75 min by default, revoked at session end | [services/model_proxy.py](../../engine/boss_engine/services/model_proxy.py) (module docstring, `session_ttl`); [services/subscription_shield.py](../../engine/boss_engine/services/subscription_shield.py) | Connect no hosted model, or only a local one |
| `api` / `worker` engines (native, OpenAI and provider lanes, chat, panels, PRDs, reviews, decisions) | Provider directly | Prompts with project context: briefs, specs, diffs, code excerpts, run history | HTTPS from the control plane; key in that process's memory; not fenced | [services/openai_adapter.py](../../engine/boss_engine/services/openai_adapter.py), [services/model_routing.py](../../engine/boss_engine/services/model_routing.py), [services/agent_sdk_engine.py](../../engine/boss_engine/services/agent_sdk_engine.py) | Same |
| microVM guests / agent hosts | `model-gateway` :8092 → provider | Same as agent CLIs | Hashed handles bound to run, epoch and VM; per-call budget reservation; ledger and audit rows | [services/streaming_model_gateway.py](../../engine/boss_engine/services/streaming_model_gateway.py) | MicroVMs are frozen by default (compose:808) |
| `api` / `worker` | An org or project LLM gateway (LiteLLM, Portkey, internal proxy) | Claude Code and Codex traffic for that project, through the model proxy | Gateway key in the secret store, never in the sandbox; a gateway whose key cannot be read refuses the run rather than going direct | [services/llm_gateway.py](../../engine/boss_engine/services/llm_gateway.py) | Remove the gateway row |
| `worker` | Hosted typed-decision service (`TYPESAFE_API_URL`, default `api.typesafe.ai`) | The decision's context text and its fixed options | HTTPS, bearer key | [services/typed_decisions.py](../../engine/boss_engine/services/typed_decisions.py) `TypeSafeDecider` | `BOSS_DECISION_BACKEND=claude` (config line 275), or never set `TYPESAFE_API_KEY`. The backend is the default, but nothing is sent without a key |

### Provider kinds the code supports

BOSS is model-agnostic; which provider receives your code is your choice.

- API keys: Anthropic, OpenAI, OpenRouter, Google Gemini (OpenAI-compatible endpoint), xAI,
  Groq, DeepSeek, any OpenAI-compatible server ("Other"), Azure OpenAI and AWS Bedrock (gateway
  adapters; Bedrock requests are SigV4-signed)
  ([streaming_model_gateway.py](../../engine/boss_engine/services/streaming_model_gateway.py) `ADAPTERS`;
  config `groq_api_key`, `deepseek_api_key`; [docs/community/MODEL_CONNECTIONS.md](../community/MODEL_CONNECTIONS.md)).
- Subscriptions: Claude Code, Codex (ChatGPT), Grok Build. Logins live in the CLI home volumes
  shared by api, worker and runner; sessions get run tokens.
- Local: Ollama or a compatible server, default `http://host.docker.internal:11434/v1`
  (compose:666). Nothing leaves the host.

How providers are configured: console **Setup › Models** (stored in the secret backend), or
environment variables in `.env` (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`,
`XAI_API_KEY`, `OPENROUTER_API_KEY`, `CODEX_AUTH_JSON`, `CLAUDE_CODE_OAUTH_TOKEN`, compose:655-672).
A key for an "Other" server is sent only to the address it was connected with, never to
loopback, link-local or metadata addresses, and to a private address only when listed in
`BOSS_MODEL_PRIVATE_SERVERS` (compose:802).

Weaker than it looks:
- **Code is not masked before it goes to a model.** The PII sanitizer is opt-in and deliberately
  not applied to code ([services/redaction.py](../../engine/boss_engine/services/redaction.py)
  docstring). A personal-data gate blocks card numbers and national IDs in builder messages only
  ([services/personal_data_gate.py](../../engine/boss_engine/services/personal_data_gate.py)).
  There is no setting that forces a restricted project onto a local model.
- Discovery web research runs on the Claude Code subscription (the CLI does the search).
- If `ANTHROPIC_BASE_URL` is set for the install, Claude subscription calls and the subscription
  token go to that gateway ([MODEL_CONNECTIONS.md](../community/MODEL_CONNECTIONS.md)).
- Model provider hosts are on the sandbox CONNECT allowlist by default (section 6), so a sandbox
  can reach a provider directly, not only through the injecting proxy.

## 4. Secrets

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off / change |
|---|---|---|---|---|---|
| Installer | `.env` on the host (0600) | DB role passwords, `BOSS_KMS_MASTER_KEY`, bootstrap API key, console session secret, KG MCP token, install id; provider keys if given | Plaintext file | `install.sh` (`.env` writer) | Use the Infisical store; keep provider keys out of `.env` |
| `.env` | Container environments | Whatever each service is given: provider keys (api, worker, model-gateway), Git host and registry credentials (egress), DB passwords | Process environment | compose (per-service `environment:`) | — |
| Console / API | Secret backend | Connection secrets, tokens, SSH keys | AES-256-GCM in Postgres under `BOSS_KMS_MASTER_KEY`; or Infisical / Vault KV. Every resolution writes an append-only access row | [services/secret_backends.py](../../engine/boss_engine/services/secret_backends.py) `DatabaseBackend`, `resolve_secret_ref`; [services/secret_refs.py](../../engine/boss_engine/services/secret_refs.py); [services/secret_access_log.py](../../engine/boss_engine/services/secret_access_log.py) | `--secret-store infisical` at install |
| Identity subsystem | `identity_vault_items` | TOTP secrets, connected accounts, signing keys, audit HMAC keys | AES-256-GCM envelope; master key file on its own volume, mounted into api, worker, build-runner, and read-only into egress and model-gateway | [identity/vault.py](../../engine/boss_engine/identity/vault.py); compose:881, :1306, :1564, :1627 | Bring your own master key file before first start |
| Model proxy / egress | Sandbox | Run tokens only (`boss_mdl_`, `boss_egr_`) | Registered with the log redactor when minted | [services/model_proxy.py](../../engine/boss_engine/services/model_proxy.py) `_register_redaction` | — |
| Logs, run output, errors | Postgres, container logs | Redacted for known secrets | [identity/redaction.py](../../engine/boss_engine/identity/redaction.py); [services/run_secret_redaction.py](../../engine/boss_engine/services/run_secret_redaction.py) | — | — |

Weaker than it looks:
- Without `BOSS_KMS_MASTER_KEY`, the database backend generates a key and stores it **in the
  same database** as the ciphertext; health reports `key_mode=auto_provisioned`
  (`DatabaseBackend.health`). The installer sets the key, so a standard install avoids this.
- Connection secrets use AES-GCM with no associated data (`secret_backends.py`, the envelope
  helpers around line 742), so a ciphertext is not bound to its row.
- The vault master key file is mounted into api, worker, build-runner, egress and model-gateway;
  code execution in any one of them exposes the vault.

## 5. Telemetry, analytics and other outbound calls

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| `api` / `worker` | Your OTLP collector | Traces including GenAI spans for model and MCP calls | OTLP/HTTP | [services/self_telemetry.py](../../engine/boss_engine/services/self_telemetry.py) | Off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set |
| `api` / `worker` | Your Sentry | Errors (traces sample rate 0.0 by default) | HTTPS | config `sentry_dsn`, `sentry_traces_sample_rate` | Off unless `SENTRY_DSN` is set |
| `worker` | A collector you name (`BOSS_TELEMETRY_URL`) | "Improve BOSS" daily heartbeat and run scorecards: SQL aggregates through a typed allow-list and secret/PII gate; the stored preview bytes are what is sent | HTTPS, one POST a day at most | [services/improve_boss.py](../../engine/boss_engine/services/improve_boss.py); [services/improve_allowlist.py](../../engine/boss_engine/services/improve_allowlist.py) | No default URL; `BOSS_TELEMETRY=off` or `DO_NOT_TRACK=1` stops every send |
| `api` (person-initiated) | The project's public upstream repository on GitHub | A self-fix: diff, title, commit message, scrubbed prose and evidence; the preview also searches upstream PRs and issues for duplicates | HTTPS; sent only after a person previews and ticks a privacy check; code is checked (never masked) against a private-infrastructure denylist, install names, non-documentation IPs and secret-shaped values | [services/self_fix_upstream.py](../../engine/boss_engine/services/self_fix_upstream.py) (docstring, `DEFAULT_UPSTREAM`) | `BOSS_TELEMETRY=off` / `DO_NOT_TRACK=1` leaves only a local patch export |
| `worker` (Discovery dossier) | `api.osv.dev` | Package names and versions from lock files | HTTPS, 5 s timeout | [services/ambient/dossier.py](../../engine/boss_engine/services/ambient/dossier.py) `OSV_URL`; config `ambient_dossier_osv` | `BOSS_DOSSIER_OSV=0` (compose:1079) |
| Sandbox (security scan) | `api.osv.dev` via egress | Dependency list | CONNECT allowlist | [engine/boss_engine/security_scan/runners.py](../../engine/boss_engine/security_scan/runners.py); connect.py `DEFAULT_ALLOW` | Remove with `BOSS_EGRESS_CONNECT_DEFAULTS=off` plus your own allowlist |
| `mcp-tools` (web-intel) | Exa hosted MCP (`mcp.exa.ai`) by default, or Tavily / Brave | The agent's search query | HTTPS; provider key passed in request headers, never in tool inputs | [tools/mcp_web_intel_server.py](../../tools/mcp_web_intel_server.py) `SEARCH_PROVIDERS`, `EXA_MCP_URL` | Remove web-intel from the roles that hold it, or set `BOSS_EXA_MCP_URL` / another provider |
| `mcp-tools` (web-intel) | Any public URL an agent chooses | Page fetches | Private, loopback, metadata and compose names refused; redirects re-checked; the browser cannot connect by itself | web-intel "outbound guard" | Remove web-intel from roles |
| Agent CLIs | Their vendor (e.g. `statsig.anthropic.com`, allowlisted) | Whatever the CLI itself reports | Through the CONNECT proxy | connect.py `DEFAULT_ALLOW` | BOSS does not set the CLIs' own telemetry opt-outs; strip the host with `BOSS_EGRESS_CONNECT_DEFAULTS=off` and your own list |
| Image build (`next build`) | Next.js telemetry endpoint | Anonymous build telemetry | — | [Dockerfile.community](../../Dockerfile.community): `NEXT_TELEMETRY_DISABLED=1` is set only in the runtime `web` stage, not in `web-builder` | Set `NEXT_TELEMETRY_DISABLED=1` in the build environment or block it at the host |
| Bundled Grafana | — | — | Update checks, analytics reporting, news feed and plugin preinstall disabled | compose:369-374 | — |
| Browser (console) | `fonts.googleapis.com` / `fonts.gstatic.com` | The viewer's IP address, user agent and referrer on each console load | HTTPS from the person's browser | `@import` in [apps/web/app/globals.css](../../apps/web/app/globals.css), [apps/web/components/v2/tokens.css](../../apps/web/components/v2/tokens.css) and others | No setting. Block the hosts at the browser or network; pages still render with fallback fonts |

## 6. Egress paths and allowlists

| Source | Destination | What is allowed | Control in code | Customer can change |
|---|---|---|---|---|
| Sandbox uid | Anything | Own loopback port slice, Docker DNS, loopback model proxy; on the compose network only API 8000, egress 8090/8091, build-services 5433, link ports. Everything else rejected. | [scripts/sandbox/entrypoint.sh](../../scripts/sandbox/entrypoint.sh); [services/sandbox_identity.py](../../engine/boss_engine/services/sandbox_identity.py) `network_fenced` | `BOSS_SANDBOX_NETWORK=off` disables it (reported by posture) |
| Sandbox | Internet via CONNECT :8091 | Port 443 to the built-in list: model and login hosts (Anthropic API/console, claude.ai, `statsig.anthropic.com`, OpenAI API, chatgpt.com, auth.openai.com, api.x.ai, Gemini API, OpenRouter), npm, yarn, PyPI, Playwright CDNs, nodejs.org, api.osv.dev; Maven Central, Gradle plugin portal, Go proxy and sum DB when the image carries Java/Go (the default `BOSS_TOOLCHAINS=java,go`). Names are resolved in egress; private, loopback, metadata, ULA, Docker-host and own-network answers are refused. Opaque TLS, no inspection. | connect.py `DEFAULT_ALLOW`, `TOOLCHAIN_ALLOW`, `allow_rules` | `BOSS_EGRESS_CONNECT_ALLOW` adds; `BOSS_EGRESS_CONNECT_DEFAULTS=off` drops the built-in list; `BOSS_EGRESS_PRIVATE_ALLOW` admits named internal registries; `BOSS_EGRESS_STRICT_SECRETS=1` removes model hosts (compose:1519) |
| Sandbox | Package registries with credentials | Registry tokens held by egress, never forwarded to sandboxes | [apps/egress/boss_egress/registry.py](../../apps/egress/boss_egress/registry.py); compose:1541-1549 | — |
| Everything in the stack | Corporate proxy / TLS-inspection CA | `BOSS_UPSTREAM_PROXY`, `BOSS_EXTRA_CA_FILE` | [services/enterprise_network.py](../../engine/boss_engine/services/enterprise_network.py); [docs/community/ENTERPRISE_NETWORK.md](../community/ENTERPRISE_NETWORK.md) | Yes |
| `api`, `worker`, `egress`, `model-gateway`, `mcp-tools` | Internet | **Not fenced.** Per-feature guards only: [identity/http.py](../../engine/boss_engine/identity/http.py) for identity fetches; ticket-connector host allowlists; MCP and SIEM private-address refusal | — | Put the host behind your own egress firewall |
| Helm pods | Internet | NetworkPolicy allows TCP 443 to `0.0.0.0/0` by default; no egress proxy is deployed | [deploy/helm/boss/templates/networkpolicy.yaml](../../deploy/helm/boss/templates/networkpolicy.yaml) | `networkPolicy.egressHttpsCidr` |

Weaker than it looks: every allowlisted host is a way out as well as in. An agent with its own
credential for a model provider or a package registry (for example an npm publish token it
found or was given) can send data there through the CONNECT proxy. The code says this about the
toolchain hosts (connect.py, comment above `TOOLCHAIN_ALLOW`); it applies equally to the model
and registry defaults. Strict mode and a trimmed allowlist reduce it; nothing removes it while
builds can install packages from the internet.

## 7. Webhooks and connectors

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| Any sender | `api` `/v1/webhooks/inbound/workflow/{token}` | Workflow inputs (up to 256 KiB) | HMAC-SHA256 over `<timestamp>.<body>`, 300 s window, delivery dedupe, per-trigger rate limit; runs as the trigger's creator with authority re-checked per delivery | [services/workflow_webhooks.py](../../engine/boss_engine/services/workflow_webhooks.py) (`TIMESTAMP_TOLERANCE_SECONDS`, `MAX_BODY_BYTES`) | Delete the trigger |
| Chat platforms, ticket systems, alerting | `api` `/v1/webhooks/inbound/chat/*`, `/v1/webhooks/tickets/*`, alert routes | Messages, ticket events, alerts | Each public route names its verifier (HMAC, URL token, or signed state) | [apps/api/app/identity_verifiers.py](../../apps/api/app/identity_verifiers.py) | Don't configure them |
| `api` / `worker` | Jira, Linear, Plane, GitHub Issues, Azure DevOps | Ticket reads and writes | Only the connector's official hosts or the connection's configured base URL; credential resolved server-side; process-wide outbound guard underneath | [engine/boss_engine/connectors/tickets/http.py](../../engine/boss_engine/connectors/tickets/http.py) | Don't connect one |
| `api` / `worker` | Slack, Mattermost, SMTP | Notifications, digests, approvals | Real sends off by default | config `BOSS_SLACK_REAL_SEND_ALLOWED`, `BOSS_MATTERMOST_REAL_SEND_ALLOWED`, `BOSS_EMAIL_REAL_SEND_ALLOWED` (lines 544, 1025-1030) | Leave them false; or use mailpit (`mail` profile) |
| `api` / `worker` | Registered MCP servers | Tool arguments chosen by agents, results | Private addresses refused unless allowed; stdio templates run as containers with network `none` by default | [services/mcp_registry.py](../../engine/boss_engine/services/mcp_registry.py); [services/mcp_stdio_supervisor.py](../../engine/boss_engine/services/mcp_stdio_supervisor.py) | Remove the server or the agent's grant |
| `api` | GitHub / skills.sh / a URL | Skills fetched on request, pinned | — | [services/skill_sources.py](../../engine/boss_engine/services/skill_sources.py) | Don't add outside skills |
| Outside agents | `kg-mcp` :8790 | Knowledge-graph reads and writes within their contract | Bearer token; scoped `boss_ext_` keys | compose:1410-1460; [engine/boss_engine/mcp/server.py](../../engine/boss_engine/mcp/server.py) | Don't issue `boss_ext_` keys |

## 8. Backups

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| `api` scheduler | `boss_community_backups` volume | Hourly `pg_dump -Fc` of the whole database as the read-only `boss_backup` role; tiered retention | Files 0600; **not encrypted** | [services/backup_scheduler.py](../../engine/boss_engine/services/backup_scheduler.py); compose:840-850 | `BOSS_BACKUP_SCHEDULE_ENABLED=false` |
| `api` scheduler | S3 (`S3_BUCKET`) | The same dumps | S3 server-side encryption AES256 by default or `aws:kms`; no client-side encryption | `backup_scheduler.py` `s3_sse_extra_args`; compose:851-858 | Off by default (`BOSS_BACKUP_S3_UPLOAD=false`) |
| Operator (`scripts/install/backup.sh`) | Local directory, optional S3 | `.env`, BOSS and Infisical databases, artifacts, identity volume, repos | Encrypted by default (age, GPG or built-in AEAD with a key kept outside the archive); `master.key` stripped into a separate wrapped escrow file; unencrypted archives refused unless explicitly allowed; S3 upload requires encryption and SSE | [scripts/install/backup.sh](../../scripts/install/backup.sh) (usage text) | Operator-run |
| Run-data keyring | Separate backup | Run-data master key | Kept out of `backup.sh` on purpose | compose:1825-1827; `scripts/install/backup-run-data-keys.sh` | — |

Weaker than it looks: the scheduled dumps in the backups volume hold every transcript, prompt
and step output in plaintext (unless run-data encryption is on, and even then transcripts stay
plaintext). The `backup.sh` archive includes `.env`, which holds `BOSS_KMS_MASTER_KEY`, so the
archive's own encryption is what protects the connection secrets inside it.

## 9. Audit log and export

| Source | Destination | Data | Transport / protection | Control in code | Customer can turn off |
|---|---|---|---|---|---|
| Every identity and security action | Postgres `identity_security_events` | Actor, chain of agents, grant, token jti, event | Written in the same transaction; append-only trigger; per-org hash chain (HMAC-SHA-256 under a vaulted key); `boss_app` cannot alter or disable triggers | [identity/audit.py](../../engine/boss_engine/identity/audit.py) `record`, `verify_chain`; [engine/boss_engine/db_roles.py](../../engine/boss_engine/db_roles.py) | — |
| Admin | API client | Audit export (JSON with anchor hash) and chain verification | `POST /v1/identity/audit/export`, `POST /v1/identity/audit/verify` | [apps/api/app/routers/identity_admin.py](../../apps/api/app/routers/identity_admin.py); `audit.py` `export` | — |
| Admin | API client | Activity export, CSV or NDJSON | `GET /v1/activity/export` | [apps/api/app/routers/activity.py](../../apps/api/app/routers/activity.py) | — |
| `api` | Your SIEM | New audit rows | https required by default; private and CGNAT ranges refused unless listed; metadata addresses always refused; pinned IP; no cross-host redirects; retries then dead letter | [identity/siem_forward.py](../../engine/boss_engine/identity/siem_forward.py) | Off until a destination is saved |

Retention defaults: security audit 400 days (minimum 30, config `BOSS_IDENTITY_AUDIT_RETENTION_DAYS`);
egress log 30 days ([identity/hygiene.py](../../engine/boss_engine/identity/hygiene.py));
activity 30 days minimum ([services/activity_retention.py](../../engine/boss_engine/services/activity_retention.py));
run ledger 400 days (`BOSS_LEDGER_RETENTION_DAYS`, compose:741); receipts kept indefinitely unless
`BOSS_RECEIPT_RETENTION_DAYS` is set (config line 951).

Weaker than it looks: the chain key sits in the vault the API can decrypt. Against someone who
controls the host or the database owner's password, tamper evidence needs SIEM forwarding or a
regular off-host export.
