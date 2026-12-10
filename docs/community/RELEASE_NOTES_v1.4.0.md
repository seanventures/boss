# BOSS Community 1.4.0

Tag: `v1.4.0`. This is a release, not a release candidate.

1.4.0 lets BOSS pick or design the workflow for a brief and staff each step from the project's agents and their templates. Every project gets a page with its preview, its last good run, its run history and a Repo tab. You can set up a sample project, or add a BOSS pack to the Workflow library, with one button in the console. The Acceptance Agent now runs inside the standard workflows, and the "Onboard a config file" API onboarding chain runs end to end, including on your own API gateway. Work that hits a network, login, limit or disk problem now waits and resumes by itself instead of failing. BOSS Community also installs on Windows with Docker Desktop. Every PR in this release had an independent review before it merged, security-relevant PRs also had a separate security review, and an independent walk of the console in a browser checked the new screens; its findings were fixed in #480 and #488–#496.

## What was tested

The release gate ran on 2026-12-09 on a laptop install upgraded to main `2e98d08d9` (`2e98d08d958797c3b22705f032a35d49a1219102`), the code in this release:

- plumbing 20/20
- engines 21/21
- journeys 2/2
- onboarding_chain 30/30

The journeys include the new `onboarding_chain` journey (`scripts/e2e-gate.sh onboarding_chain`, scripted engine, no model spend).

## Highlights

- **Set up a sample project from the console.** **Try a sample** opens a gallery (deep link `?new_project=sample&sample=<key>`). One button sets up the API partner onboarding sample: the project, its repository (shipped in the image), the "Onboard a config file" workflow and its pack, the agents with their Passports, and a gateway. You can use BOSS's bundled stand-in gateway or connect your own. Each row shows its progress. A failed row can be retried, moved to another port, connected, skipped or replaced with the stand-in, and the whole sample can be reset. No script, shell or API key is needed. (#485, #490, #493, #494)
- **BOSS packs in the Workflow library, one click to add.** Workflows › Library lists every shipped pack: API partner onboarding, SRE / Helpdesk, Banking data quality, AML alert investigation, Regulatory compliance, Rulebook extraction and Everyday team workflows. A new project sees **Start with a BOSS workflow**. Once it has workflows of its own, the packs fold into one **From BOSS · N to add** strip. A card whose needs are unmet is locked and says what to do (**Load sample**, **Add a regulation**). **Try example** fills the workflow's start form field by field. (#482, #488, #493, #494, #496)
- **The start card shows who runs each step, and you can change it.** New work shows one line, "Agents picked for N steps · Change". Change opens each step's agent, why it was picked and the alternatives. A swap picker ranks the project's agents for that step and folds away the ones that cannot run it, each with the reason (separation of duties, other work, Passport, paused). **Create from template** makes a new agent and picks it for the step. Start uses your swaps. (#483, #491, #495)
- **A page for every project.** It has a preview hero (Open, Restart), the last good run with its step lane, agents, PR, tests and cost, run history with filters, and one-click Change and Build. Each run shows one status everywhere. A run that says it is live but has had no working step for too long reads **Stalled**; a GitHub or environment wait that BOSS resumes by itself stays Running. (#470, #456, #458, #480, #489, #492, #495)
- **Repo tab.** Browse files at any branch or tag, commit history (it follows renames), blame, and compare/diffs, for every repository the project has. It reads with the same credentials builds use, and content is masked like build output. The tab also lists pull requests with their build and agents. (#455, #468, #476, #489, #492, #495)
- **You approve the workflows BOSS designs.** Create scores the standard workflows against the brief and decides to reuse one, fork one or design a new one. When it forks or designs, agents agree on a workflow in the background while the project runs its best standard one. The new workflow joins the project library only after a person approves its card. Workflows › Designed by BOSS shows the diff against the nearest standard, the fit and the dissent, with **Approve** or **Reject** with a reason. (#453, #457, #463, #466, #469)
- **Onboard partner configs on your own API gateway.** A new guide, [Onboard partner configs on your own API gateway](ONBOARD_PARTNER_CONFIGS.md), walks a design partner through the "Onboard a config file" workflow and the Acceptance agent on their own gateway repository. The product gaps it found are fixed. An opt-in `BOSS_CONFIG_TARGET_DIRS` mounts validated folders as config targets (system trees, home, the install folder and symlinks out are refused). The Config folder form has a **Reload URL** field, the host drawer shows **Host id** with Copy, and `boss targets hosts` lists the ids. (#479, #484)
- **One-person approvals for pilots.** Identity › Seats has a switch for the org policy `single_operator_waiver`. Tier-3 decisions, production among them, normally need two different people. With the switch on, one approver is enough. It turns on by itself when the org has exactly one active person (Identity › Seats shows the count), and you can still set it either way. Use it for a pilot run by one or two people, where nobody else could give the second approval; turn it off when the team grows. Only someone with `security_policy:manage` can flip it, the change is logged, and production deploys still always ask for an approval. (#485)
- **Template A/B bench (for maintainers).** `scripts/harness-bench ab` compares arms × models × repeats with a spend estimate. It uses the same staffing pick that ships, and a real run needs an approved spend key. (#475, #478, #459)
- **Windows.** BOSS Community installs and runs natively on Windows 10/11 with Docker Desktop, with no WSL distribution needed: `powershell -ExecutionPolicy Bypass -File .\install.ps1`. Then `boss status`, `boss doctor`, `boss upgrade` and the other lifecycle commands work from PowerShell, cmd.exe and Git Bash. See [Windows](WINDOWS.md). Contributed by an enterprise contributor. A security follow-up added Windows private-file ACL checks. (#464, #487)

## Agent templates and dynamic workflows

- **Every agent knows its template.** Each project agent is linked to its Agency template. A free word-match pass runs first, then a model judgment for close calls. You can unlink one, and BOSS remembers. (#460)
- **New agent from a template.** It makes a new agent on its own role, with the template's skills and MCP servers granted, and it is offered on every row. Before, installing a template rewrote the shared role it named, so "Code Reviewer" changed the reviewer every build used. (#462, #476)
- **Template installs are honest.** Each profile keeps its own model policy, a template's playbook reaches the step that runs it, the install says which agent it changed, and the Agency (MIT) notice is listed. (#454)
- **Step staffing.** A run started from a prompt proposes an agent for each step (who, why, the alternatives), fitted to the project's stack and domain. (#461, #473)
- **Fit check.** All ungated standard workflows are now offered to the fit check. Before, 4 of 20 were never considered. (#453, #457)

## Acceptance Agent and API onboarding

- **Acceptance is a step in 12 standard workflows.** It runs after the checks and before the report and release, against the running preview or the deployed environment. An unedited seeded copy of a workflow takes the new step on upgrade. (#432)
- **The run report leads with the verdict.** The run page has an Acceptance strip, the decision card has its own section, and a Findings ledger is also in the API and MCP. (#433)
- **The project's own checks count as evidence.** Before planning, BOSS runs every check the project declares (`.boss/validators.yaml`, acceptance `checks`, or a `lint`/`validate` script) on the files it ships. A check that could not run says "Couldn't validate here" instead of rejecting. (#436, #437)
- **"Onboard a config file"** runs validate/fix, checks, merge, staging, contract tests, Acceptance against staging, and then production, on a sealed install. Repeated practice runs brought these fixes:
  - No build may loosen a security setting (CORS, credentials, TLS, auth, limits, inline secrets) unless the brief asks.
  - Review sees only this run's input.
  - Failures already on the base commit never block.
  - Repairs cover only failures the change caused, under one cap.

  (#436–#439, #442–#446)
- Acceptance runs in the API container's sealed sandbox. It no longer retries for an hour on the worker. A toolchain's own cache or Go telemetry no longer marks a session as tainted. (#448, #450)
- The worker-run acceptance check now actually asks the project's engine. Before, it planned and judged nothing. (#435)

## Approvals and runs

- **Approval cards colour by meaning.** Known gaps are amber, and only real failures are red. There is one approve flow ("I've read the N open findings" plus a reason), and the approver list shows only eligible people. Production honours a person's recorded decision on "a person decides" findings. (#452)
- **Nobody approves a deploy that cannot run.** Before a staging or production card opens, BOSS checks that the environment has a target. If it has none, the run waits with the fix (Infra › Fleet › + Add › App target) instead of failing after the approval. (#451)
- **One test verdict everywhere.** A suite whose failures all exist on the base commit no longer reads "Not ready — a failing test suite" on the merge card. (#441)
- **Environment failures wait and resume.** When the network is down, a model limit is hit, a login expired, the disk is full or a host is asleep, the work waits with a plain reason and the fix, and resumes by itself when the cause clears. (#440)
- A gated step is never claimed before its approval card exists, and a waiting merge step notices BOSS's own merge on every wake. (#467, #471)
- The risk tier is repeatable (a model may raise it only with quoted evidence). There is a plan card, plain step log lines and one cost source. (#442–#444)
- The first Start on a second project no longer fails with `agent_without_passport`. (#486)
- The New work Application picker lists only a project's real apps, not run titles. (#480)

## Disk and backups

- **Upgrade backups no longer grow without bound.** BOSS keeps the newest 5, then one a day for 7 days, within 10 GB. `boss prune` applies the same rule, only to this install's backups. (#449)
- The throwaway Postgres in the e2e gate no longer leaves a volume behind. `boss doctor` and the Storage card show an "Upgrade backups" row and the safe command for unused volumes. (#449)

## Security

- **The sign-in rate limit holds across the window boundary.** It was a fixed-window counter, so a burst split across a minute boundary was never refused. (#472, #474)
- Tool-free model calls are checked against a flag allowlist, and Maven and Gradle reach the egress proxy by address. (#438)
- A ServiceNow change close can no longer cite another project's receipt, and `cancel_workflow_run` is classed as destroying work. (#434)
- On Linux, the network seal falls back to nftables only when iptables names CONNMARK or conntrack; any other error fails closed and is printed. (#487)
- Schedulers and routes no longer start new work for archived projects. Step output and run input are no longer read or written in SQL outside the sealed path. (#481)

## Console fixes from the UI walk

- Library confirms, toasts and menus stay in view on every area. The area transition animates opacity only. (#488)
- The start card's staffing read and Start answer within their caps: a display-only permission question no longer waits on the org's audit lock. (#495)
- Arriving at a place in the console waits for the panels above it to settle, and URL writes reach the router, so a dropped parameter does not come back. (#496)
- Runs keep a one-line step lane that scrolls sideways, the composer names the PR or build branch instead of a raw branch id, and Retry and Skip have icons and tooltips. (#489, #492)

## Changes you may notice

- **Custom ("Other") model servers on a private network over https.** List the host in `BOSS_MODEL_PRIVATE_SERVERS`. Otherwise Connect, Test and the model list refuse it. Builds are not affected. (#501)
- **A saved secret is sent only to the server it was saved for.** If you move an MCP server, gateway, tracker, email, intake connection, external or remote agent, or embedding model to another server, type its secret again. Edits that keep the same server keep the secret. Changing between http and https, or changing the port, counts as a move. (#501, #504)
- **Telemetry and the Kubernetes walk.** (#504)
  - Datadog (`DD_*`) and PagerDuty (`PAGERDUTY_TOKEN`) keys go only to Datadog and PagerDuty.
  - Any other token needs its host in `BOSS_CREDENTIAL_HOSTS`. Use `connector=host` for that connector's own prefixes, for example `prometheus=prom.internal` for `PROM_*`. Otherwise list it by the variable's name.
  - A public host needs https.
- **Secrets used as HTTP auth headers need an "Only sent to" server** (Infra › Secrets). Secrets marked this way before 1.4.0 show **Needs server** and stop working until you save them again with a server. (#504)
- **Deploy targets.** Moving a target to another host drops its bound secrets, except the new host's own SSH key. Only deploy-type secrets can be bound to a target. (#504)
- **Remote agents.** A profile whose `token_env` is outside the allow-list shows why it can't run and names the setting to change. BOSS's own secrets can never be used. (#501)
- **Compose installs now pass `BOSS_CREDENTIAL_HOSTS` and `BOSS_SECRET_REF_ENV_ALLOW`** to the containers. `.env.example` documents both. (#504)
- **The console moves between screens without full page reloads.** It keeps showing data you have already loaded while it refreshes, and it clears that data on any change and when you sign out. (#505, #506)
- **Old `build:` links in notifications now open the build cockpit.** Work rows use `work:` links. (#503)
- **The Community API contract (`api/openapi.yaml`) is now generated from the running API**, so it lists every route the Community API mounts. (#502)
- **Faster navigation.** (#507, #511, #513, #516)
  - Each browser keeps one live connection, so having many tabs open no longer freezes the console.
  - Switching projects usually takes under a second.
  - A move that stalls recovers by itself.
- **The API no longer stalls on GitHub calls.** A slow GitHub answer no longer holds up the rest of the API. (#517)
- **Built-in MCP tools now work.** Install and upgrade create the internal token they need. BOSS's token is never sent to search providers, and you can't register BOSS's own tool addresses as your own MCP server. (#509, #514)
- **New setting `BOSS_WEB_INTEL_ALLOW_PROXY_ONLY_NAMES`**, off by default. (#509)
- **New setting `BOSS_API_WORKERS`**, held at 1 for now. Multiple API workers come once the stateless-API work (BOSSAPP-1640) is done. (#510)

## Upgrade notes

- Back up first. `boss upgrade --to v1.4.0` writes a backup (database, keys, artifacts and the local repositories volume), applies the schema and rebuilds the images. The console changes appear only after the web image is rebuilt, which `boss upgrade` does.
- New tables: `agent_template_links`, `step_staffing_proposals`, `workflow_design_drafts` and `workflow_version_provenance`. New column: `workflow_definitions.dismissed_suggestions`. The sample setup adds its own setup records.
- **On by default** (each can be turned off): `BOSS_ACCEPTANCE_STEP`, `BOSS_AGENT_TEMPLATE_LINKS`, `BOSS_AGENT_FROM_TEMPLATE`, `BOSS_STEP_STAFFING`, `BOSS_DYNAMIC_WORKFLOW_DESIGN`, `BOSS_PROJECT_PAGE_V2` and `BOSS_REPO_BROWSE_ENABLED`. With `BOSS_PROJECT_PAGE_V2` off, the project page is as before. **Off by default:** `BOSS_ACCEPTANCE_BACKFILL` (it backfills reports for old runs) and `BOSS_CONFIG_TARGET_DIRS` (nothing is mounted while it is unset).
- Unedited seeded workflows gain the Acceptance step on upgrade. Edited copies are left alone.
- **Backup retention changes on upgrade.** The steward keeps only the newest 5 pre-upgrade backups plus one a day for 7 days, within 10 GB, so older ones can be pruned after the upgrade. Copy any you want to keep before you upgrade.
- Dynamic workflow design can spend model credit in the background, capped by `BOSS_WORKFLOW_DESIGN_COST_CAP_CENTS`. Turn it off with `BOSS_DYNAMIC_WORKFLOW_DESIGN=0`.
- The version stamps now say 1.4.0 everywhere: the console, the API's `X-Boss-Version`, the packages and the Helm chart (`version` and `appVersion`).

## Known limits

- A typical move between screens takes about 1.5 s on a busy laptop. Occasional pauses of about 7 s remain while the API runs one worker. Work continues in BOSSAPP-1640 and follow-ups.
- The console was not walked in a browser at 1280, 768 or 400 px wide in this release.
- Preview logs are shown without redaction (BOSSAPP-1652).

## Known issues

- On the Repo tab, changing the ref may reload the whole page in some browsers. It has not been reproduced outside a browser yet.
- The start card's brief box keeps every keystroke in tests. One walk saw keys lost while the staffing card answered late, and that still needs a trace in a real browser.
- The Regulatory sample shows as "Coming soon" in the sample gallery. The Regulatory compliance pack can still be added from the Library.
- The template A/B bench has run only at $0; no real-model comparison has run yet.
- Windows support is new. It has had less use than the Linux and macOS installs, and the e2e gate does not run on Windows.

## Merged since 1.3.1

Every pull request merged to main between v1.3.1 and this release, one line each.

- #432 The Acceptance step is placed in the standard workflows, added on upgrade, and shown in the editor.
- #433 The run report leads with the Acceptance verdict, with a decision card section and a Findings ledger (also in the API and MCP).
- #434 Security guards are green again: ids classified, writes declared, the cancel test fixed.
- #435 The worker-run acceptance check asks the project's engine; the Acceptance battle test joins P1.
- #436 The onboarding and Acceptance chain runs end to end and reads plainly.
- #437 The config-file chain runs on a sealed install.
- #438 Tool-free model calls use a flag allowlist; Maven reaches the proxy by address.
- #439 No build loosens security, review sees only its own input, and base-commit failures never block.
- #440 Environment failures wait with a plain reason and resume when they clear.
- #441 One test verdict, base commit included, on the merge card and everywhere else.
- #442 Repeatable risk tier, a plan card, confirmed login loss and a plain step log.
- #443 A run notices BOSS's own merge, names who decided and cancels its builds.
- #444 Repairs only for failures the change caused, under one cap; one cost source.
- #445 BOSS's file edits run before the gate, and a re-verify is judged like the gate.
- #446 Acceptance always has a contract; review judges this run's file.
- #447 "Onboard a config file" becomes a release-gate journey (`onboarding_chain`), with six fixes it found.
- #448 Acceptance runs in the API container's sealed sandbox, or waits on one blocker.
- #449 Disk leaks behind the hand-run prunes are fixed; upgrade backups are capped.
- #450 A toolchain's own cache and Go telemetry no longer taint a session.
- #451 Nobody approves a deploy that has no target to run on.
- #452 Approval cards colour by meaning; production honours acknowledged findings.
- #453 Design doc: reuse a standard workflow or design one for the brief.
- #454 Template installs keep each profile's model policy, pass playbooks to the step and list notices.
- #455 Repo API: files at any ref, file history, blame and compare.
- #456 Measured today's clicks for Change, Build, Preview, runs and repo.
- #457 Fit check: reuse, fork or design a workflow for the brief.
- #458 Wireframes for the project page.
- #459 Benchmark fixtures for UI, service and backend projects.
- #460 Every agent is linked to its Agency template.
- #461 Step agents are proposed from the prompt, the project's agents and their templates.
- #462 Create a new agent from a template, on its own role.
- #463 Agents agree on and draft a workflow in a design meeting.
- #464 BOSS Community installs and runs natively on Windows with Docker Desktop.
- #465 The onboarding chain judges the staging card from the record, not from what its poller caught.
- #466 Approve a designed workflow into the library (API).
- #467 A gated step is never claimed before its approval card exists.
- #468 Repo tab: files, commits, blame and diffs.
- #469 Review a workflow BOSS designed in the console: approve or reject.
- #470 Project page: preview, last good run, run history, one-click Change and Build.
- #471 A waiting merge step reads BOSS's merge record on every wake.
- #472 The sign-in rate limit holds across its window boundary.
- #473 Step agents fit the project's stack and domain.
- #474 The rate-limit boundary test no longer flakes.
- #475 Template A/B bench: arms × models × repeats, with a spend estimate.
- #476 The Repo tab reads like builds do; New agent from template on every row.
- #478 The template A/B bench uses the staffing pick that ships.
- #479 Guide: onboard partner configs on your own API gateway.
- #480 Project page fixes from the UI walk: real apps in Change, one status per run.
- #481 Main CI green for 1.4.0: archived projects start no work, sealed step data.
- #482 BOSS packs in the Workflow library, one click to add.
- #483 The start card shows the agent for every step, and a swap changes it.
- #484 Partner onboarding runs on your own gateway from a normal install.
- #485 Set up a sample project from the console; one-person approvals switch.
- #486 The first Start on a second project has its agents' Passports.
- #487 Windows follow-up: private-file ACLs, nftables fallback only for CONNMARK, safe watcher kill.
- #488 Library dialogs and toasts stay in view; unmet needs lock the card.
- #489 One status per run, Runs at tablet width, Repo tab fixes.
- #490 Sample setup: Connect yours for Admins, waits for step-up.
- #491 Start card fixes from the UI walk.
- #492 Re-walk fixes on the start card, Runs, project header and Repo.
- #493 Re-walk fixes on Library packs, samples and Infra.
- #494 Second re-walk fixes on Library packs, sample setup, the start form and Infra.
- #495 Second re-walk fixes on the start card, tabs, Runs and Repo.
- #496 Third re-walk fixes on Library, Knowledge Graph arrival, Infra and the start form.
- #497 Identity, audit and security guards fixed at their cause, none loosened.
- #498 Third re-walk of the start card (a stale brief is never sent), the Helm read deadline, staffing row lock, Runs, Learned ids and the Repo author picker.
- #499 Model key checks go through one real HTTP client, so Connect no longer shows "Proof held" for OpenRouter and other providers.
- #501 A stored credential is only sent to the server it was saved for (models, gateways, MCP, trackers, email, outside agents).
- #502 Script, worker and migration guards fixed; the Community API contract is generated from the mounted API.
- #503 Wireframe parity fixes on the start card, project page and sample setup.
- #504 Stored credentials follow only their own server for telemetry, intake, contract tests and deploy targets.
- #505 Faster console: one summary read per page, last answer shown first, no setup wait before feeds.
- #506 Rail clicks are soft navigations; Command Center and Workflows read steps once.
- #507 A slow screen move never reloads the page; a project switch reads only what is shown; counts wait for their list.
- #508 Fourth UI walk fixes, including the Repo Compare picker.
- #509 Install and upgrade create BOSS's internal MCP tools token; a missing one is named.
- #510 Console reads ask for org facts once; limits live in the database; the API worker count is wired but held at 1.
- #511 One event stream per browser, so console tabs never starve the connection pool.
- #512 Fifth UI walk fixes, including the Skills summary.
- #513 A newer log panel pauses the older one and says so, instead of freezing it.
- #514 BOSS's MCP tools token is used only for its own seeded tools; internal hosts are refused before step-up.
- #515 Sixth UI walk fixes.
- #516 Every soft move lands; recently used areas are kept; the rail prefetches.
- #517 GitHub calls never hold the API up (the API-wide stalls of about 15 s).
