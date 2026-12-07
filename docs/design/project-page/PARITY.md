# Project page redesign: parity table (BOSSAPP-1574, T11)

This maps every capability on today's project page to where it lives in the wireframes
(`project-page-wireframes.html`, screens W1 to W5). It covers each tab, header action, drawer, and detour
(Workflows, Code Tasks cockpit, commit page, change page). The inventory was taken from the code:
`apps/web/app/projects/project-page.tsx`, `tab-*.tsx`, `drawers*.tsx`, `new-work.tsx`,
`factory/cockpit.tsx`, `projects/[projectId]/commits/[sha]/project-commit-view.tsx`, and
`changes/[projectId]/[number]/change-set-view.tsx`.

Nothing is removed. "Unchanged" means the same place and the same component. Rows that start with "—" are new
capabilities.

The click budget, the tester walk (15 steps at 400, 768, 1280 and 1600 px) and the open questions (G1 to G5)
are in the wireframe file. The operator answers G1 to G5 before T12 and T14 start.

| Area | Today | In this design | Screen |
|---|---|---|---|
| Header | Project mark, name | Header (unchanged) | — |
| Header | Repo chip (opens Repo & knowledge) | Header repo chip → **Repo › Code** | W1 |
| Header | "Add a repo" chip | Header chip → Settings › Repos (unchanged) | — |
| Header | "History" chip | Header chip → **Repo › Commits** | W3c |
| Header | "Local · Publish to GitHub" chip | Unchanged (header chip + Publish sheet) | W1b |
| Header | Live URL chip (staging ↗) | Unchanged; also "Staging ↗" under the preview | W1 |
| Header | Deploy chip (4 states) + Why? | Unchanged | W1 |
| Header | Health chip + Why? | Unchanged | W1 |
| Header | "Build failed / Waiting for your OK" tag + Why? + Next | Folded into the **Build** chip (red / amber) and Latest activity; Why? kept on the chip | W1, W4b |
| Header | Stage tag + onboarding clock | Unchanged | W1 |
| Header | Captain face + **Ask** | Unchanged (Ask Helm button) | W1 |
| Header | **+ New work** button, key **N** | Renamed **Change** (same composer, same N) | W1, W4a |
| Header | ⋯ Settings / Archive / Delete | Unchanged | W1 |
| Tabs | Overview | Overview (preview hero first) | W1 |
| Tabs | — | **Runs** (new) | W2 |
| Tabs | — | **Repo** (new: Code, Commits, Branches, Compare, Pull requests) | W3 |
| Tabs | Work (count + amber needs-you) | Work, unchanged | W1 |
| Tabs | Findings · Roadmap · Deployments · Health · Settings | Unchanged | — |
| Tabs | Repo & knowledge | Split: repo parts → **Repo**; dossier, docs, graph, learned → **Knowledge** | W3 |
| Tabs | Arrow-key tab switching | Kept, over the longer tab row (scrolls sideways under 900px) | W5 |
| Overview | "Waiting for your consent — Start" card | Unchanged, above the hero when present | — |
| Overview | Started cards (Watch it, Comment) | Unchanged, above the hero when present | — |
| Overview | Journey strip + stage drawers + How it works | Folded "Journey" row below the hero; same drawers | W1 |
| Overview | Tiles: Open work, Running, Staging, Cost · week | Running → Build chip + activity; Open work → Work badge; Staging → header chip; Cost → Captain fold. Tiles stay in the Journey fold | W1 |
| Overview | Your app: Open app, Recreate preview, Open in new tab, Try it live | Preview hero: **Open**, **Restart**, Log, Recreate, Staging ↗; Start preview when stopped | W1, W1b |
| Overview | Needs you list / All clear | Latest activity (amber items first) + Work tab badge | W1 |
| Overview | Recent work rows + All work | Latest activity timeline (rows open the same work drawer) | W1 |
| Overview | This week | Captain fold | W1 |
| Overview | Try it demo logins + Settings link | Under the preview ("Demo logins") | W1 |
| Overview | Captain card: Change, Ask, Plan next week / Choose a captain | "Captain · Helm" fold, same buttons | W1 |
| Overview | What's next: Roadmap, Accept, Rank the backlog | Captain fold | W1 |
| Overview | — (last good run lived in Workflows › Done) | **Last good run** card + honest empty state | W1, W1b |
| Work | New work bar | Kept; opens the same composer as **Change** | W4a |
| Work | Ticket import, Waiting for BOSS, Ready to start | Unchanged | — |
| Work | Latest strip: Workflow #N, Build, Change #N, Preview | Kept; Workflow → Runs › run; Build → build drawer; Change → change page | W2b, W4b |
| Work | Filters, List/Board/Tree/Mine, row actions, re-rank, Start now | Unchanged | — |
| New work | Application, kinds, textarea, full screen, attach | Composer (W4a): unchanged | W4a |
| New work | Talk it through, Continue in Ask Helm | "Talk it through" button in the composer | W4a |
| New work | Brief card, Workflow, Priority, Profile, Quality, Deploys, Crew, Branch, Read first, Issue, Also tell | "Picked for you" fold (one line; open to change) | W4a |
| New work | Add to Next, Start (⌘↵) | Unchanged | W4a |
| New work | — (step agents only after a run starts) | **Who does what** step-agent chips with swap (T5) | W4a |
| Findings | Tiles, filters, ledger, finding detail, waive/reopen/file | Unchanged | — |
| Roadmap | Plan lanes, recommendations, rec drawer, Elsewhere | Unchanged | — |
| Repo & knowledge | Repositories: Add repo, access chips, Re-check | **Repo** › repo picker ⋯ (Add repo, access, Re-check); also Settings › Repos | W3a |
| Repo & knowledge | History list (+ Change link, All N / Fewer) | **Repo › Commits** (paged, filters, PR/run chips) | W3c |
| Repo & knowledge | This app / Whole repo scope (kscope) | Toggle on Repo › Commits for multi-app repos | W3c |
| Repo & knowledge | Dossier, Docs & decisions, Knowledge graph, Learned on the job | **Knowledge** tab, unchanged | — |
| Commit page | /projects/[id]/commits/[sha]: message, author, ± , PR link, parent, layout, full screen | **Repo › Compare** with base = parent (same data, inside the tab); old URL redirects | W3d |
| Change page | Code tab file tree (PR head only) | **Repo › Code** at any ref; the change page keeps its Code tab | W3a |
| Change page | Overview, Conversation, Commits, Files changed, Checks | Unchanged; reached by **Review PR #n** and Repo › Pull requests | W3d |
| Deployments | Flow, environments, Redeploy, Promote, Roll back, logs, servers, history | Unchanged | — |
| Health | Watch, env health, incidents, monitoring, alerts, rules | Unchanged | — |
| Settings | All sections, danger zone, publish sheet | Unchanged | — |
| Drawers | work / run / build | Kept. run also opens in Runs (W2b); build drawer = cockpit drawer (W4b) | W2b, W4b |
| Drawers | needs, stage, env, deploy, captain, learned, rec, dossier, doc | Unchanged | — |
| Workflows area | Project-scoped run list, Done/Failed filters, run detail | **Runs** tab (project scope); Workflows area unchanged for all projects | W2a |
| Workflows area | Run full page (← Work) | Run view inside Runs; **← Runs** keeps filters; full page still in ⋯ | W2b |
| Code Tasks | Cockpit: Steer, Stop, Preview, attempts, ⋯ (Retry, Ask BOSS, Activity log, Copy link, Diagnostics, Share) | Build drawer, same actions; "Open the full cockpit ↗" | W4b |
| Code Tasks | Cockpit ⋯ **Change it**, **＋ Add a feature** | **Change it** in the drawer → composer on the project page | W4b |
| Code Tasks | + New build (opens New project) | Unchanged in Code Tasks; on the project, building onto the app = **Change** | W1 |
| — | — (no blame anywhere) | **Repo › Blame** | W3b |
| — | — (no file history) | **Repo › History** (commits filtered to a file, follows renames) | W3c |
| — | — (no branch/tag picker) | **Repo** branch and tag picker | W3a |
| — | — (no code search UI) | **Search code** + Go to file (T) | W3a |
