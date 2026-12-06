# Project page click audit (BOSSAPP-1573, T10)

Measured on 2026-12-06 against the real running console on the laptop (`http://localhost:3000`),
signed in as the seeded local Owner. Playwright, headless Chromium, 1600×1000 window.
The walk was read only: it pressed no Start, Open app, Approve, Merge, Deploy or Delete, and it
did not open Approvals. The guard in the walk script refused any button whose label starts with a
state-changing verb.

**How it was measured.** Every journey starts on the project list (`?area=projects`), fully
loaded. A *click* is one press. *Time* runs from the first press until the target is on screen
(for example the run's step lane, the diff header or the file tree), so it includes every page
load on the way. Each journey ran once per project in a fresh tab. Times are from a laptop that
was busy with other work, so read them as the order of magnitude, not as a benchmark.

**Projects:** `helpdesk` (6 runs, 1 completed), `helpdesk-ai` (2 runs, none completed) and
`northgate-api-gateway` (1 run, none completed). None of the three had a preview running
(`your app` state `none`).

## Results

Clicks are to reach the surface where the job is done. "+N to act" is the press(es) that would
then start something, which the walk did not make.

| Job | Clicks (to reach) | +to act | Time, median (helpdesk / helpdesk-ai / northgate) | Route | Areas left |
|---|---|---|---|---|---|
| Running preview | 1 | +1 (Open app; with no preview running it starts one, about a minute) | 3.5 s (3.5 / 2.5 / 11.1) | List → project card → Overview "Your app" → **Open app** | none |
| Latest workflow run | 3 | – | 11.6 s (6.5 / 11.6 / 13.5) | Card → **Work** tab → "Latest: Workflow #n" chip → full-page run | project → Workflows |
| Last *successful* run | 4 | – | 6.2 s (helpdesk only) | Card → rail **Workflows** → **Done** filter → expand the run row | project → Workflows |
| ↳ when no run has succeeded | 3, dead end | – | – (helpdesk-ai, northgate: "Done 0", empty list) | same | – |
| Run history | 2 | – | 5.4 s (5.4 / 4.9 / 7.5) | Card → rail **Workflows** (project-scoped "Runs (n)") | project → Workflows |
| Start a Change (project route) | 2 | +1 (type, then **Start**) | 2.6 s (3.5 / 2.6 / 2.0) | Card → header **New work** → composer (workflow "Minor Feature" preselected) | none |
| Start a Change (factory route) | 5 | +1 (**Start** in the sheet) | 5.6 s (12.2 / 5.5 / 5.6) | Card → **Work** → "Latest: Build" chip → cockpit → **⋯** → **Change it** | project → Code Tasks |
| Start a Build: open this app's build | 3 | +1 (**＋ Add a feature**, which returns to the project composer) | 6.1 s (6.0 / 6.1 / 10.1) | Card → **Work** → "Latest: Build" chip → build cockpit | project → Code Tasks |
| Start a Build: "+ New build" | 2 | +1 | 2.9 s (6.9 / 2.9 / 2.9) | Card → rail **Code Tasks** → **+ New build** | project → Code Tasks |
| Repo: commits | 2 | – | 4.9 s (6.9 / 3.8 / 4.9) | Card → **Repo & knowledge** tab → History list | none |
| Repo: a diff | 3 | – | 6.9 s (11.4 / 6.9 / 3.2) | Card → **Repo & knowledge** → a commit → `/projects/<id>/commits/<sha>` | project → commit page |
| Repo: files | 4 | – | 7.9 s (13.6 / 7.9 / 5.7) | Card → **Work** → "Latest: Change/PR" chip → `/changes/<id>/<n>` → **Code** tab | project → change page |

Notes on the table:

- "+ New build" in Code Tasks opens the **new project** flow (`openNewProject`,
  `apps/web/app/code-tasks-ui.tsx:208`), not a build of the open project. There is no "Build"
  button on the project page. Building onto the app today means New work (2 clicks), or the
  cockpit's "＋ Add a feature", which only links back to the project's composer.
- "Latest: Workflow #n" on the Work tab is the latest run, not the last good one. Nothing in the
  project says "last successful run"; it takes the Workflows area and its Done filter. When no run
  succeeded, the operator learns that only after 3 clicks, from an empty list.
- The full-page run opened from Work goes back to Work, not to the run list, so going from one
  run to the history is another rail click.
- There is no repository file browser. The only file tree is a change's **Code** tab, so files
  are reachable only through a change or PR, and only at that change's head.
- Opening the project page alone took 1.0–11 s across tries (the first press of every journey),
  most of the time in the slower journeys.
- To check: on Code Tasks › Apps, the HelpDesk AI row's "＋ Add a feature" links to
  `project_id=boss-dogfood` rather than `helpdesk-ai`. It may be where that app was built, but it
  sends a change for that app into another project.

### Where the "about ten clicks" comes from

No single job takes ten clicks. The count comes from doing them in a row, because each job lives
in a different place (project page, Workflows, Code Tasks, the commit page and the change page)
and nothing brings you back to the project. One ordinary pass, "look at the app, check the last
good run, look at what changed, ask for a change", costs 1 + 4 + 3 + 3 = **11 presses**, plus a
return to the project between each, across **four** surfaces.

## Screenshots

Small copies are in [`click-audit/`](click-audit/). The full set (33 PNGs, one per journey and
project, named `<project>--<job>.png`) stays outside the repo in the run's scratch folder.

| Job | Screenshot |
|---|---|
| Preview (Overview, Your app) | ![](click-audit/northgate-api-gateway--preview.jpg) |
| Latest run (full page) | ![](click-audit/helpdesk--latest_run.jpg) |
| Last successful run (Workflows › Done) | ![](click-audit/helpdesk--last_successful_run.jpg) |
| Change (New work composer) | ![](click-audit/helpdesk--change.jpg) |
| Change (cockpit ⋯ › Change it) | ![](click-audit/helpdesk-ai--change_cockpit.jpg) |
| Build (Code Tasks, + New build) | ![](click-audit/helpdesk--build_new.jpg) |
| Diff (commit page) | ![](click-audit/northgate-api-gateway--repo_diff.jpg) |
| Files (change › Code) | ![](click-audit/helpdesk-ai--repo_files.jpg) |

## Recommendation for the T11 wireframes

Put the six jobs on the project page and keep the operator there. The Overview hero should show
the live preview frame with Open and Restart (1 click). Next to it, the **last successful run** as
a card with its steps, PR and time, linked straight to the run (1 click). It should say plainly
"No run has succeeded yet" instead of leaving the operator at an empty Done filter. One primary
**Change** button opens the existing New work composer in place (1 click, then Start). A
**Build** status chip opens the build cockpit as a drawer inside the project rather than in Code
Tasks. That chip replaces the cockpit's "Change it" and "Add a feature" detours, which cost 3–5
clicks today.

A **Runs** tab should hold this project's history with the Done/Failed filters from Workflows.
Opening a run there should go back to the list, not to Work. A **Repo** tab should merge today's
"Repo & knowledge" history, the commit diff page and the change page's file tree. That gives
files at any ref, commits and diffs one click from the project, without a PR in between (T13/T14).

Target for T12's nav budget: every job above in 1 click from the project page, and at most 2 from
the project list. The current worst cases are 4 for the last good run and files, and 5 for Change
from the factory.
