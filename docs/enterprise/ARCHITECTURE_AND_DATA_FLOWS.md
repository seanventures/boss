# Architecture and data flows

For a security reviewer answering "what runs where, where does our data live, and what leaves our
network". Checked against `main` at `v1.0-rc10.39`; `file:line` references are on that commit.
"compose" means `scripts/install/community-compose.yml`. Paths under `engine/boss_engine/` are
shortened to `identity/…` and `services/…`.

BOSS is **self-hosted software**: the customer installs and operates it on a machine they control.
The vendor runs no service in the data path and has no access to an install.

## 1. Components

One Docker Compose project on one Linux host (installed by `install.sh`). There is no
multi-host or HA mode today (design in review: BOSSAPP-1524).

| Service | Role | Listens on | Holds |
|---|---|---|---|
| `db` | Postgres 16 + pgvector + Apache AGE; all BOSS state | `127.0.0.1:5432` (compose:111) | volume `boss_community_pg` (compose:114) |
| `api` | HTTP API, control plane, in-process sandboxes for builds | `${BOSS_API_BIND:-127.0.0.1}:8000`, preview `${BOSS_PREVIEW_BIND:-127.0.0.1}:3001` (compose:755, :757) | identity volume `/var/lib/boss/identity` (vault master key), repos `/var/lib/boss/repos`, sandboxes `/var/lib/boss/sandboxes`, backups, CLI homes (compose:758-797) |
| `worker` | Job runner (workflow steps, builds) | no published port | same volumes minus backups and sandboxes (compose:1083-1114) |
| `egress` | Git/API proxy (8090) and CONNECT proxy (8091) for sandboxes; injects per-run GitHub tokens | compose network only (compose:1283-1284) | identity volume read-only (compose:1313) |
| `model-gateway` | Streams model calls to providers | compose network only, 8092 (compose:1353) | the install's provider API keys in its environment (compose:1359-1363) |
| `web` | Console (Next.js) | `127.0.0.1:3000` (compose:1517) | nothing persistent; calls the API with the install's API key (compose:1496-1497) |
| `mcp-tools` | Bundled MCP tool servers (web research, document render, demo/mock servers) | compose network only, 8765/8770/8771 (tools/mcp_tools_mux.py:70) | — |
| `kg-mcp` | Knowledge-graph MCP server | compose network only, 8790, bearer token required (compose:1204, :1219) | — |
| `build-services` | Throwaway Postgres for builds' tests | 5433 on the compose network, data on tmpfs (compose:136-168) | nothing durable |
| Optional profiles | `infisical` + `redis` (secrets backend), `prometheus` + `grafana` (started with the `web` profile), `mailpit`, `registry`, `runner` | loopback only where published: Infisical 8080, Grafana 3300, mailpit 8025, registry 5000 (compose:296, :353, :368, :388) | their own volumes |
| Host self-installer (on the host, not in Compose; scripts/install/self_fix.sh, install.sh:2012-2046) | `boss self-fix watch` user service enrolled by `install.sh` on a development install; pulls an approved self-fix with a signed install ticket and rebuilds/re-tags the host's BOSS images | outbound to the API only | its own `sys_self_installer` key (0600) | 
| Host steward (`boss steward`, on the host; services/host_jobs.py:1-13) | Pulls typed, Ed25519-signed, expiring jobs from the API (one verb from an allow-list) and acts on host Docker images, volumes and backups under its own label gate | outbound to the API only | — ; the signing seed is `BOSS_HOST_JOBS_SIGNING_KEY` or, by default, kept in the database (`system_state['host_jobs_signing']`) |

All BOSS images are built on the host from `Dockerfile.community` and
`scripts/install/db-image/Dockerfile` (see [SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md)).

The compose file defines no extra networks: every service is on the one default compose network
(no `networks:` key in compose). Isolation between services rests on authentication, not network
segmentation; isolation of agent code rests on the sandbox fence (§3).

## 2. Trust boundaries

```
                        customer network                                     │ internet
                                                                             │
 browser ──TLS (operator's proxy)──▶ web :3000 ──▶ api :8000 ──▶ db :5432    │
   ▲ B1                                  B2 │ B3        │                     │
   │                                         ▼          ▼                     │
 MCP / CLI clients ──API key / session──▶ api      worker ──▶ model-gateway ──┼──▶ model provider   (B6)
 host helpers (self-installer, steward) ◀──signed tickets / jobs── api        (B8)
   (B1)                                         │             :8092          │
                                                ▼                            │
                         ┌──── sandbox (per-run Unix user, fenced) ────┐     │
                         │ agent CLI ─▶ 127.0.0.1 model proxy (run token)┼──▶ model-gateway        (B4)
                         │ git / gh  ─▶ egress :8090 (boss_egr_ cred) ──┼────┼──▶ GitHub / GHES   (B5)
                         │ npm / pip ─▶ egress :8091 CONNECT allowlist ─┼────┼──▶ registries      (B5)
                         └──────────────────────────────────────────────┘    │
 api/worker ──▶ connectors you add (tickets, Slack, SMTP, SIEM, OTLP) ────────┼──▶ those services   (B7)
```

| # | Boundary | Who crosses it | Control | Evidence |
|---|---|---|---|---|
| B1 | User / client → API | People (browser session), CLI and MCP clients (API keys), SCIM | **TLS is the operator's:** BOSS serves plain HTTP on loopback; a TLS proxy the operator runs faces the network (docs/community/hostname.md:3, :33-87). Session cookie `__Host-`, Secure, HttpOnly, SameSite=Lax; CSRF origin + header token; every route declares a permission | identity/sessions.py:243-254; identity/authn.py:178-195; apps/api/app/identity_guard.py:690-694 |
| B2 | web → api | The console server | The install-wide `BOSS_API_KEY` over the compose network. It is a legacy bridge: Owner-equivalent until the first Owner claims, then the Owner set minus identity writes until the cutoff (claim + 30 days). The worker's `BOSS_WORKER_API_KEY` maps to principal `system` with no people cutoff. Both are plaintext in `.env` and container environments (R27) | compose:1496-1497; identity/legacy.py:9, :224-225, :364-366, :446-487; install.sh:1399-1403 |
| B3 | api/worker → Postgres | Control plane | Password generated at install (`openssl rand -hex 12`); **no TLS** on this hop (same host, compose network) | compose:107; install.sh:878-881; `DATABASE_URL` compose:444 |
| B4 | Sandbox → model | Agent CLI inside a build | The sandbox holds a run token for a loopback model proxy, never the provider key or subscription login | services/model_proxy.py:15-26; services/subscription_shield.py:1-29 |
| B5 | Sandbox → internet | git, package managers | Network fence (iptables owner match on sandbox uids 61000-61999); only egress proxy, API and link ports reachable, plus any loopback destination in the container (R28); CONNECT allowlist; GitHub only through the credential-injecting proxy | scripts/sandbox/entrypoint.sh:32, :122-140; apps/egress/boss_egress/connect.py:52-106 |
| B6 | model-gateway → provider | Prompts and code context | The provider the customer connects; TLS to the provider | services/streaming_model_gateway.py:256-267 |
| B7 | api/worker → connectors | Ticket, chat, email, SIEM, telemetry | Each off until configured; ticket connectors restricted to the connection's host | see §4 |
| B8 | control plane → host Docker | The host self-installer and the steward | No docker.sock in the API container; host helpers pull signed, expiring, single-use tickets/jobs and apply their own label gates. **The control plane holds the signing keys**, so whoever controls it can issue host jobs and install tickets (R29) | services/host_jobs.py:1-13; services/self_fix_install.py:12-25; install.sh:2012-2046 |

The api, worker, egress and model-gateway processes themselves are **not** fenced: only sandbox
uids are (scripts/sandbox/entrypoint.sh:32, :140). Their outbound access is whatever the host
allows; put the host behind the customer's own egress controls if required (customer
responsibility, [CONTROLS.md](CONTROLS.md)).

## 3. How agent work reaches the outside

### Credential injection, not credential holding

| Need | What the sandbox holds | Who adds the real credential | Evidence |
|---|---|---|---|
| Model API | `boss_mdl_` run token for a loopback proxy, model paths only; lifetime `max(code_agent_timeout, 3600) + 900` s (about 75 min by default) | `services/model_proxy.py` adds the provider key | services/model_proxy.py:15-26, :98, :101-102, :610-616; test engine/tests/test_an_agent_session_never_holds_the_model_key.py |
| Subscription login (Claude Code, Codex, Grok) | A run token; Codex gets a session `CODEX_HOME` with no `auth.json` | Model proxy reads the real login live | services/subscription_shield.py:15-18, :347-348, :419; test engine/tests/test_subscription_logins_stay_out_of_the_sandbox.py |
| GitHub | A per-run `boss_egr_` credential bound to the sandbox's source address | `apps/egress/boss_egress/proxy.py` strips inbound credentials and injects a GitHub App installation token minted for this run: only the run's repositories, permissions = grant ∩ passport ceiling ∩ step needs | proxy.py:8-17, :656-660; identity/github_app.py:162-188, :266-294; identity/runs.py:491-511, :574-591 |
| GitHub request rules | — | Deny by default: run repos only, no admin endpoints, no merge, pushes only to `refs/heads/boss/<run>-*`, no force-push or delete, no `.github/workflows` without `workflows: write` | identity/egress_rules.py:1-13 |
| BOSS API calls on a person's behalf | DPoP-bound EdDSA run token, 300 s, one audience, permission = intersection at every hop | identity/tokens.py:1-14, :273-275; identity/delegation.py:43-44; identity/dpop.py:29-30, :111-120 |

Exception: **Bitbucket** gets the install-wide credential, not a per-run token
(apps/egress/boss_egress/proxy.py:36-38, :246).

### Egress allowlist (CONNECT proxy)

- Default allowlist (connect.py:52-63): model and login hosts (Anthropic API and console,
  claude.ai, OpenAI API, chatgpt.com, auth.openai.com, api.x.ai, Gemini API, OpenRouter), package
  hosts (npm, yarn, PyPI, Playwright CDNs, nodejs.org) and `api.osv.dev`. Toolchain hosts (Maven
  Central, Gradle plugin portal, Go proxy and sum DB) are added when the image carries Java or Go,
  which is the default (connect.py:71-82; compose:1140).
- Never tunnelled: github.com, `*.github.com`, `*.githubusercontent.com`, GHES hosts
  (connect.py:104-106, enforced :241-243) — GitHub goes only through the injecting proxy.
- Private, loopback, link-local/metadata, multicast, ULA, Docker-host and own-network targets are
  refused; mixed public/private DNS answers are refused (connect.py:251-253, :323-337, :410-424).
- `BOSS_EGRESS_CONNECT_ALLOW` adds hosts; `BOSS_EGRESS_CONNECT_DEFAULTS=off` drops the built-in
  list; `BOSS_EGRESS_STRICT_SECRETS=true` removes model hosts (connect.py:21-22, :113-127, :154-156).
- Corporate upstream proxy and TLS-inspection CA: `BOSS_UPSTREAM_PROXY`, `BOSS_EXTRA_CA_FILE`
  (services/enterprise_network.py; scripts/install/with-extra-ca.sh; docs/community/ENTERPRISE_NETWORK.md).

## 4. What leaves the customer network

| Data | Destination | When | Off by default? | Evidence |
|---|---|---|---|---|
| Prompts, and the code and context an agent reads | The model provider the customer connects (Anthropic, OpenAI, OpenRouter, Azure OpenAI, AWS Bedrock, xAI, Gemini, Groq, DeepSeek, an OpenAI-compatible endpoint) or a local model (Ollama, default `host.docker.internal:11434`) | Every agent step | Nothing is sent until a model is connected | services/streaming_model_gateway.py:256-267; engine/boss_engine/config.py:602, :606; compose:592; docs/community/MODEL_CONNECTIONS.md |
| Code changes (branches, PRs), clone traffic | GitHub or GitHub Enterprise Server | Builds | Until a repository is connected | services/github_adapter.py:129-143 |
| Package downloads (requests, not customer data) | Public registries or the customer's mirror | Builds | Allowlist above | connect.py:52-82 |
| Ticket reads/writes | The tracker connected (Jira, Plane, Linear …), that host only, same-host redirects only, metadata hosts blocked | When used | Yes | engine/boss_engine/connectors/tickets/http.py:3-5, :58-66, :109 |
| Messages | Slack, Mattermost, SMTP | Only when real sends are switched on | Yes (`*_REAL_SEND_ALLOWED` false) | engine/boss_engine/config.py:500, :946-950 |
| Security events | The customer's SIEM | Only once a destination is saved | Yes | identity/siem_forward.py:1-6 |
| Traces, errors, metrics | The customer's OTLP collector / Sentry | Only when configured; Sentry sample rate 0.0 by default | Yes | services/self_telemetry.py:4-5; compose:466-470 |
| "Improve BOSS" daily heartbeat and run scorecards | A collector the customer names (`BOSS_TELEMETRY_URL`) | At most one POST a day | **Yes: there is no default collector**; `BOSS_TELEMETRY=off` or `DO_NOT_TRACK=1` disables it entirely | services/improve_boss.py:1-19; config.py:839-843; README.md (Telemetry paragraph) |
| Self-fix sent upstream ("Send to BOSS team") | A **public** pull request (or comment) on github.com/seanventures/boss with the fix's diff and scrubbed evidence; the preview also searches upstream PRs and issues for duplicates | Only when a person previews and sends it; blocked entirely (only a local patch export is offered) when `BOSS_TELEMETRY=off` or `DO_NOT_TRACK=1` | Yes (person-initiated) | services/self_fix_upstream.py:1-30, :79 |
| Decision context for the decision model | api.typesafe.ai (`BOSS_DECISION_BACKEND` defaults to `typesafe`) | When the project holds a TypeSafe key; otherwise the configured Claude model answers | Only sent once a key is set | engine/boss_engine/config.py:228-239 |
| Installer and upgrades | Clones `github.com/seanventures/boss`, pulls public base images, OS and language packages | Install / upgrade | — (operator-initiated) | install.sh:28, :939-948; scripts/install/bootstrap.sh:46, :67 |

Nothing is sent to the vendor unless a person sends a self-fix upstream. That creates a public PR, and is blocked when `BOSS_TELEMETRY=off`. No update check was found in the
code. Settings for an analytics tool (`POSTHOG_HOST`, `POSTHOG_KEY`, config.py:157-158) exist but
no code reads them.

**Inbound** from outside (only if the operator exposes the API): workflow webhooks, authenticated
by HMAC-SHA256 over `<timestamp>.<body>` with a 300 s window and delivery dedupe
(services/workflow_webhooks.py:79, :113-124, :548-561); SSO callbacks; SCIM.

## 5. Where data lives

All on the customer's host:

| Data | Store | Protection at rest | Evidence |
|---|---|---|---|
| Identity secrets: TOTP secrets, connected accounts, signing keys, audit HMAC keys | Postgres `identity_vault_items` | AES-256-GCM, per-row data key wrapped by a master key in `/var/lib/boss/identity/master.key` (0600, dir 0700, created with `O_EXCL`); only `vault.py` decrypts | identity/vault.py:9-16, :257-264, :338, :351; db/schema.sql:8674-8679; test engine/tests/test_identity_agents_vault_and_grants.py::test_r9_only_vault_py_decrypts |
| Passwords | Postgres | argon2id (m=64 MiB, t=3, p=1) | identity/passwords.py:1-7, :37-41 |
| Session tokens, API keys | Postgres | SHA-256 hash only; the key is shown once | identity/sessions.py; identity/api_keys.py:1-8 |
| Connection and app secrets (secret references) | Postgres `secret_material`, or Infisical / HashiCorp Vault | AES-GCM under `BOSS_KMS_MASTER_KEY` (written to `.env` by the installer). Without that key BOSS generates one and stores it **in the same database** (health shows `key_mode=auto_provisioned`). No associated data is bound in this backend | services/secret_backends.py:671, :743-756, :885-890; install.sh:896 |
| Run data: step inputs/outputs, agent transcripts, run events, trace spans and payloads, app logs | Postgres (`workflow_step_runs`, `agent_turns`, `run_events`, `trace_spans`, `trace_payloads`, `app_logs`) | **Plaintext** (redacted for known secrets). Relies on disk encryption. Encryption with a customer-managed key is BOSSAPP-1522 (in progress) | db/schema.sql:4232, :4580-4583, :12124, :12247, :12276 |
| Audit log | Postgres `identity_security_events` | Append-only trigger, hash chain (HMAC-SHA-256 under a vaulted per-org key). The API and worker connect as `boss_app`, which may read and append to the log and nothing else (no DDL, cannot disable or drop a trigger); the owner `boss` migrates from the API's entrypoint and is not in the API's environment (BOSSAPP-1535). The chain key sits in the vault the API decrypts; tamper evidence against a compromised host or the owner's password needs SIEM forwarding or off-host export (R26) | identity/audit.py:233, :247-300; db/schema.sql:8899-8925 |
| Repository clones | `/var/lib/boss/repos` (bare), per-build clones under `/var/lib/boss/sandboxes` | Filesystem permissions | compose:782, :797 |
| Backups | `boss_community_backups` volume (hourly `pg_dump`, 0600); `scripts/install/backup.sh` archives | **Not encrypted.** `backup.sh` archives `.env` (holds `BOSS_KMS_MASTER_KEY`), the identity volume (holds `master.key`) and the database together; optional S3 upload sets no server-side encryption | services/backup_scheduler.py:1-24, :216-223, :278; scripts/install/backup.sh:22-23, :212, :335 |

Retention defaults: activity (`agent_turns`, `app_logs`) 30 days; run ledger (`run_events`) 400
days; security audit 400 days (minimum 30); egress log 30 days; telemetry windows 7-90 days
(services/activity_retention.py:28, :43-49; services/ledger_retention.py:27-29; config.py:1930-1931;
identity/hygiene.py:29-30; services/telemetry_retention.py:9-20). Receipts have no retention
prune (config.py:868-871). Workflow step inputs/outputs have no documented purge.

## 6. Tenancy

One organisation per install, with many projects (docs/community/FEATURES.md:20, :40;
docs/community/RELEASE_NOTES_v1.0-rc6.md:74). Separate business units that must not see each
other's data need separate installs.

## Related

- [THREAT_MODEL.md](THREAT_MODEL.md) · [CONTROLS.md](CONTROLS.md) ·
  [QUESTIONNAIRE_CAIQ_V4.md](QUESTIONNAIRE_CAIQ_V4.md)
- [docs/security/SECURITY_REVIEW_PACK.md](../security/SECURITY_REVIEW_PACK.md) — the earlier,
  shorter pack for a guided preview
