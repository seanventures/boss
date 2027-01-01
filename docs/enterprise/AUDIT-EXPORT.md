# Audit export and the signed evidence bundle

How to get the security audit trail out of BOSS — as JSON, as CSV, and as a **signed evidence
bundle** an auditor can verify offline — and what the org's **data-residency** tag records.
Background on the log itself (append-only, hash-chained, written in the same transaction as the
change): [Identity administration](../community/IDENTITY_ADMIN.md#the-security-audit-log).

All three exports go through one door (`boss_engine/identity/audit.py` `export`), so every export
verifies the hash chain first, declares when its row cap cut the range (`truncated`), and records
an `audit.exported` event **in the same transaction** — there is no export without its record.
Everything in an export was redacted at write time: no secret, token, assertion or password is in
the log to begin with, and a class-style guard
(`engine/tests/test_identity_audit_export_scrub.py`, a security guard that runs in every tier)
proves no credential shape the redactor knows survives into any export format.

## Formats

| Format | Route | Who |
| --- | --- | --- |
| JSON bundle | `POST /v1/identity/audit/export` | Owner, Admin, Auditor (`audit:export`) |
| CSV | `POST /v1/identity/audit/export/csv` | same |
| Signed evidence bundle (zip) | `POST /v1/identity/audit/evidence` | same |

All three take optional `since` and `until` (ISO-8601) query parameters.

**JSON** is the canonical bundle: every event in range oldest-first, the chain verification
result, the chain head (`anchor`), and the hash recipe, so it can be re-verified offline.

**CSV** is the same events, one row per event, under stable columns (`id`, the hashed fields,
`prev_hash`, `hash`, `hash_alg`); `details` is a JSON cell. Cells that could execute as a
spreadsheet formula (`=`, `+`, `-`, `@`, tab) are prefixed with a quote, so an attacker-typed
user agent cannot run in Excel.

## The evidence bundle

`POST /v1/identity/audit/evidence` answers a zip (`boss-audit-evidence/1`) of these four files:

| File | Holds |
| --- | --- |
| `audit.json` | the JSON bundle above |
| `audit.csv` | the CSV above |
| `manifest.json` | org, period, event count, `truncated`, the chain verification as of export, the chain anchor, the org's **data-residency** tag, a `sha256` + size for each payload file, and the signing key (`kid` + public Ed25519 JWK) |
| `manifest.sig` | base64 Ed25519 signature over `manifest.json`'s exact bytes |

**Attachments.** A caller can add its own files under `attachments/<lowercase path>` with
`evidence_bundle(..., attachments={name: bytes})`. For example, a Solution Pack adds its
regulator report (see [Regulatory change](../packs/REG-CHANGE.md)). Each attachment is listed
in `manifest.json` (`files` with sha256 and size, plus `attachments`), so the signature covers
it and the verifier checks it like the core files. A name outside `attachments/`, a `..`
segment or an upper-case name is refused. With no attachments the bundle is the four files
above.

Each org has one active **evidence signing key** (Ed25519), created at the first evidence export
and reused after that; the private half is vault ciphertext, in its own table
(`identity_audit_evidence_keys`) so it can never verify a run/actor token and vice versa. Pin the
public JWK (from the manifest, or the table) out of band on first receipt: later bundles must be
signed by the same `kid` unless you rotated it deliberately.

### Verify a bundle — offline

```bash
python -m boss_engine.identity.audit_export verify bundle.zip
```

No database, no network. Exit 0 and `"ok": true` means: the signature verifies over
`manifest.json` with the embedded public key; every listed file's sha256 and size match; the zip
holds nothing unlisted; `audit.json` agrees with the manifest (org, count); sequence numbers
increase; each row's `prev_hash` names the row before it; and every **unkeyed** chain link
(`hash_alg` 1) re-computes. The same checks are callable as
`boss_engine.identity.audit_export.verify_bundle(path_or_bytes)`.

**Keyed links** (`hash_alg` 2, HMAC under the org's chain key) cannot be re-computed without that
key; the verifier counts them and says so. Re-verify the live chain on the install
(`POST /v1/identity/audit/verify`) — the bundle embeds that verification's result as of export
time, and the daily chain anchors in the activity log expose any later truncation.

Tamper behaviour is tested exhaustively (`engine/tests/test_identity_audit_evidence_bundle.py`):
a changed payload byte, a re-written manifest, a smuggled extra file, a dropped event, a missing
file and a missing signature each turn the verifier red with words, never an exception.

### Solution Pack events in the bundle

A Solution Pack app keeps its own audit log (the Case Management pack's is append-only and
hash-chained in the pack database). Each of its events is also written to this log as one generic
event, `pack.audit_event`, in the same transaction, so it rides in every export and evidence
bundle with no second export path. Its `details` carry only ids and enums: `pack_id`, the pack
`action`, `object_type` and `object_id`, the actor's pack role, and `pack_event_hash` (the pack
event's own chain hash, which reconciles the two logs). Diffs, reasons, notes and SAR content stay
in the pack log. The Case Management pack's auditor export embeds this bundle beside its evidence
packs (`packs/case-management/app/api/case_decisions/auditor_export.py`).

## The org data-residency setting

| Action | Route | Who |
| --- | --- | --- |
| Read | `GET /v1/identity/org/residency` | any signed-in role (`org:read`) |
| Set / clear | `PUT /v1/identity/org/residency` `{"region": "eu", "note": "..."}` (`region: null` clears) | Owner, Admin (`org:update`, step-up) |

The region is a short lowercase tag (`us`, `eu`, `uk`, `apac`, `us-gov`, ... — any
`[a-z][a-z0-9-]{1,31}` tag). Every change is audited (`policy.changed`, setting
`data_residency`, old and new value), and every evidence bundle's manifest records the tag that
was set at export time.

**What it does today — and does not.** The tag is a *recorded declaration*, not an enforcement
boundary:

- it IS stored per org, surfaced in the API, stamped into every evidence bundle (so a bundle
  from the wrong install is visibly wrong), and audited on change;
- it does NOT move data, choose storage locations, route model or egress traffic, or refuse
  requests from other regions. BOSS is self-hosted: where the data lives is decided by where the
  operator runs Postgres, the API and the model endpoints (see
  [Air-gapped install](AIR-GAPPED-INSTALL.md) and
  [Enterprise network](../community/ENTERPRISE_NETWORK.md) for keeping traffic inside your
  boundary). Regional pinning of outbound services is future work; nothing in the console or the
  exports implies otherwise — every surface repeats this disclosure.

## Retention and prune

`POST /v1/identity/audit/prune` (Owner, step-up, 30-day floor) is the only deletion: it writes a
checkpoint event carrying the hashes needed to keep the remaining chain verifiable, so a pruned
log still exports and verifies. Export before you prune when your retention program needs the
raw rows.
