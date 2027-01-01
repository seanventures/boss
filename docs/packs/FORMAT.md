# The Solution Pack format (`boss-pack.yaml`)

A **Solution Pack** is one installable, versioned bundle: an app starter built to the app
runtime contract, a domain model plus synthetic seed data, exportable BOSS workflows, role
agents with skills and MCP grants, guardrails, integrations with mock providers, an ops pack,
evidence commitments, docs and acceptance tests. Customers customize only through a
**configuration overlay** — they never fork, so pack upgrades keep their customizations.

The format is owned by `engine/boss_engine/packs/` (schema, validator, integrity, overlay
merge, install service) and served at `/v1/solution-packs` (`apps/api/app/routers/
solution_packs.py`). The living example is `examples/packs/hello-pack/boss-pack.yaml`, which
exercises every part of the manifest; `overlay.example.yaml` beside it is a customer overlay.

> `/v1/packs` is the older role/spec-pack surface (`services/specpack.py`). Solution Packs are
> the whole bundle and mount beside it, not under it.

## The manifest

`boss-pack.yaml` is one YAML mapping, validated against the JSON Schema in
`boss_engine/packs/schema.py` (`MANIFEST_SCHEMA`). Every section is required:

| Section | Holds |
| --- | --- |
| `pack` | `id`, `name`, semver `version`, `description`; optional `publisher`, `license`, `min_boss_version` |
| `app.starter` | the app starter: `path`, `runtime_contract`, optional `start_command`, `health_path` |
| `app.web` (optional) | the pack's web apps for the central viewport check (`.github/workflows/pack-viewport.yml`): each a `path`, optional `env` (its mock mode), `start_command`, `ready_path`, `routes`, `params` (values for dynamic route segments). A `web/` folder with a package.json or index.html is checked without an entry; an entry adds only what the check cannot infer |
| `domain` | `entities` (fields may name a `data_class`) and `seed_data` — synthetic rows only, never real customer, company or person data |
| `workflows` | each with an `export` of a versioned `format` (`boss-workflow-export/vN`) and a `path` or inline `definition` |
| `agents.roles` | role agents: `key`, `name`, `skills`, `mcp_grants` (`server`, `scopes`) |
| `guardrails` | `risk_policy` (a `boss.risk.yaml` path or inline), `maker_checker` (+ rules), `approval_limits`, `data_classes`, `retention` (+ per-data-class overrides) |
| `integrations` | `connectors` and the `mock_providers` that stand in for them |
| `ops` | `metrics`, `dashboards`, `alerts`, `runbooks`, `vigil_tasks`; optional `components`, `slos` and the strict `format: boss-pack-ops/v1` companion contract ([OPS.md](OPS.md)) |
| `evidence` | `audit_trail.events`, `evidence_pack_export.format`, `control_mapping` |
| `docs` | the pack's documents (`title`, `path`) |
| `acceptance_tests` | what "installed and working" means (`id`, `description`, `kind`) |
| `overlay_schema` | **what a customer overlay may set** (below) |
| `integrity` | the content checksum and the optional signature (below) |

Beyond the schema, the validator cross-checks references: a seed row's entity exists, a
field's `data_class` and a retention override's `data_class` are declared, a maker-checker
rule's and an approval limit's role is a declared agent role, and a mock provider mocks a
declared connector. `validate_manifest` returns **every finding at once**, each as
`<json-path>: <message>`.

The inner shape of a workflow export and of a connector contract belong to their own streams;
the manifest holds a small local interface for each (the versioned `format` marker plus an
opaque payload / a free `kind` word) so packs validate today and tighten when those formats
land.

### Sections in their own file

A section may be kept in a file of its own inside the pack and referenced by path
(`INCLUDABLE_SECTIONS` in `validator.py`: `ops` today):

```yaml
ops:
  include: ops/ops.yaml      # relative to the pack root; never outside it
  sha256: <hex>              # optional: pins the file's content
```

`validate_manifest(manifest, base_dir=<pack dir>, warnings=[])` reads the file and checks it like
the inline section. A file that is not present (yet) is a warning, and that section is not
checked; a path that leaves the pack, a file that is not a YAML mapping, or a `sha256` mismatch
is an error. The manifest checksum covers the stub, and `sha256` extends it to the file.

## The configuration overlay

An overlay is `{section: {key: value}}` over a closed section list — `roles`, `limits`,
`fields`, `forms`, `rules`, `branding`, `integrations`. Which keys exist, their types and
defaults are the pack's own `overlay_schema`:

```yaml
overlay_schema:
  limits:
    keys:
      bulk_send_limit_usd: {type: number, default: 10}
```

A customer overlay may set only declared keys, with values of the declared type; anything else
is refused key by key (`overlay_invalid`). The configuration a project effectively runs on is
the pack's defaults with the overlay on top (`effective_config`, returned by the status API).

## Upgrade semantics: the 3-way merge

`POST /v1/solution-packs/{pack_id}/upgrade` merges three points: the **base** (installed)
manifest, the **new** manifest, and the customer's **overlay** (the one sent, or the stored
one). Conflicts are **reported, never silently dropped**:

| Kind | When | Resolution |
| --- | --- | --- |
| `changed_default` | the new version changed the default of a key the customer also overrode | the customer's value is kept; the conflict carries `base_value`, `new_value`, `overlay_value` for review |
| `removed_key` | the customer set a key the new version no longer declares | the value leaves the merged overlay but is preserved in the conflict report |

A key only the pack changed takes the new default; an override that equals the new default is
no conflict. The conflict list lands on the install row, in the upgrade response and in the
audit event, and `GET .../status` keeps showing it until the next upgrade.

## Integrity

- **Checksum (required to install):** `integrity.checksum = "sha256:<hex>"` over the
  manifest's canonical JSON — every key but `integrity`, sorted keys, compact separators,
  UTF-8 (`boss_engine.packs.integrity`). A pack whose content does not match its checksum is
  refused with `pack_integrity_refused` ("checksum mismatch — … modified after it was sealed,
  or corrupted in transit"). `seal()` is what a publisher runs last.
- **Signature (optional):** `integrity.signature = {algorithm: hmac-sha256, key_id?, value}` —
  HMAC-SHA256 over the checksum string, keyed by a secret shared out of band. When the install
  configures `BOSS_PACK_VERIFY_KEY`, a pack must carry a signature and it must verify;
  unsigned, unknown-algorithm and wrong-key packs are refused. With no key configured, only
  the checksum is enforced. Key material never appears in logs or errors.

## The API

All under `/v1/solution-packs`; reads are `pack:read`, writes are `pack:install` (owner/admin
only, step-up). Every operation — refusals included — is audited through the event log
(`solution_pack.installed` / `.upgraded` / `.uninstalled` / `.refused` in `events`). Audit
payloads carry what was **stored** (read back from the install row), and a refusal event
carries a stable `reason_code` — the full human reason goes back to the caller in the HTTP
answer, and the event fan-out never carries text an outsider wrote.

| Operation | Route |
| --- | --- |
| List installs | `GET /v1/solution-packs?project_id=` |
| Inspect (dry run, writes nothing) | `POST /v1/solution-packs/inspect` `{project_id, manifest_yaml}` |
| Install | `POST /v1/solution-packs/install` `{project_id, manifest_yaml, overlay?}` |
| Upgrade (3-way merge) | `POST /v1/solution-packs/{pack_id}/upgrade` `{project_id, manifest_yaml, overlay?}` |
| Uninstall | `POST /v1/solution-packs/{pack_id}/uninstall` `{project_id, retention: keep\|purge}` |
| Status + effective config + conflicts | `GET /v1/solution-packs/{pack_id}/status?project_id=` |

Uninstall's retention choice: `keep` keeps the install row (status `uninstalled`) and the
project's data — a later install revives it; `purge` deletes the install row. The audit trail
stays either way. Install state is one row per `(project, pack)` in `solution_pack_installs`
(`db/schema.sql`).

## Tests

- `engine/tests/packs/test_pack_manifest_validates.py` — the schema, good and broken manifests
- `engine/tests/packs/test_pack_integrity.py` — checksum, tamper refusal, signatures
- `engine/tests/packs/test_pack_overlay_merge.py` — the overlay rules and the 3-way merge
- `apps/api/tests/test_solution_packs_api.py` — the flows over HTTP, authZ, the audit trail
