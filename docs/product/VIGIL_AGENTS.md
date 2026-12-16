# Operation Vigil: agents, root cause, customer impact and health skills

Slice S5 of Operation Vigil (BOSSAPP-1677, epic BOSSAPP-1670). Detection, grouping and health
cost no tokens; models are used only where this page says, each on the engine and model the org
chose, through BOSS's agent step (so budgets, the ledger, audit and the engine contract apply).

## Operation Vigil: getting started

Everything below is done in the console; no API call or CLI is needed.

1. **Load data.**
   - **Try it first:** Health & Reports › Getting started › **Set up Operations**, then **Load the demo fleet**. That loads 12 regions and 4 services with labelled incidents, in about two minutes on the worker.
   - **Or your own:** **Connect a metrics source** (Prometheus, Mimir or VictoriaMetrics by URL; Grafana through a Grafana source; BOSS metrics for data BOSS stores). A credential is stored as a vault reference, never in the task.
2. **Import a dashboard.** New task › Signals: paste a Grafana dashboard URL (through the Grafana source) or upload its JSON. Each panel becomes a signal with a kind, a direction and a plane. Correct any that say "needs you" in Tasks › Signals; a correction makes a new version of the signal set.
3. **Set up regions.** Tasks › Regions: **Discover** reads the region label (for example `region`) from the source. Add groups by rule, for example the top 6 by traffic, a label, or a name pattern. Give each group a tier (0 is checked first) and each region its time zone. "Timezone?" marks a region whose busy hours fit another zone; **Use** sets it.
4. **Draft a health skill, and have a second person approve it.**
   - Tasks › Health models › **Draft with BOSS**: name the services and say what healthy means; the skill-author agent writes the skill from your signals. **Paste or upload** a YAML file instead, or read one **from a repository**.
   - BOSS checks the skill against the last 4 weeks of data and proposes it as a diff in the **Operations** project's Approvals.
   - **Another person approves it.** Separation of duties stops whoever proposed it from approving it; a single-person install records the exception. Until it is approved, the skill is not offered to tasks.
5. **Create a task.** Tasks › **New task**: pick the signal set, the regions (groups or a selector), the health model (Standard plus any approved skills), then **Try it**. The dry run covers 3 regions and shows series, findings, problems and cost. Then choose when it runs (weekly, daily or on demand), where the report goes (HTML always; Confluence needs a connection and a person's approval), and how long its data is kept.
6. **Scheduled runs need no setup.** Run now and Investigate act as you. A **scheduled** run acts under the task owner's standing delegation, which BOSS makes for you when you create, edit or run the task (see *Access with no setup* below). The task page shows "Scheduled runs act under" with the grant's purpose, scope and end date. **Renew authority** is only needed if you revoked or narrowed that delegation yourself.
7. **Pick the root-cause engine and model.** Tasks › Settings › Models: choose the validator's and the root-cause agent's engine and model separately; Codex is a good choice for root cause (see below). Settings › Data & parallelism › **Agent runs at once** sets how many runs each engine takes at once; a CLI engine signed in as one account defaults to 1.

Then press **Run now** on the task. The run view shows each step, its time and cost, the regions as they finish, and a live run log. The report lands in Health & Reports.

## The agents

| Agent (role in the Operations project) | When it runs | Engine and model |
|---|---|---|
| `vigil_validator` | Only for findings whose deterministic checks disagree, one run per finding (at most 25 per run) | `validator.engine` / `validator.model` |
| `vigil_root_cause` | Validated problems at or above `root_cause.auto_severity`, at most `root_cause.max_per_run`, within `root_cause.budget_usd`; any other problem on demand ("Investigate") | `root_cause.engine` / `root_cause.model` |
| `vigil_skill_author` | "Draft with BOSS", and to normalise every imported or repo-sourced health skill | the validator's engine and model |

The validator and the root-cause agent are read-only: `boss.propose_fix`, `knowledge.propose`
and every other skill that proposes or writes is taken off them and never offered to their runs
("Create fix" is the explicit, person-pressed path). The engine pin is set only by BOSS's own
code: a pin inside any caller-supplied `finalize_ctx` is dropped. Under pytest, a Vigil agent
refuses every engine but the scripted conformance engine (CLIs, HTTP SDK providers, local
models), at the agent and again at the harness boundary, unless
`BOSS_VIGIL_TESTS_REAL_ENGINE=1`.

Each role is made in the org's Operations project on first use. It holds BOSS's baseline skills
(including the knowledge-graph tools `kg_blast_radius`, `kg_callers`, `kg_precedent`), the
read-only metric tools `vigil.read` (`vigil_series`, `vigil_requery`) and, through `role_skills`,
the task's health skills. The skill author also holds the Operations project's MCP servers.
Every run is an ordinary agent run: it shows in the activity log, its turns are in the ledger,
and the tokens and dollars are written on the finding's verdict (`validation.jsonl`) or the
root-cause card (`rca/<problem>.json`) and summed in the report's appendix.

## Where agents run: on the worker, never in a step or a request

Every Vigil agent run is started on BOSS's agent-run worker (`vigil/jobs.py`), with an idempotency
key per job (`<vigil run>:rc:<problem>`, `<vigil run>:val:<finding>`, a skill job, an Investigate).
No agent work runs while a workflow step holds its lease or while an HTTP request holds a database
transaction:

- `vigil.validate` and `vigil.root_cause` start the runs they need and **wait** (the step is parked,
  not leased) until every run has ended, then collect the answers. A retried step reuses runs that
  are in flight or finished, so it never spends twice; the run's agent spend (`agent_usd`,
  `agent_tokens`, `validator_usd`, `root_cause_usd`) is the cumulative total of its agent runs, and
  the root-cause budget is enforced on that total.
- Draft with BOSS, import and from-repo answer **202** with a job (`GET /v1/vigil/health-skills/jobs/{id}`:
  running, proposed with the proposal and the agent's cost, or failed with why). Investigate answers
  **202** with the agent run (`GET /v1/vigil/runs/{run}/problems/{problem}/root-cause?agent_run_id=`).
- A run that ends without its answer gets one **final-answer turn** (told to answer now with what it
  found); only then is the attempt "no answer", with the reason and partial findings. Tool results
  are capped and summarised (`vigil_series`, `vigil_requery`: at most 96 points plus a summary).
- Every attempt is kept, newest first (`rca/history/<problem>.json`); the problem screen shows the
  latest attempt and links its agent run (`GET /v1/vigil/agent-runs/{id}`: its turns, answer, cost).
  An agent run's turns carry run content (log samples, tickets, changes, metric points), so reading
  one needs `run_content:read` on its Vigil run (restricted runs need `vigil:restricted_read` too),
  and every read is audited as `vigil.content.read`; a skill author's run needs `vigil:manage`.
- Two admits of one key never start two runs (an advisory lock on project + key). Investigate runs
  one at a time per problem: a second click gets the run already in flight.
- If the worker dies between an agent's settlement and its after-commit hook, the next poll (the
  root-cause poll or the skill-job poll) finishes the job; finishing is idempotent and locked. A
  finish that keeps raising is tried 3 times, then the job (or the attempt) is failed with the
  reason; it never stays "running".
- **Who an agent acts for.** An agent admitted inside a request (Investigate, Draft with BOSS)
  acts for that person. One admitted on the worker (a run's validator and root cause, a
  final-answer or correction turn) acts for the run's authority: Run now / rerun / dry run → the
  person who pressed it (`vigil_task_runs.on_behalf_of`, with their grant when their session had
  one); a scheduled run → its schedule's standing grant (`consent.schedule_acting`, re-checked at
  the admission). A person acted for without a grant is re-checked at every admission (still an
  active member of the org). Saving a task's schedule while signed in links the person's
  NARROWEST standing grant that covers Vigil's agents, audited as `vigil.schedule.grant_linked`.
  A run with nobody behind it is refused, saying so — never run as nobody.
- **A failed run's "Done — retry" card** is withdrawn only when exactly the same work completed
  later: the same workflow version, the same input (a scheduled firing's time included) and,
  for a Vigil run, the same period. Another week or another version never supersedes it.
- **Engine slots.** Each engine runs at most `parallelism.agent_slots[engine]` Vigil agent runs at
  once, install-wide, across the validator, root cause and skill author (default 1 for CLI engines
  such as Codex and Claude Code, whose one account is rate-limited; 4 otherwise). The count is
  taken under an advisory lock in the admitting transaction. A full engine starts nothing: a
  workflow step waits, Investigate and Draft answer 409 "try again in a minute". One automatic
  root cause of a run is in flight at a time.
- **Transient refusals** (429, overload) are run again at most twice (`<key>:r1`, `:r2`) after a
  growing backoff (60 s, 120 s; the provider's Retry-After when it gives one); the caller keeps the
  first run's id. A final-answer turn is told what the run found — its notes and every tool
  result, summarised, capped, redacted and fenced as untrusted reference data.
- **Stuck jobs.** The leased retention pass settles health-skill jobs left without an outcome: an
  ended run is finished; one with no live run for 6 hours is failed with why. No GET writes.
- **Separation of duties.** A health-skill proposal's requester is the person who pressed Draft,
  Import or From a repo (a repo sync: who linked the source); the agent is recorded as its
  author. In a multi-person org someone else approves it; the only person of an install may
  approve their own, recorded as the exception. The card says which.
- **Spend.** `vigil_runs.counts` holds the run's agent spend, always recomputed from its agent
  runs: `agent_usd`, `agent_tokens`, `agent_runs` (every agent of the run, Investigate included)
  and per kind `validator_usd`/`_tokens`, `root_cause_usd`/`_tokens`, `investigate_usd`/`_tokens`.

## Choosing the engine: Codex for root cause

The validator and the root-cause agent each have their own engine and model in **Vigil
settings**, separate from each other and from BOSS's global routing:

```json
PUT /v1/vigil/settings
{"settings": {
  "root_cause": {"engine": "codex", "model": "gpt-5.2-codex",
                 "auto_severity": 80, "max_per_run": 3, "budget_usd": 5},
  "validator":  {"engine": "claude_code", "model": "", "adjudicate": true}
}}
```

- `GET /v1/vigil/engines` lists the engines this install can run and the models each one offers
  (Codex lists the models of the signed-in account).
- Saving checks the pair: an engine that is not installed, or a model the engine does not list
  (`opus` on `codex`), is refused with the reason. An empty model is the engine's default.
- At run time the agent step is **pinned** to that engine and model (`agent_steps.run(...,
  engine_pin=...)`): the router records the route as an agent policy pin in both Fixed and Smart
  mode, and the turn goes through the harness boundary (`model_routing.adapter_for` → the Codex
  CLI adapter). The project's own routing is not consulted for these runs.
- `validator.adjudicate: false` turns the validator agent off: disagreements stay inconclusive
  and no model is called.

## Validation (deterministic first)

`vigil/verify.py` runs on every finding: a 1-minute re-query and a change-point re-check;
coverage (gaps, lost scrape targets from `up`, counter resets); an alternate source when a
health skill names one (`investigate.alternates`); baseline sensitivity (3 weeks, 5 weeks, the
suspect week dropped; the finding must survive 2 of 3); peers (other regions in the group, and
other replicas/zones of the same series); known changes (deploys BOSS ran, releases and merged
PRs of the health skill's repositories, maintenance windows from the skill, holidays from
settings); and exclusions people set through feedback. Missing data and excluded windows
reject a finding outright; any other disagreement goes to the validator agent, which answers
confirmed, rejected or inconclusive with a one-line reason and may move the window.

**Tokens only where judgement is needed (v1.5.3).** Three kinds of finding are settled by the
checks themselves and never go to the agent:

- **Context, not incidents.** A finding whose kind the detector classes as not an incident (a
  chronic burn, a weekly pattern shift, a spike) gets the verdict `context`. It is listed in the
  report's appendix under *Context, not incidents* and never becomes a problem.
- **An artefact on a sparse rate.** On a per-second rate under one event a minute at its
  expected level, a finer re-query whose deviation is *reversed* together with a change point
  somewhere else is a 5-minute bucket artefact: `rejected`, with that reason.
- **A breach a threshold already confirmed.** A disagreement on a series whose Sev line is
  confirmed breached in the same window is `confirmed`.

**The validation budget.** Vigil settings › Validation and root cause › *Validation budget per
run* (`validator.budget_usd`, $1 by default) is the most one run spends on the validator
agent. The agent takes findings on a Sev2 line or a thresholded signal first, then the most
severe, two at a time; a new one starts only while what was spent plus an estimate for it fits
the budget. Findings it does not reach stay inconclusive and are labelled **not agent-checked**
in the report. The run view's Validate step shows the use: "$0.72 of $1.00 budget · 12 not
agent-checked". 0 means the agent checks nothing.

**An alternate source.** When an MCP source (for example Grafana MCP) reads a
Prometheus-compatible datasource that BOSS can also reach directly, add that address as a
Prometheus (or VictoriaMetrics) source and pick it as the MCP source's **Alternate source for
validation** (`config.alternate_source_id`). The alternate-source check then re-reads each
finding's window there with the signal's own PromQL and compares. A health skill's own
`investigate.alternates` query for a signal still comes first. In the egress sample this is the
VictoriaMetrics behind Grafana, `http://host.docker.internal:8428` (its host must be on the
organization's source allowlist).

The alternate check reads through **the organization's direct source and its credentials** (the
secret reference stored on that Prometheus source, or none), not through the person's MCP
account: anyone whose task uses the MCP source gets its validation from that direct source.
Pick an alternate whose credential sees only what the MCP source's datasource sees. A source
archived after it was picked is not used: the check is skipped, and the run log says why.

## Root cause

The agent gets facts, not dumps: the problem and its findings; the window's logs as templates
with at most 20 redacted samples (`vigil/logs.py`, through `telemetry_mining`); the change feed;
BOSS's statistical hypotheses (`services.investigation`, the knowledge graph's prior causes and
the service subgraph); the health skill's repos, paths, runbooks, owners and hosts (references
only: an MCP server, a host-registry id, a kubectl context with a `secret_ref`); and the matched
tickets. It answers a card — **cause → first failure → impact**, evidence links, a confidence
and a suggested fix — written to `rca/<problem>.json`. The report is then re-rendered as the
period's next version (v2 after v1) with the root-cause section.

- `POST /v1/vigil/runs/{run}/problems/{problem}/investigate` runs one on demand (a complete run
  is amended: its folder re-sealed with the new files; audited as `vigil.root_cause_investigated`).
- `POST /v1/vigil/runs/{run}/problems/{problem}/fix` opens a BOSS code task on the owning
  repository (`investigate.repos[].repo` and its BOSS `project`) with the card as the brief.

## Customer impact

`vigil/impact.py` matches tickets opened in the problem's window plus 24 h (`impact.follow_s`)
that share a service/component/label/CMDB CI (mapped in the health skill), a region (or an
alias), or the error signature of the problem's log templates. Each match keeps a score and its
reasons; only ticket keys, titles, links and reasons are stored — never bodies or customer
names. Hours with an unusual number of unmatched tickets are reported as spikes. Sources: every
tickets connector of the Operations project (Jira, Linear, GitHub Issues, Azure DevOps, Plane) and
ServiceNow incidents through a ServiceNow intake connection. BOSS has no Zendesk connector.
`impact.embedding_similarity` (off by default) adds a similarity score through the project's
governed embedding slot.

## Health skills (`kind: health_model`)

A health skill is a BOSS skill in the Operations project whose body is one fenced YAML document
with `kind: health_model` (schema `vigil.health_model/v1`; `GET /v1/vigil/health-skills/schema`
shows it, `GET /v1/vigil/health-skills/demo` returns the demo fleet's). Three ways in:

1. **Draft with BOSS** — `POST /v1/vigil/health-skills/draft`: the skill-author agent writes it
   from the org's dashboards, metrics, repos and logs.
2. **Import** — `POST /v1/vigil/health-skills/import` with the file's text (YAML or markdown).
3. **From a repo** — `POST /v1/vigil/health-skills/from-repo` through `skill_sources` (a markdown
   file holding the YAML fence); the source keeps the link for later syncs.

Health-skill YAML is parsed without anchors or aliases and within node, depth and size caps.
Validation is total: any shape gets a problem naming the field and the shape it needs, never an
exception. A file (or an upstream sync) that is already valid is proposed **as is** — no agent
rewrites it. Only a file with problems goes to the skill-author agent, which may fix those but
never add a field the schema does not have; if its output still fails, the job fails with the
file's own problems. A draft that fails BOSS's checks gets one correction turn (the problems and
the exact schema), then is proposed or failed with the reason; the Health models page lists the
newest drafts and imports and how each ended (`GET /v1/vigil/health-skills/jobs`). The skill
author runs on the validator's engine and model (or the root-cause model on the same engine).
The skill author is shown the org's real signal sets (signal ids, kinds, queries) and metric
sources and must use those ids; an SLI the live check finds no data for goes back to it as a
correction, and a skill none of whose SLIs returns data is proposed only with a warning.
The live check runs off the request thread with a statement timeout and ends within 20 s; a
query that did not answer in time is a check that says so. Whatever the way in, BOSS refuses
any literal credential;
BOSS checks it against live data (every SLI returns data; every target is plausible against the
last 4 weeks); and it is proposed as a diff. Nothing goes live until a person approves the
decision; each approval is a new version. Tasks reference skills by key (and optionally a
version); each report records the health-model versions it used.

## Feedback

`POST /v1/vigil/runs/{run}/feedback` with `{target: finding|problem, id, verdict}`:

- `confirm` on a problem with a root cause marks the card confirmed and writes the cause to the
  knowledge graph (`caused_by` from each service to a `root_cause` node; the text has no metric
  values and no customer names);
- `not_anomaly` (optionally `reason: expected|maintenance|data_issue`, `every: day|week`) tunes
  that series in Vigil settings — an exclusion window with a reason, a lower sensitivity without
  one — as a new settings version;
- `wrong_cause` (optionally with `correction`) rejects the card; a correction is learned instead.

Every answer is audited (`vigil.feedback`) and kept in the run folder (`feedback.jsonl`).

## Access with no setup (v1.5.3)

Vigil's agents get what a run over an MCP source needs without any configuration. Restrict anything you want; BOSS never undoes a restriction you make.

- **Passports.** Vigil Validator and Vigil Root Cause are on the `vigil` Passport preset. It holds the baseline reads, plus invoking skills (a governed MCP read is a skill invocation) and seeing MCP servers. It holds nothing that writes. An install upgraded from 1.5.2 moves the two agents from `baseline` to `vigil` on upgrade. No other agent changes. If a person narrows a Passport, it becomes `custom` and is never widened again.
- **MCP servers.** Every MCP server registered in the Operations project is granted to both agents automatically: when it is registered, when the agents are made, and on the periodic reconcile. The grant is the whole server, so tools added by a later resync are included. A write tool still waits for a person's approval at every call. Vigil only reads, so that approval never blocks a run. If you take a server off an agent, it stays off.
- **Tool review.** When a person adds an MCP server to Operations, BOSS reviews, once, on the server's first tool list, every tool that the server's own annotations mark read-only (MCP `readOnlyHint: true`, or `x-boss-access: read`) as a read: tier 0, Allow. A tool is never reviewed this way if anything flags it as a write: `readOnlyHint: false`, `destructiveHint`, a write or catalog `x-boss-access`, a claimed tier above 0, a tier or an Ask/Off policy from the connector catalogue (or set at registration), a workstation inventory write, or an open "tool changed" review. Those tools, and tools with no annotation, stay on Ask behind a person's approval. Each reviewed read is pinned to its schema and description; a later change quarantines it until a person reviews it. A resync never reviews anything, and a tool that appears later waits for a person. The audit records "auto-reviewed from server annotations", the drawer says so, and **Undo auto-review** there takes it all back in one click (your own tool choices stay). Turn any tool Off or to Ask and a sync never changes it back. If you un-review the server, undo the auto-review or change its URL, BOSS never reviews it again; a person does. Only a server a person adds by hand in a signed-in session (the console, or the API with their own session) is reviewed this way: never one a chat, a workstation sync, an extension, an import, an agent acting for someone, or BOSS's seed registered.
- **Read-only agents are offered reads only.** A Vigil Validator or Vigil Root Cause run is offered only the reviewed tier-0 reads of its servers: a write tool is not in its reach at all, so nothing in a ticket's text can get one held for somebody to release.
- **Your account, your approval.** A write any agent is held on, on a server that signs in with each person's own account and called for that person through their delegation, is approved by that person only: never another approver, a Full-auto policy or dev autonomy.
- **Your delegation.** When you register or connect your MCP account in Operations, create or edit a Vigil task, or press Run now or Rerun a period, BOSS gives you one standing delegation for both agents. It covers the Operations project, the agents' permissions (within your own access) and "use my connections" for your MCP servers in Operations. It is audited (`delegation.created`), listed in **My account › Agents for me**, and revocable there. Scheduled runs act under the task owner's delegation.
- **When something is still missing,** BOSS repairs what it can. For example, it renews a delegation it made that has expired. Otherwise the run says what you must do, with a direct link. For example, it asks you to connect your account in Skills & MCP, or to give back a delegation you revoked. It never shows a bare 403.

## Reading metrics through a personal MCP connection

Register the MCP server in the organization's Operations project, select **Each person** on the connection, and connect your own account. When you add it, the tools the server annotates as read-only are reviewed as reads for you; review any other read tool yourself (Review as read-only). Vigil's agents get the server and you get your delegation automatically (*Access with no setup* above).

**A shared read-only connection.** Many teams connect Grafana once, with a shared read-only service account. Vigil reads through a **Shared** connection too, or **Each person, shared as fallback**. Two conditions apply:
- the server is in the Operations project;
- every tool Vigil calls is reviewed read-only (tier 0, Allow). A write tool is refused on every policy, and a Vigil agent run is offered reads only, whichever connection carries them.

Each person's own connection is preferred when they have one. A shared read needs no personal delegation and no extra grant. The run still records whose it is: the person who started it, or the task owner for a scheduled run. The audit (`vigil.mcp.shared_read`) and the run log say "via shared connection <name>". A write held on a person's own account (Each person, or the fallback when it carries theirs) is approved by that person only. Scheduled collection runs under the task owner's standing delegation, which BOSS makes for them (*Access with no setup*).

In the Vigil task setup, add an MCP metric source with the registered server ID, dashboard read tool and range-query tool. For Grafana's official MCP server, use the built-in `grafana_mcp` profile (see *Use Grafana's official MCP server*). Use the standard profile for tools that accept a dashboard UID and return timestamp/value series. Provider packages can register adapters in the Python entry-point group `boss.vigil.metric_profiles`. Install a trusted adapter on the API and workers, then enter its profile name on the source. Adapters translate dashboard definitions, requests and metric results. BOSS checks the account, agent's tool access and live grant at read time.

Use **Start from a dashboard**, choose this source, review the imported signals and select the regions. Preview the task and check the per-region collection failures before using the report to judge service health. Expired provider sign-in requires reconnecting the selected account. An expired delegation requires renewed authority for the task.

## Use Grafana's official MCP server

Most teams already run Grafana in front of Prometheus (or Mimir, Thanos or VictoriaMetrics). Vigil can read through Grafana's official MCP server, [grafana/mcp-grafana](https://github.com/grafana/mcp-grafana), with the built-in **`grafana_mcp`** profile. No adapter needs to be installed.

1. **Run mcp-grafana for Vigil.**
   - Use streamable-HTTP mode (`--transport streamable-http`), on an address only BOSS can reach.
   - Give it a Grafana service account with the **Viewer** role, and only read access to the dashboards and datasources Vigil reviews.
   - Start it with `--disable-write`, so no write tool is offered.
   - Start it with `--allowed-hosts`, listing the host name BOSS uses for it.
   - Require a caller bearer token. Keep the token in the server's own secret store or environment, never in a dashboard, a source or a report.
2. **Register it per person.** In the Operations project (Skills & MCP), register the server and set its connection policy to **Each person**. Each person connects their own account. The read tools it annotates `readOnlyHint: true` are reviewed as reads (tier 0, Allow) for you; if your server version does not annotate them, review these as read-only yourself:
   - `get_dashboard_by_uid`
   - `query_prometheus`
   - `list_prometheus_label_values`
   - `list_datasources`
3. **Nothing to grant.** Vigil's agents get the server, and you get your delegation, when you register it or connect your account (*Access with no setup*). BOSS checks the account, the agent's tool access and the live grant on every read.
4. **Add the metric source.** In Tasks › Signals › **Add a source**, choose **MCP**, the server, and the profile **Grafana MCP**.
   - Press **Detect**. It lists the server's Prometheus datasources, the Grafana default first. Pick one. Its UID is saved as `profile_options.datasource_uid`. It is never read from the environment.
   - The tools are filled in for you: `query_prometheus` reads metrics and `get_dashboard_by_uid` reads dashboards.
   - Optionally, set the **Grafana browser URL**. It is used only for links in the report.
   - By API: `POST /v1/vigil/sources` with `{"kind": "mcp", "config": {"server_id": "<id>", "profile": "grafana_mcp", "profile_options": {"datasource_uid": "<uid>"}}}`.
5. **Test it.** Select the source and press **Test**, or call `POST /v1/vigil/sources/{id}/test`. Test runs one read-only range query over the last hour: the first signal imported from this source, else `count(up)`. It shows how many series and points came back, and it changes nothing.
6. **Discover regions.** Use Regions › **Discover**. It reads the region label's values through `list_prometheus_label_values` (the last 7 days).

**How the queries are built:**
- Each signal's PromQL is built exactly as the direct Prometheus source builds it: template variables are filled and escaped, a variable left without a value is refused, and the region and service are pinned on every selector.
- A long range is read in chunks under Prometheus' 11,000-point cap. An answer with many series that still comes back over the 100,000-point answer cap is read again in halves of its window, as often as needed.
- NaN and infinite samples become gaps.
- A Grafana error or warning answer is a source error for that region. It is not counted as data.
- Each read reserves its budget in its own short transaction, so regions collected side by side, and the validator agent's own re-queries, never wait on one another's budget admission.
- A read refused for now (a busy budget admission, a per-minute cap) is retried with backoff, up to 6 tries. A query that still fails is logged with the signal, the region, the error in words (redacted) and its invocation receipt. The report, which can be published, lists it under *Queries that failed* with its error class and receipt id only.
- Each validator agent run is capped at the per-run estimate ($0.40): past it the agent answers with what it has.

## Weekly incident evidence

A health skill can name a delegated Jira search tool under `investigate.tickets.jira_mcp`. Set its Operations `server_id`, HTTPS `site`, and `projects`. Its optional `fields` mapping accepts Jira field IDs for severity, incident start and end (`started`, `ended`), region, cause, mitigation and customer impact. Set `require_region: true` and supply regional aliases for a regional ledger. The report records the issue creation time, scoped Sev1 and Sev2 tickets, evidence linking tickets to metric problems, and incomplete searches. Ticket descriptions stay out of the report. Explicit impact statements and redacted cause excerpts retain a link back to the ticket.

A service can also register positive alarm predicates under `investigate.tickets.alarm_checks`. Each entry names a `name`, literal `ticket_term`, fixed `query`, `entity_label` and optional metric profile `target`. When a scoped ticket names the alarm, Vigil checks it through the task’s governed metric connection for the report interval. It counts distinct positive entities across query shards and checks whether identifiers mentioned in scoped tickets crossed near the recorded incident start or filing. The report stores counts. A weekly predicate crossing alone establishes neither customer impact nor outage duration.

For weekly trends choose the task’s **Metric sampling interval** to match the source. An API task can set `period.step_s` to 60, 120, 300, 600 or 900 seconds. The default is 300. Vigil compares identical series and UTC slots with at least 80% paired coverage, shows the five strongest relative shifts per region, and labels a zero baseline separately. A preview runs these checks without a model call. On a model-assisted run an explicitly selected Codex validator or root-cause model uses high reasoning. The worker’s provider account must support the selected model.

### Reading the weekly report

Open a completed run in Health & Reports. The Anomalies tab starts with measured changes, followed by threshold crossings for the operator’s timeline. Select a timestamp to open the imported Grafana panel at the region and UTC interval used for the finding. A single-bucket observation opens one collection step. The score links explain the regional roll-up and its coverage. Printing includes every section.

A Grafana source uses its configured address. For an MCP metric source, set the optional **Grafana browser URL** in the source form, or supply it on the installed metric profile as `grafana_url`. Profiles can map selector values with `grafana_region_values` and Grafana UID-to-slug pairs with `grafana_dashboard_slugs`. A profile can pin its Grafana organization and dashboard variables using `grafana_org_id` and `grafana_variables`. These values construct browser links only. Metrics and ticket reads still use the run’s delegated connectors.

Weekly Sev2s count tickets filed within the report’s UTC interval, including tickets without a detector match. Multi-region tickets have one chart bucket. Overlapping earlier filings and ticket coverage gaps are labeled separately. An explicit filing channel or recognizable ticket evidence determines origin. A traffic-driver callout requires attribution in the ticket RCA.

For upstream operations incidents that affect the service, configure the health skill’s `investigate.tickets.jira_mcp` with the service’s Jira `projects` and the independent `upstream_projects` (the operations team’s project). Use service-specific projects for RCA attribution. For structured relationships, provide `service_names` and map `fields.causing_service` and/or `fields.impacted_services` to Jira fields. Map `fields.channel` when the tracker records filing origin. The same delegated search tool must be able to read both project sets. A ticket must match a selected region to be included (`require_region`, default true), and an unrestricted run never shows a ticket that names a restricted region. An upstream reference in a service RCA can match a Jira issue key or the bracketed incident ID at the start of the upstream incident’s title.

Filing channels are neutral: **Alarm-filed**, **Support case**, **Manual** and **Unclassified**. Vigil ships only generic channel names; set your tracker’s own under `jira_mcp.channels`: `values` maps your channel field values to `alarm`, `support_case` or `manual`; `alarm_markers` lists description patterns that mark an alarm-filed ticket; `support_case_pattern` (one group: the case number) reads a support case number from the record of a source listed in `support_case_sources`; `support_case_phrases` marks customer reports by their opening words. All default to empty.
