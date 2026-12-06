# Reuse a standard workflow, or design one (design, not built)

BOSSAPP-1569 (T6) under epic BOSSAPP-1563. It decides how T7 (fit check), T8 (design meeting)
and T9 (approval into the library) are built. Line numbers refer to origin/main `a5580cf9f`.
Paths are under `engine/boss_engine/` unless they start with `apps/` or `db/`.

## The problem in one paragraph

When a project is created from a prompt, one Helm turn picks the workflow
(`services/project_experience/add_project.py:471`, `_understand_words`). Its rules say "Pick
... a workflow ONLY from the offered keys" (`add_project.py:81`). `_picks` keeps the key only
when it was offered (`add_project.py:393-395`). With no model, a timeout or a refusal, the pick
is empty, and Create falls back to the `project.new` mapping
(`add_project.py:743`, `default_workflow`), which is seeded as `standard_product_delivery`
(`services/workflow_catalogue.py:2904-2906`). Nothing can answer "none of these fits". Two
smaller defects make this worse:

- **Only 16 workflows are offered** (`add_project.py:493-496`, `[:16]`), but a new project has
  20 ungated catalogue workflows (`new_project_workflow_keys`, `add_project.py:690`). The list
  is sorted paths-first and then by name (`add_project.py:739`), so the last four by name are
  never shown to the model.
- **The model's choice carries no score.** There is only `{key, because}`
  (`add_project.py:61-62`), so nothing can tell a confident pick from a forced one.

Every piece a dynamic design needs exists, but they are not connected:

- `workflow_drafting.draft_from_description` (`services/workflow_drafting.py:1383`) drafts a
  spec from a sentence.
- The `draft_workflow` and `draft_custom_step` tools (`tools/builtin.py:1955`, `:2180`) define
  and publish workflows and steps.
- The library is immutable and versioned (`workflows.publish_version`,
  `services/workflows.py:2345`; `/v1/delivery-workflows/fork`, `apps/api/app/main.py:27952`).
- Meeting panels exist (`meeting_service.convene_prd_meeting_core`,
  `services/meeting_service.py:1105`).

## Decisions at a glance

| Question | Decision |
|---|---|
| How is fit judged? | Inside the **existing** Helm turn, with no extra model call. The model scores each candidate and lists what is missing. **Code**, not the model, turns that into reuse, fork or design. |
| Reuse threshold | Reuse when the best score is at least **80** and nothing is missing. Most briefs reuse. |
| Fork | Fork when the best score is at least **55** and **1–2** missing capabilities can each be added as a single step. |
| Design | Design in every other case: the "nothing fits" branch. |
| Who designs? | A `workflow_design` meeting with at most **6 seats**: 4 core seats plus up to 2 template-linked specialists. It runs **2 rounds**, then a facilitator synthesis that emits JSON steps. No PRD is written. |
| Compiling the draft | The meeting's JSON goes through the same compiler `draft_from_description` uses. That compiler is split out, so there is one path from model JSON to spec. |
| Caps | Default caps are **$1.00**, **10 min**, **12 steps**, **2 rounds**, **6 seats** and **1 repair**. Hitting any cap falls back to the best standard workflow and shows the reason. |
| Mandatory gates | A central `mandatory_gate_problems` runs inside `spec_problems`, so the editor's Check, the publish and the start all refuse a designed workflow that drops review, security, tests or production approval. |
| Approval | A hold-default decision answered by a **person** who holds `workflow:publish`. The choices are Approve to library, Run once or Reject. |
| Provenance | A new `workflow_version_provenance` table keyed by version id, kept outside the spec so that `content_hash` dedup still works. |
| Staffing | Captains are never frozen into the library version. T4's `step_staffing.propose` staffs every run as soft captains. |
| Switch | `dynamic_workflow_design` is on by default. The thresholds and caps are in Setup › Advanced. Everything is Community. |

## 1. Deciding: reuse, fork or design

### 1.1 The fit check (T7)

**Extend the turn that exists.** Add `fit` to `BRIEF_ARGUMENTS` (`add_project.py:39-70`):

```json
"fit": {"type": "array", "description": "the 3 offered workflows that fit best, best first:
  {key, score 0-100, missing: [capabilities the brief needs that this workflow has no step
  for, max 4], because: one sentence, the brief's words that decided it}"}
```

The rules (`SYSTEM`, `add_project.py:74-84`) get a short rubric so that scores mean the same
thing across models:

- **90–100:** every must-have maps to a step the workflow already has.
- **70–89:** it fits, but one or two capabilities would need a step added.
- **40–69:** the shape is roughly right, but the work is a different kind.
- **Below 40:** wrong kind of work.

Each offered workflow is described with its **objective** and its **step capability list**,
not just its name and step count. Today it gets `steps` as a count and `detail` cut to 160
characters (`add_project.py:493-496`), and a model cannot judge "missing monitoring" from that.
The `[:16]` cap rises to **32**, and each entry is compacted to a key, a 120-character
objective and a list of capability keys. That costs about 1.5k extra input tokens and no extra
call.

**The verdict is computed, not asked for.** Models are poorly calibrated on self-scores, and a
verdict field invites them to agree with themselves. `fit_verdict(fit, thresholds)` in a new
module, `services/workflow_fit.py`, works like this:

```
best = fit[0]
reuse   if best.score >= reuse_threshold (80) and not best.missing
fork    if best.score >= fork_threshold (55) and 1 <= len(best.missing) <= 2
           and every missing item maps to a palette entry (capability, custom step or skill)
design  otherwise, which is the "nothing fits" branch
```

The palette check matters. If a missing item names something BOSS has no capability, skill or
MCP tool for, adding a single step cannot fix it, so a fork would be dishonest. The model's
`missing` list is checked against `workflow_capabilities.palette()`, the same palette
`draft_from_description` builds (`workflow_drafting.py:1401-1407`).

**Explained confidence.** The confirm screen shows the best workflow's score as a word, not a
number: *Fits well* (≥ 80), *Fits with changes* (55–79) or *Doesn't fit* (< 55). A tooltip
carries `because` and `missing`. The full top-3 is recorded on the project's seed
(`save_seed`, `add_project.py:835`) for the metrics in §6.

**When the switch is off, or no model answered.** The behaviour is today's: `picks.workflow`
is the best key, and the fallback is `default_workflow`. With `dynamic_workflow_design` off,
a *design* verdict still shows *Doesn't fit well*, but the screen offers only the best standard.
BOSS never designs without the switch.

**Scope of entry points.** v1 wires the fit check into Add project and the chat's draft path.
New work stays deterministic (`project_experience/new_work.py:177`, `choose`), because it adds
to an app whose workflow is already chosen. Easy Mode keeps `easy_mode_mvp`
(`services/factory_launch.py`), because its promise is speed. Both are listed as follow-ups,
not done silently.

**Dedup against earlier designs.** Approved designed workflows (§3) carry the library tag
`designed_by_boss`. They are offered to the fit check next to the standards. When one wins
with *reuse*, Add project installs a copy into the new project as a fork, with
`forked_from_version_id` set (`db/schema.sql:4340`), the same way `/fork` does
(`apps/api/app/main.py:27952`). That stops BOSS from designing the same pipeline twice.

### 1.2 What each verdict does

```mermaid
flowchart LR
  P[Person types brief] --> H[Helm turn: brief + fit top-3]
  H -->|score >= 80, nothing missing| R[Reuse: start the standard]
  H -->|55-79, 1-2 addable steps| F[Fork: copy nearest, add steps]
  H -->|otherwise| D{Switch on?}
  D -->|no| R2[Best standard + 'does not fit well' note]
  D -->|yes| M[Design meeting]
  F --> G[Guardrails + spec_problems]
  M --> G
  G --> A[Decision: Approve / Run once / Reject]
  A -->|approve| L[Library vN+1 + provenance]
  A -->|run once| T[Trial run, not in library]
  A -->|reject| R2
```

**Fork without a meeting.** Adding one or two known steps is a mechanical change, so a
six-seat panel would waste money. The fork path makes **one** drafting call. It sends
`draft_from_description`'s prompt (`workflow_drafting.py:1300-1323`) with the nearest
standard's steps given as the base: "keep these steps, in this order; add steps for: <missing>".
Code then checks that the result is a superset of the base, using the same mandatory-gate
check as §2.2. If the model removed a base step, the fork is refused and retried once with the
problem fed back, the same repair pattern as `workflow_drafting.py:1412-1434`. If it fails
again, the best standard is used.

## 2. The design meeting (T8)

### 2.1 Panel

The new meeting purpose is `workflow_design`. Today the `request_meeting` tool offers only
`prd` and `security_review` (`tools/builtin.py:2803`), and `_meeting_constraints` copies only
`security_review` across (`tools/builtin.py:2883-2884`). Both gain the new value.

| Seat | Agent | Why it is on the panel |
|---|---|---|
| Chair | `pm` | The brief's outcome, its scope and the gates a person must see. |
| Architect | `chief_architect` | Step order, data flow, which capabilities fit. |
| Quality | `acceptance_agent`, else `qa` | What "done" means and where tests and acceptance sit. |
| Security | `security_reviewer` | Risk steps and the gates that must stay. |
| Specialists (0–2) | The top 2 agents from T4's ranker for this brief, limited to agents with a T1 template link | Domain knowledge, such as a data or ML engineer for a pipeline. |
| Facilitator | Not a seat | Reconciles and emits the step list. |

Specialists are picked by **reusing T4's ranker**. `step_staffing.propose` ranks eligible
agents against the brief, each agent's mission, its T1 template and its past results. The
design meeting asks the same ranker for "the two agents most relevant to this brief", rather
than building a second matching rule. Ties and the no-model case resolve to no specialists,
and the core four still meet.

**Seat plumbing.** Meeting seats are `meeting_roles` rows, and `resolve_roles` silently drops
keys it does not know and falls back to the default panel (`meeting_service.py:306-321`).
Seating an agent such as `chief_architect` would therefore quietly convene the PRD panel
(`DEFAULT_ROLE_KEYS`, `meeting_service.py:182`). T8 adds `agent_seat(role_key)`, which builds
the persona `{key, title, lens}` from the agent's `roles.spec` mission plus its T1 template's
summary. A `workflow_design` run resolves its seats through that function, never through the
fallback. `seat_voices` (`services/agent_persona.py:725`) then gives each seat its agent's
voice, as it already does.

### 2.2 Rounds and how the seats talk to the model

The design meeting reuses the PRD meeting's phase machine (`_advance_phase`,
`meeting_service.py:1407`) and its governance:

- every seat goes through `_seat` and the budget gate;
- panel members and the facilitator use their own routing (`RouteRequest(kind="panel")`,
  `meeting_service.py:1450-1462`);
- the job persists and moves to the next phase after each step (`meeting_service.py:1559-1570`).

Only the prompts and the last two phases change:

1. **research** runs only when the brief's domain is not covered by the palette's capability
   summaries. In that case it calls `create_discovery` (`tools/builtin.py:1830`,
   `discovery_service.start_discovery`, `services/discovery_service.py:156`) and the meeting
   waits for the dossier. Otherwise the phase is skipped, as a compact panel's is
   (`meeting_service.py:987`).
2. **round1: proposals.** Every seat gets the same base. The base holds the brief, the fit
   top-3 with `missing`, the nearest standard's steps, and the **palette**: capabilities,
   custom steps, agents with their holdings, and skills and MCP tools. These are the same four
   lists `_draft_prompt` renders (`workflow_drafting.py:1300-1323`). Each seat proposes, from
   its own lens, the steps it would add, remove or reorder. It must name each step by a
   palette key and give a one-line reason.
3. **round2: critique.** Each seat reads round 1 (`_panel_blob`) and states what it accepts
   and what it rejects. The security and quality seats must say explicitly whether any
   mandatory gate (§3.2) is missing.
4. **synthesis.** The facilitator replies with **one JSON object** in the `STEP_SHAPES`
   grammar (`workflow_drafting.py:1261-1277`), at most 12 steps, and each step adds two
   fields: `proposed_by` (the seat key) and `why`. It also lists `dissent` (seat, point) and
   `missing_grants` (skills or MCP tools nobody holds).
5. **compile** replaces the PRD **draft** phase. The JSON goes through
   `compile_draft(answer, palette)`, which is split out of `draft_from_description`
   (`workflow_drafting.py:1412-1448`). It calls `_spec_from_steps`, `_bind_named_tools`
   (which **writes nothing**, `workflow_drafting.py:1344`), `_resolve_subworkflows` and
   `wire_spec`. If `spec_problems` or the guardrails refuse the result, the facilitator gets
   **one** repair turn with the problems fed back. Then the meeting stops.

At most **4 seats × 2 rounds + 2 specialists × 2 + 1 synthesis + 1 repair = 14** model
calls. The PRD draft prompt and `settle_build_readiness` (`meeting_service.py:1641`) are not
used.

### 2.3 What the meeting produces

`_finalize_meeting` (`meeting_service.py:1677`) branches on the purpose, just as it already
skips the PRD decision for `security_review` (`meeting_service.py:1720-1738`). A
`workflow_design` meeting writes the following.

**1. Minutes.** The existing artifact: rounds, gists and the synthesis.

**2. A `workflow_design` artifact:**

```
{ spec,                       # compiled and checked; not yet a workflow_version
  name, description,
  steps_rationale: [{step_id, proposed_by, why}],
  dissent: [{seat, point}],
  fit: [...top-3...], nearest_standard: key@version,
  diff_vs_nearest: {added, removed, reordered},
  missing_grants: [{step_id, skill|mcp, needs}],
  estimate: new_work.estimate(spec),
  cost_usd_micros, model_calls, caps_hit: [] }
```

**3. The T9 decision** (§3.3). The meeting never creates a definition or a version.

**4. The flow diagram** in the Meetings area. Its rows read "who proposed it, then who agreed
or dissented, then the step that resulted". That is the who, did, agreed and outcome chart the
operator asked for.

```mermaid
flowchart LR
  subgraph Round1[Round 1: proposals]
    PM[PM: gate before release] --> S1
    AR[Architect: ingest -> validate -> transform] --> S1
    QA[Quality: acceptance + contract tests] --> S1
    SEC[Security: PII scan before load] --> S1
    SP[Data specialist: drift monitor] --> S1
  end
  S1[Round 2: critique] --> FAC[Facilitator: 11 steps, 1 dissent]
  FAC --> C[compile + guardrails]
  C --> DEC[Decision for a person]
```

## 3. Guardrails

### 3.1 Caps

These are project settings in `services/project_settings.py` `KNOBS` (`:25`), shown under
Setup › Advanced.

| Knob | Default | Enforced where |
|---|---|---|
| `workflow_design_cost_cap_usd` | 1.00 | The meeting's reservation. Today a PRD meeting reserves `plan_budget_usd_micros * 4` (`meeting_service.py:1199-1203`); a design meeting reserves this cap instead and refuses the next phase once spent + next estimate > cap. |
| `workflow_design_wall_clock_s` | 600 | Checked at each phase boundary against the run's `created_at`. |
| `workflow_design_max_steps` | 12 | In `compile_draft`. It matches "2 to 12 steps" in `_draft_prompt` (`workflow_drafting.py:1321`). |
| `workflow_design_max_rounds` | 2 | In the phase machine. 1 is the compact mode (`meeting_service.py:1485-1486`). |
| `workflow_design_max_seats` | 6 | In seat resolution. |
| `workflow_fit_reuse_threshold` / `workflow_fit_fork_threshold` | 80 / 55 | In `fit_verdict`. |

A cap that is hit **never fails the project**. The meeting stops at the phase boundary, its
outcome is "fell back to <best standard>: <cap> reached", and Create continues with that
standard. This is the same idea as `fallback_to_brief` (`tools/builtin.py:2796`, `:2897-2898`).

### 3.2 Gates that can never be removed

The gates live in two places today, and the guardrail has to respect both:

- **Inside every build.** The quality bar's floor blocks at every bar: `security_clean`,
  `written_tests_pass`, `no_committed_secrets` and `existing_tests_intact`. `code_review_passed`
  blocks at standard and production (`services/quality_bar.py:55-74`).
- **At the door to production.** A Deploy step promises a person unless `follows_policy` is
  set (`workflow_catalogue.py:122-155`), and a production deploy always asks
  (`deploy_policy.refuse_unasked_production`, `services/deploy_policy.py:111`).

Add **`workflow_guardrails.mandatory_gate_problems(spec)`** and call it **inside
`workflows.spec_problems`** (`services/workflows.py:1469`) for any spec whose provenance marks
it as designed or forked by BOSS. That single collector serves the editor's Check, `publish_version`
(`workflows.py:2364-2370`) and start, so no path can skip it. A person who later edits the
library copy is held to the same rules, because the marker travels with the definition. The
rules are:

| Gate | Rule | Problem shown when broken |
|---|---|---|
| **Tests and review** | Code changes only through build-family capabilities (`build`, `retry_build`, `security_fix`), each of which runs the quality gates. An agent step may not be scoped to a repo-writing tool. | "Step X changes code outside a build step, so it would skip review and tests." |
| **Quality bar** | The spec may not carry `quality_bar` or `quality_bar_gates` that lower the project's bar (`quality_bar.lowers`, `services/quality_bar.py:390`). Stricter is allowed. | "A designed workflow cannot lower the quality bar." |
| **Acceptance** | Every build step is followed, before any deploy, by an `acceptance` step or a `preview` step whose output feeds one. Every product standard that builds already does this. | "Nothing checks the build against the brief before release." |
| **Security** | If the brief or the fit check flags auth, personal data, payments or regulated data, a `security_review` or `security_scan` step must appear before any deploy. | "This brief handles <x>; add a security review before release." |
| **Production approval** | Every `deploy`, `config_deploy` and `promote_config` step has `approval.mode != "auto"`. `follows_policy` is allowed only where the step's target is not production, and the run-time deploy policy still applies. | "Step X would ship to production without a person." |
| **Merge** | A designed workflow's PR merge stays with a person, as today. No `merge` step with `approval.mode = auto`. | "A person merges." |
| **Fork superset** | A fork keeps every decision step, every `approval` block and every `approver_role` of its base. | "The fork removes <gate> from <standard>." |

**Only known things.** Every capability, custom step, skill and MCP tool a step names must
already exist. The compile path uses `_bind_named_tools` (no writes), **not**
`_ensure_steps_for_skills` or `_ensure_steps_for_mcp_tools`, which define custom steps as a
side effect (`tools/builtin.py:2025-2026`). A skill nobody holds becomes an agent step scoped
to it. `assignment_problems` (`services/step_agents.py:654`) then reports it, and it is listed
under `missing_grants` on the decision. **Nothing is granted automatically.** A grant is a
separate action by the person in Agent Studio, and the decision links to it.

### 3.3 A person approves

On a design or a fork, BOSS creates the decision **"New workflow: <name>"** with
`create_blocking_decision` (`services/core.py:573`, default action `hold`). It shows:

- the diff against the nearest standard;
- the step list, with who proposed each step and why;
- the dissent;
- `missing_grants`;
- the estimate and the meeting's cost;
- the fit scores.

The person has three choices:

| Choice | What happens |
|---|---|
| **Approve to library** | Creates a product-namespace definition and publishes version N+1. Writes provenance. Tags it `designed_by_boss`. Optionally maps a new work class; `project.new` and `any` are never auto-mapped, mirroring `tools/builtin.py:2083-2090`. Starts the project's run on it. |
| **Run once** | Publishes the version on a definition with `status='draft'`. The schema already allows it (`db/schema.sql:4320-4321`). It is hidden from the library and from `workflows()` (which reads `status='active'`, `add_project.py:717`), and it cannot be mapped. The run's input carries the decision id, and the start checks it. |
| **Reject (reason)** | Starts the run on the best standard. The reason is stored and counts toward the metrics. |

**Who may answer.** The answerer must be a person who holds `workflow:publish`. That is the
permission `/fork` already requires (`apps/api/app/main.py:27953`). It is checked with
`quality_bar.is_person_actor` (`services/quality_bar.py:110`), so an agent, a job or `boss`
can never approve. `draft_workflow`'s direct publish (`tools/builtin.py:2067`) stays as it is
for chat-authored workflows. A spec marked as designed by BOSS, however, is refused by
`publish_version` unless it carries an approving decision id. That is T9's enforcing test.

## 4. After approval

### 4.1 Versioning and provenance

- **Version.** Each approval publishes N+1 through `publish_version`. Identical content does
  not create a new version: `UNIQUE(workflow_definition_id, content_hash)`
  (`db/schema.sql:4367`) and the duplicate branch (`workflows.py:2406-2416`) handle it.
- **Provenance is not part of the spec.** If it were, the decision id and the approver would
  change `content_hash` on every approval and defeat that dedup. Instead, a new table:

```sql
CREATE TABLE IF NOT EXISTS workflow_version_provenance (
  workflow_version_id TEXT PRIMARY KEY REFERENCES workflow_versions(id) ON DELETE CASCADE,
  project_id TEXT NOT NULL REFERENCES projects(id),
  origin TEXT NOT NULL CHECK (origin IN ('designed', 'forked')),
  brief TEXT NOT NULL,                 -- the person's words, as confirmed
  brief_hash TEXT NOT NULL,            -- for dedup (§1.1)
  fit JSONB NOT NULL,                  -- top-3 {key, score, missing, because}
  forked_from_version_id TEXT,
  meeting_run_id TEXT,                 -- NULL for a meeting-less fork
  minutes_artifact_id TEXT,
  design_artifact_id TEXT,
  prompt_version TEXT NOT NULL,        -- hash of the design prompts + palette snapshot
  models JSONB NOT NULL,               -- {engine, model} per phase, from the turn's `by`
  cost_usd_micros BIGINT NOT NULL,
  decision_id TEXT NOT NULL,
  approved_by TEXT NOT NULL,           -- the person
  approved_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

When identical content is re-approved, the new decision is appended to a `decisions` list on
the existing row. No second version is created. The Workflows library shows a *Designed by
BOSS* chip whose tooltip carries the brief, the meeting link and who approved it. A designed
workflow can then be edited and forked like any other. An edit publishes N+1 with
`origin='forked'` and keeps the guardrail marker.

### 4.2 How steps get agents (consistent with T4)

The step that proposed a design and the agent that runs it are **different things**. A
library workflow is reused for many briefs, so freezing the meeting's choices into it would
bring back the static staffing problem T4 removes. The rules:

1. **The library version stores no captains** for built-in capability steps. Gates keep
   `captain: "human"`, which is the default in `_build_work_step` (`workflow_drafting.py:605`).
   `proposed_by` lives in the design artifact, not on the step.
2. **At every start**, T4's `step_staffing.propose(project, spec, brief)` staffs each step as
   a **soft** captain, with `default_captain` semantics (`workflow_catalogue.py:193-200`,
   `step_agents.is_default_captain`, `services/step_agents.py:138`). It uses one eligible
   agent directly, or makes one batched decision for the whole workflow when there are several.
   It records the result on the run (`with_run_agent`, `step_agents.py:164`) and in
   `ran_as.why`.
3. **An operator's choice always wins.** A captain the person sets on the library copy is a
   hard captain and is never re-staffed.
4. **At run time, nothing changes.** `step_agents.resolve` (`step_agents.py:867`) applies the
   documented order (`step_agents.py:19-42`). Agent steps draw from the pool holding their
   scoped skills (`_agent_work_pool`, `:613`) and, when several hold them, from
   `agent_steps.choose_agent` (`services/agent_steps.py:522`). A built-in step left unstaffed
   still runs as the run actor (`step_agents.py:986-989`).
5. **No model.** T4 falls back to `default_agent_for` (`workflow_catalogue.py:158`) and
   `DEFAULT_STEP_AGENTS` (`:63-97`), labelled "default". Designing already needed a model, so
   this only affects later runs of an approved design.

## 5. Failure modes and fallbacks

| Failure | Detected at | Outcome the person sees |
|---|---|---|
| No model connected | The Helm turn (`add_project.py:527-559`) | Today's behaviour: the default workflow, and "Helm could not read it". No fit is recorded. |
| The model omits `fit` or returns keys that were not offered | `_picks` and `fit_verdict` | Unknown keys are dropped. No usable fit means reuse of the picked or default workflow. |
| Switch off | `fit_verdict` caller | Best standard, plus the *Doesn't fit well* label. |
| Design meeting cost, time or round cap reached | Phase boundary | The best standard starts, with the reason on the project and in the meeting. |
| The synthesis is not valid JSON, or still fails `spec_problems` or the guardrails after 1 repair | compile | Same as a cap: best standard, with the problems listed in the meeting. |
| More than 12 steps | compile | Refused, then 1 repair asking to merge steps, then fallback. |
| A step needs a skill or MCP tool nobody holds | `assignment_problems` | Listed in `missing_grants`. Approve to library is allowed, but Run once and the start stay blocked until it is granted, with a link to Agent Studio. |
| The person rejects | Decision | Best standard. The reason feeds the metrics. |
| Nobody answers | Decision (`hold`) | The project waits on the decision, with *Start with <best standard> instead* offered on the card. BOSS never auto-approves. |
| The same brief is submitted again while a design runs | `meeting_fingerprint` and `active_duplicate_meeting` (`meeting_service.py:1150-1162`) | The running design is returned. No second panel starts. |
| A fork drops a base gate | Fork superset rule | 1 repair, then the best standard. |

## 6. Rollout

### 6.1 Community switches and metrics

- **Switches.** `dynamic_workflow_design` (default **on**) plus the knobs in §3.1, all in
  Setup › Advanced with tooltips. They are project settings, so an org can set them once and a
  project can override them (`project_settings.source_of`, `services/project_settings.py:795`).
  There is no edition gating.
- **Metrics.** These come from the seed's fit record, the provenance rows and run outcomes, and
  are shown on the Workflows library header:
  - **reuse / fork / design rate:** the share of new projects by verdict;
  - **approval rate:** approved, run once or rejected, with the rejection reasons grouped;
  - **run success:** designed and forked workflows against standards, over the same 30 days,
    using the acceptance verdict and whether the run reached deploy;
  - **cost per design:** median and p90 against the cap.
- **Tuning.** Tuning is manual in v1, guided by the metrics. If more than 30% of designs are
  rejected with "a standard would do", raise the fork threshold. If designed workflows beat
  their nearest standard on run success, lower the reuse threshold. Automatic tuning waits
  until there are at least 50 decisions per install.

### 6.2 Test plan

**Unit and engine tests, which are enforcing and become part of each ticket's definition of
done:**

| Ticket | Test |
|---|---|
| T7 | `fit_verdict` as a table: boundaries 54, 55, 79 and 80; `missing` 0, 1, 2 and 3; a missing item that is not in the palette makes a fork become a design. |
| T7 | Schema test: `BRIEF_ARGUMENTS.fit` is present; every offered workflow is sent with its objective and capability list; there is no `[:16]` cut while 20 or more are offered. |
| T7 | Regression: 5 common briefs pick the same workflow as today with the scripted engine, and no extra model call is made (call count stays 1). |
| T7 | No model or timeout leads to `default_workflow`, and no fit is written. |
| T8 | Scripted meeting end to end on 3 briefs, one each for reuse, fork and design. The design brief yields 12 steps or fewer, every step has `proposed_by`, and `missing_grants` is filled for a skill nobody holds. |
| T8 | `agent_seat`: a `workflow_design` run never falls back to `DEFAULT_ROLE_KEYS`. |
| T8 | Caps: the cost cap stops at the next phase; wall clock and rounds; 13 steps lead to a repair and then a fallback. Model calls are 14 or fewer. |
| T8 | **Mandatory gates** (enforcing): for each rule in §3.2, a spec that breaks it is refused by `spec_problems`, `publish_version` and start with the same words. Dropping review, setting deploy to `auto` and lowering the bar are all refused. |
| T8 | No grants and no writes: the design path creates no `workflow_custom_steps`, `role_skills` or `role_mcp_servers` rows. This is asserted by row counts before and after. |
| T9 | Approve, run once and reject. Run once is not in `workflows()` and cannot be mapped. Re-approving identical content creates no new version and appends the decision to the provenance row. |
| T9 | **Enforcing:** a spec marked as designed by BOSS cannot be published without an approving decision by a person with `workflow:publish`. An agent actor is refused. |
| T9 | Provenance: every approved version has exactly one row, with the brief, the meeting, the prompt version and the approver. |

**E2E journey (one, through `~/boss-ops/heavy.sh`):**

1. In Add project, type the "regulated data pipeline with model monitoring" brief.
2. The confirm screen shows *Doesn't fit* and *Design a workflow for this*.
3. The meeting runs on the scripted engine, and its flow diagram renders in Meetings.
4. The decision card shows the diff, the dissent and one missing grant.
5. Grant the skill in Agent Studio.
6. Approve to library.
7. The library shows *Designed by BOSS* with provenance.
8. The run starts with T4 staffing shown on the start card.
9. A second project with a near-identical brief reuses the designed workflow and convenes no
   meeting.

Walk the screens at 400, 768, 1280 and 1600 px.

**Eval set.** These 20 briefs are scored on the fit verdict, and on the steps a design must
contain. They run on the scripted engine in CI, plus once on a real model before T8 merges,
within budget.

| # | Brief (short) | Expected | Why |
|---|---|---|---|
| 1 | Team task tracker SaaS with logins and email reminders | reuse `standard_product_delivery` | The full path covers it. |
| 2 | Quick MVP of a recipe sharing site, ship today | reuse `easy_mode_mvp` | Speed is the explicit ask. |
| 3 | Add CSV export to the existing reports page | reuse `minor_feature` | Small addition. |
| 4 | Checkout returns 500 on coupons, fix it | reuse `fast_fix` | Bugfix. |
| 5 | Production is down after the last deploy | reuse `incident_response` | Incident. |
| 6 | REST service for invoices with an OpenAPI contract | reuse `backend_service_setup` | Service-first. |
| 7 | Move users from MySQL to Postgres without downtime | reuse `data_migration` | Migration. |
| 8 | Integrate our app with a payments provider's webhooks | reuse `third_party_integration` | Integration. |
| 9 | Retire the v1 API with notice to customers | reuse `deprecation_sunset` | Sunset. |
| 10 | Pen-test style review of our web app | reuse `security_review` | Security scan and panel. |
| 11 | Explore whether users want offline mode, no build yet | reuse `research_led_discovery` | Research only. |
| 12 | Build the dashboard in four weekly increments | reuse `incremental_build` | Increments. |
| 13 | New admin console, accessibility certified (WCAG AA) | reuse `ux_certification` | UX review step exists. |
| 14 | Minor feature that touches login and session handling | fork `minor_feature` + `security_review` | Auth is flagged. |
| 15 | SaaS app whose release notes must be published to the docs site | fork `standard_product_delivery` + `document` | One missing step. |
| 16 | Backend service that must load-test before release | fork `backend_service_setup` + a load-test agent step | One addable step. |
| 17 | Regulated data pipeline with model monitoring and drift alerts | **design** | Ingest, validate, PII scan, transform, train or score, acceptance, a security review, a drift monitor, and a deploy with approval. No standard has the data and model steps. |
| 18 | Nightly ETL from three vendors' SFTP drops into a warehouse with reconciliation reports | **design** | Scheduled ingest plus reconciliation, which no standard has. |
| 19 | Mobile app plus backend, released through app-store review | **design** | The store-submission gate and two build targets. |
| 20 | Weekly content pipeline: draft, legal review, publish to three channels | **design** | Non-code, multi-gate and multi-channel. A build step is not required, but each publish needs a person. |

A design outcome passes when its spec passes the guardrails and holds the steps named in the
"Why" column. Briefs 17 and 20 also check that no step was granted and that every publish or
deploy asks a person.

## 7. Worked examples

**A standard SaaS app.** The brief is: "A team task tracker: sign-in, projects, tasks with due
dates, email reminders." Helm returns `fit[0] = {standard_product_delivery, 92, missing: [],
because: "full app: sign-in, data, email; the research, spec review and deploy gate fit"}`.
`fit_verdict` gives **reuse**. The confirm screen reads *Fits well*. No meeting runs, and there
is no extra model call. T4 staffs the run. This is today's flow, plus one recorded score.

**A regulated data pipeline with model monitoring.** The brief is: "Ingest loan applications
daily, mask PII, score them with our risk model, alert when the model drifts; auditors must
see every change." Helm returns:

- `data_migration` at 48, missing `[pii_scan, model_scoring, drift_monitor]`;
- `standard_product_delivery` at 41;
- `compliance_release` at 39.

The verdict is **design**, because 48 is below 55 and 3 items are missing. The meeting seats
`pm`, `chief_architect`, `acceptance_agent`, `security_reviewer`, and two specialists from
T4's ranker: a data engineer and an ML engineer, both template-linked through T1. In round 1,
the architect proposes the ingest, validate, transform and score order. Security proposes a
PII scan before load and a `security_review` before deploy. The ML specialist proposes an
agent step, `drift_monitor`, scoped to a monitoring skill. In round 2, quality rejects a
deploy that has no acceptance step. The synthesis produces 11 steps:

1. `research`
2. `meeting`
3. `spec_review` (gate)
4. `build`
5. agent step `pii_scan`
6. `acceptance`
7. `security_review`
8. `report`
9. `deploy` (approver `release_manager`)
10. agent step `drift_monitor`
11. `notify`

There is one dissent: the PM wanted a second spec review. `drift_monitor`'s skill is held by
nobody, so it goes in `missing_grants`. The compile passes the guardrails. The decision shows
the diff against `data_migration`. The person grants the skill and approves. Version 1 is
published with provenance, and the run starts.

## 8. What this doc does not do

- It does not auto-design for New work, Easy Mode or tickets. Those are follow-ups once the
  metrics from §6.1 exist.
- It does not auto-tune the thresholds.
- It does not grant skills or MCP tools.
- It does not change system workflows. They stay non-editable
  (`workflows.refuse_operator_edit_of_boss_workflow`, `services/workflows.py:1697`).

T7, T8 and T9 start after the operator approves this doc.
