# BOSS Community 1.5.2

Tag: `v1.5.2`, on main `1a7a7e375` (`1a7a7e3753064494e45ed19810dc2cae78c59d26`). This is a release, not a release candidate.

This release adds governed enterprise MCP tools and a richer weekly Operation Vigil review, both contributed by an enterprise team and hardened in review. The Vigil workflow is now visible in the Library, and a built-in sample task shows the whole setup end to end. Every Vigil run reports its cost per workflow step.

### Enterprise MCP tools (contributed)

- **Workstation catalogues.** An operator syncs a workstation's reviewed MCP catalogue. Agents discover tools across pages, and the console shows each imported tool's properties and which agents may use it. A later sync keeps administrator choices, so tools an admin removed stay removed.
- **Personal connections and approved writes.**
  - Named agents can request reviewed reads and writes through the active person's project-scoped delegation.
  - A write always waits for approval. Only the person whose account it uses may approve it, and the worker rechecks authorization when the approved action resumes.
  - A run without a delegation is refused straight away, with a pointer to My account › Agents for me.
- **Large catalogues.** The agent is offered a page of relevant tools plus whatever its search finds. Every granted tool stays callable, so an approved action always runs exactly once.
- **Reasoning effort.** It is now an engine setting: it maps to Codex and Claude Code, and other engines ignore it with a note.

### Operation Vigil

- **Governed MCP metric source.** Tasks can query metrics through an Operations-project MCP connection, with a configurable provider profile, native sampling intervals, size caps and timeouts. Reads use the person's or task's delegated authority; no credential is stored on the source.
- **Weekly review (contributed):**
  - findings grouped by metric;
  - scores linked to their evidence;
  - Grafana links that keep the dashboard selectors and time window;
  - weekly Sev2 triage and corroboration of customer impact;
  - upstream operations incidents and weekly trends;
  - a model-written weekly analysis, on by default, which spends tokens on each 7-day run.
- **Incident channels.** Alarm-filed, Support case, Manual and Unclassified. Each org maps its own labels and case-number patterns in config.
- **Cost per step.**
  - Every run records tokens in and out, USD and calls for each workflow step, including retries and rate-limited attempts.
  - The figures appear in the run log, the run view, a "Cost by step" table in the report appendix, and the run data.
  - Statistics-only steps read "0 · statistics only".
  - Collection, detection, impact matching, ticket validation, rendering of the core report, publishing and learning never call a model, and tests enforce it. Previews stay at $0 unless you opt in to `analyze_previews`.
- **The workflow is visible.** The Library has an **Operations** section listing Vigil's workflows: Health & Anomaly Report, and Load the Vigil demo fleet. Every task and run links to **View workflow**, and a task's run history links each run to its exact workflow run.
- **Sample task.** "Sample: weekly health from a dashboard" is under Tasks › Samples and linked from Getting started. **Use this sample** creates a real task and adds only what's missing. [docs/product/VIGIL_SAMPLE_TASK.md](https://github.com/seanventures/boss/blob/v1.5.2/docs/product/VIGIL_SAMPLE_TASK.md) documents:
  - the task definition and trigger;
  - the workflow and its steps;
  - where to find a run's workflow run;
  - the expected report;
  - how to point the sample at your own MCP metric source.
- **Getting started** shows demo reload progress. Previews say "agent check skipped in preview".

### Security and correctness

- **Restricted regions:** restricted regions, their aliases and their tickets never reach an unrestricted run, its report or the model. Tickets that match no selected region are set aside, not listed as unassigned.
- **Escaping:** Markdown exports escape ticket and metric text and allow only http(s) links. Confluence output uses valid storage format.
- **Bounds:** report links are bounded. Org-supplied patterns are length-capped and validated.
- **Restored from 1.5.1:** the Threshold breaches table and the spikes lists, in all report formats.

### Upgrade notes

- **Weekly analysis cost.** The weekly analysis is on by default and spends tokens once per weekly run: about $0.33 on the 12-region demo. Turn it off in Vigil settings if you don't want it.
- **Delegation.** To let agents use your MCP connections, go to My account › Agents for me, pick a project and allow "Use my connections and run skills". This grants running skills for that agent's runs in that project.
- **Incident labels.** Set your org's incident channel labels and case-number pattern in Vigil settings (`jira_mcp.channels`) to classify tickets. Unconfigured, tickets read as Unclassified.

### Known issues

- A preview that overlaps a real run takes about twice as long (around 100 s).
- The weekly Markdown export is large, about 180 KB on the demo, and heavy for Confluence.
- The Health & Reports card says "Alert annotations" where the report says "Threshold breaches".
- On the Library graph, the "Regions" node's label overlaps its text.

### How it was checked

- **Review:** the contribution was reviewed independently in three areas: authorization and credentials, the shared agent loop, and Vigil. Every blocker was fixed and re-verified.
- **Release gate:** plumbing 20/20, engines 21/21, onboarding 30/30 on main 1a7a7e375.
- **Laptop acceptance walk:**
  - the Library Operations section;
  - the sample task, View workflow and the exact run links;
  - a dry run (46 s, $0);
  - a real run (9 m 38 s, $1.22: weekly review $0.33, root cause $0.88, every other step statistics only);
  - the report sections and wording;
  - 1.5.1 regressions.
