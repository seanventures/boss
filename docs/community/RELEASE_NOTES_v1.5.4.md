# BOSS Community 1.5.4

Tag: `v1.5.4`, on main `5adf6235a` (`5adf6235a6080e6291c1a0079046f9fede4017ad`). This is a release, not a release candidate.

Two fixes for Operation Vigil, both found by scoring real reports against a labelled sample.

### Weekly review never times out on large reports
- **Bounded evidence packet.** The weekly review's packet is capped at about 80 KB. It includes Sev-line breaches first, then the most severe problems, then the largest weekly changes. Anything left out is counted, listed in the report, and still shown in the sections below.
- **Retry once.** A failed review is retried once on a smaller packet, and the report says so.
- **Failures are explained.** If both attempts fail, the report gives each attempt's error and packet size. Previously, data-plane reports that included the Hosts dashboard timed out with only "the agent run ended failed".

### Less per-host noise, without hiding fleet problems
- **Fleet-pooled normal.** For groups of 5 or more replicas, a host's "normal" is the median across hosts of each host's own p90 breach depth and length, so routine restarts and single OOMs at the line stop becoming problems and one chronically bad host can't set the bar.
- **Peer stand-out.** A host's statistical window with no line must stand out from its siblings (z ≥ 3). In groups of fewer than 5, each host is compared with its steadiest sibling, so 2 of 3 broken hosts are both reported.
- **Fleet-wide findings.** When the fleet itself moved against its baseline, BOSS reports one fleet-wide finding, even if only some hosts crossed detection or the change rolled out in waves up to 6 h apart. Severity scales with the share of the fleet that moved, with Sev3 as the floor at half or more.
- **Traffic context.** A host whose movement just follows its region's traffic counts as context, but only when the region's traffic itself has a finding.
- **Repeats and informational panels.** Recurring minor windows on one series merge into one finding. Informational panels with no line are context only.

### Results on the sanitized egress-proxy sample (4 weekly reports, independent scorer)
| | 1.5.2 baseline | 1.5.3 | **1.5.4** |
|---|---|---|---|
| Incidents caught | 9/13 | 13/13 | **13/13** |
| Precision | 9% | 23% | **37%** |
| Cost | $40.38 | $6.53 | **$6.39** |
| Weekly reviews completed | 2/4 | 2/4 | **4/4** |

### Known issues
- **Planned maintenance.** A drained host during planned maintenance is still reported, with a maintenance note.
- **Rerunning a period.** Rerunning the same period on an unchanged task returns the earlier run. Save the task, which creates a new version, to force a fresh run.
- **Root-cause cards.** The cap of 3 per run leaves some incidents without a card. Use Investigate on them.

### How it was checked
- **Release gate.** Both PRs were reviewed independently and passed the release gate: plumbing 20/20, engines 21/21, onboarding 30/30.
- **Detection accuracy.** Unchanged on the replay and regression sets.
- **Live confirmation.** A real run on a laptop install through Grafana MCP: both data-plane weekly reviews completed on the first attempt, and data-plane problems dropped from 46 to 30 and from 41 to 24.
