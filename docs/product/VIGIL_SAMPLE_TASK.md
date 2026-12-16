# The sample Vigil task: weekly health from a dashboard

BOSS ships one supported, built-in sample task. Compare your own setup with it: the task definition, what starts it, the workflow it runs, where to find each run, and what its report shows on the demo fleet.

- **Where:** Tasks › Samples › *Sample: weekly health from a dashboard*. Getting started links to it in step 3.
- **View** shows the sample read-only.
- **Use this sample** makes a real task from it, which you can then change.
- **API:**
  - `GET /v1/vigil/sample-task` (needs `vigil:read`) returns the sample.
  - `POST /v1/vigil/sample-task/use` (needs `vigil:manage`) makes the task.

  Asked again, it returns the live task made from the sample (`created: false`).

## What it needs

- **The Operations project:** Getting started, step 1. Using the sample makes it if the org has none.
- **The demo fleet loaded:** Getting started, step 2. The task can exist without it, but a run has no data until it is loaded.

**Use this sample** adds only what the org does not have yet. It never changes anything that exists:

- the neutral region groups *Highest traffic*, *Newest regions* and *All other regions* (never a restricted group);
- the twelve demo regions, each in its neutral groups;
- a metric source of kind `boss_floor` over the Operations project's own metric floor;
- the demo dashboard imported as a signal set. Its thresholds come from the panels' lines.

## The task definition

This is what `POST /v1/vigil/tasks` takes. The sample fills in the two ids when it is used.

```json
{
  "name": "Sample: weekly health from a dashboard",
  "description": "Weekly health and anomaly review of the demo fleet, read from its Grafana dashboard: thresholds from the panels, Balanced noise profile, HTML report.",
  "signal_set_id": "<the demo dashboard's signal set>",
  "source_id": "<the metric source over the Operations project's floor>",
  "region_selector": {"groups": ["Highest traffic", "Newest regions", "All other regions"]},
  "health_model": {"standard": true, "skills": []},
  "period": {"days": 7},
  "outputs": {"internal": true, "confluence": null},
  "run_as": "service",
  "approval": {"publish": "auto"},
  "settings": {"noise": {"profile": "balanced"}},
  "schedule": {"cadence": "weekly", "weekday": 0, "hour": 6, "minute": 0, "timezone": "UTC"}
}
```

The fields:

- **`region_selector`** picks the regions by group. A group's tier sets the run order: *Highest traffic* runs first.
- **`settings.noise.profile`**: `balanced` counts a threshold breach when 3 of 4 consecutive 5-minute points are past the line, about 15 minutes. `strict` needs 4 of 5; `sensitive` needs 2 of 3.
- **`outputs.internal`** is the report in BOSS: HTML, JSON and Markdown in the run's folder, shown in Health & Reports. Confluence is off.
- **The health objectives:** on the demo dashboard, the task is graded against the demo's own objectives. They are added when the task is saved: 99.5% availability, a 99% error objective, and the demo health skill.

**Several dashboards in one task.** `signal_set_ids` takes a list (at most 10). The first dashboard is the primary one: its links, and its source by default. The run reads the signals of all of them, and each query is read once even when two dashboards chart it. The report adds a **By dashboard** section with each dashboard's findings, regions, problems and Sev2/Sev3 breaches. A task saved with the single `signal_set_id` reads as a one-item list. In the console, pick the other dashboards under *Also review in the same report*, or read several in **Start from a dashboard**.

## The trigger

- **Schedule:** the task's weekly schedule (Mondays 06:00 UTC) starts a run for the 7 days that end then.
- **Run now:** Tasks › the task › **Run now**, or `POST /v1/vigil/tasks/{task_id}/run`, starts the same workflow for the latest 7 days.
- **Dry run:** `POST /v1/vigil/tasks/{task_id}/dry-run` previews 3 regions.
  - It picks the ones whose signals crossed their own lines most, or you pick them.
  - It publishes nothing.
  - It runs only the deterministic checks: the preview table says "agent check skipped in preview".

## The workflow and its steps

Every Vigil task runs the catalogue workflow **Health & Anomaly Report** (`vigil_health_anomaly_report`), installed in the Operations project. To find it:

- **Workflows › Library › Operations** lists it beside the demo load (`vigil_demo_fleet`) for anyone who can read the Operations project. Changing it needs permission to manage workflows there.
- **View workflow** on a task or a run opens it directly.

| Step | Capability | What it does |
|---|---|---|
| `scope` | `vigil.scope` | Resolves the task's regions, signals, settings and period, and opens the run folder. |
| `regions` | `for_each` | Collects each region, several at once, tier 0 first. |
| `collect_region` | `vigil.collect_region` | Reads the region's signals through the metric source, then detects and rates its health. |
| `fan_in` | `vigil.fan_in` | Compares peers, groups findings into problems, and rolls up health. |
| `validate` | `vigil.validate` | Re-checks every finding deterministically. On a real run, an agent settles disagreements. |
| `impact` | `vigil.impact` | Matches tickets and log context to the problems. |
| `render` | `vigil.render` | Writes `report/v<N>.json`, `.html` and `.md`. |
| `publish` | `vigil.publish` | Publishes the internal report. Confluence, when set, waits for a person. |
| `root_cause` | `vigil.root_cause` | Runs the root-cause agent on critical problems (real runs only). |
| `learn` | `vigil.learn` | Keeps what the run taught for later runs. |

## Finding a run's workflow run

Each task run is one workflow run. There are three ways to get from the task to it:

- **Tasks › the task › Runs:** the *Workflow run* column links each run to its workflow run id.
- **A run's page:** **Workflow run** opens that exact run in Workflows, with every step and its inputs and outputs. **View workflow** opens the workflow itself.
- **API:** `GET /v1/vigil/tasks/{task_id}/runs` lists each run's `workflow_run_id` beside its `vigil_run_id`.

## What the report shows for the demo fleet

These are the expected results under the Balanced profile, for the demo fleet's final week:

- **Threshold breaches:** this section follows the fleet KPIs.
  - **Sev2:** the data-plane 5xx ratio in eu-central-1, about 8.2% against the 5% line, for about 40 minutes (the injected error burst).
  - **Sev2:** data-plane availability in eu-central-1, below its 99% line in the same window.
  - **Sev3:** a short 5xx blip in eu-central-1 two days earlier, about 15 minutes past the 1% line, with availability past its line for the same 15 minutes. Strict does not report it. Sensitive also reports a second, 10-minute blip.
- **Problems:**
  - A memory leak after a release: it starts in na-east-1 and reaches eu-west-1, ap-south-1 and sa-east-1 in waves. It is one problem, with origin na-east-1.
  - The eu-central-1 5xx burst and its availability drop, as one problem.
  - A data-plane traffic drop to about a third in ap-east-1, for about 90 minutes.
  - A p99 latency rise in na-east-1 for about 45 minutes. It stays below its Sev3 line, so the statistical detectors find it and mark it below threshold.
- **Pattern shifts:** the daily traffic peak in eu-north-1 moves four hours later for the whole week. This has its own section and is never an incident.
- **Not reported:** a 30-minute scrape gap in na-west-1. It is missing data, not lost traffic, and validation rejects it.
- **Files:** `report/v<N>.html`, `report/v<N>.json` and `report/v<N>.md` in the run's folder. Open them from Health & Reports, or from `GET /v1/vigil/reports/{run_id}/html`.

The demo data is generated relative to the time it is loaded. Reload it (Getting started shows "reloading N/48" while it runs) to move the incidents into the latest week.

## Mapping the sample to your own metric source

The task's shape stays the same. Only the source, the signal set and the regions change.

1. **Connect your metrics.** Add a metric source in Tasks › Getting started › **Connect a metrics source**, or `POST /v1/vigil/sources`. For a governed MCP metric source, use kind `mcp` with these config keys:
   - `server_id`: an MCP server registered in the Operations project;
   - `dashboard_tool`: the tool that reads a dashboard definition;
   - `query_tool`: the tool that runs a range query;
   - `profile`: `standard`, `grafana_mcp` (Grafana's official MCP server: it fills in the tools and takes `profile_options.datasource_uid`), or an installed metric profile;
   - optionally `grafana_url`, which is used only to build browser links.

   **Use Grafana's official MCP server** (grafana/mcp-grafana) when Grafana already fronts your Prometheus:
   - run it in streamable-HTTP mode with a Viewer service account, `--disable-write`, `--allowed-hosts` and a caller bearer token;
   - register it per person in the Operations project;
   - choose the **Grafana MCP** profile and **Detect** the datasource;
   - press **Test**. Vigil's agents get the server's tools automatically.

   The full steps are in `VIGIL_AGENTS.md` under *Use Grafana's official MCP server*.

   The source uses each person's own connection. Vigil's agents and your delegation, which scheduled runs use too, are set up for you when you register the server, connect your account, or create or run the task. See *Access with no setup* in `VIGIL_AGENTS.md`.
2. **Import your dashboard.** Use **Start from a dashboard** with that source, or `POST /v1/vigil/signal-sets/import`. Each panel's Sev2/Sev3 lines become the signal's thresholds. Check *what we understood* for the region variable and the services.
3. **Add your regions and groups.** Add them in Tasks › Regions. Keep the neutral group names, or use your own; the sample's selector is only `{"groups": [...]}`.
4. **Make the task.** Use the sample's definition with your `signal_set_id`, `source_id` and `region_selector`. Keep `settings.noise.profile` and the weekly `schedule`, or change them.
5. **Preview it.** Dry-run it on 3 regions, then compare its workflow run step by step with the sample's.

A difference that remains after these steps is in the data or the thresholds, not the setup:

- a region not collected (its error is on the run page);
- a signal without lines (*no thresholds* in the preview);
- a profile that hides a short breach.
