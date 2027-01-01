# Case core: model, state machines, ingest, queues

The case-core of the Case Management pack (`case-mgmt-aml`). The product spec is the source of
truth; this page is how the code meets it, and the surface the other streams build on.

## Layout

| Path | What it is |
| --- | --- |
| `boss-pack.yaml` | The manifest (Solution Pack format). Generated: `app/tools/build_manifest.py` |
| `overlays/case-mgmt-aml.example.yaml` | A customer overlay |
| `app/api/case_mgmt/config.py` | Overlay keys, defaults, value rules, the frozen rules |
| `app/api/case_mgmt/model.py` | The entities (one dataclass per table) |
| `app/api/case_mgmt/statemachine.py` | The alert and case machines, four-eyes, the limits matrix |
| `app/api/case_mgmt/service.py` | `CaseCore`: every write, with its audit event, in one transaction |
| `app/api/case_mgmt/ingest.py` | File drop and REST ingest, dedupe, scoring, routing |
| `app/api/case_mgmt/queues.py` | Routing, SLA timers, queue stats, breach risk |
| `app/api/case_mgmt/scoring.py` | The deterministic score and its breakdown |
| `app/api/case_mgmt/audit.py` | The hash-chained audit log |
| `app/api/case_mgmt/store.py` | `MemoryStore` and `PgStore` |
| `app/api/case_mgmt/seed.py` | The synthetic bank (`generate_seed`, `load_seed`) |
| `app/api/case_mgmt/api.py` | The HTTP API (FastAPI) |
| `app/migrations/0001_case_core.sql` | The tables. Generated: `app/tools/gen_migration.py` |
| `tests/` | The acceptance tests (given/when/then, SPEC §12) |

## Overlay keys

The pack format gives an overlay seven flat sections. The spec's dotted keys map onto them
one to one:

| Spec key | Overlay key |
| --- | --- |
| `org.name`, `branding.*` | `branding.org_name`, `branding.logo`, `branding.primary_color`, `branding.evidence_footer` |
| `roles.<role>.sso_groups`, `.display_name` | `roles.<role>_sso_groups`, `roles.<role>_display_name` |
| `limits.matrix`, `limits.users.*.max_exposure`, `alert.fp_close_requires_checker` | `limits.matrix`, `limits.users_max_exposure`, `limits.fp_close_requires_checker` |
| `alert.types`, `alert.reason_codes`, `case.outcomes`, `fields.alert`, `fields.case` | `fields.alert_types`, `fields.alert_reason_codes`, `fields.case_outcomes`, `fields.alert_fields`, `fields.case_fields` |
| `forms.case_checklist` | `forms.case_checklist` |
| `org.base_currency`, `org.timezone`, `queues`, `sla.*`, `case.*`, `scoring.*`, `ingest.dedupe_window_days`, `screening.*` (but provider), `ai.*`, `sar.*`, `retention.*`, `export.pii`, `auditor.pii_unmasked`, `qa.*`, `vigil.*`, `notifications.*` | `rules.<dots as underscores>` |
| `ingest.sources`, `screening.provider`, `core_banking.provider` | `integrations.ingest_sources`, `integrations.screening_provider`, `integrations.core_banking_provider` |

The rules no overlay can change (four-eyes, admin approvals, agent decisions, removing audit
events, retention below the floor without a reason, SAR visibility) have no key at all, so the
generic validator refuses them; `config.FROZEN_RULES` holds the reason the Customization Agent
explains. `config.merge()` also checks the values the generic validator cannot see (bands
ascending, weights summing to 1, a queue's shape, a custom field's data class, no `admin` in an
approver chain, SAR filing and reopen always the MLRO's).

## State machines

`POST /v1/packs/case-mgmt/alerts/{id}/transition` and `.../cases/{id}/transition` take
`{action, ...payload}`. The refusal order is fixed:

1. an agent identity: **403** `agent_cannot_decide` (agents make no transition at all);
2. an action the state does not offer: **409** with `allowed`;
3. a role that may not: **403** `role_not_permitted`;
4. a missing field or a failed guard: **409** `guard_failed` with the reason ("You are the
   maker: ...").

Every 403 writes `auth.denied`. A user outside the SAR circle who tries a SAR action gets a
**404**, so the SAR's existence does not leak.

Alert actions: `claim`, `assign {assignee_id}`, `release`, `close_fp {reason_code, note}`,
`approve`, `return {comment}`, `promote` (creates the case), `link_case {case_id}`,
`reopen {reason}`. Case actions: `start`, `escalate {reason}`, `propose {outcome,
reason_code}`, `approve`, `return {comment}`, `reject {comment}`, `mark_ready`,
`record_filing {external_ref, filed_at}`, `withdraw {reason}`, `close`, `reopen {reason}`,
`set_legal_hold {on}`. After the last approval the system moves the case on by itself
(`approved` to `sar_drafting` or `closed`).

### Approvals

`propose` fixes the decision's **approval chain** from `limits.matrix` (by decision kind, band
and exposure; a recommended SAR/STR is `sar_recommendation`, a checker then the MLRO). An
approver at or above the due tier, within their personal `max_exposure`, satisfies it. Anyone
else on the ladder (checker, then mlro) "approves and routes": the approval is recorded, and
the decision goes to the next tier (`decision.routed_next_tier`). The maker, a narrative
editor, someone who already approved a tier, and an admin can never approve.

## Extending it (for the other streams)

```python
core.case_machine.add_guard("propose", screening_guard)   # fn(case, ctx) -> reason | None
core.on_transition(hook)              # hook(kind, record, from_state, to_state, effects)
core.policy = MyApprovalPolicy(...)   # required_chain(), personal_limit()
```

`Case.narrative_editor_ids` is where the narrative stream records editors (they count as
makers); `Case.sar_id`, `decision_id`, `narrative_id` and `evidence_pack_ids` are the
references the decisions and investigator streams fill.

## Ingest

Sources are `integrations.ingest_sources[]`. A drop (`sftp`, `folder`) is polled through the
Phase 1 pack connector `mock_file_drop` (`Ingester.poll_drop`); CSV, JSON Lines and the
connector's JSON alert files are read. A file is idempotent on its SHA-256 and moves to
`processed/` (with `<name>.errors.csv` for rejected rows) or `rejected/`. REST is
`POST /v1/packs/case-mgmt/alerts` (at most 1,000 per batch, `Idempotency-Key` required), or a
pull through `mock_rest` (`Ingester.pull_rest`). Counts reconcile on `ingest.file_processed`.

## Seed

`seed.generate_seed(seed=42, customers=200, days=120)` is the synthetic bank Northbank (sample).
`seed.load_seed(core)` loads it through the real ingest and state machines on the seed's own
clock. The result has 300 alerts in every type and band, and ALR-000123 is J1's alert: it scores
82, routes to AML – High risk and stays queued. There are 41 cases, so J1's promotion is
CASE-2026-0042: 26 closed and 15 open, two of them SAR cases. The seed also tags names for
screening (Counterparty 7 `screen:sanction`, Customer F `screen:pep`) and plants one memo that
gives instructions, which must be read as data. `samples/alerts_sample_100.csv` and
`alerts_sample_98_2_bad.csv` are `seed.sample_csv()` output (AT-01, AT-02).

## Running it

`cd app/api && python3 -m case_mgmt.serve` needs `DATABASE_URL` and refuses to start without
it (the in-memory store is for tests only and is never picked automatically). Attachment bytes
live in Postgres (`cm_blobs`, content-addressed and immutable), so every worker reads them. It
also reads `CASE_MGMT_OVERLAY`, `CASE_MGMT_TOKEN_DIGESTS` (a file of SHA-256 digests mapped to user
ids, never tokens) and `CASE_MGMT_SEED=42`. It binds the first internal port of the app runtime
contract. The SLA scheduler calls `POST /v1/packs/case-mgmt/sla/tick` with a service identity.

## Unrouted

An alert no queue takes lands in `Unrouted` (SLA 24 h). It is a Vigil finding: add a queue
whose `alert_types` and `rule` cover it, through the Customization Agent.
