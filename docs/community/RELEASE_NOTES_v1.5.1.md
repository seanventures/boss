# BOSS Community 1.5.1

Tag: `v1.5.1`, on main `458406bf8` (`458406bf822ab8291eadace35d9acc1b168c6fbd`). This is a release, not a release candidate.

Operation Vigil now honours your Grafana thresholds and cuts noise. You can start from a dashboard at any time, and preview a week against your own Sev2/Sev3 lines in under a minute before scheduling anything. This release also fixes the three known issues from 1.5.0.

### Operation Vigil

- **Start from a dashboard, any time.** **Start from a dashboard** is always in the Health & Reports and Tasks headers. Paste Grafana URLs or upload dashboard JSON (up to 5 MB). BOSS shows what it understood: services, signals, Sev2/Sev3 thresholds and where each came from, regions from the dashboard variables, and the noise profile. It then prefills a new task. **Getting started** stays reachable after you have tasks and shows each step's status and what to do next.
- **Grafana thresholds are honoured.**
  - **Where thresholds come from:**
    - panel threshold steps: red is Sev2 and orange/yellow is Sev3, and the mapping is editable;
    - legacy graph thresholds;
    - "Sev2"/"Sev3" in a panel's title or description;
    - Grafana alert rules, where the source's token can read them; an alert's `for:` becomes the persistence.
  - **Direction:** it is inferred only from unambiguous colour bands. A line drawn against the signal's bad direction is held for a person to confirm, and never reaches detection until confirmed.
  - **Detection:** a new `threshold` detector reports a sustained Sev2 breach as critical and a Sev3 breach as major. Statistical detectors keep running, and drifts that stay under the line are marked "below threshold".
  - **Editing:** you can edit a threshold per signal (Signals › Sev2, Sev3, direction, persistence). Each threshold shows whether it came from the panel, an alert rule or a person. Re-importing a dashboard shows threshold changes.
- **Less noise.**
  - **Sustained deviations only:** every detector now needs a sustained deviation. Pick a noise profile in Settings, or per signal:

    | Profile | Points past the line | Over | z |
    |---|---|---|---|
    | Strict | 4 of 5 | 25 min | 5 |
    | Balanced (default) | 3 of 4 | 15 min | 4 |
    | Sensitive | 2 of 3 | 10 min | 3 |

  - **Spikes:** a one-bucket spike is ignored unless it is extreme, meaning past Sev2 by the Sev3-to-Sev2 gap again. An extreme spike is listed as a spike, never as an incident.
- **A fast preview against your thresholds.**
  - A dry run uses only deterministic checks: no agents, $0 model spend, about 45–50 s on the 12-region demo.
  - It previews the regions that crossed their lines most this period and says why it picked them. You can also pick up to 10 regions yourself.
  - Every signal gets a chart with its Sev2/Sev3 lines. A **Too noisy?** switch reruns the preview under Strict, Balanced or Sensitive.
  - Real runs still use the validator and root-cause agents.
- **Threshold breaches in reports.**
  - A new section after the key figures lists Sev2 then Sev3 breaches with service, region, start, duration, peak and the line crossed, in HTML, Markdown and Confluence.
  - Sparklines draw the threshold lines.
  - Percent values read as percentages (8.2%, "above 5%").
  - The Health & Reports landing page shows the same breaches.
- **Neutral region groups.**
  - The samples are Highest traffic, Newest regions, Restricted and All other regions. Region groups offer **Start from a sample**, with rules by traffic rank, launch age, compliance label, geography prefix or an explicit list, plus "all other regions".
  - "Tier" is now "priority".
- **Demo reload is resumable.** Reloading the demo fleet runs in passes that continue where they left off. The previous demo stays readable until the new one is complete.

### Fixed (the 1.5.0 known issues)

- The run header's cost now counts every attempt, including rate-limited ones, and matches the report appendix.
- A root-cause card's agent-run link opens the attempt that produced the card.
- A database lock conflict no longer leaves the root-cause step "waiting to start". Signing never waits on a held step row, and a background sweep restores any missing act link.

### Security

- An unrestricted dry run never scores, picks or names a region in a restricted group, and restricted group names are removed from its scope and report.
- Dashboard imports over 5 MB are refused before parsing (HTTP 413), and so are Grafana alert-rule responses over 5 MB.

### Known issues

- During a demo reload, Getting started shows "Done" instead of the reload progress. The API reports it correctly.
- In a dry run, "agent check skipped in preview" is recorded in the report data but isn't yet shown in the preview table.
- The console can't change a task's region groups or archive a task: use Pause, or the task API (BOSSAPP-1688).
- Per-team packs (team spaces, a report builder, pipeline hooks, and regions resolved from your MCP by an agent) are the next phases and aren't in this release.

### Upgrade notes

- **Noise profile default.** The default noise profile is **Balanced**, so 1.5.1 reports fewer, longer-lived findings than 1.5.0 did. Detector settings you set explicitly still win over the profile.
- **Demo reload.** If you loaded the demo fleet on 1.5.0, reload it (Health & Reports › Getting started, or `POST /v1/vigil/demo-fleet`) to get the patterns that show the noise profiles.

### How it was checked

- **Review and release gate:** each change was independently reviewed and passed the release gate (plumbing 20/20, engines 21/21, onboarding 30/30) on main.
- **Laptop acceptance walk** on main 458406bf8:
  - dashboard upload, thresholds and preview;
  - noise switch (Strict 1 / Balanced 2 / Sensitive 2 breaches per thresholded signal);
  - threshold editing;
  - report and Health card;
  - upload cap;
  - demo reload (completed, data readable throughout);
  - a real run with agent validation ($0.85).
- **Detection accuracy is unchanged** on the held-out set (precision 0.994, recall 0.830).
