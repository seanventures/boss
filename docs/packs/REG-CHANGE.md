# Pack 2: Regulatory change to controls

Phase 3 of the [Solution Packs roadmap](ROADMAP.md). A rule change comes in; the pack shows which
obligations changed, which controls cover them, what is missing, how each gap is remediated
through a governed BOSS build, and who attested that each control works.

The pack is built in four streams, each with its own section below:

| Stream | Builds |
| --- | --- |
| `feat/p3-ingest` | rulebook PDF/HTML ingestion into the obligation register (knowledge graph) |
| `feat/p3-mapping` | obligations to the control library, and controls to systems and code (code graph) |
| `feat/p3-gaps` | gap analysis, and remediation of each gap as a governed BOSS build |
| `feat/p3-attest` | attestation, the regulator-ready report, and the pack's UI (this section) |

## Attestation, report and UI (`feat/p3-attest`)

Code: `packs/regulatory-change/app/api/reg_attest/` (Python, the pack API) and
`packs/regulatory-change/app/web/` (React views).

### The interface it reads

Attestation only reads the register, the control library and the gaps, through
`reg_attest/interface.py`:

- `RegisterSource`: `obligations()`, `controls()`, `mappings()`, `implementations(control_id)`,
  `evidence(control_id)` and `gaps()`. It returns frozen records (`Obligation`, `Control`,
  `Implementation`, `Evidence`, `Mapping`, `Gap`).
- `Directory`: `manager_of(user)`, `users_with_role(role)` and `display_name(user)`, used for
  escalation.

Until the ingest, mapping and gaps streams land, `StubRegister` and `StubDirectory` stand in, seeded
by `samples.py`. That seed is a fictional regulation with two versions, one changed obligation and
one new one. A graph-backed `RegisterSource` replaces the stub without any change to attestation.

### Attestation workflow

- **Owners.** A compliance admin or the compliance lead assigns one owner per control. An open
  attestation follows its control to a new owner.
- **Schedule.** Periods follow the calendar. The default cadence is quarterly, the overlay can
  change it, and a control can set its own. An attestation opens for the period that has just
  ended, and it's due `attestation_due_days` after that period ends. Opening is idempotent.
- **Signing.** Only the owner can sign. A signature records:
  - the statement, which is always required;
  - at least `attestation_min_evidence` evidence links, each an evidence id of this control, an
    `https://` link or a `boss://` reference (anything else is refused);
  - the signer and the time;
  - a SHA-256 digest over all of the above.
- **Maker-checker.** The overlay applies it to `all` controls, to `high_risk` ones (the default) or
  to `none`. The checker holds the checker role and is never the signer. Returning an attestation
  needs a reason, and the owner then signs again.
- **Exceptions.** An owner can attest that the control did **not** work as designed
  (`outcome: exception`). An exception needs no evidence, because the statement is the record. It
  never counts as attested: the compliance lead is told at once, and it keeps escalating until it's
  closed. Closing it takes someone other than the person who raised it, holding the checker or lead
  role, with a note and evidence of the fix. The history keeps that the period had an exception.
- **Escalation.** An overdue attestation escalates in three steps:
  1. on the due date, the owner is notified, or the checkers if the attestation is waiting on
     review;
  2. after `escalation_manager_days`, the owner's manager is told, or the fallback role if the owner
     has no manager;
  3. after `escalation_lead_days`, the compliance lead is told.

  Each step fires once, in order, and a late run fires every step it missed. A step with nobody to
  tell falls through to the compliance lead, so no escalation is dropped.
- **Audit.** Every action, refusals included, is one event in an append-only, hash-chained log
  (`audit.py`). A changed, dropped or reordered event breaks `verify_events`.

### Overlay keys

The keys are declared in `packs/regulatory-change/overlay-fragment.attestation.json`, which the
pack's `boss-pack.yaml` merges into its `overlay_schema`. A test holds that file equal to the code.

| Key | Default |
| --- | --- |
| `rules.attestation_cadence` (monthly, quarterly, semiannual, annual) | quarterly |
| `rules.attestation_due_days` | 15 |
| `rules.attestation_min_evidence` | 1 |
| `rules.escalation_manager_days` / `rules.escalation_lead_days` | 7 / 14 |
| `rules.attestation_maker_checker` (all, high_risk, none) | high_risk |
| `roles.attestation_checker_role` | compliance_reviewer |
| `roles.compliance_lead_role` | compliance_lead |
| `roles.owner_manager_fallback_role` | control_owner_manager |
| `roles.attestation_admin_role` | compliance_admin |

**Frozen rules.** No overlay can make the statement optional, let the signer review their own
attestation, switch off the lead step or switch off auditing. An overlay that tries is refused with
the reason.

### The regulator-ready report

`report.build_report` produces `boss-regchange-report/1`: one row per obligation, each carrying its
controls, their implementations, the evidence, the current attestation and the attestation
history. You can filter it by regulation, version and status. The statuses, worst first, are
`gap`, `exception`, `overdue`, `unowned`, `pending` and `attested`.

- **Every live obligation in scope appears.** One with no control, or with an open gap, is a `gap`
  row; it's never left out. Retired obligations are counted but not listed.
- **`completeness`** lists the unmapped obligations, open gaps, and controls with no owner, no
  evidence, an open exception or no current attestation. `complete` is true only when all of those lists are empty.
- **JSON export** is canonical and carries `content_sha256`. `verify_report_json` recomputes it, so
  a changed byte is caught.
- **CSV export** has one row per obligation and control. Cells are formula-safe: a cell that starts
  with `=`, `+`, `-`, `@`, a tab or a carriage return gets a leading quote.
- **PDF export** is deterministic: the same report always gives the same bytes.
- **The signed evidence bundle.** `bundle_attachments(report, audit)` produces
  `attachments/regulatory-change/report.json`, `report.csv`, `report.pdf` and
  `attestation-audit.json`. These go
  into the org's signed evidence bundle (`boss-audit-evidence/1`, [audit export](../enterprise/AUDIT-EXPORT.md))
  through `evidence_bundle(attachments=...)`. Each attachment is listed in the manifest with its
  sha256 and size, so the Ed25519 signature covers it and the offline verifier checks it.

### API (`/v1/packs/reg-change`)

| Route | Who |
| --- | --- |
| `GET /me`, `GET /obligations`, `GET /controls/{id}`, `GET /gaps`, `GET /report`, `GET /report.pdf`, `GET /report.csv` | any signed-in role (exports are audited) |
| `GET /attestations/inbox` | anyone; it shows what that person has to attest, review or chase |
| `POST /attestations/{id}/submit` | the control's owner |
| `POST /attestations/{id}/review` | a checker who isn't the signer |
| `POST /attestations/{id}/close` | a checker or the lead who didn't raise the exception |
| `PUT /controls/{id}/owner`, `POST /schedule/run` | compliance admin or lead |
| `GET /audit` | auditor, admin or lead |

A refusal returns `{code, reason}`: 403 for a role or four-eyes refusal, 404 when the thing is
missing, 409 for a wrong state and 422 for invalid input. The app runtime authenticates the caller;
`build_app(state, resolve_actor)` takes that resolver as a parameter.

### UI

The views are the inbox, the obligation register, the control detail (its mapping, implementation,
evidence, attestation history with signer, checker and digest, and the audit trail), the gap list
and the report (the completeness check plus JSON and PDF exports).

- **Layout.** Mobile first. At 375 px, tables read as labelled cards; from 768 px they're real
  tables; at 1280 px the frame widens. Touch targets are 44 px, the focus ring is visible, and the
  views support dark mode and reduced motion.
- **Accessibility.** The shell has a skip link and `aria-current` on the open view, and focus moves
  to the new view's heading after each navigation. Every control has a label, every table has a
  caption and column headers, and errors are announced with `role=alert`.
- **Data in tests.** The web mock's data is the real API's answers: `lib/api/fixture.json` is
  generated by driving the API, and a Python test fails when the two drift. To regenerate it, run
  `REGEN_WEB_FIXTURE=1 pytest engine/tests/packs_reg_change/test_web_fixture_matches_the_api.py`.

### Tests

- **Python:** `engine/tests/packs_reg_change/` (P1) covers schedules and escalation, the signer,
  maker-checker and the audit chain, exceptions, report completeness, filters and export integrity, the API,
  the overlay keys, the web fixture, and a scripted Phase 3 exit check (rule change, then gap, then
  remediation build, then attestation, then the report). `engine/tests/test_evidence_bundle_attachments.py` covers
  attachments in the signed bundle.
- **Web:** `packs/regulatory-change/app/web/tests/` runs through `scripts/pack-tests.sh web` (vitest) and a
  `tsc -p` type check in the CI web job.

### State: the database, never the process

The pack API is stateless, because several workers serve it and restarts happen. All attestation
state lives in the pack's Postgres (`app/db/001_attestation.sql`), in these tables:

- `reg_attest_owners` and `reg_attest_schedules`: control owners and each control's schedule;
- `reg_attest_attestations`: one row per control and period;
- `reg_attest_escalations`: one row per step, keyed by attestation and level, with a link to its
  audit event;
- `reg_attest_notifications`: the outbox;
- `reg_attest_audit`: the hash chain.

`store.PgStore` is what a deployment runs: `routes.make_state(database_url, ...)` applies the
migrations, which are idempotent. `store.MemoryStore` backs unit tests and the demo. One contract
test runs against both (`test_attestation_store_contract.py`, in P0).

Each operation is one transaction. The state change, its audit event, the escalation step and its
outbox rows commit together. A refusal rolls back and is then audited on its own.

Escalation has no timers. Each sweep reads the stored due date and level, row-locks the
attestation, and claims each missing step by its primary key. So after a restart, or with N workers
sweeping at once, every step fires exactly once; the contract test proves both. The audit chain
appends under a transaction-scoped advisory lock, so N writers keep one verifiable chain.

### Not done yet

- **Notifications.** They are written to the outbox in the same transaction, then handed to a
  `Notifier` (`MemoryNotifier` in tests). The BOSS notification-channel adapter plugs in there and
  should deliver from the outbox, setting `delivered_at`, so a crash between commit and send loses
  nothing.
- **The bundle route.** The org evidence route (`POST /v1/identity/audit/evidence`) doesn't call
  the pack yet. The pack's export passes `bundle_attachments(...)` to `evidence_bundle`; a
  per-pack contributor hook on that route comes once pack apps register with BOSS.
