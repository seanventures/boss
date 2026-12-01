# BOSS Acceptance Agent: how it works

*Epic BOSSAPP-1213 · design for review · 2026-11-15*
*Companion docs: `boss-acceptance-agent-lld.md` (for the engineering agents) and the wireframes `acceptance-wireframes.html`.*

---

## 1. The problem in one paragraph

BOSS built the Northgate gateway in **Node** when the brief said **Go**, and shipped it with about fifteen must-haves missing. The reviewers had noticed: they wrote BLOCKER and MAJOR findings. But the fast lane (`lean`) treats reviewer findings as advice, so the pull request opened anyway. The follow-up run only carried two small findings, so the original requirements were lost. In the end the card said **"Automated checks: passed"**. A person then had to clone the branch, run `make run-staging`, send real requests, edit the config, and write a request-changes note by hand. That check is what BOSS should do itself.

> Operator, 2026-11-15: *"Can we build also the Acceptance Agent in the workflow pipeline to see if these missing gaps can be caught in the workflow rather by you or the Human asking for these? … fast lane is fine but those genuine feedbacks are lost and never communicated back to the workflow pipeline."*

## 2. The idea in one picture

```mermaid
flowchart LR
    T["Source of truth<br/>ticket · brief · PRD"] --> C["Acceptance contract<br/>(the list, frozen, word for word)"]
    C --> B["Build<br/>(inner check: is it in the code?)"]
    B --> PR["Pull request"]
    PR --> A["Acceptance Agent<br/>runs the app and checks every item"]
    A --> R["One report<br/>verdict first"]
    A --> L["Findings ledger<br/>nothing is lost"]
    L --> TK["Tickets<br/>Jira / Plane / BOSS"]
    L --> F["Follow-up run<br/>carries the exact gaps"]
    F --> PR
    R --> Card["PR card · run page · ticket comment"]
```

Four new things, each built on parts BOSS already has:

| # | New thing | In plain words | Built on |
|---|---|---|---|
| 1 | **Acceptance contract** | The list of what was asked, copied word for word from the ticket, brief and PRD, and frozen when the build starts. | PR #136's item extraction plus the ticket connectors' `acceptance_criteria` |
| 2 | **Acceptance Agent** + **`acceptance` step** | A role agent that checks out the branch, runs the app and tests every item. It can be placed in any workflow. | Role agents, the code-task sandbox, the preview service, workflow capabilities |
| 3 | **One merged run report** | The existing run report, now with the acceptance verdict first and the "what was done" detail after it. | `run_retrospective.workflow_markdown`, the `report` step |
| 4 | **Findings ledger** | Every gap and every reviewer finding becomes a tracked row with a ticket. It stays open until a later check proves it fixed. | `work_items`, `work_tracker_bindings`, `ticket_sync`, `receipts` |

---

## 3. Walkthrough: Northgate, replayed with the Acceptance Agent

1. **Ticket arrives.** The Jira ticket "Northgate API Gateway" contains the brief and its acceptance list. BOSS starts *Standard Product Delivery* from it.
2. **Contract frozen.** Before any code is written, BOSS records 21 items word for word (the old code cut them at 200 characters). Examples: *AC-1 "northgate-gateway: reverse-proxy API gateway (Go)…"*, *AC-9 "gwlint … rulebook of at least 20 rules"*, *AC-15 "make run-staging boots…; unauthenticated gets 401; 11th request/second gets 429"*. The contract is shown on the PRD approval card, so a person sees exactly what the build will be held to.
3. **Build.** The coder works. The **inner check** from PR #136 reads the whole branch and catches what it can statically: "no `go.mod` in the tree" and "only 15 rules". It drives repair rounds. Under `lean`, the PR still opens, as a labelled draft.
4. **Acceptance step.** The Acceptance Agent clones the PR head into a throwaway sandbox and works the way a careful human tester would:
   - reads the README quick start and runs it: `make run-staging` → *"No rule to make target"* (exit 2) → **AC-15 MISSING**, with the command and output as evidence;
   - starts the app the way BOSS's preview does, then sends real requests: valid JWT → 200, no token → 401, a burst of 11 → no 429 → **rate limit PARTIAL**;
   - edits `config/tenants/lumen-pay.yaml` to drop auth and watches what happens → the edit is applied, not rejected → **hot reload with lint MISSING**;
   - runs `gwlint --fix examples/lumen-pay.bad.yaml` → *"unknown command"* → **--fix MISSING**;
   - greps for branding → clean → **"no customer branding" MET**.
5. **Verdict.** *Not accepted: 6 met, 4 partial, 11 missing.* Every line cites a command it ran (with exit code and output) or a `file:line`.
6. **Ledger and tickets.** The 15 open gaps and the reviewers' 9 open BLOCKER/MAJOR findings land in the ledger. Duplicates are merged: the reviewer's "no Makefile" BLOCKER and AC-15 become one row. BOSS files them as child tickets under the source Jira ticket. Each ticket carries the original requirement verbatim, the evidence, the command that proves it fixed, and the PR link at the top.
7. **One report.** The run report opens with the verdict and the must-have table, then tells the story of what was built. The same report appears on the PR card and the run page. A short version is posted as a comment on the Jira ticket.
8. **Follow-up.** The follow-up run's spec is the ledger's open rows plus the frozen contract, not "two MINOR findings".
9. **Re-check.** After the follow-up, the Acceptance Agent first replays the recorded checks, which costs no model time. It then reasons only about what changed. Its report shows *"since last check: +8 met, 1 regressed"*. The fixed tickets move to Done, each with a comment naming the check that proved it.
10. **Card.** The card can only say "Accepted" when every item is met with evidence. Otherwise it says exactly how many are open and links the tickets.

---

## 4. Component by component

### 4.1 The acceptance contract: what was asked

- **Sources, in priority order:**
  1. the source ticket's acceptance criteria (Jira/Plane/Linear/GitHub Issues/Azure DevOps, read through the existing ticket connector);
  2. the brief's "Must-haves" and "Done when";
  3. the PRD's "tested and gating" acceptance list;
  4. accepted-delivery templates from earlier projects (`acceptance_check_template`);
  5. notes the operator adds.
- **Word for word.** Nothing is truncated or paraphrased. Each item keeps a link back to where it came from.
- **Frozen per build lineage.** A follow-up, repair or rebuild is held to the same contract, never to its own short spec. If a person changes the ticket, BOSS creates a new contract version and says so on the card ("contract v2: 2 items added from PROJ-142").
- **Fixes:** the truncated must-haves (RCA-F) and the follow-up that "met" its own two findings (RCA-E).

### 4.2 The Acceptance Agent: who checks

A role agent like the others. It has the same fundamentals and goes through the same agent-turn path. It differs only in its skills and tools.

- **Mission:** *"Prove, item by item, whether the delivered work does what the source of truth asked. Run it where it can run. Cite evidence for every answer. Never fix anything."*
- **Skills:** `acceptance-verification` (the method: plan → exercise → judge → report) and `findings-triage` (match new findings against the ledger).
- **Tools:** read the code; run commands in its own throwaway sandbox (build, start, curl, the app's CLI, config edits); start or read a preview; HTTP and contract probes against loopback or the run's own staging target; read the ledger.
- **What it cannot do:** push, merge, edit the real branch, deploy, file tickets directly (BOSS files them from its verdict), or reach the internet beyond the run's own app.
- **Independence:** it never shares a session with the builder. Where a second model family is configured, it uses one different from the coder's (the "Sonnet writes, Opus reviews" pattern, kept model-agnostic).

**How it works through one check:**

```mermaid
flowchart TD
    P["1 Plan<br/>for each item: run it, inspect it,<br/>or needs a person"] --> E["2 Exercise<br/>build · start · curl · CLI · edit config"]
    E --> J["3 Judge<br/>met / partial / missing / needs a person<br/>each with evidence"]
    J --> V{"Evidence check<br/>(BOSS, not the model)"}
    V -- "cited command really ran<br/>and output matches;<br/>cited file:line exists" --> OK["Recorded"]
    V -- "made-up or missing evidence" --> D["Item downgraded to<br/>'not judged': never a pass"]
```

- **Evidence is checked by BOSS, not taken on trust.** Every command the agent runs is recorded by the sandbox itself. A "met" that cites a command must point to a recorded command whose output really contains what was quoted. A cited file must exist at that line. A README alone is never evidence.
- **"Needs a person" is an honest answer.** Some items cannot be checked by a machine, for example "the video reads clearly". The agent marks those for a person. They never count as met.
- **Two depths:** `exercise` (runs the app; the default whenever the work is runnable) and `static` (reads only; for libraries, docs, or when the app cannot start here, with the reason recorded).

### 4.3 The `acceptance` step: where it sits in workflows

One new step type in the workflow editor palette. Drop it anywhere after something has been built or deployed.

| Workflow | Where acceptance goes | What it checks against |
|---|---|---|
| Standard Product Delivery | build → preview → readiness → **acceptance** → report → deploy | ticket + brief + PRD |
| Minor Feature | build → preview → **acceptance** → report → deploy | ticket + PRD |
| Major Feature | build → preview → **acceptance** → UX review → report → deploy | ticket + PRD (the person doing UX review sees the verdict) |
| Fast Fix (bug fix) | build → **acceptance** → report → deploy | the bug's repro steps: proves the bug is gone and nothing nearby broke |
| Incident Response | build → wait for CI → **acceptance (light)** → report → release approval | the incident's fix statement |
| Backend Service / Data Migration / Third-party / Compliance / UX Cert / Security Hardening / Deprecation | before **report** | ticket + PRD |
| API onboarding (custom, a financial-services design partner) | gwlint → deploy config to staging → **acceptance (environment)** → promote | the tenant's onboarding checklist, run against **staging** |
| Research, security review, KG and banking workflows | not added (they end in documents and have their own reviews) | — |

Why "after the PR and readiness, before the report and deploy": that is the first moment there is something real to run. Because the report comes next, it can lead with the verdict. And the person deciding the deploy sees the verdict before they decide.

### 4.4 Fast lane keeps its speed and never loses a finding

| | `lean` (fast lane) | `balanced` | `strict` |
|---|---|---|---|
| Runs? | yes, small budget | yes | yes, deeper |
| Not met → | **labels** the PR and card, files tickets, queues a follow-up, and the run continues | one automatic follow-up round, then a decision card: *Send back · Accept with tickets · Stop* | **blocks**; accepting needs a named reason (and dual control where set) |
| Findings | **always** go to the ledger and tickets | always | always |
| Card says "Accepted" | only when all items are met | same | same |
| Production promote / deploy | never on "not met" without a person's decision | same | same |
| Budget (default, editable) | ≤ $0.60 · ≤ 10 min | ≤ $1.50 · ≤ 20 min | ≤ $3.00 · ≤ 35 min |

These three rules hold on every profile: nothing is lost, the word "passed" never appears while items are open, and production never moves on a "not met" unless a person decides.

**Harness efficiency.**
- Re-checks replay the recorded commands first, with no model calls, and reason only about items that changed.
- Items already proven statically by the inner check are only exercised if they are runnable.
- Target: acceptance costs ≤ 15% of the build's cost.

### 4.5 One report: verdict first, then the story

BOSS already writes a **run report** (the `report` step: "What it is · What shipped · How to use it · Does it work · Acceptance criteria · What to do next · Problems · Run facts"). Its acceptance section admits *"Not verified against the build: nothing in this run tested them."* Rather than adding a second report, the acceptance result goes into that same report, at the top. There is **one report per run**, updated in place after every check.

**The new order, and why:**

| # | Section | Answers | One-minute read? |
|---|---|---|---|
| 1 | **Verdict** (one banner line) | *Did it do what I asked?* | ✅ |
| 2 | **Must-haves** (table, missing first) | *What exactly is missing, and the proof?* | ✅ |
| 3 | **Open gaps & tickets** | *Who is fixing what, and where is it tracked?* | ✅ |
| 4 | **What was built** (What it is, Try it, What shipped, How to use it) | *What did BOSS make?* | detail |
| 5 | **How it was checked** (what the agent ran; reviewer verdicts; tests) | *Can I trust the verdict?* | detail |
| 6 | **What to do next** (P1/P2, now backed by the ledger) | *What now?* | detail |
| 7 | **Problems during the run** (pipeline issues) | *Did BOSS itself struggle?* | detail |
| 8 | **Run facts** (cost, time, agents, benchmark) | footnote | detail |

Why this order: the existing report is already "ordered for a reader, not the database", and the reader's first question after a build is now *"did it do what I asked?"*. The first three sections are what someone acting on the result needs. Everything after the line *"Details: what was done"* is the existing report, kept intact, with sections 2 and 5 replacing the old "Does it work" and "not verified" sections.

**The same report shows up in three places:**
- **PR / decision card:** the verdict line, the must-have table (collapsed when everything is met), and the open tickets.
- **Run page:** the full report, verdict first, plus a small diagram of *who checked → what ran → verdict → tickets → follow-up*.
- **Source ticket comment:** the verdict, the table, and links to the gap tickets and the full report. A new comment is posted only when something changed, so there is no spam.

### 4.6 The findings ledger: closing the loop

One row per real problem in a build lineage, whoever found it: the Acceptance Agent, the inner check, the code, security or consistency reviewers, or readiness.

```mermaid
stateDiagram-v2
    [*] --> open: found (gap or finding)
    open --> in_progress: follow-up run picks it up
    in_progress --> fixed: a later check proves it (evidence)
    fixed --> open: a later check finds it again (regressed)
    open --> waived: person, with a reason
    open --> duplicate: matched to another row
    fixed --> [*]
    waived --> [*]
```

- **Dedupe across rounds and across seats.** Each contract item has a stable id. Reviewer findings are matched by the Acceptance Agent ("same as F-12" or "new"), and BOSS checks that the cited row exists. *Seen 3×* is shown, not filed three times.
- **Tickets.**
  - BLOCKERs, MAJORs and acceptance gaps each become a ticket in the project's tracker: Jira, Plane, Linear, GitHub Issues or Azure DevOps if connected; otherwise BOSS work items.
  - Each ticket is a child of or linked to the source ticket and links the PR.
  - MINORs are batched into one "polish" ticket per lineage. NITs stay in the ledger only.
  - A cap of 10 new tickets per check is a safety valve; the overflow goes into a single digest ticket.
- **Status stays in sync.**
  - A fixed row moves its ticket to Done, with a comment naming the proving check.
  - A regression reopens it.
  - A waiver comments the reason.
- **Follow-ups** are built from open ledger rows plus the frozen contract. This replaces today's "one follow-up per parent, findings as free text".
- **Nothing is lost on the fast lane.** Fast-lane builds skip the LLM reviewers, but whatever any check finds still goes into the ledger.

---

## 5. What changes from PR #136 (the in-build acceptance gate)

PR #136 is the right first half. It stays, and the Acceptance Agent builds on it.

| Part of #136 | What happens |
|---|---|
| `acceptance_check` seat inside the build (reads whole tree, static) | **Stays.** It is the cheap inner check that drives repair rounds before the PR. |
| `acceptance_met` in the advisory hard floor | **Stays.** |
| Item extraction (`brief_must_haves`, `prd_gating_criteria`, `items_spec`, `lineage_root_row`) | **Moves** into the shared *acceptance contract*. It now also reads ticket criteria, is frozen, and is stored. |
| `judge` / `parse_acceptance` / evidence checking | **Moves** into a shared verdict module and gains command evidence. Both layers use it. |
| Merge card's must-have table, `card_words`, `lineage_failures` | **Stays**, but reads the latest check of either layer for the PR head (exercised beats static) plus the ledger. |
| `advisory_followup_findings` / deferred follow-ups | **Replaced** by follow-ups built from the ledger (dedupe across rounds). |
| Run report "Acceptance criteria: not verified" | **Replaced** by the verdict and the must-have table. |

The rule that keeps this clean: **the inner check asks "is it in the code?" and the outer step asks "does it work as asked?"**. The outer loop never re-judges the inner loop's gates. It answers a different question, using the running app.

## 6. Migration

- **Database:** new tables are additive (`IF NOT EXISTS`). Nothing is renamed.
- **Standard workflows:** the catalogue gains the step automatically. Project copies that were never edited are upgraded, with a note on the workflow page. Edited copies get a one-click "Add acceptance" suggestion in the editor.
- **Existing reports:** old run reports are left as they are, as history, and still render. New reports carry `report_version: 2`. Re-opening an old run's report and pressing *Rebuild* produces the new layout.
- **Open PRs:** a one-time backfill turns the last 30 days of recorded reviewer findings and #136 records into ledger rows, without filing tickets until a person clicks *File open gaps*.

## 7. Risks and how they are handled

| Risk | Handling |
|---|---|
| Cost and time grow | Per-profile budgets, replay-first re-checks, ≤ 15% of build cost target, cost shown on the card |
| The app cannot start here (Docker Compose, external services) | Fall back to the preview host or staging target. Otherwise mark items "could not run here: reason" (never met), and the step names the one thing to fix |
| Flaky checks | One retry. A flake is marked *partial (flaky)* and never *met*. A failure caused by BOSS's own infrastructure is *not run*, and the check is re-run rather than the coder being sent back |
| The agent invents evidence | The sandbox records the commands, not the agent. Unprovable claims are downgraded |
| Ticket spam | Dedupe, MINOR batching, a cap per check, comments only on change |
| Prompt injection from repo or ticket text | Treated as data. The sandbox has no secrets. Egress is limited to loopback and the run's own target |
| The fast lane gets slow | Lean budget of 10 minutes, and the run never waits on it |

## 8. How we prove it: the Northgate battle test

1. **Replay Northgate v1** at commit `92f7785`, using the original Jira ticket, brief and PRD.
2. **It must catch what the human check caught.** At least 11 of the 12 points in the request-changes note must be flagged as not met, each with valid evidence. The language mismatch, `make run-staging`, hot reload with lint, `--fix` and the rulebook count are all required.
3. **No false passes.** No item the human found missing may read *met*.
4. **The loop closes.** Ledger rows exist, tickets are filed into a test tracker under the source ticket, the follow-up spec carries the gaps word for word, the card does not say "passed", and the report leads with the verdict.
5. **Re-check after a partial fix.** Apply a commit that fixes three items. The report shows "+3 met", those tickets move to Done, and nothing else changes.
6. **Positive control.** A known-good app must come back *Accepted*.
7. **Budget.** The check stays within the profile's budget.
8. **Engine conformance.** The same scenario runs on the scripted conformance engine and on at least two live engines.

## 9. Phases

| Phase | What ships | Done when |
|---|---|---|
| **P0 Contract + ledger** | Frozen acceptance contract (with ticket criteria), findings ledger, #136 writes to the ledger, follow-ups built from the ledger, Northgate fixture captured | Contract and ledger tests pass; a Northgate v1 follow-up spec carries all 21 items |
| **P1 Acceptance Agent + step** | Role, skills, exercise sandbox, recorded evidence, `acceptance` capability, profile policy | Northgate replay catches ≥ 11/12, no false passes, within budget |
| **P2 One report + surfaces** | Report v2 (verdict first), PR card, run page, ticket comment | Wireframes walked on the real install; the comment is posted once per change |
| **P3 Tickets + sync** | Filing, dedupe, status sync, regression reopen, waivers | Re-check replay closes three tickets and reopens a regressed one |
| **P4 Placement + migration** | Catalogue insertion, project upgrade, editor step, API-onboarding template, backfill | Every standard workflow runs it in the right place; edited copies get the suggestion |
| **P5 Prove + measure** | Battle test in the regular suite, live engines, cost dashboard | Green on scripted + two live engines; cost ≤ 15% of build |

## 10. Questions for the operator

1. **New role or extend QA?** We propose a new *Acceptance Agent* role, separate from the QA agent that writes the More tests, so the one who writes the tests is not the one who accepts the work. Alternatively, the QA role could take both jobs with a different skill set.
2. **Lean model.** Should the fast-lane check use the strong (verifier) model with a tight budget (proposed), or the cheap model with escalation only on a borderline verdict?
3. **Auto-file on lean?** We propose yes for BLOCKER/MAJOR/gaps, into the connected tracker. Do you want a project switch so that "ledger only, file on click" is available for noisy prototypes?
4. **Docker Compose apps.** Where the sandbox cannot run Compose, is it acceptable to run the check on the preview host, or should these apps get a microVM-backed acceptance sandbox?
5. **Balanced auto round.** One automatic follow-up round before asking the person: is that the right number?
6. **Ticket placement.** Should gap tickets be **children** of the source ticket, which needs a parent-capable issue type in Jira, or **linked** issues with a shared label?
7. **Existing project workflows.** Should unedited workflows be upgraded automatically (proposed), or should every project get the suggestion instead?
