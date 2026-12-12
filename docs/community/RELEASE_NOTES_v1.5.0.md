# BOSS Community 1.5.0

Tag: `v1.5.0`, on main `7f051d9d6` (`7f051d9d69c58dfc8b4e5aa1883ddb8efbe17ff9`). This is a release, not a release candidate.

The main new feature is **Operation Vigil**: scheduled or on-demand health and anomaly reviews across your regions and services. Statistics do the detection, so it costs no model tokens. An independent agent validates each finding, reports render to HTML and Confluence, and agents find root causes from your logs, deploys and code. The release also makes the API stateless and multi-worker, and speeds up console navigation.

## Operation Vigil

New console pages: **Tasks**, and **Health & Reports**, which also takes over Reliability and AI SRE.

- **Bring your dashboards.**
  - Import a Grafana dashboard by URL, by uploading its JSON, or through a configured Grafana source. Each panel becomes a signal: availability, latency, errors, traffic, saturation and so on. You can correct any signal's classification.
  - Sources supported: Prometheus, Mimir, VictoriaMetrics (with optional push-down recording rules), any Grafana datasource, CSV/Parquet, read-only SQL, and MCP tools.
- **Regions at fleet scale.** A region catalogue with groups (e.g. Big-6, Frontier), tiers and time zones, discovered from a metrics label. Runs fan out per region in tier order, in parallel within an install-wide CPU budget.
- **Detection without models.**
  - The detectors are seasonal baselines in local time (DST-safe), MSTL, CUSUM, change points, count tests, latency, error and saturation rules, leak trends, weekly pattern shifts, and comparison with peer regions.
  - False-discovery control and an ensemble vote keep noise down.
  - Every detector is tunable in **Vigil settings**, with plain-words help for each setting.
- **Health grades, availability first.** Fleet, group and region scores, with a "why" for every grade. Missing data reads as Unknown, never as healthy.
- **Validation.** Deterministic checks (finer requery, coverage, an alternate source, baseline sensitivity, peers, recent changes) confirm or reject each finding. An agent is consulted only when those checks disagree. Rejected findings stay listed in the report.
- **Root cause.**
  - Agents on the engine and model you choose for root cause (Codex and Claude Code are supported) produce a cause → first failure → impact card. Each card has its evidence, confidence, attempt history, and a link to the agent's turns.
  - **Investigate** re-runs it on demand. **Create fix** opens a code task.
- **Health skills.**
  - Define what "available" means for your services, plus where to look when something breaks: repos, logs, hosts (by vault reference only), runbooks and owners.
  - Ways to create one: **Draft with BOSS** (an agent reads your sources), import a file, or sync from a repo.
  - Every change is a diff a person approves.
- **Customer impact.** Tickets from connected ticket systems are matched to problems by time, service or region, and error text.
- **Reports.** HTML, Confluence (a person approves the publish) and Markdown, in versions v1, v2 and so on. A live **run log** and a **progress header** show what each step is doing.
- **Your data stays in files.** Metric aggregates, findings, reports and logs live in the Vigil store (a local volume, or S3-compatible), never in the database. They are kept for **21 days** by default (admin ceiling 90), with legal hold and audited deletion. Encryption at rest is planned.
- **Demo fleet.** Health & Reports › Getting started loads a 12-region demo fleet with labelled incidents, so you can try everything before connecting your own data.

## Platform

- **The API is stateless and runs several worker processes.** All state moved to the database. `BOSS_API_WORKERS` defaults to `auto`, capped by cores, database connections and memory.
- **Faster console navigation:** soft navigation, one event stream per browser, warmed caches, and fixes for API stalls.

## Upgrade notes

- **API workers.** The API now runs several workers. To go back to one, set `BOSS_API_WORKERS=1` and restart the API.
- **Bigger images.** They now include numpy, scipy, statsmodels, ruptures, pyarrow and pandas, about 150 MB more.
- **Run content access.** Holders of `run_content:read` (including service accounts and custom roles) can open Vigil run content in their projects. Each opening is audited (`vigil.content.read`). Runs covering a restricted region group also need `vigil:restricted_read`.
- **Separation of duties for skill changes.** In an org with more than one person, the person who proposed a skill change can't approve it; a single-person install records the exception. This applies to all skill changes, not only Vigil's.
- **Scheduled Vigil runs need a standing grant.** Go to My account › Agents for me and give **Vigil Validator** and **Vigil Root Cause** a standing grant for the **Operations** project. Then open the task and press Renew authority. Run now and Investigate act as you, so they need no grant.
- **Engine rate limits.** Vigil runs one agent session per CLI engine at a time by default (Settings › Data & parallelism › Agent runs at once), and backs off on 429s. A CLI account with a low rate limit makes root cause slower but still completes.

## Known issues (fix coming in 1.5.1)

- The run header's cost can differ slightly from the report appendix when an attempt was rate-limited.
- A root-cause card's agent-run link can open the rate-limited attempt instead of the one that produced the card.
- A database lock conflict can leave the root-cause step showing "waiting to start" for several minutes. It recovers on its own.

## How it was checked

- Each change was independently reviewed and passed the release gate: plumbing 20/20, engines 21/21, onboarding 30/30.
- Operation Vigil passed an independent acceptance walk on a laptop install using real Codex and Claude engines:
  - automatic root cause named the release behind the demo's nginx leak;
  - Investigate on Claude reached 0.78 confidence;
  - viewers were refused run content;
  - switching tabs took about 0.1 s.
