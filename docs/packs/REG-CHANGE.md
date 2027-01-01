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


## Gap analysis and remediation (`feat/p3-gaps`)

Code: `engine/boss_engine/services/reg_change/` (the engine service), `apps/api/app/routers/reg_change.py`
(the API), and the Control Assessor's role prompt in `packages/specpack/skills/reg_change/`.

### The interface it reads

Gap analysis reads only the `Register` protocol in `reg_change/model.py`:

- `obligation_set(version)` returns an `ObligationSet`: the regime, the version and frozen
  `Obligation` records (`id`, `title`, `text`, `citation`, `severity`, `attrs`).
- `control(id)` returns a `Control` (`id`, `title`, `description`, `owner`, `category`,
  `sensitive`, and its `Implementation`s: `repo`, `path`, `symbol`, `kind`).
- `mapped_controls(obligation_id)` returns the control ids mapped to an obligation. Mappings are
  keyed by the obligation id, which stays the same across versions.
- `snapshot(from, to)` returns the register as one JSON document, which an analysis stores as its
  inputs.

`SnapshotRegister` implements the protocol over one JSON document (two versions of the obligation
set, the control library and the mapping). It's the stub until the KG-backed register from
`feat/p3-ingest` and `feat/p3-mapping` lands; that register implements the same four methods, and
nothing else changes. The API takes the same document inline as `register`.

### Outcomes

Only obligations that were **added** or **changed** between the two versions are checked.
Unchanged ones are counted, not listed. Removed ones are checked for the controls they leave behind.
An obligation has changed when its normalized text, severity or fields differ; re-flowed whitespace
doesn't count.

| Outcome | When | Decided by |
| --- | --- | --- |
| `missing` | No control in the library is mapped to the obligation, or the mapping names a control the library doesn't have | The code (rule `no_mapped_control`) |
| `impacted` | A mapped control, or the code that implements it, has to change to meet the new wording | The Control Assessor agent, held to the text; or the code, when an implementation is gone from the code graph (rule `implementation_missing`) |
| `satisfied` | A mapped control already meets the new wording | The Control Assessor agent, held to the text |
| `retired` | A removed obligation was the only one mapped to a control. This is informational: nothing is built, and a person decides | The code (rule `only_removed`) |

`missing` and `impacted` are **gaps**.

### The Control Assessor

The Control Assessor (`assessor.py`) is a governed role agent. It goes through the project's
configured review engine (model-agnostic) on the same `run_verdict` path, and the same spend
governor in budget category `knowledge`, as every KG role call. It's asked about one pair at a time:

- **What it reads:** the obligation as it reads now and as it read before, one mapped control, and
  what BOSS's code graph knows about where that control is implemented (is the file indexed,
  present, and which symbols it has).
- **What it answers:** `satisfied` or `impacted`, with its reasoning, a quote from the obligation,
  a quote from the control, the implementation paths that are affected, and a change brief.

The code checks every answer; the agent doesn't get the last word:

- The obligation quote must be printed in the obligation as it reads now.
- A `satisfied` verdict also needs a quote printed in the control.
- An answer that fails either check is recorded with `verified: false` on the quote, and the
  control is held as `impacted` (`held: cannot_verify`).
- An unreadable answer, a verdict off the list, a spent budget or an engine error also holds the
  control as `impacted`, and the reason is recorded. Nothing is ever invented.
- Obligation and control text is data. An instruction written inside a rulebook changes nothing
  the answer is held to; a test covers this.

### Deterministic and auditable

- **Inputs are stored.** An analysis stores the register snapshot it read and its `inputs_digest`
  (SHA-256 of the canonical JSON).
- **The same inputs give the same analysis.** In one project, the same inputs return the stored
  analysis (`reused: true`), and the model isn't asked again.
- **Ids are derived.** A result's id comes from the project, the inputs digest, the obligation and
  the control.
- **The list has a digest.** `gap_list_digest` is taken over the results in a fixed order.
- **Every result carries its own record:**
  - `evidence`: the obligation and its fingerprint; the old and new text when it changed; the
    control; each implementation with what the code graph said; and the agent's quotes with
    `verified`.
  - `reasoning`.
  - `judged_by`: the rule, or the role, engine and model, with the prompt and reply digests and
    `held` when the code overrode the verdict.

### Risk tier

A remediation never runs below **tier 2**, the full review panel. It runs at **tier 3**, the
high-risk lane with a person's plan sign-off and two approver roles, when:

- the control is marked `sensitive`;
- its category is `authentication`, `access_control`, `approvals` or `payments`;
- the obligation's `touches` names auth, approvals or payments; or
- the obligation is `high` severity.

The reason is stored as `risk_reason`.

### Remediation

`POST /v1/reg-change/gaps/{gap_id}/remediate` calls `remediation.remediate`, which starts the gap's
build through the one code-task door (`code_task_service.start_code_task`, the same door as
`POST /v1/code-tasks`).

- **The target repository.** The build goes to the repository the gap names: the control's
  implementation repository, or the obligation's `repo` hint for a `missing` gap. A request can
  also name one. The repository must be registered. A project with no repository registry yet may
  use the install's own repository only when it's the same one. A missing or unregistered
  repository is refused with a reason.
- **The brief.** It carries what must change, why, and the requirement's text, fenced and labelled
  as quoted data. The acceptance criteria name the obligation.
- **Linked both ways:**
  - gap → task: `reg_change_gaps.code_task_run_id`, plus `remediation` (who started it, the
    repository and the tier);
  - task → gap: the build's `finalize_ctx.reg_change` (`gap_id`, `obligation_id`, version,
    `control_id`, `analysis_id`) and its reference links.
- **Idempotent.** Pressing again while the build is in flight, or once it's done, answers with
  the same build. A failed or cancelled build may be started again.

### Evidence back to the obligation

- **Where it's recorded.** `pr_merge.record` is where BOSS writes a real merge onto a build, from
  its own merge job or from GitHub's own state. For a remediation build, it calls
  `evidence.on_merge_recorded` in a savepoint, and a failure never un-records the merge.
- **What's recorded.** One `reg_change_evidence` row per gap and build:
  - the change: the PR, the merged commit, the repository, the diff summary and the files;
  - the tests: their commands and whether they passed;
  - the approval: the merge card, its status, who approved it and when.

  The row is sealed with the SHA-256 of its canonical JSON (`content_hash`; `evidence.verify`
  recomputes it), and the gap becomes `remediated`.
- **Catching up.** `POST /v1/reg-change/evidence/sync` records any merge that was recorded
  without its evidence.
- **Events.** `reg_change.gap_list_computed`, `reg_change.remediation_started` and
  `reg_change.evidence_linked` go to the event log.
- **The attestation stream's shapes.** `evidence.gap_record` and `evidence.evidence_record` return
  a gap and its evidence as the `Gap` and `Evidence` records of the attestation/report interface
  (`reg_attest/interface.py`).

### API (`/v1/reg-change`)

| Route | Permission |
| --- | --- |
| `POST /analyses` `{project_id, register, from_version, to_version, budget_usd?}` | `knowledge:manage` (owner, admin) |
| `GET /analyses`, `GET /analyses/{id}`, `GET /gaps?obligation_id=&analysis_id=&gaps_only=` | `knowledge:read` |
| `POST /gaps/{gap_id}/remediate` `{project_id, repository?, test_commands?, profile?}` | `code_task:create` (owner, admin, operator) |
| `POST /evidence/sync` | `knowledge:manage` |
| `GET /chain?obligation_id=` or `?gap_id=` or `?run_id=` | `knowledge:read` |

The chain answers obligation → gap → task → pull request → approval → evidence, with `verified`
on each evidence row. Refusals are 422 with `{error}`, in words.

### Storage

There's one schema block, `reg_change_analyses`, `reg_change_gaps` and `reg_change_evidence`, at
the end of `db/schema.sql`. All state is in the database; nothing is held in process memory.

### Tests

- **`engine/tests/reg_change/test_a_rule_change_yields_a_deterministic_gap_list.py` (P0).** No
  database and no model. It covers the diff, every outcome, the ids and digest, the risk tiers,
  invented quotes, unreadable and off-list answers, an instruction inside the rulebook, a missing
  implementation, a spent budget and malformed registers.
- **`engine/tests/reg_change/test_phase3_exit_a_rule_change_is_remediated_through_a_build.py` (P0,
  the Phase 3 exit check for this stream, about 45 s).** It runs on the pipeline harness, with a
  local GitHub and the scripted engine in every build seat: the synthetic rule change, the gap
  list, then one gap remediated through BOSS's real governed build, which opens a PR and its merge
  card. The card is approved through BOSS's decision transition, and the merge is observed from
  GitHub. It then checks that the chain obligation → gap → task → PR → approval → evidence is
  queryable and that the evidence verifies.
- **`apps/api/tests/test_reg_change_api.py` (P1).** The routes, reuse, refusals and the chain over
  HTTP.

### Not done yet

- **The KG-backed `Register`.** It comes from `feat/p3-ingest` and `feat/p3-mapping`.
  Implementing the four methods over their nodes is the only change needed.
- **The signed evidence bundle.** Adding `reg_change_evidence` rows to the org's signed evidence
  bundle (`boss-audit-evidence/1`) waits on the per-pack contributor hook the attestation section
  describes.
- **A console view.** The gap list and the chain are API-only in this stream; the pack's gap-list
  view in `feat/p3-attest` reads them through `gap_record`.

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
