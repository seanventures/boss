# Secrets handling

How BOSS stores, resolves, hides and logs secrets, checked against the code on `main`. The
intended rule is **references, not values**: agents, workflows, packs and configuration hold a
pointer to a secret, and the value is read from a store only when it is used. Most of BOSS works
this way. Some values do live outside a store, and the last two sections list them.

Paths are relative to this file. `ET` = `engine/tests`, `AT` = `apps/api/tests`.

## 1. Two stores, two keys

BOSS has two encrypted stores. They use different master keys.

| Store | Holds | Encryption | Master key lives in | Code |
|---|---|---|---|---|
| **Identity vault** (`identity_vault_items`) | People's OAuth connections (GitHub, Google), the GitHub App private key, OIDC client secrets, TOTP secrets, run/actor signing keys, app secrets per environment, legacy PATs | AES-256-GCM envelope: a random data key per row, wrapped by the master key; associated data binds each ciphertext to its item, owner, provider and kind, so a ciphertext copied to another row fails to decrypt. Only `vault.py` decrypts; no plaintext fallback | `BOSS_MASTER_KEY_FILE` (default `/var/lib/boss/identity/master.key`, mode 0600, on the `boss_community_identity` volume; created once at first install). Only its key check value is in the database. Helm: a pre-created Kubernetes Secret mounted read-only | [identity/vault.py](../../engine/boss_engine/identity/vault.py); [ET/test_identity_agents_vault_and_grants.py](../../engine/tests/test_identity_agents_vault_and_grants.py) |
| **Secret references** (`secret_refs` + a backend) | Connection credentials, deploy host keys, model keys saved in the console, MCP server sign-ins, agent-proposed secrets | Depends on the backend (next table). The default `database` backend stores AES-256-GCM ciphertext in `secret_material` **with no associated data** | `BOSS_KMS_MASTER_KEY` in `.env` (the installer generates it), or `BOSS_KMS_MASTER_KEY_FILE`. If neither is set, BOSS generates a key and stores it **in the same table** as the ciphertext (see §8) | [services/secret_backends.py](../../engine/boss_engine/services/secret_backends.py) (`DatabaseBackend`, `LocalVaultBackend`); [ET/test_installer_writes_the_kms_master_key.py](../../engine/tests/test_installer_writes_the_kms_master_key.py) |

Rotation of the identity vault master key: `boss identity rotate-master-key --new-key-file F`
re-wraps every data key ([identity/cli.py](../../engine/boss_engine/identity/cli.py)). There is
**no equivalent command for `BOSS_KMS_MASTER_KEY`**.

Run payloads (transcripts, step outputs) have a third, separate scheme with per-run data keys and
pluggable key providers (file, Vault Transit, AWS KMS, GCP KMS, Azure Key Vault):
[identity/run_data_keys.py](../../engine/boss_engine/identity/run_data_keys.py),
[identity/key_providers.py](../../engine/boss_engine/identity/key_providers.py). The threat model
lists run payload encryption as in progress (R1 in
[THREAT_MODEL.md](../enterprise/THREAT_MODEL.md#residual-risks)).

## 2. Reference format

A reference is a `secret_refs` row. Its credential form is `<kind>:<key>`, parsed by
`SecretRefService.parse_credential_ref`
([services/secret_refs.py](../../engine/boss_engine/services/secret_refs.py)).

| Kind | Backend | Where the value is |
|---|---|---|
| `database` | `DatabaseBackend` | Ciphertext in Postgres (`secret_material`) |
| `infisical` | `InfisicalBackend` | A bundled or external Infisical project (optional compose profile) |
| `vault` | `VaultKvBackend` | HashiCorp Vault or OpenBao KV (`BOSS_VAULT_ADDR`, `BOSS_VAULT_TOKEN`) |
| `platform_secret_store` | `PlatformSecretStoreBackend` | An operator's secret store over HTTP |
| `local_vault` | `LocalVaultBackend` | AES-256-GCM files under `BOSS_SECRETS_DIR/vault/` |
| `local_runner` | `FileBackend` | A 0600 file on the BOSS host (group/world-readable files are refused) |
| `env` | `EnvBackend` | An environment variable of the BOSS process (read-only) |
| `identity_github` | `IdentityGitHubBackend` | Nothing stored: a 1-hour GitHub App installation token minted at use |

Other reference shapes that point into these: `{secret_ref: <id>}` for a contract-test header
([tools/builtin.py](../../engine/boss_engine/tools/builtin.py), `_SECRET_HEADER`), an MCP server's
`secret_ref_id` ([services/mcp_registry.py](../../engine/boss_engine/services/mcp_registry.py)), a
deploy target's named requirement bound to a reference (`POST /v1/deployment-targets/{id}/secrets`),
and an app secret binding (`app_secret_bindings`, value in the identity vault;
[templates/secrets.py](../../engine/boss_engine/templates/secrets.py)).

Guards on references:

- An `env` key must be a variable name, never a value, and can never name one of BOSS's own
  secrets (master keys, database URL, API keys); a file reference can never name
  `/proc/self/environ`, the identity directory or the master key
  ([services/env_refs.py](../../engine/boss_engine/services/env_refs.py);
  [AT/test_a_secret_reference_never_names_boss_own_secrets.py](../../apps/api/tests/test_a_secret_reference_never_names_boss_own_secrets.py),
  [ET/test_a_secret_key_is_not_a_path.py](../../engine/tests/test_a_secret_key_is_not_a_path.py)).
- Reference metadata that looks like raw material (`token`, `password`, `*_secret`, …) is refused
  with "store a SecretRef instead"; `*_ref` fields must parse as references
  (`_validate_metadata`; [ET/test_secret_refs_have_one_checked_way_in.py](../../engine/tests/test_secret_refs_have_one_checked_way_in.py)).
- Agent instructions that contain a credential are refused by line, never echoed
  ([services/agent_instructions.py](../../engine/boss_engine/services/agent_instructions.py);
  [AT/test_instructions_never_carry_a_secret.py](../../apps/api/tests/test_instructions_never_carry_a_secret.py)).
- A build's diff and an imported app are scanned for committed secrets before deploy
  ([templates/secret_scan.py](../../engine/boss_engine/templates/secret_scan.py)).

We found **no save-time check** that refuses a literal secret in a workflow spec, a custom step or
a pack manifest. References are the supported way; a literal typed there is stored as typed
(it is still redacted from output, §5).

## 3. Writing a secret, and who can read it

- **Write-through.** `POST /v1/secrets` and `POST /v1/secrets/keypair` hand the value to the
  backend and keep only a reference, a fingerprint (for SSH keys), the **last 4 characters**
  (values of 8+ characters), and a version row. A keypair returns only its public half
  ([services/secrets_service.py](../../engine/boss_engine/services/secrets_service.py),
  [apps/api/app/main.py](../../apps/api/app/main.py) `put_secret_endpoint`).
- **No read-back API.** There is no endpoint that returns a secret value. `GET /v1/secrets`,
  `GET /v1/secrets/{id}` and `GET /v1/apps/{app_key}/secrets` return metadata only
  ([apps/api/app/routes_templates.py](../../apps/api/app/routes_templates.py)). One exception: a
  demo-login password BOSS itself generated for a preview is shown to the app's owner
  (`demo_login_values`, [templates/secrets.py](../../engine/boss_engine/templates/secrets.py)).
- **Permissions.** `secret:read_metadata` (owner, admin, operator) and `secret:manage`
  (owner, admin; step-up; not delegable). `app_secret:live` (owner, admin) is needed for a live
  deploy key, and a live key is used only after a person approves
  ([identity/permissions_gen.py](../../engine/boss_engine/identity/permissions_gen.py)).
- **Agents never supply a value.** An agent can propose a secret (`propose_secret`); the tool has
  no value argument. A person types it on the decision card
  (`POST /v1/secret-proposals/{decision_id}/store`); a plain Approve without a value is refused
  ([services/secret_proposals.py](../../engine/boss_engine/services/secret_proposals.py);
  [ET/test_secret_proposals_871.py](../../engine/tests/test_secret_proposals_871.py)).

## 4. When values are resolved, and where they go

All references become values in one function, `resolve_secret_ref`
([services/secret_backends.py](../../engine/boss_engine/services/secret_backends.py)), at the
moment of use. It checks, in order: the reference exists; it belongs to the project it is used for,
or is shared to that project's workspace or org; its status is usable (`active`, `rotating`,
`rotation_due`); a person- or agent-scoped reference is used only by that person or agent; the
stored material was written for this reference. Then it reads the backend, writes an access row,
and registers the value for run redaction. An org- or workspace-scoped value is then bound to its
provider's hosts, so it cannot be sent elsewhere (`_hold_to_provider`;
[ET/test_a_stored_model_key_stays_on_its_destination.py](../../engine/tests/test_a_stored_model_key_stays_on_its_destination.py)).

Where the resolved value is used:

| Secret | Resolved in | Reaches the agent sandbox? |
|---|---|---|
| Model API key or subscription login | The api/worker process, held by the loopback model proxy | **No.** The session gets `boss_mdl_…`, a run token valid for the session plus 15 min (at least 75 min), usable only on that provider's model paths ([services/model_proxy.py](../../engine/boss_engine/services/model_proxy.py), [services/subscription_shield.py](../../engine/boss_engine/services/subscription_shield.py); [ET/test_an_agent_session_never_holds_the_model_key.py](../../engine/tests/test_an_agent_session_never_holds_the_model_key.py), [ET/test_subscription_logins_stay_out_of_the_sandbox.py](../../engine/tests/test_subscription_logins_stay_out_of_the_sandbox.py)) |
| MCP server sign-ins | The MCP gateway on loopback, at call time | **No.** The session gets a `boss_mcpgw_…` token per run ([services/mcp_gateway.py](../../engine/boss_engine/services/mcp_gateway.py); [ET/test_mcp_gateway_814.py](../../engine/tests/test_mcp_gateway_814.py)) |
| GitHub / Bitbucket credentials | The `egress` container, per request | **No.** The sandbox gets a `boss_egr_…` run credential; egress strips it and injects a per-run, down-scoped installation token ([apps/egress/boss_egress/proxy.py](../../apps/egress/boss_egress/proxy.py); [ET/test_egress_never_sends_a_credential_to_another_host.py](../../engine/tests/test_egress_never_sends_a_credential_to_another_host.py)) |
| App secrets (test, generated, live) | The engine when it starts a preview, app-start proof or deploy | **Yes, by design**, as environment variables of the app being run. Live keys are deploy-only ([templates/run_env.py](../../engine/boss_engine/templates/run_env.py)) |
| Deploy host SSH keys, kubeconfigs | The api/worker process during a governed deploy | No |

The sandbox's own environment is deny-by-default: master keys, the database URL, API keys and
cloud keys are not passed
([services/agent_env.py](../../engine/boss_engine/services/agent_env.py),
[services/sandbox_identity.py](../../engine/boss_engine/services/sandbox_identity.py);
[ET/test_identity_f1_sandbox_boundary.py](../../engine/tests/test_identity_f1_sandbox_boundary.py)).
Known limits of this (from [SECURITY_REVIEW_PACK.md §3](SECURITY_REVIEW_PACK.md#3-secrets)): on a
host without the sandbox helper the agent runs as the control plane's uid; the legacy micro-VM
contract v1.0 carries a Claude token into the guest; the sandbox fence accepts all loopback (R28).

## 5. Redaction

Three layers, all applied to output, not to what the model sees in code:

1. **Log filter** at the logging root of every process that imports the audit module: removes
   credential-named keys and headers, BOSS token shapes, JWTs, `Bearer`/`Basic` values, and every
   literal secret the install is configured with
   ([identity/redaction.py](../../engine/boss_engine/identity/redaction.py);
   [AT/test_no_secret_leaves_the_log.py](../../apps/api/tests/test_no_secret_leaves_the_log.py),
   [ET/test_identity_audit_redaction.py](../../engine/tests/test_identity_audit_redaction.py)).
2. **Pattern redaction** of provider token shapes, private keys, connection-URL passwords and
   `NAME=value` assignments
   ([services/redaction.py](../../engine/boss_engine/services/redaction.py);
   [ET/test_redaction_masks_every_credential.py](../../engine/tests/test_redaction_masks_every_credential.py)).
3. **Exact-value redaction per run**: every value `resolve_secret_ref` hands out is registered with
   its base64 and URL-encoded forms, and scrubbed to `[SECRET]` from turns, tool logs, telemetry,
   trace payloads and PR/MR text (GitHub, GitLab, Bitbucket, Azure DevOps adapters)
   ([services/run_secret_redaction.py](../../engine/boss_engine/services/run_secret_redaction.py);
   [ET/test_run_secret_redaction_866.py](../../engine/tests/test_run_secret_redaction_866.py)).

Limits: the exact-value registry is **process memory**, so it covers values resolved in the same
process that writes the output; values shorter than 8 characters are not registered (pattern
redaction still applies); a value is forgotten an hour after its run releases it. The model
provider receives whatever code and tool output the agent reads; content masking toward the model
is opt-in and not applied to code.

## 6. Access logging

Every resolution, resolved or refused, appends one `secret_access_events` row: reference, project,
run, person, agent, principal, version, outcome, reason. Never the value. The table is append-only
(update and delete raise). Identical accesses within 60 s are one row. BOSS's own by-name reads of
install credentials are logged under `system:boss` (or `store:<key>` when no reference row exists).
Read it at `GET /v1/secrets/{id}/access-log?project_id=…`
([services/secret_access_log.py](../../engine/boss_engine/services/secret_access_log.py);
[ET/test_secret_access_log_865.py](../../engine/tests/test_secret_access_log_865.py)). Writes emit
`secret.written` events with name, backend and fingerprint only. A log row that cannot be written
never fails the resolution.

## 7. Rotation

- **Re-save** a secret under the same name: a new version row, same reference; parked steps that
  were waiting on a credential are retried.
- **Overlap**: a reference can be `rotating` with `overlap_expires_at` and
  `supersedes_secret_ref_id`, so old and new both work until the overlap ends; `revoked` and
  `disabled` stop use at once (`PATCH /v1/secret-refs/{id}`).
- `rotation_due_at` is a date field. **Nothing rotates third-party secrets automatically** and we
  found no job that moves a reference to `rotation_due`.
- Rotated automatically: GitHub App installation tokens (1 h), OAuth refresh tokens in the
  identity vault (single-flight refresh), model-proxy and MCP-gateway run tokens (per session),
  per-run egress credentials. Console API keys rotate at
  `POST /v1/identity/me/api-keys/{id}/rotate`.
- Identity vault master key: `boss identity rotate-master-key`. `BOSS_KMS_MASTER_KEY`: no command.

## 8. Where values exist outside a store

Stated plainly, for a standard Compose install unless noted.

| Where | What | Protection | Evidence |
|---|---|---|---|
| **`.env` on the host** (install directory) | Database passwords (owner, app, backup, self-test roles), `BOSS_KMS_MASTER_KEY`, `BOSS_IDENTITY_SERVER_KEY`, `BOSS_API_KEY`, `BOSS_WORKER_API_KEY`, the legacy console password, provider API keys given at install (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, …), `CLAUDE_CODE_OAUTH_TOKEN`, Infisical `INFISICAL_ENCRYPTION_KEY` / `AUTH_SECRET` / machine-identity token | File mode 0600, installer runs under `umask 077`; plaintext | [install.sh](../../install.sh) (`ENV_FILE`, `chmod 600`); THREAT_MODEL R27 |
| **Container environments** | The same values, passed by compose into `api`, `worker`, `egress`, `model-gateway` and others | Readable by root in the container, `docker inspect`, `docker compose exec` | [community-compose.yml](../../scripts/install/community-compose.yml) (`environment:` blocks) |
| **Identity volume** | `master.key` (identity vault KEK), `egress-service.key` | 0600 file on a named volume, mounted into api, worker, egress, model-gateway | [community-compose.yml](../../scripts/install/community-compose.yml) |
| **`env` and `local_runner` references** | The value is a host env var or a host file | As the host protects them | §2 |
| **Database, `secret_material`** when `BOSS_KMS_MASTER_KEY` is unset | The generated key row `__boss_master_key__` sits next to the ciphertext; health reports `key_mode=auto_provisioned`. The installer always sets the key; **the Helm chart does not pass `BOSS_KMS_MASTER_KEY`**, so a Helm install takes this path unless the operator adds it through `extraEnv` | A database copy alone decrypts these secrets | [secret_backends.py](../../engine/boss_engine/services/secret_backends.py) (`_ensure_provisioned_key`, `health`); [deploy/helm/boss/templates/configmap.yaml](../../deploy/helm/boss/templates/configmap.yaml), [values.yaml](../../deploy/helm/boss/values.yaml) |
| **Database, `run_egress_secrets.secret_value`** | A per-run outbound secret set with `PUT /v1/runs/{run_id}/egress-secret` is stored **as plaintext text** | Database access control only | [services/run_egress.py](../../engine/boss_engine/services/run_egress.py) (`put_run_secret`); [db/schema.sql](../../db/schema.sql) (`run_egress_secrets`); [apps/api/app/routers/gap_1265.py](../../apps/api/app/routers/gap_1265.py) |
| **Database, `secret_refs.metadata.last4`** | Last 4 characters of each saved value | Metadata readers (`secret:read_metadata`) | [secrets_service.py](../../engine/boss_engine/services/secrets_service.py) (`_metadata`) |
| **Full backup** (`scripts/install/backup.sh`) | `.env` (including `BOSS_KMS_MASTER_KEY` and database passwords), the database dump, the identity volume | Encrypted by default (age, GPG, or built-in AEAD with an operator key kept outside the archive); `master.key` is split into a separate escrow file; `CLAUDE_CODE_OAUTH_TOKEN` and `CODEX_AUTH_JSON` are blanked; S3 uploads use server-side encryption. **`BOSS_KMS_MASTER_KEY` stays inside the archive with the ciphertext it protects**; `--allow-unencrypted-local` disables encryption | [backup.sh](../../scripts/install/backup.sh), [backup_archive.py](../../scripts/install/backup_archive.py) (`BLOCKED`); [scripts/tests/test_encrypted_backups_1530.py](../../scripts/tests/test_encrypted_backups_1530.py) |
| **Scheduled hourly backups** | `pg_dump -Fc` of the database into the `boss_community_backups` volume (and optional S3 with server-side encryption) | **Not encrypted by BOSS** on disk. Contains ciphertext tables, plaintext `run_egress_secrets`, and the auto-provisioned key when `BOSS_KMS_MASTER_KEY` is unset | [services/backup_scheduler.py](../../engine/boss_engine/services/backup_scheduler.py) |
| **App containers** | App secrets as environment variables of previews and deploys | As the app's runtime protects them | [templates/run_env.py](../../engine/boss_engine/templates/run_env.py) |
| **Process memory** | Resolved values in the api/worker process, the egress token cache, the model proxy | Lifetime of the process / token | §4 |

Note: the "Newer check" block in [SECURITY_REVIEW_PACK.md](SECURITY_REVIEW_PACK.md) and R20 in the
threat model say `backup.sh` archives are unencrypted. That was true when written; encryption by
default has since landed. The key placement point above still applies.

## 9. What to do on your install

- Keep `.env`, the identity volume and backups on encrypted disks with host access limited to
  administrators. Prefer console-saved model keys over install-time env keys.
- Confirm `BOSS_KMS_MASTER_KEY` is set in every api and worker process (the database backend's
  `health()` reports `key_mode=configured` then). On Helm, add it from a Kubernetes Secret through
  `api.extraEnv` and `worker.extraEnv`.
- Use an external store (`vault` or `infisical`) for project secrets if your policy needs one.
- Run full backups with `--age-recipient` or `--gpg-recipient`; store scheduled dumps on an
  encrypted volume or bucket.
- Do not use `PUT /v1/runs/{run_id}/egress-secret` for production credentials until it stores a
  reference.
