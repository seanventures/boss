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

## What this does and does not measure

- **Every step is a no-op.** The numbers are the engine's own overhead and ceiling, not how fast
  real work finishes. A real build or model step adds its own minutes on top.
- **No HTTP load.** Nothing else was calling the API during the runs. Requests and the advancer
  share the database; under a busy console, expect some of the headroom to go to requests.
- **One advancer, in the test process.** An install runs one per API process. Several processes
  coordinate per run (an advisory lock), and the throughput of several was not measured.
- **Model steps.** A model step runs inside the API process, in the slow lane: at most
  `BOSS_WORKFLOW_SLOW_STEPS` (4) at once. Each starts only with 512 MB to spare above admission's
  memory reserve; otherwise it waits and is looked at again 20 s later.
- **Same method before and after.** Before and after used the same ramp, the same windows and the
  same database. Under the 20 s tick, no run finishes inside a level, so "sustained" is 0. In that
  mode, *implied* workflows per hour (the steps moved ÷ 32) is the number to compare.

## Results

Run on 2026-11-29 on an Apple M4 Pro laptop: 12 cores, 24 GB RAM, macOS 15.3.1, Python 3.13.7.
The test database was Postgres 16.12 in Docker. The laptop was shared, one heavy run at a time.

| | Commit | Driver |
|---|---|---|
| Before | `main` at `1e4f19cf4` | the 20 s tick (`--mode tick`) |
| After | branch `perf/workflow-advance-on-event` | the event-driven advancer |

### Latency (ms)

| Boundary | Before p50 | Before p95 | Before p99 | After p50 | After p95 | After p99 | Target |
|---|---|---|---|---|---|---|---|
| Run start → first step | 20,392 | 20,515 | 20,524 | 266 | 368 | 407 | p50 < 500 |
| Step done → next step | 20,149 | 20,519 | 20,546 | 86 | 144 | 247 | p50 < 250, p99 < 1,000 |
| Decision approved → next step | 20,360 | 20,360 | 20,360 | 102 | 125 | 127 | p50 < 500 |
| Timer due → next step | 19,441 | 19,441 | 19,441 | 86 | 94 | 95 | p50 < 500 |
| Child run done → parent's next step | 84 | 84 | 84 | 194 | 305 | 317 | p50 < 500 |
| Fan-out: first of 16 branches starts | 20,472 | 20,472 | 20,472 | 294 | 313 | 315 | |
| Fan-out: last of 16 branches starts | 322,702 | 322,702 | 322,702 | 1,101 | 1,215 | 1,233 | p50 < 2,000 |

- **Sample sizes.** Before ran 1 round, because one round under the tick takes 6 minutes. After
  ran 5 rounds.
- **Child-run row.** The low "before" child-run figure is luck: the parent happened to be ticked
  right after its child, in the same tick.
- **When.** The before latency column is from 2026-11-28, on `main` at `e459e6d9f`. Nothing in the
  workflow engine changed on `main` between that commit and `1e4f19cf4`.

### Throughput: same ramp both sides (30 → 480 runs/min, 30 s per level, 30 s to drain)

| Measure | Before (20 s tick) | After (event advance) |
|---|---|---|
| Workflows per hour, sustained | 0 (0 of 15 runs at 30/min finished) | **3,600** (60/min) |
| Run time at the sustained rate, p50 / p95 | — | 4.3 s / 4.6 s |
| Implied workflows per hour (steps ÷ 32, whole ramp) | 37 | 2,796 |
| Engine steps per hour, whole ramp | 1,198 | 89,483 |
| Light agent steps per hour (scripted turn) | 638 | 119,272 |
| Builds per hour, scripted engine, one slot | 215 (16.7 s each) | 201 (17.8 s each) |
| Process CPU / peak RSS during workflows | 2.5 % / 214 MB | 98 % / 159 MB |
| Postgres CPU avg / max; connections max | 5 % / 17 %; 5 | 84 % / 107 %; 16 |
| Lowest free memory | 8.8 GB | 9.0 GB |

What the after ramp did at each level:
- 30/min: run time p50 3.2 s.
- 60/min: run time p50 4.3 s. This is the sustained rate.
- 120/min: every run finished, but run time p50 grew to 29 s. That is a backlog, so the ramp
  stopped there.

The limit is Postgres CPU. Builds per hour are the same either way, within noise. A build is one
job whose time is the pipeline itself; this work changes how workflow steps are dispatched, not
how a build runs.

### Other hosts

| Host | Commit | Workflows/h | Step boundary p50 | Builds/h (scripted) |
|---|---|---|---|---|
| boss-1 (8 vCPU, 16 GB) | — | to be added after merge | | |
