# BOSS Community 1.4.0

Tag: `v1.4.0`. This is a release, not a release candidate.

1.4.0 lets BOSS pick or design the workflow for a brief and staff each step from the project's agents and their templates. Every project gets a page with its preview, its last good run, its run history and a Repo tab. You can set up a sample project, or add a BOSS pack to the Workflow library, with one button in the console. The Acceptance Agent now runs inside the standard workflows, and the "Onboard a config file" API onboarding chain runs end to end, including on your own API gateway. Work that hits a network, login, limit or disk problem now waits and resumes by itself instead of failing. BOSS Community also installs on Windows with Docker Desktop. Every change had an independent review, and an independent walk of the console in a browser checked the new screens; its findings were fixed in #480 and #488–#496.

## What was tested

<<E2E: plumbing _/20, engines _/21, journeys _/_, onboarding_chain _/30>>

The main session fills in this line from the release gate on the release commit, before the tag is published. The journeys include the new `onboarding_chain` journey (`scripts/e2e-gate.sh onboarding_chain`, scripted engine, no model spend).

## Highlights

- **Set up a sample project from the console.** **Try a sample** opens a gallery (deep link `?new_project=sample&sample=<key>`). One button sets up the API partner onboarding sample: the project, its repository (shipped in the image), the "Onboard a config file" workflow and its pack, the agents with their Passports, and a gateway. You can use BOSS's bundled stand-in gateway or connect your own. Each row shows its progress. A failed row can be retried, moved to another port, connected, skipped or replaced with the stand-in, and the whole sample can be reset. No script, shell or API key is needed. (#485, #490, #493, #494)
- **BOSS packs in the Workflow library, one click to add.** Workflows › Library lists every shipped pack: API partner onboarding, SRE / Helpdesk, Banking data quality, AML alert investigation, Regulatory compliance, Rulebook extraction and Everyday team workflows. A new project sees **Start with a BOSS workflow**. Once it has workflows of its own, the packs fold into one **From BOSS · N to add** strip. A card whose needs are unmet is locked and says what to do (**Load sample**, **Add a regulation**). **Try example** fills the workflow's start form field by field. (#482, #488, #493, #494, #496)
- **The start card shows who runs each step, and you can change it.** New work shows one line, "Agents picked for N steps · Change". Change opens each step's agent, why it was picked and the alternatives. A swap picker ranks the project's agents for that step and folds away the ones that cannot run it, each with the reason (separation of duties, other work, Passport, paused). **Create from template** makes a new agent and picks it for the step. Start uses your swaps. (#483, #491, #495)
- **A page for every project.** It has a preview hero (Open, Restart), the last good run with its step lane, agents, PR, tests and cost, run history with filters, and one-click Change and Build. Each run shows one status everywhere. A run that says it is live but has had no working step for too long reads **Stalled**; a GitHub or environment wait that BOSS resumes by itself stays Running. (#470, #456, #458, #480, #489, #492, #495)
- **Repo tab.** Browse files at any branch or tag, commit history (it follows renames), blame, and compare/diffs, for every repository the project has. It reads with the same credentials builds use, and content is masked like build output. The tab also lists pull requests with their build and agents. (#455, #468, #476, #489, #492, #495)
- **You approve the workflows BOSS designs.** Create scores the standard workflows against the brief and decides to reuse one, fork one or design a new one. When it forks or designs, agents agree on a workflow in the background while the project runs its best standard one. The new workflow joins the project library only after a person approves its card. Workflows › Designed by BOSS shows the diff against the nearest standard, the fit and the dissent, with **Approve** or **Reject** with a reason. (#453, #457, #463, #466, #469)
- **Onboard partner configs on your own API gateway.** A new guide, [Onboard partner configs on your own API gateway](ONBOARD_PARTNER_CONFIGS.md), walks a design partner through the "Onboard a config file" workflow and the Acceptance agent on their own gateway repository. The product gaps it found are fixed. An opt-in `BOSS_CONFIG_TARGET_DIRS` mounts validated folders as config targets (system trees, home, the install folder and symlinks out are refused). The Config folder form has a **Reload URL** field, the host drawer shows **Host id** with Copy, and `boss targets hosts` lists the ids. (#479, #484)
- **One-person approvals for pilots.** Identity › Seats has a switch for the org policy `single_operator_waiver`. Tier-3 decisions, production among them, normally need two different people. With the switch on, one approver is enough. Use it for a pilot run by one or two people, where nobody else could give the second approval; turn it off when the team grows. Only someone with `security_policy:manage` can flip it, the change is logged, and production deploys still always ask for an approval. (#485)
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

## Upgrade notes

- Back up first. `boss upgrade --to v1.4.0` writes a backup (database, keys, artifacts and the local repositories volume), applies the schema and rebuilds the images. The console changes appear only after the web image is rebuilt, which `boss upgrade` does.
- New tables: `agent_template_links`, `step_staffing_proposals`, `workflow_design_drafts` and `workflow_version_provenance`. New column: `workflow_definitions.dismissed_suggestions`. The sample setup adds its own setup records.
- **On by default** (each can be turned off): `BOSS_ACCEPTANCE_STEP`, `BOSS_AGENT_TEMPLATE_LINKS`, `BOSS_AGENT_FROM_TEMPLATE`, `BOSS_STEP_STAFFING`, `BOSS_DYNAMIC_WORKFLOW_DESIGN`, `BOSS_PROJECT_PAGE_V2` and `BOSS_REPO_BROWSE_ENABLED`. With `BOSS_PROJECT_PAGE_V2` off, the project page is as before. **Off by default:** `BOSS_ACCEPTANCE_BACKFILL` (it backfills reports for old runs) and `BOSS_CONFIG_TARGET_DIRS` (nothing is mounted while it is unset).
- Unedited seeded workflows gain the Acceptance step on upgrade. Edited copies are left alone.
- **Backup retention changes on upgrade.** The steward keeps only the newest 5 pre-upgrade backups plus one a day for 7 days, within 10 GB, so older ones can be pruned after the upgrade. Copy any you want to keep before you upgrade.
- Dynamic workflow design can spend model credit in the background, capped by `BOSS_WORKFLOW_DESIGN_COST_CAP_CENTS`. Turn it off with `BOSS_DYNAMIC_WORKFLOW_DESIGN=0`.
- The version stamps now say 1.4.0 everywhere: the console, the API's `X-Boss-Version`, the packages and the Helm chart (`version` and `appVersion`).

## Known issues

- On the Repo tab, changing the ref may reload the whole page in some browsers. It has not been reproduced outside a browser yet.
- The start card's brief box keeps every keystroke in tests. One walk saw keys lost while the staffing card answered late, and that still needs a trace in a real browser.
- The Regulatory sample shows as "Coming soon" in the sample gallery. The Regulatory compliance pack can still be added from the Library.
- The template A/B bench has run only at $0; no real-model comparison has run yet.
- Windows support is new. It has had less use than the Linux and macOS installs, and the e2e gate does not run on Windows.

## Also landing before the tag (if merged)

- **#497** — identity, audit and security guards that were red on main (BOSSAPP-1621): restricted-role and schema-change guards, notify and storage routes, and the identity audit admin API.
- **#498** — the third re-walk of the start card (a stale brief), the Helm read deadline, the staffing row lock, Runs, Learned ids and the Repo author picker.

These two are listed here only if they are on the release commit.
