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
| `POST /gaps/{gap_id}/remediate` `{project_id, repository?, test_commands?, base_branch?, profile?}` | `code_task:create` (owner, admin, operator) |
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
