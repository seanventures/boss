# The Acceptance step: rollout, upgrade and backfill (`BOSSAPP-1227`, `BOSSAPP-1228`)

The Acceptance Agent runs what a workflow delivered and checks every item of the ticket, brief
and PRD, with evidence. This page is for the person who runs a BOSS install: where the step
appears, how existing projects get it, the flags, and how to rebuild old run reports.
Design: [docs/design/acceptance-agent/](../design/acceptance-agent/).

## Where the step appears

| Workflow | Acceptance step | What it checks against |
|---|---|---|
| Standard Product Delivery | after Production launch readiness, before the report and the deploy | the preview |
| Minor Feature, Major Feature, Fast Fix | after Preview, before the report and the deploy | the preview |
| Backend Service Setup, Data Migration, Third-Party Integration, Compliance Release, UX Certification, Security Hardening, Deprecation / Sunset | after Preview, before the report and the deploy | the preview |
| Incident Response | after CI, before the report and the person's release approval (5 minute budget) | the build |
| Onboard a config file (API onboarding) | after the contract tests, before production | staging (`mode: environment`) |
| Research-Led Discovery, Security Review, the rules and knowledge-graph workflows, Easy Mode, Incremental Build | not added | |

In API onboarding the contract is the tenant onboarding checklist: the run's acceptance
criteria (the "Try an example" fills in the default checklist), or the ticket's own when the
run starts from a ticket. The verdict leads the run report and the message on the partner's
pull request. Production is still promoted only behind a person, and a `not_met` verdict is on
that person's card.

The step runs before the pass-2 split, so More tests never pushes to the branch while an
acceptance follow-up does.

## How existing projects get it

On the next boot (`shipped_cast.sync_project`), for every project:

- **A standard nobody edited** takes the new version by itself. The editor shows
  **BOSS added Acceptance** on it. Recorded once, as the receipt
  `workflow-upgrade:acceptance:<definition id>` and the event `workflow.upgraded`.
- **A standard someone edited** is never overwritten. It shows **New standard available**
  (take it with your changes, take it only, or not now), and the editor's check suggests
  **Add Acceptance after …** with one click.
- **A team's own workflow** that builds or deploys gets the same suggestion. For a custom API
  onboarding (validate, staging deploy, contract tests, approval, production) the suggestion
  places it before the approval, checking staging.

Runs already going keep the version they started on.

## Configuring the step

In the workflow editor, select the Acceptance step:

| Control | Input | Values |
|---|---|---|
| How | `mode` | Auto (default), Run the app (`exercise`), Read only (`static`), Against staging (`environment`) |
| If not met | `on_not_met` | Profile default, Label (`label`), Ask (`decide`), Block (`block`) |
| Profile | `profile` | Project default, Lean, Balanced, Strict |
| Tickets | `file` | File automatically (default), On click (`on_click`), Ledger only (`ledger_only`) |

Profile budgets: Lean ≤ $0.60 and 10 minutes, labels and files tickets, never waits.
Balanced ≤ $1.50 and 20 minutes, sends back once, then asks a person. Strict ≤ $3.00 and 35
minutes, blocks until the gaps are fixed or waived. A budget that runs out is `not_met`,
never a pass.

## Flags

| Flag | Default | Effect |
|---|---|---|
| `BOSS_ACCEPTANCE_STEP` | `on` | `off` keeps the step out of the standards and stops the project upgrade. Steps already in a project's workflows stay until removed in the editor. |
| `BOSS_ACCEPTANCE_BACKFILL` | `off` | Must be `on` for the backfill script's `--apply`. |

## Backfill: rebuild old run reports to v2

Runs that finished before the Acceptance Agent kept their acceptance record in the build's
quality gate, and their reviewers' findings on the build. Their run report says "Acceptance
criteria: not verified". The backfill turns those records into acceptance checks and
findings-ledger rows, and rebuilds each run report that now has a verdict to v2, in place (same
report, same links). A report with no acceptance record anywhere is left as it is.

It never files, comments on or moves a ticket. Gaps reach your tracker only when someone
presses File in the console.

```bash
# 1. Dry run (default): one transaction, rolled back. Prints what it would do.
python3 scripts/backfill_acceptance_reports.py --days 30
python3 scripts/backfill_acceptance_reports.py --days 30 --project <project id> --json

# 2. Apply, when the dry run reads right.
BOSS_ACCEPTANCE_BACKFILL=on python3 scripts/backfill_acceptance_reports.py --days 30 --apply
```

The database is `DATABASE_URL` (or `--database-url`); it is never printed. On an install, run
the same command as a module inside the API container, where `DATABASE_URL` is already set:
`docker compose exec api python3 -m boss_engine.services.acceptance.backfill --days 30`.

Exit codes: `0` done, `1` some records could not be backfilled (each is listed, the rest went
through), `2` refused (no database, or `--apply` without the flag). Running it twice is safe:
the second run finds nothing to do.

A dry run against a copy of a bench database seeded with 40 in-build acceptance records and 30
sets of review comments printed:

```text
DRY RUN (nothing written): last 30 days, every project
  Would record 40 in-build acceptance check(s) and 30 review finding(s) in the findings ledger
  Would rebuild 2 run report(s) to v2; 3 left as v1 (no acceptance record)
  Tickets filed: 0; tracker events: 0
```
