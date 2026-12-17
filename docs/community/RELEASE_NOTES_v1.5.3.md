# BOSS Community 1.5.3

Tag: `v1.5.3`, on main `a259c838d` (`a259c838d3e1c08664128296bd6b68ac5dfec463`). This is a release, not a release candidate.

Operation Vigil now works end to end through Grafana's official MCP server, with no permission setup.

On a realistic sanitized egress-proxy sample (6 dashboards, 3 regions, 13 labelled incidents, 3 traps), the four weekly reports compare with 1.5.2 like this:
- **Incidents caught:** 13 of 13, up from 9 of 13.
- **Precision:** 3× higher.
- **Cost:** $6.53 in total, down from $40.38.
- **Time:** 79 minutes, down from about 4.5 hours.

### No setup for MCP
- **Agent permissions.** The Vigil agents get the MCP access they need by default. Upgrading fixes existing installs; a Passport someone customised is left alone.
- **Automatic delegation.** Connecting an account, creating or editing a task, or pressing Run now creates the standing delegation automatically. It is audited, shown in My account › Agents for me, and revocable there.
- **Reads only.** Vigil agents are only ever offered reviewed read tools. A write on a personal account can only be approved by that person; another approver, an auto policy or dev autonomy can't do it.
- **Read-only tools.** Tools a server marks read-only are allowed when a person first adds the server in the console. The rest of the safeguards:
  - their schema is pinned, so a changed tool is quarantined;
  - "Undo auto-review" reverts it in one click;
  - this never happens for servers added by a chat, a sync or an import.
- **Secrets.** No part of a secret, such as the last four characters, is returned by any MCP route.

### Grafana's official MCP server
- **A built-in "Grafana MCP" profile** for `grafana/mcp-grafana`, with a datasource picker (Detect). Source **Test** takes an hour you choose, and Regions › Discover works through MCP.
- **Alert rules** are read through MCP, so each alert's threshold and `for:` set the line and how long a breach must last.
- **Shared connections.** A shared read-only connection, such as a service account, can feed a metric source, and every shared read is audited.

### Tasks and sources
- **Several dashboards per task** (up to 10), with a By-dashboard section in the report.
- **Edit and archive** for metric sources and tasks. Region discovery asks where new regions go, and never into a sample catch-all.

### Detection quality
- **Dashboard import:**
  - drop, retry, ejection, overlimit and retransmit panels are read as higher-is-bad;
  - 4xx is weighted as client errors, but a combined 4xx/5xx panel stays a server error; 429 counts as throttling; 401/403 keep full weight;
  - threshold units are converted, including min, s, ms, %, bits and bytes, and scientific notation;
  - colour steps win over title text.
- **Signal rules:**
  - error-budget burn rules apply only to ratio or percent signals;
  - findings that stay below the team's line never become problems on their own.
- **Grouping and timing:**
  - one finding per signal, series and region episode;
  - windows are trimmed to the actual breach;
  - every problem has a Sev level with the reason;
  - breaches that are standing (always over the line) or routine (normal weekly blips) are folded only when their depth and length match what is normal.
- **Region scoping** now reaches inside `topk`, aggregations and joins.
- **Planned maintenance** is read from Grafana annotations:
  - Sev3 and statistical findings inside a scoped window become context;
  - Sev2 breaches and hard findings are kept, with a note;
  - long or unscoped org-wide annotations fold nothing.

### Cost and reliability
- **Validation budget.** A per-run budget (default **$1**, in Settings), with each agent call capped. The most valuable findings are checked first and the rest are labelled "not agent-checked".
- **No agent where it adds nothing.** Chronic burns, pattern shifts and spikes are context and never go to an agent. Clear-cut cases are confirmed or rejected without an agent.
- **Collection fix.** Collection no longer loses regions: a budget-admission lock was dropping queries. Busy reads retry with backoff, oversized answers are split, and every failed query has a receipt in the run log and the report.
- **Root cause:**
  - uses only the task's own context, with no other tasks' memory or knowledge graph;
  - the cap of 3 picks threshold-backed, then severe, then distinct problems, and the rest get "Not investigated (cap 3)" with an Investigate button;
  - cards say when there is no change feed.
- **Restricted causes.** Root causes from restricted runs are never written to the shared knowledge graph.

### Known issues
- **Weekly review.** On data-plane tasks that include the Hosts dashboard, the weekly review agent can fail ("incomplete: the agent run ended failed"). The rest of the report is unaffected.
- **Data-plane noise.** Data-plane reports with Hosts still list noisy per-host problems (precision about 20%). Control-plane reports are clean.
- **Planned maintenance.** A drained host's drop-to-zero and Sev2 restarts during planned maintenance are reported, with a maintenance note, rather than folded.
- **Root-cause coverage.** The cap of 3 per run leaves some incidents without a card. Use Investigate on them.

### How it was checked
- **Review.** Every change was independently reviewed, including security reviews of the permission and budget changes.
- **Release gate.** Every PR passed the gate: plumbing 20/20, engines 21/21, onboarding 30/30.
- **Laptop runs.** Before-and-after runs on the sanitized egress sample through Grafana MCP, scored against its answer key by an independent scorer:
  - recall 69% → 100%;
  - precision 9% → 23%;
  - cost per caught incident $4.49 → $0.50.
