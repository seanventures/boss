# BOSS architecture for security reviewers

What runs, where it listens, what it holds, and where the trust boundaries are. Checked against
the code on `main` at the end of December 2026. Where this page and older pages
([SECURITY_REVIEW_PACK.md](SECURITY_REVIEW_PACK.md),
[../enterprise/ARCHITECTURE_AND_DATA_FLOWS.md](../enterprise/ARCHITECTURE_AND_DATA_FLOWS.md))
disagree, this page was checked later. Data movement is in [DATA_FLOWS.md](DATA_FLOWS.md).

"compose" below means [scripts/install/community-compose.yml](../../scripts/install/community-compose.yml)
(`compose:<line>`). "config" means [engine/boss_engine/config.py](../../engine/boss_engine/config.py).

BOSS is self-hosted. The customer runs it on infrastructure they control. The project runs no
service in the data path and has no remote access to an install.

There are two deployment shapes, and they are **not** equivalent:

1. **Docker Compose on one Linux host** (the installer's path, `install.sh`). This is the shape
   the sandbox, egress fence and credential-injection controls below were built and tested for.
2. **Helm chart** ([deploy/helm/boss](../../deploy/helm/boss/)). It deploys only the API and
   worker pods against an external Postgres. See [Helm chart](#helm-chart) for what it leaves out.

## Compose services

All BOSS images are built on the host from [Dockerfile.community](../../Dockerfile.community)
(Python base images and Node base image pinned by digest). The database image is built from
`scripts/install/db-image/Dockerfile`.

### Always started

| Service | What it runs | Listens | Holds / mounts | Evidence |
|---|---|---|---|---|
| `db` | Postgres 16 with pgvector and Apache AGE. All BOSS state. | `127.0.0.1:5432` on the host; `db:5432` on the compose network | volume `boss_community_pg` | compose:78-158 (port :138) |
| `api` | FastAPI control plane (`apps.api.serve`); runs builds and previews as child processes in per-run sandboxes; runs the schema migration at start | `${BOSS_API_BIND:-127.0.0.1}:8000`, preview origin `${BOSS_PREVIEW_BIND:-127.0.0.1}:3001` | identity volume (vault master key), run-data keyring, repos, sandboxes, backups, artifacts, CLI login homes (`.codex`, `.claude`, `.grok`) | compose:416-935 (ports :862, :864; volumes :865-911) |
| `worker` | Job runner (`apps.worker.boss_worker.main`); leases jobs, runs agent reasoning loops, asks the API to run builds | none | same as `api` minus backups, sandboxes and build-host volumes | compose:979-1333 |
| `egress` | `boss-egress`: git/GitHub API reverse proxy on 8090 that injects per-run credentials; allowlisted HTTPS CONNECT proxy on 8091 for sandboxes | compose network only (no published port) | identity volume **read-only**; Bitbucket, GitLab and package-registry credentials in its environment | compose:1466-1578 |
| `model-gateway` | Central streaming model gateway (`boss_model_gateway`) on 8092 for microVM/agent-host lanes | compose network only | the install's `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, Azure OpenAI key in its environment; identity volume read-only | compose:1585-1640 |
| `mcp-tools` | BOSS's built-in MCP servers in one process: devops-reference 8765, web-intel 8770, doc-render 8771, service-desk mock 8772, AML and DQ sample mocks 8773/8774 | compose network only | artifacts volume | compose:1338-1404; [tools/mcp_tools_mux.py](../../tools/mcp_tools_mux.py) |
| `kg-mcp` | Knowledge-graph MCP server (`boss_engine serve-mcp --http`) on 8790 | compose network only; refuses to start without `BOSS_MCP_HTTP_TOKEN` | connects to Postgres as `boss_app` | compose:1410-1460 |
| `build-services` | A throwaway Postgres on 5433 for builds' own tests: one role and database per run, data on tmpfs | compose network only | superuser password in a volume readable by root and `boss` only | compose:160-199 |

### Optional (Compose profiles)

| Service | Profile | Listens | Notes | Evidence |
|---|---|---|---|---|
| `web` | `web` (the installer enables it) | `127.0.0.1:3000` | Next.js console. Forwards the person's identity cookies to the API; adds no `Authorization` header. | compose:1720-1773; [apps/web/app/v1/[...path]/route.ts](../../apps/web/app/v1/%5B...path%5D/route.ts) |
| `prometheus` | `web`, `monitoring` | not published | OTLP and remote-write receivers on, no auth, compose network only | compose:331-347 |
| `grafana` | `web`, `monitoring` | `127.0.0.1:3300` | **Anonymous Viewer, no login** for anyone who can reach the port | compose:351-379 |
| `build-runner` | `build-runner` | none | Same image, entrypoint and sandbox fence as `api`; owns long builds so an API restart does not end them; no owner DB credential | compose:937-977 |
| `runner` | `runner` | none published (8095 internal) | Owns coding-agent processes; same sandbox fence; no database access | compose:1647-1718 |
| `infisical` + `infisical-redis` | `secrets` | Infisical `127.0.0.1:8080` | Secret store. **Image tags are not pinned** (`infisical/infisical:latest-postgres`, `redis:7-alpine`) | compose:286-323 |
| `mailpit` | `mail` | `127.0.0.1:8025` | Local test inbox; mail sent to it never leaves the host | compose:385-394 |
| `registry` | `toolchains` | `127.0.0.1:5000` | Local registry for captured toolchain images, no TLS, loopback only | compose:403-414 |
| `db-test` | `dev` | `127.0.0.1:55700` | Developer/test Postgres; not used by a normal install | compose:225-278 |

### Host-side helpers (outside Compose)

| Helper | What it does | Trust | Evidence |
|---|---|---|---|
| `boss steward` | Pulls typed, expiring, Ed25519-signed jobs from the API (one verb from an allow-list) and acts on host Docker images, volumes and backups under its own label gate | The API holds the signing seed (secret store, else the `system_state` table). The steward pins the public key on first use (trust on first use). Whoever controls the API can sign host jobs. | [engine/boss_engine/services/host_jobs.py](../../engine/boss_engine/services/host_jobs.py) (module docstring); [scripts/install/steward.py](../../scripts/install/steward.py) (`pinned_key`, `pin_key`) |
| Self-fix installer | On a development install, pulls an approved self-fix with a signed install ticket and rebuilds the host's BOSS images | Same: the control plane issues the tickets | [engine/boss_engine/services/self_fix_install.py](../../engine/boss_engine/services/self_fix_install.py); [scripts/install/self_fix.sh](../../scripts/install/self_fix.sh) |

No container mounts the Docker socket. Host actions go through these pull-based helpers only.

### Networks and ports

- The compose file declares **no `networks:`**. Every service is on one default bridge network.
  Isolation between BOSS services rests on authentication (database passwords, bearer tokens,
  service keys), not on network segmentation. Any BOSS container can open a TCP connection to any
  other.
- Published ports bind `127.0.0.1` by default. Only the API (`BOSS_API_BIND`) and the preview
  origin (`BOSS_PREVIEW_BIND`) can be widened by a setting (compose:859-864). Web, Postgres,
  Infisical, Grafana, mailpit and the registry stay on loopback.
- BOSS serves plain HTTP. TLS to browsers and clients is the operator's reverse proxy
  ([docs/community/hostname.md](../community/hostname.md)).
- `api` and `worker` map `host.docker.internal` to the host (compose:916, :1332) so they can reach
  a local Ollama. That also means those processes can reach any service listening on the host's
  bridge address.

## Trust boundaries

```mermaid
flowchart LR
  subgraph Outside["Outside the install"]
    B[Browser]
    C[CLI / MCP clients<br/>API keys]
    WH[Webhook senders]
    GH[GitHub / GHES / Bitbucket / GitLab]
    MP[Model providers]
    PKG[Package registries]
    CX[Connectors you add:<br/>tickets, chat, SMTP, SIEM, OTLP, S3]
  end

  subgraph Host["Customer host"]
    TLS[Operator TLS proxy]
    subgraph Net["Compose default network (no segmentation)"]
      WEB[web :3000]
      API[api :8000 / preview :3001]
      WK[worker]
      DB[(db :5432)]
      EG[egress :8090 git / :8091 CONNECT]
      MG[model-gateway :8092]
      MCP[mcp-tools :8765-8774]
      KG[kg-mcp :8790]
      BS[(build-services :5433)]
      subgraph SB["Sandbox: per-run uid 61000-61999 inside api / build-runner / runner"]
        AG[Agent CLI, build, tests]
        MPX[Loopback model proxy<br/>boss_mdl_ run token]
      end
    end
    ST[boss steward<br/>host helper]
  end

  B --> TLS --> WEB -->|person's cookie| API
  C --> TLS --> API
  WH -->|HMAC| API
  API --> DB
  WK --> DB
  WK -->|worker credential| API
  API --> SB
  AG -->|run token| MPX
  MPX -->|real key| MP
  AG -->|boss_egr_ credential| EG -->|per-run token| GH
  AG -->|CONNECT allowlist| EG --> PKG
  EG -.->|model hosts on default allowlist| MP
  AG --> BS
  API --> MCP
  API --> MG --> MP
  API -->|unfenced| MP
  WK -->|unfenced| MP
  API --> CX
  WK --> CX
  ST -->|pulls signed jobs| API
```

| # | Boundary | Crossed by | Control | Where it is weaker than it looks |
|---|---|---|---|---|
| B1 | Network → API | Browsers (via `web`), CLI/MCP clients, SCIM, SSO callbacks, inbound webhooks | Transport auth on every `/v1` request (`BOSS_REQUIRE_API_AUTH=true`, compose:587, config `require_api_auth`); one permission check per route ([identity/authz.py](../../engine/boss_engine/identity/authz.py) `check`, [apps/api/app/identity_guard.py](../../apps/api/app/identity_guard.py)) | TLS is the operator's job. The pre-claim bootstrap `BOSS_API_KEY` is Owner-equivalent until the first Owner claims (see below). |
| B2 | `web` → API | The console server | Forwards only the person's identity cookies and CSRF headers, strips identity-bearing headers, adds no key | `BOSS_API_KEY` is still passed into the `web` container's environment (compose:1753) even though the proxy does not use it |
| B3 | Services → Postgres | api, worker, egress, model-gateway, kg-mcp | Separate roles: `boss_app` (rows only, no DDL/trigger changes), `boss_backup` (read-only), `boss_selftest`; the owner `boss` is used only by the migration and removed from the API's environment ([engine/boss_engine/db_roles.py](../../engine/boss_engine/db_roles.py); compose:470-489) | **No TLS** on this hop in Compose. `boss_app` can still UPDATE/DELETE every non-audit table. |
| B4 | Sandbox → everything | Agent CLIs, builds, tests, previews | Per-run unprivileged uid; iptables owner-match fence; loopback limited to the run's own ports, Docker DNS and the model proxy ([scripts/sandbox/entrypoint.sh](../../scripts/sandbox/entrypoint.sh)) | Same kernel and container as the control plane; not a VM. Fence opens the API (8000), egress (8090/8091), build-services (5433) and link ports on the compose network. |
| B5 | Sandbox → internet | git, package managers, agent CLIs | GitHub only via the credential-injecting proxy; everything else via the CONNECT allowlist ([apps/egress/boss_egress/connect.py](../../apps/egress/boss_egress/connect.py) `DEFAULT_ALLOW`, `NEVER`) | Default allowlist includes model-provider hosts and public package registries, which are also exfiltration paths (see DATA_FLOWS.md). |
| B6 | Control plane → internet | api, worker, egress, model-gateway, mcp-tools | Per-feature guards: SSRF-safe client for identity fetches ([identity/http.py](../../engine/boss_engine/identity/http.py)), host allowlists for ticket connectors, private-address refusal for MCP, web-intel and SIEM | These processes are **not** network-fenced. Their outbound reach is whatever the host allows. |
| B7 | Control plane → host | `boss steward`, self-fix installer | Signed, expiring, single-use jobs/tickets; helper-side label gates | The API holds the signing keys; a compromised API can issue host jobs. |

## Identity, authentication, authorization

Entry points, all in [engine/boss_engine/identity/](../../engine/boss_engine/identity/) unless noted:

| Credential | How it is checked | Evidence |
|---|---|---|
| Browser session | `__Host-boss_session` cookie (Secure, HttpOnly, SameSite=Lax, no Domain); CSRF: Origin = public origin, `Sec-Fetch-Site`, `X-Boss-CSRF` = HMAC(session) | [sessions.py](../../engine/boss_engine/identity/sessions.py) `set_cookie_header`; [authn.py](../../engine/boss_engine/identity/authn.py) `check_csrf` |
| Sign-in methods | Password (argon2id), passkeys (WebAuthn), TOTP, email links, OIDC (PKCE, nonce, JWKS), SAML 2.0 SP, social presets | [passwords.py](../../engine/boss_engine/identity/passwords.py), [webauthn.py](../../engine/boss_engine/identity/webauthn.py), [totp.py](../../engine/boss_engine/identity/totp.py), [email_signin.py](../../engine/boss_engine/identity/email_signin.py), [sso_oidc.py](../../engine/boss_engine/identity/sso_oidc.py), [sso_saml.py](../../engine/boss_engine/identity/sso_saml.py), [social.py](../../engine/boss_engine/identity/social.py) |
| Provisioning | SCIM 2.0 (cannot set roles; deprovision ends sessions) | [scim.py](../../engine/boss_engine/identity/scim.py) |
| API keys | Prefixed keys with 32 random bytes and a CRC32 checksum (a typo is refused before any database access); stored as SHA-256 hashes; shown once | [api_keys.py](../../engine/boss_engine/identity/api_keys.py); `authn.py` `parse_api_key` |
| Worker | Short-lived vault-minted worker credential (`BOSS_WORKER_EPHEMERAL_CREDENTIALS=true`, TTL 3600 s) | compose:595-596; [services/worker_credentials.py](../../engine/boss_engine/services/worker_credentials.py) |
| Run tokens | DPoP-bound run tokens for calls an agent makes on a person's behalf; permission is the intersection at every hop | [tokens.py](../../engine/boss_engine/identity/tokens.py), [dpop.py](../../engine/boss_engine/identity/dpop.py), [delegation.py](../../engine/boss_engine/identity/delegation.py) |
| Agent hosts | `BossHost` proof against a pinned certificate with single-use jti | `authn.py` `_host_proof`; [services/fleet_ca.py](../../engine/boss_engine/services/fleet_ca.py) |
| Legacy bridges | Pre-claim `BOSS_API_KEY` (Owner set before the first claim, Owner set minus identity writes after, nothing after the 30-day cutoff); shared console password and `BOSS_CONSOLE_AUTH=network` on older installs | [legacy.py](../../engine/boss_engine/identity/legacy.py) (module docstring, `LEGACY_CUTOFF_DAYS`); `install.sh` generates the bootstrap key into `.env` |
| Internal services | `BOSS_MCP_TOOLS_TOKEN` for mcp-tools, `BOSS_MCP_HTTP_TOKEN` for kg-mcp, egress service key file | [services/mcp_auth.py](../../engine/boss_engine/services/mcp_auth.py); compose:520, :1443, :763 |

Authorization: roles `owner`, `admin`, `operator`, `viewer`, `auditor` plus custom roles, bound
to people or groups at org or project scope; one decision point, enforced by default
(`BOSS_AUTHZ_MODE=enforce`, config `authz_mode`). See [identity/authz.py](../../engine/boss_engine/identity/authz.py),
[identity/bindings.py](../../engine/boss_engine/identity/bindings.py),
[identity/roles.py](../../engine/boss_engine/identity/roles.py).

Tenancy: one organisation per install with many projects. Business units that must not see each
other's data need separate installs.

## Where state lives

| State | Store | Protection at rest | Evidence |
|---|---|---|---|
| Everything BOSS knows: projects, runs, step inputs/outputs, agent transcripts, decisions, receipts, audit log, secret ciphertext | Postgres volume `boss_community_pg` | Disk encryption is the customer's. Run content is plaintext unless run-data encryption is on (below). | compose:1809 |
| Identity vault (TOTP secrets, connected accounts, signing keys, audit HMAC keys) | Postgres `identity_vault_items` | AES-256-GCM; per-row key wrapped by the master key in `/var/lib/boss/identity/master.key` on its own volume | [identity/vault.py](../../engine/boss_engine/identity/vault.py); compose:689-698 |
| Connection and app secrets (secret references) | Postgres `secret_material` (default), Infisical, HashiCorp Vault KV, local encrypted files | AES-256-GCM under `BOSS_KMS_MASTER_KEY` (written to `.env` by the installer). Without it, BOSS generates a key and stores it **in the same database** (`key_mode=auto_provisioned`) | [services/secret_backends.py](../../engine/boss_engine/services/secret_backends.py) `DatabaseBackend`, `health`; [services/secret_refs.py](../../engine/boss_engine/services/secret_refs.py) |
| Run data (build saved files, trace payloads) | Postgres | **Opt-in** (`BOSS_RUN_DATA_ENCRYPTION=on`): per-run AES-256-GCM keys wrapped by a file keyring on its own volume or Vault Transit / AWS KMS / GCP KMS / Azure Key Vault. Transcripts, briefs and conversations stay plaintext even when on. | [identity/run_data_keys.py](../../engine/boss_engine/identity/run_data_keys.py); compose:701-721 |
| Repositories | `boss_community_repos` (bare repos, local projects' only copy until published); per-build clones in `boss_community_sandboxes` | Filesystem permissions; sandbox run dirs 0711 roots | compose:895, :911 |
| CLI subscription logins | `boss_community_cli_home`, `_claude_home`, `_grok_home` volumes shared by api, worker, runner | Filesystem permissions; not copied into sandboxes | compose:904-908 |
| `.env` | Install directory on the host, mode 0600 | Plaintext: DB passwords, `BOSS_KMS_MASTER_KEY`, provider API keys, bootstrap API key, subscription tokens if set there | `install.sh` (`.env` writer) |
| Backups | `boss_community_backups` (hourly `pg_dump -Fc`, files 0600); `scripts/install/backup.sh` archives | Scheduled dumps: **not encrypted**. `backup.sh`: encrypted by default (age, GPG or built-in AEAD) | [services/backup_scheduler.py](../../engine/boss_engine/services/backup_scheduler.py); [scripts/install/backup.sh](../../scripts/install/backup.sh) |
| Vigil run folders | `boss_community_vigil` (or S3) | Filesystem; 21-day retention; not in `backup.sh` | compose:880, :1848 |

## Sandboxes and the egress fence

- **Provider.** Default `BOSS_SANDBOX_PROVIDER=local`: a per-run unprivileged uid from
  61000-61999 inside the `api` (or `build-runner` / `runner`) container, started through the
  `boss-sandbox-exec` helper ([Dockerfile.community](../../Dockerfile.community), `setcap` on
  the helper). MicroVM execution is frozen by default (`BOSS_MICROVM_CLAIMS_FROZEN=true`,
  compose:808).
- **Isolation mode.** Compose sets `BOSS_SANDBOX_ISOLATION=required` (compose:748): a build never
  runs as the control plane's uid. The code default when unset is `auto`, which runs the build
  **unisolated** if the helper or fence is missing and only logs a warning
  ([services/sandbox_identity.py](../../engine/boss_engine/services/sandbox_identity.py) `mode`,
  and the acquire path that returns `None` under `auto`).
- **Network fence.** The container entrypoint starts as root with `NET_ADMIN`, installs
  iptables/ip6tables owner-match rules for the uid pool, writes a root-owned marker, then drops to
  `boss` for good ([scripts/sandbox/entrypoint.sh](../../scripts/sandbox/entrypoint.sh) header
  comment and `fence_ipv6`). A sandbox uid may reach: its own loopback port slice, Docker DNS,
  the loopback model proxy, and on the compose network only ports 8000, 8090, 8091, the
  build-services port and link ports. If the host cannot install the rules,
  `BOSS_SANDBOX_NETWORK=enforce` holds every build; `off` lets builds reach the container's
  networks.
- **Sealed sub-pool.** The top 100 uids (acceptance checks) get loopback only: no API, no
  egress, no DNS (entrypoint.sh, `SEALED_RANGE`).
- **Not fenced:** the api, worker, egress, model-gateway and mcp-tools processes themselves.

## Model gateway and model proxy

There are two credential boundaries for model calls, sharing one implementation
([engine/boss_engine/services/streaming_model_gateway.py](../../engine/boss_engine/services/streaming_model_gateway.py)):

- **Loopback model proxy** (the default lane in Compose). The process that starts an agent
  session runs a proxy on `127.0.0.1`; the session gets a `boss_mdl_` run token and a base URL.
  The proxy accepts only the provider's model paths, strips inbound credentials, adds the real
  key or subscription login, and forwards to a fixed upstream. The token lives
  `max(BOSS_CODE_AGENT_TIMEOUT_SECONDS, 3600) + 900` seconds (75 minutes by default) and is
  revoked when the session ends ([services/model_proxy.py](../../engine/boss_engine/services/model_proxy.py)
  `session_ttl`, `MIN_TTL_SECONDS`, `TTL_GRACE_SECONDS`).
- **Central `model-gateway` service** for microVM guests and agent hosts: hashed handles bound to
  run, fence epoch and VM, per-call budget reservation, ledger and audit rows. On a default
  Compose install with microVMs frozen, this service is largely idle: the local lane goes through
  the loopback proxy, and `BOSS_MODEL_PROXY_VIA_GATEWAY` (which would route it through the
  gateway) is not forwarded by the compose file.
- Control-plane engines (native, OpenAI and provider lanes, chat, decisions) call providers
  directly from the api/worker process with the key in that process.

## MCP tool servers

| Server | Where | Auth | Outbound |
|---|---|---|---|
| Built-in (`mcp-tools`): devops-reference, web-intel, doc-render, service-desk / AML / DQ mocks | `mcp-tools` container | `BOSS_MCP_TOOLS_TOKEN` required ([services/mcp_auth.py](../../engine/boss_engine/services/mcp_auth.py) `wrap_mcp_tools_app`) | web-intel fetches agent-chosen URLs with a private-address guard and a browser that cannot connect on its own ([tools/mcp_web_intel_server.py](../../tools/mcp_web_intel_server.py) "outbound guard"); web search defaults to Exa's hosted MCP endpoint without a key |
| Knowledge graph (`kg-mcp`) | `kg-mcp` container | Bearer token; outside agents use scoped `boss_ext_` keys | Postgres only |
| Customer-registered HTTP MCP servers | Called from api/worker | Per-server credentials resolved server-side | Private addresses refused unless allowed per server or in `BOSS_OUTBOUND_ALLOW_PRIVATE` ([services/mcp_registry.py](../../engine/boss_engine/services/mcp_registry.py) `allow_private_destination`) |
| Customer stdio MCP templates | Spawned as containers (`docker run -i --rm`, network `none` unless the template says otherwise) | — | [services/mcp_stdio_supervisor.py](../../engine/boss_engine/services/mcp_stdio_supervisor.py) |
| BOSS's own MCP server for client agents | `boss_engine serve-mcp` | API key or token to the API | [engine/boss_engine/mcp/server.py](../../engine/boss_engine/mcp/server.py) |

## Helm chart

[deploy/helm/boss](../../deploy/helm/boss/) renders: an API Deployment, a worker Deployment,
optional per-version worker pools, a ClusterIP Service, optional Ingress, HPA/KEDA, PDBs, a
ServiceAccount (token not automounted) and NetworkPolicies. Pods run as uid 10001, non-root,
`readOnlyRootFilesystem`, all capabilities dropped, seccomp `RuntimeDefault`
([values.yaml](../../deploy/helm/boss/values.yaml) `api.securityContext`). Postgres (and
optionally Redis) are external; the master key comes from a pre-created Secret
([templates/api-deployment.yaml](../../deploy/helm/boss/templates/api-deployment.yaml)).

What a reviewer should know:

- **Not deployed by the chart:** `egress`, `model-gateway`, `web`, `mcp-tools`, `kg-mcp`,
  `build-services`. The credential-injecting GitHub proxy and the sandbox CONNECT allowlist
  therefore do not exist in a Helm install.
- **No sandbox fence.** The pods drop `NET_ADMIN` and run non-root, so the entrypoint cannot
  install the iptables rules and the helper's file capabilities cannot be used. The chart does not
  set `BOSS_SANDBOX_ISOLATION`, so the code default `auto` applies, which runs work unisolated when
  isolation is unavailable. The chart also does not set `BOSS_ENABLE_CODE_TASK`, whose code
  default is `false` (config `enable_code_task`), so code tasks are off unless the operator turns
  them on via `extraEnv`. Treat the chart as a control-plane deployment, not a build runtime.
- **NetworkPolicies are broad by default.** API ingress allows any namespace
  (`namespaceSelector: {}`); egress allows TCP 443 and the Postgres port to `0.0.0.0/0`
  ([templates/networkpolicy.yaml](../../deploy/helm/boss/templates/networkpolicy.yaml);
  `networkPolicy.*Cidr` in values.yaml). Narrow them.
- Postgres `sslMode` is `require` in values.yaml and `verify-full` in
  [values-ha.yaml](../../deploy/helm/boss/values-ha.yaml). Ingress TLS is empty by default.
- The chart references images at `ghcr.io/boss-ai/boss-api` and `boss-worker`. No workflow in
  this repository publishes those images; build and push your own.
- The worker readiness and liveness probes only check that an environment variable is set
  ([templates/worker-deployment.yaml](../../deploy/helm/boss/templates/worker-deployment.yaml)).
- The chart has no migration Job and gives the pods only the `boss_app` URL; how the schema is
  created and upgraded on Helm is not shown in the chart.
