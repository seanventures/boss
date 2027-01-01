# Regulatory gaps and governed remediation (Phase 3)

Code: `engine/boss_engine/services/regulatory/gaps/`. API: `apps/api/app/routers/regulatory_gaps.py`.
Everything here is deterministic: no model, no network.

## Inputs (plain dicts, extra keys ignored)

- `obligations`: the current register, each `{id, title, modality?, critical?}` (`obligation_id`/`key` also read).
- `diff`: `{from_version, to_version, added[], changed[], removed[]}`. Items are obligations or bare ids; a changed item may be `{before, after}`. This is the shape of `diff_versions` from the obligations stream.
- `mappings`: `{obligation_id, control_id, status}`. Only `confirmed` counts as cover; `proposed` and `rejected` do not.
- `controls`: `{id, title, owner, code_links[]}`, plus an optional separate control-to-code list `{control_id, path}`.

## Gaps

| Kind | When | Default severity |
|---|---|---|
| UNCOVERED | a current obligation has no confirmed control | high (medium if the obligation already existed) |
| IMPACTED | a changed obligation has confirmed controls | medium: review the controls |
| STALE | a removed obligation still has confirmed controls | low: they may be retired |

Severity drops one step for `should`/`may` obligations and rises one for critical ones. A gap id is
`gap_` plus a hash of kind, obligation and both versions, so re-running the analysis yields the same ids.

## Remediation

`remediate_gap(gap, starter=..., store=...)` builds a request and hands it to the injected build starter. In production the starter is `TaskIntakeStarter`, a task through the same intake every governed build starts from, with its dedupe key `regulatory-gap:<gap id>` (one gap never starts two builds).

Risk tier (`classify`):

- config-only: tier 2, config-only gates;
- code: tier 2, normal gates (the engine raises a build to tier 3 itself when its plan changes a declared sensitive path in `boss.risk.yaml`);
- anything that mentions auth, approvals, payments, credentials, permissions or identity in the obligation, control code links or planned paths: tier 3.

The link `gap -> build -> PR -> evidence -> obligation` lives in `GapStore`. `record_build_outcome` (called when the build ends) stores the PR and evidence on the obligation and resolves the gap; a failed build reopens it. `chain()` returns the row for the report.

## API

- `POST /v1/regulatory/gaps/analyze` (`use_synthetic: true` loads the fictional v1 to v2 rulebook change)
- `GET /v1/regulatory/gaps`, `GET /v1/regulatory/gaps/{id}`
- `POST /v1/regulatory/gaps/{id}/remediate`
- `POST /v1/regulatory/gaps/outcome`

Reads need `work_item:read`, writes `work_item:manage`, both project-scoped; every write emits an audit event.

## Limits

The store is in process memory (no schema change: `db/*.sql` is a tier 3 path). Persisting gaps and links, and calling `record_build_outcome` from the build-completion hook, are follow-ups once the obligation register has its tables.
