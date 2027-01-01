# The Vigil ops companion for Solution Packs (Phase 5)

Every Solution Pack ships the ops content Vigil needs to run its app: components, metrics,
SLOs, dashboards, alert rules, runbooks and Vigil anomaly tasks. When a task fires, the
companion runs one loop, and every step of it is audited:

```
detect ─► root cause (with evidence) ─► proposed fix ─► governed BOSS code task
  ▲                                                       │  the normal gates: tests, review,
  │                                                       ▼  quality, a PR a person merges
close ◄── verified: the metric recovered ◄── deploy ◄── build passed
```

- The ops schema is `engine/boss_engine/packs/ops_schema.py`. It is embedded in the manifest
  schema, see [FORMAT.md](FORMAT.md).
- Load on install and remove on uninstall: `engine/boss_engine/packs/ops.py`.
- The loop: `engine/boss_engine/vigil/companion.py`.
- The Case Management ops content: `packs/case-management/ops/ops.yaml`, with its runbooks.
- Templates for the other packs: `engine/boss_engine/packs/ops_templates/` (`claims`,
  `disputes`, `regulatory-change`).

## The ops section

The `ops` section of `boss-pack.yaml` keeps its five required lists (`metrics`, `dashboards`,
`alerts`, `runbooks`, `vigil_tasks`). It adds `components` and `slos`, plus optional fields on
every item. A pack written before Phase 5, such as the hello pack, still validates.

A pack that declares `format: boss-pack-ops/v1` is held to the **companion contract**:

- every metric has a `kind`, a `signal`, a `component` and a `query`;
- every alert names a `metric`, an `op` and a `threshold`, so BOSS can evaluate and render it;
- every Vigil task names a `signal`, a `method` and a `remediation`;
- a `threshold` task names the SLO it holds its signal to.

The validator reports every broken reference at once, each as `<json-path>: <message>`. The
references it checks are components, metrics, SLOs and runbook paths.

| Part | Fields | Notes |
| --- | --- | --- |
| `components[]` | `key`, `archetype`, `description` | `archetype` is one of `control_plane`, `data_plane`, `fleet`, `async`, `stateful`. **Generic archetypes, never service names**: dashboards, findings and the root-cause agent all speak archetypes, so one pack reads like another. |
| `metrics[]` | `name`, `kind` (counter, gauge, histogram, ratio), `signal` (Vigil's kinds: availability, latency, errors, traffic, saturation, queue, business, other), `direction` (up_bad, down_bad, both), `unit`, `component`, `query`, `quantile` | `query` is PromQL over the app's `/metrics`. `$app` is bound to the installed app's label. |
| `slos[]` | `name`, `metric`, `op`, `target`, `objective`, `window` | The objective is the share of buckets in the window that must meet the target. |
| `dashboards[]` | `title`, `uid`, `panels` (metric names), or a `path` to your own JSON | BOSS renders dashboards that list `panels`: one panel per metric, grouped by archetype, with the SLO target drawn as the threshold line. |
| `alerts[]` | `name`, `condition`, `severity`, `metric`, `op`, `threshold`, `for`, `slo`, `runbook` | BOSS renders each alert to a Prometheus alerting rule. |
| `vigil_tasks[]` | `name`, `schedule`, `signal`, `method`, `slo`, `params`, `raises`, `notify`, `remediation` {`mode`, `verify_for`, `max_attempts`} | See the two lists below. |

Task **methods**:
- `seasonal_anomaly` runs Vigil's statistical suite (`vigil.detect.suite.detect`) over
  `params.window` (24 hours by default), against 3 baseline weeks.
- `threshold` fires when the SLO's target is broken for the whole `for` duration of the
  task's alert (`params.for`, 15 minutes by default).
- `projection` measures SLA breach risk. It counts the items due within `params.horizon` that
  `params.clearance_metric` cannot clear in time.
- `gap` fires when no data has arrived within `params.expected_every`.

Remediation **modes**:
- `governed_fix` runs the whole loop.
- `customization` proposes the fix as a configuration change through the Customization Agent,
  which is still governed: an overlay diff plus an approval. It is then deployed and verified.
- `notify` sends the root cause to the people named in `notify` and proposes no change.

## Install, upgrade, uninstall

- **Install** (`packs.service.install`): `packs.ops.load` writes one row per object into
  `pack_ops_objects`, including the rendered Grafana dashboard and Prometheus rule. It audits
  the load as `pack_ops.loaded`, with counts by kind.
- **Upgrade**: replaces the rows. An alert the new version dropped loses its row.
- **Uninstall**, with either retention choice: `packs.ops.unload` deletes the rows and the
  pack's dashboard files, and audits `pack_ops.unloaded`. A `keep` uninstall keeps the
  project's data, but nothing keeps watching an app the pack no longer runs.
- **Grafana**: the bundled Grafana's file provider reads `monitoring_dashboards_dir`.
  `services.bundled_monitoring.write_dashboards` also writes every loaded pack dashboard there
  (`boss-pack-*.json`), and removes any pack file that no loaded pack owns.

`pack_ops_objects` holds **configuration only**.

## The loop

`Companion(pack_id, ops, ports, ledger).tick()` runs each task once. It then moves every open
incident as far as it can go without waiting on the world: a build running, a person merging,
or the stability window.

| Stage | What happens | What it reuses |
| --- | --- | --- |
| `detected` | A task's method fires. The finding names the signal, the archetype, the window, and the observed and expected values. One incident per task at a time. | Vigil's detectors, and the pack's SLOs |
| `investigated` | The root-cause agent gets the problem, the finding, the change feed around the window (deploys, config changes), the runbooks, and, on a retry, what the failed verification saw. It answers with Vigil's card: cause, first failure, impact, evidence, confidence, suggested fix. With no supported cause, the incident escalates. | `vigil.agents.run_agent` with role `root_cause` and `vigil.rootcause.ASK`, on the engine and model from Vigil settings (`root_cause.engine/model`). Model-agnostic. |
| `fix_proposed` | The card becomes the code task's brief, as in `vigil.rootcause.create_fix`. Its acceptance criteria include the recovery the loop will verify. | |
| `build_requested` | A **governed BOSS code task** starts: tests, review, the quality gate, and a PR. A second incident with the same cause joins the first one's build, so one cause gets one build. | `create_code_task` (building onto the pack app with `extends_run_id`) |
| `build_passed` | The build's state is `merged`, `deployed` or `done_no_pr`. `pr_open` waits for a person to merge. A stopped build escalates. | `get_code_task`, then the `factory_view` state |
| `deployed` | The merged build ships. A deploy gate waits for its person. A deploy shared with a joined incident ships once. | `deploy_app` and its deploy policy |
| `verified` | After `verify_for`, BOSS reads the metric again. It checks only the buckets after the deploy (one more bucket to settle). The task must not fire on that window, and every SLO on the signal must meet its objective. If it did not recover, the loop investigates again, up to `max_attempts`, then escalates. | The principle of `incident_response.look_at_recovery`: BOSS's own reading, never the fixing agent's word |
| `closed` | Closed and audited. | |

**Terminal stages:**
- `closed`: verified.
- `notified`: the task's mode is `notify`.
- `escalated`: a person must act. The cause was unsupported, the build was refused or stopped,
  the deploy failed, or the app did not recover.

Escalations and notifications go to the task's `notify` list.

**Where incidents live** (`IncidentLedger`):
- Each incident is an ordinary BOSS incident (`incidents`, `incident_evidence`,
  `remediations`).
- Its status follows the stage: open, diagnosing, remediating, then resolved, or triaged for
  one that was notified or escalated.
- Every transition emits `pack_ops.incident.<stage>` into the event log, carrying ids, the
  stage, the code task and the evidence checksum.
- **The Vigil data rule applies.** The finding, the card, the brief and the verification are
  files on the Vigil store, under `<org>/packops-<pack>/<day>/<incident>/`. Postgres holds
  only ids, stages, references and SHA-256 checksums.

**Wiring:** `companion.for_install(connection, settings, project_id, pack_id, metrics=...)`
builds the companion for one installed pack:
- the loaded ops objects;
- the org's Vigil settings;
- BOSS's deploy feed;
- the governed build tools;
- the incident ledger.

`metrics` is the pack app's metric source. `companion.prometheus_metrics(source, app=...)`
binds the pack's PromQL to a Vigil Prometheus source.

## The Case Management ops content

| Component | Archetype |
| --- | --- |
| `case-api` | data plane |
| `alert-ingest` | async |
| `routing` | control plane |
| `case-store` | stateful |

| Task | Method | Remediation |
| --- | --- | --- |
| `alert-volume-anomaly` | `seasonal_anomaly` on `case_mgmt_alerts_ingested_total` | `governed_fix` |
| `sla-breach-risk` | `projection`: `case_mgmt_alerts_due_soon` against `case_mgmt_alerts_cleared_per_hour`, 4 h horizon | `notify` the queue owner and the MLRO |
| `api-error-rate` | `threshold`, SLO `http_error_ratio <= 0.01` | `governed_fix` |
| `api-latency-p95` | `threshold`, SLO `p95 <= 0.5 s` | `governed_fix` |
| `ingest-stall` | `gap` on alert files | `notify` |
| `unrouted-alerts` | `threshold`, SLO `routing-complete` | `customization` (a routing rule) |

The pack ships one rendered dashboard, "Case desk operations", four alert rules and three
runbooks. To use it, paste `ops.yaml` as the pack's `ops:` section. The pack's manifest build
can inline it instead.

## The exit test (scripted)

`engine/tests/packs/test_pack_ops_loop.py` is in P0. It needs no model, no database and no
containers, and runs in about 5 seconds.

**The fixture** is the sample Case Management pack app, `engine/tests/packs/ops_sample_app.py`.
Its metrics come from **running its own handler code** against a synthetic case store:
- p95 latency comes from query counts;
- the error ratio comes from requests that exceed the timeout;
- alert inflow comes from how ingest dedupes files that overlap.

So a fault is a bad release that lands in the change feed, and a fix is new code. The cases
the test drives:

1. **The main run.** It deploys `n_plus_one` (case notes load one query per note), which
   breaks both the p95 and the error-rate SLOs. Each is detected with the `data_plane`
   archetype. The scripted root-cause agent names the release from the change feed. One
   governed build serves both incidents. Its gates (the app's own checks, review, quality)
   pass, and the PR **waits for a person to merge**. Then it deploys once, holds the
   stability window, verifies recovery from the metric, and closes, with every stage audited
   in order.
2. **A half fix.** The fix passes the app's checks but leaves large cases slow. Verification
   fails, the loop investigates again, a second build runs, and then it verifies.
3. **A fix that never holds** escalates to a person.
4. **A candidate the gates stop** escalates and is never deployed.
5. **A `duplicate_export` release** is found as an alert-volume anomaly against 3 seasonal
   baseline weeks, then fixed and verified.
6. **SLA breach risk** notifies the queue owner and the MLRO, and proposes no change.

**The DB-backed test** is `engine/tests/packs/test_pack_ops_db.py`, also P0. It runs on CI's
Postgres and covers:
- install, upgrade and uninstall of the ops objects, with their audit;
- the Grafana files;
- the loop on the incident tables, with content on the Vigil store;
- root cause through BOSS's real agent step on the scripted engine.

The schema tests are in `engine/tests/packs/test_pack_ops_schema.py` (P1).

## Not in this phase

- **Pushing rendered alert rules into `app_alert_rules` for the pack app's deployment target.**
  The rules exist only once the app is deployed. The companion evaluates the pack's own alerts
  until then.
- **Scheduling the companion tick on the monitor scheduler.** `for_install(...).tick()` is the
  entry point. Today the loop is driven by its caller: tests, or a workflow step.
- **The Customization Agent path for `customization` remediations.** It lands with the
  onboarding agent (G2). Until then, the change goes through the governed build.
