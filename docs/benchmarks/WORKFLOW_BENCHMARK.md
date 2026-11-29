# Workflow engine benchmark

How fast BOSS's workflow engine moves a run, and how much work it can move per hour, with no
model thinking. The model's own time is left out on purpose, so what shows is the platform's
ceiling. Both are release gates (`scripts/latency-budget.sh`, BOSSAPP-1511).

## How to run it

```
BOSS_LATENCY_BUDGET_DATABASE_URL=postgresql+psycopg://boss:…@127.0.0.1:55700/boss_test_<name> \
  ~/boss-ops/heavy.sh scripts/latency-budget.sh [--report latency.json]               # ~1 min
BOSS_LATENCY_BUDGET_DATABASE_URL=… \
  ~/boss-ops/heavy.sh scripts/latency-budget.sh --throughput [--report throughput.json] # ~5 min
```

Add `--mode tick` to measure the legacy worker tick (one `tick_per_step` every 20 s). That is how
the "before" numbers below were taken, on unchanged `main`.

## Method

- **Workload.** One synthetic product workflow on a scratch test database. Every executed step is
  a no-op (`cost_check` with a recording tool). The workflow has:
  - 10 sequential steps;
  - a 16-way `parallel` with a `join`;
  - an Approval gate (`decision`), approved programmatically the moment it waits;
  - a 1 s `timer`;
  - for latency only, a child run (`subworkflow`).
- **Latency** (`engine/tests/test_workflow_latency_budget.py`). Five rounds of five shapes. Each
  boundary comes from the database's own clocks (`started_at`, `completed_at`,
  `decisions.approved_at`, `run_after`).
- **Throughput** (`engine/tests/test_workflow_throughput_budget.py`). Three parts:
  - *Workflows per hour.* Runs start at rising rates (30, 60, 120, 240, 480 per minute, 30 s each,
    30 s to drain). A level counts as **sustained** when every run it started finished, and run
    time p50 stayed within 3 times the first level's. The ramp stops at the first level that
    fails. Under the legacy tick a single run takes longer than the whole window. There, the
    measure is the steps per hour moved under a standing backlog, divided by the 32 executed
    steps in one run.
  - *Light agent steps per hour.* A workflow of 10 `agent_work` steps, run by a named agent that
    holds a skill. A scripted agent answers each turn at once. Everything else around the turn
    runs as it does for a real agent: choosing the agent, scoping, judging the outcome,
    recording. 8 runs are kept in flight.
  - *Builds per hour.* The full governed pipeline on the scripted conformance engine, back to
    back, one at a time, exactly as the worker runs it. This covers clone from a local GitHub,
    write tests, implement, review panel, acceptance, push, pull request and merge card. Three
    builds are run.
- **Resources.** Sampled every 5 s:
  - this process's CPU and peak resident memory;
  - the test Postgres's CPU, memory and connection count (`docker stats`, `pg_stat_activity`);
  - free memory. A level stops early below 1.5 GB free, before memory admission would refuse
    work.

## Results

Machine: Apple M4 Pro laptop, 12 cores, 24 GB RAM, macOS 15.3.1, Python 3.13.7. The test database
is Postgres 16.12 in Docker. The machine was shared with other agents' runs, one heavy run at a
time. Date: 2026-11-28. Before: `main` at `e459e6d9f`. After: branch
`perf/workflow-advance-on-event`.

### Latency (ms)

| Boundary | Before p50 | Before p95 | Before p99 | After p50 | After p95 | After p99 | Target |
|---|---|---|---|---|---|---|---|
| Run start → first step | 20,392 | 20,515 | 20,524 | 257 | 448 | 503 | p50 < 500 |
| Step done → next step | 20,149 | 20,519 | 20,546 | 87 | 139 | 186 | p50 < 250, p99 < 1,000 |
| Decision approved → next step | 20,360 | 20,360 | 20,360 | 114 | 162 | 169 | p50 < 500 |
| Timer due → next step | 19,441 | 19,441 | 19,441 | 87 | 106 | 108 | p50 < 500 |
| Child run done → parent's next step | 84 | 84 | 84 | 179 | 330 | 332 | p50 < 500 |
| Fan-out: first of 16 branches starts | 20,472 | 20,472 | 20,472 | 310 | 343 | 344 | |
| Fan-out: last of 16 branches starts | 322,702 | 322,702 | 322,702 | 1,119 | 1,149 | 1,154 | p50 < 2,000 |

The before sample sizes are smaller, because one round under the 20 s tick takes 6 minutes.
The before child-run number is low because the parent happened to be ticked right after its
child, in the same tick.

### Throughput

| Measure | Before (20 s tick) | After (event advance) |
|---|---|---|
| Workflows per hour, sustained | 24 (765 steps/h ÷ 32) | 3,600 (60/min) |
| Run time at that rate, p50 / p95 | > 10 min (no run finished in 4 min) | 4.3 s / 4.6 s |
| Engine steps per hour over the ramp | 765 | 96,024 |
| Light agent steps per hour | 750 | 123,387 |
| Builds per hour, scripted engine, one slot | 190 (19.0 s each) | 194 (18.6 s each) |
| API-side process CPU / peak RSS, workflows | 1.4 % / 144 MB | 118 % / 150 MB |
| Postgres CPU avg / max, workflows | 13 % / 27 % | 108 % / 196 % |
| Postgres memory / connections max, workflows | 595 MiB / 3 | 541 MiB / 16 |
| Lowest free memory during the run | 6.2 GB | 6.7 GB |

What the after ramp did:
- 30/min: run time p50 3.2 s.
- 60/min: run time p50 4.3 s. This is the sustained rate.
- 120/min: every run finished, but run time p50 rose to 30 s. That is a queue, not a rate.
- 240/min: 16 of 120 runs finished in the drain window.

The limit at 120/min is the database: Postgres reached about 2 cores. Builds are unchanged by this
work, as expected. A build is one job whose time is the pipeline itself; this branch changes how
workflow steps are dispatched, not how a build runs.

### Other hosts

| Host | Commit | Workflows/h | Step boundary p50 | Builds/h (scripted) |
|---|---|---|---|---|
| boss-1 (8 vCPU, 16 GB) | — | to be added after merge | | |
