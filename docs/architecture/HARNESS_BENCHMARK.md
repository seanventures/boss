# The harness benchmark

BOSSAPP-959, phase 0 of the harness kernel epic (BOSSAPP-958). Every later change to how BOSS
drives a coding agent — prompts, context, routing, repair, the kernel itself — is accepted or
rejected by this benchmark. It replaces "I think it is better" with a number and a verdict.

## What it is

- **A suite** (`bench/harness/suite.yaml`, versioned): fourteen tasks.
  - Three small fixes and three features on existing apps: HelpDesk (`fixtures/helpdesk-lite`,
    HelpDesk's ticket domain in dependency-free Node) and a Python library (`fixtures/textkit`).
  - Two new apps from an empty repository: a Node slug service and a Python converter.
  - Three realistic projects, a fix and a feature each, with briefs written the way a customer
    writes them (BOSSAPP-1578):
    - **UI** (`fixtures/pantry-ui`, `ui-*`): a shopping-list web app in plain browser ES modules.
      Its held tests drive the page in headless Chromium through Playwright.
    - **Service** (`fixtures/rooms-api`, `svc-*`): a meeting-room booking HTTP API with an
      OpenAPI contract that its contract tests check live answers against.
    - **Backend** (`fixtures/ledger-job`, `be-*`): a nightly Python data job (bank CSV files in,
      daily totals, rejects and a summary out), integration-tested through its command line.
  - Every fixture stays dependency-free, so a build's own tests run offline in the sandbox. The
    browser is the benchmark's tool for the held UI tests, never the app's dependency.
  - Each fixture is pinned by the sha256 of its files, written in the suite file. Change a
    fixture without re-pinning and the suite refuses to load.
- **A runner** (`scripts/harness-bench`, the module `scripts/harness_bench.py`). For every task,
  and every pass of `--repeat`, it:
  1. seeds the fixture into a local GitHub (the e2e gate's: git smart-HTTP and the REST API on
     loopback, `tests/e2e/gate/remote.py`); its CI answers at once with one passing check;
  2. starts the build exactly as the API does (`code_task_service.start_code_task`) and runs it
     exactly as the worker does (`run_code_task`). That is BOSS's real governed pipeline, in this
     process, on the chosen engine — the engines gate's way;
  3. follows the lineage: a repair child the build queued (a cold review-repair round, a
     checks-failing continuation) is run next, as the worker would;
  4. reads what the build cost and did from the database (`engine/boss_engine/harness_bench/metrics.py`);
  5. clones the pull request's head and runs the acceptance checks itself (below).
- **Storage**: `harness_bench_runs` and `harness_bench_results` (`db/schema.sql`), and one JSON
  report per run.
- **A comparison** (`harness_bench/compare.py`) with a named baseline: a verdict of better,
  same or worse; an exit code of 1 when a guard fails.
- **CI** (`.github/workflows/ci.yml`, job `bench-scripted`): the scripted run against the
  committed baseline `bench/harness/baselines/scripted.json`, on every pull request.
- **The harness score**: `GET /v1/harness/score` and `scripts/harness-bench report`. Each shows
  the latest run per engine and level against its baseline, with the verdict per metric.

## Running it

It runs only on a database named `boss_test*` (`--db-url`, else `BOSS_BENCH_DATABASE_URL`, else
`DATABASE_URL`). It refuses any other, so it can never touch a live install. It applies the
schema itself and works in a throwaway project per run.

### Scripted: no model, no cost, about 2 minutes

```bash
export BOSS_BENCH_DATABASE_URL=postgresql+psycopg://boss:<password>@localhost:5432/boss_test_bench
scripts/harness-bench run --engine scripted --baseline scripted      # the CI job, locally
scripts/harness-bench run --engine scripted --save-baseline scripted # after a suite change
```

The scripted conformance engine (`services/scripted_engine.py`) writes each task's solution
overlay (`bench/harness/solutions/<task>`) stage by stage. It plays the task's faults: a
reviewer BLOCKER on `helpdesk-priority`, and failing tests on `new-slug-service`. So the fix
rounds run in the baseline too.

The UI tasks' held tests need Playwright and Chromium on the host (`pip install
playwright==1.60.0 && python3 -m playwright install chromium`; `apps/api/requirements.txt`
already pins Playwright). A host without them is refused up front with that instruction,
rather than failing the UI tasks for the host's sake; leave them out with `--tasks`. Tasks are
picked by id or glob: `--tasks 'ui-*,svc-*,be-*'`.

This run proves the plumbing and the measuring:

- every stage, gate, PR and acceptance check runs;
- cost is zero;
- model calls, turns and repair rounds are fixed numbers, so a harness change that adds a call
  or a round shows up exactly.

### The bare level: the plain-coding-agent baseline, in dollars (BOSSAPP-977)

`--level bare` is the standing bar made measurable: beat a plain coding agent on time, tokens
and quality. The task brief (the same title, instructions, acceptance criteria and test
commands the pipeline receives) goes to the **engine's own loop** — one `run_role` session of
`claude_code`, `codex`, or any registered harness — in an isolated clone of the fixture. No
pipeline, no stages, no review panel, no gates, no approvals, no repair rounds, no PR.

The bench still does its part, identically to the governed levels:

- it seeds the same pinned fixture into the local GitHub;
- it lands the session's work on a branch itself (`bare/<task>-<pass>`) and runs the **same
  acceptance checks** on a clean checkout of it: the task's own tests and the held tests the
  agent never sees;
- it reads wall time, tokens and dollars from the **engine's own telemetry** — Claude Code's
  session/cost output, codex's event stream priced at list — via each engine's `run_role`
  result. An engine that reports no number gets **UNKNOWN** (null in the report, named in the
  result's `telemetry_unknown`), never a fabricated zero; the numeric store columns coerce
  null to 0, so the report's `detail` is the record of what was actually known.

Results land in the same tables and report shape, so the compare table and the CI guard read
them unchanged. Success with no pipeline is `completed` + `changed` + `acceptance_passed`
(the pipeline's components are not pretended); `repair_rounds` and `interventions` are exactly
0 by construction. The session's turn budget is fixed (80: a whole task in one session, where
the pipeline's 40 is per stage), and the pipeline's `--set` knobs are refused — the bare level
runs none of them.

```bash
scripts/harness-bench run --engine scripted --level bare --baseline scripted-bare   # CI, free
scripts/harness-bench run --engine claude_code --level bare --repeat 3 --budget-usd 40 \
    --allow-unisolated                                           # the real baseline
scripts/harness-bench run --engine codex --level bare --budget-usd 15 --allow-unisolated
```

A comparison across levels is refused unless asked for:

```bash
scripts/harness-bench compare <pipeline run id> --baseline claude_code-bare --cross-level
```

On the scripted engine the bare lane is deterministic and guarded in CI against the committed
baseline `bench/harness/baselines/scripted-bare.json`. That baseline honestly fails
`new-slug-service` (7/8 pass): the suite plays its `failing_test` fault there, and with no
pipeline nothing runs the repair round — which is precisely the pipeline value the lane exists
to show. In the harness score, a run that named no baseline is scored against
`<engine class>-<level>` (`scripted-bare`, `claude_code-bare` …), never against a pipeline
baseline by accident.

**What a real bare run costs**: one session per task instead of the pipeline's many stages.
Against the same 60-day claude_code history as below (whole builds, every stage: p50 $4.27),
a single implement-sized session on these small tasks is roughly $0.50–1.50 and 3–10 minutes;
one pass of eight tasks about **$4–12 and 25–80 minutes** per engine, three passes about three
times that. `--budget-usd` still bounds the whole run, and an engine with the `budget_limit`
capability (Claude Code) is additionally told its per-task share.

### A real engine: costs money, needs a budget

```bash
scripts/harness-bench run --engine claude_code --repeat 3 --budget-usd 120 \
    --allow-unisolated --baseline claude_code-<date>        # compare with an earlier real run
scripts/harness-bench run --engine codex --budget-usd 40 --allow-unisolated
scripts/harness-bench run --engine native:qwen2.5-coder --budget-usd 20 --allow-unisolated
```

- **`--budget-usd`** is required. It is the most the whole run may spend, at list price.
  - Each build's own budget reservation (`code_task_budget_usd_micros`) is capped at what is left.
  - When the budget is spent, the remaining tasks are skipped. The run is then `incomplete`, and
    an incomplete run cannot be compared.
- **`--allow-unisolated`** is required on a host without `boss-sandbox-exec` (a laptop). There,
  the engine's sessions run as you, outside the sandbox.
- **Credentials** come from the environment: the `claude` or `codex` CLI's own sign-in, or
  `OPENAI_API_KEY` for `native`. The test database holds no stored keys.
- **`--dry-run`** prints the plan, the config fingerprint and the guards. It builds nothing.

**Expected cost and time** come from `scripts/harness-bench estimate --history-db-url <url>`.
That command reads past builds read-only. On the laptop install, the last 60 days of claude_code
builds (133 completed) were:

| Per build | p50 | p75 | p90 |
|---|---|---|---|
| USD at list price | $4.27 | $6.65 | $11.46 |
| Wall time | 23 min | 48 min | 111 min |

- Those builds were whole apps. The suite's tasks are smaller, so expect at or below the p50:
  roughly $2–4 and 10–25 minutes per task.
- One pass of eight tasks is about $20–35 and 2–3 hours. Three passes cost about three times that.
- 78% of those builds ran on a subscription, where the dollar figure is list-price value, not money.

### Comparing

```bash
scripts/harness-bench compare <run-id | report.json> --baseline scripted [--json]
scripts/harness-bench report                    # the harness score in this database
```

A baseline is a name: `bench/harness/baselines/<name>.json`, else the latest run saved under
that name in the database. It can also be a report path.

The comparison refuses with exit code 2 when:

- the suite changed (a different sha256);
- the engines differ (unless `--cross-engine`);
- the levels differ (unless `--cross-level`);
- the arms differ (unless `--cross-arm`);
- the candidate is incomplete.

### Options

| Option | Meaning |
|---|---|
| `--engine` | `scripted`, `claude_code`, `codex`, `native:<model>`, or any registered harness `name[:model]` |
| `--level` | the scaffold level: `delegate` (the governed pipeline) or `bare` (the engine's own loop: the plain-coding-agent baseline); phase 3 adds `guided` and `stepwise` |
| `--cross-level` | compare across scaffold levels on purpose: BOSS's pipeline vs the bare baseline |
| `--tasks` | `all`, or comma-separated task ids or globs (`ui-*,svc-*,be-*`) |
| `--arm` | a label for the run: `core` (the default) or `templates`. It is part of the config and its fingerprint, and sets nothing: the template A/B is `scripts/harness-bench ab` (below), and a real engine is refused in `templates` on `run` |
| `--cross-arm` | compare across arms on purpose (the A/B itself) |
| `--repeat N` | N passes over the tasks. Spread needs at least 2; use 3 for a real engine |
| `--set key=value` | a harness setting for this run, e.g. `code_repair_max_retries=2`. It is recorded in the config, and unknown keys are refused |
| `--scripted-faults` | faults added to every task on the scripted engine, e.g. `failing_test` |
| `--save-baseline NAME` | write `bench/harness/baselines/NAME.json` and mark the run in the database |

## What each number means

All numbers are read from BOSS's records, never from what the agent says.

| Metric | Better | Read from |
|---|---|---|
| `success_rate` | higher | runs where every success component holds / runs |
| `wall_s` | lower | the runner's clock, from `start_code_task` to the end of the lineage |
| `tokens_in` | lower | `llm_calls`: prompt + cache read + cache write tokens |
| `tokens_out` | lower | `llm_calls.completion_tokens` |
| `cache_share` | higher | cache read / `tokens_in` |
| `cost_usd` | lower | `llm_calls.cost_usd_micros` / 1e6 (list price, also on a subscription) |
| `model_calls` | lower | `llm_calls` rows for the lineage |
| `turns` | lower | the sum of `llm_calls.turns` (the engine's own count) |
| `repair_rounds` | lower | `quality_gates.evidence.repair_attempts` (the implement loop's retries) + `code_task.inrun_convergence_round` (warm review rounds) + `code_task.review_repair_round` (cold rounds) |
| `interventions` | lower | `decisions` asked in the project while the task ran, except the planned merge question (`code_task_runs.decision_id`, "Approve code change: …"), plus a run parked in `awaiting_gate_override` or `awaiting_plan_approval` |
| `test_iterations_to_green` | lower | test runs the build needed: 1 + `repair_rounds` (every fix round re-runs the tests); `tests_green` says whether they ended green. Unknown on the bare level, whose engine reports no rounds |
| `tests_added` | informational | test cases the change adds: `test(`/`it(` in JS, `def test_` in Python, on the diff's added lines in test files. Reported, never a verdict on its own |
| `seeded_bugs_caught` | higher | seeded bugs the branch's tests catch (below); `seeded_bugs_total` is how many there were |
| `mutation_score` | higher | mutants killed / mutants made on the change's own lines (below), as summed parts over the tasks |

### What the build's own tests are worth (BOSSAPP-1578)

`engine/boss_engine/harness_bench/quality.py` measures the branch's tests, on throwaway copies,
with the task's own `test_commands`. The held acceptance tests are never in those copies.

- **Seeded bugs** (`bench/harness/seeded_bugs/<task>.yaml`, held like the acceptance tests).
  Each bug is a set of exact edits on the task's **reference**: the fixture overlaid with the
  scripted solution's non-test files.
  - The branch's test files (the fixture's `test_paths`) are put on the reference. They must pass
    there; tests bound to their own implementation catch nothing measurable, and the result says so.
  - A bug is caught when those tests fail with it applied.
  - The briefs name the function the rule lives in, the way a dev lead does, so tests written
    against that interface carry over to the reference.
- **Mutation score**, where cheap (`quality.mutation: true`, at most `max_mutants`, default 12):
  - small operator swaps (`<`→`<=`, `===`→`!==`, `and`→`or`, a dropped `not`, …) on the lines
    the change added to its non-test `.js`/`.mjs`/`.py` files, never inside strings or comments;
  - picked evenly and deterministically;
  - each run against the change's own tests; a timeout counts as killed. A suite that fails with
    no mutant scores nothing.

`engine/tests/test_harness_bench_quality.py` proves the measures discriminate on every new task:
the scripted solution's tests catch every seeded bug, and the same implementation with only the
fixture's original tests catches none. `test_harness_bench_suite.py` proves every seeded bug is
real: the held tests fail with it applied.

Each result also keeps:

- `tool_calls` and transcript rows (from `agent_turns`);
- cost and tokens per stage, the engines, models and routes;
- the gate verdicts;
- the release gate's own end-of-build checks (`scripts/e2e_gate_agent.py: final_checks`);
- the fixture commit;
- the lineage.

**Success** is every one of these, and nothing less:

| Component | Holds when |
|---|---|
| `completed` | the lineage's last run ended `completed` |
| `pr_opened` | it opened a pull request |
| `verify_passed` | BOSS's own test run passed (`quality_gates.tests_passed`, and `written_tests_pass` did not fail) |
| `review_passed` | the review gate passed (`code_review_passed`) |
| `gates_passed` | the quality gate's status is `pass` |
| `no_checks_failing_pr` | no PR opened with its checks failing |
| `acceptance_passed` | the benchmark's own checks passed (next table) |

The **acceptance checks** run on a clean clone of the pull request's head:

- the branch carries a change, and the files the task must change did change (or must exist do
  exist);
- the task's own test commands pass;
- the **held tests** pass. These are `bench/harness/acceptance/<task>`, copied into
  `bench_acceptance/` over anything the branch put there. The agent never sees them.

A held test fails on the untouched fixture and passes on the scripted solution.
`engine/tests/test_harness_bench_suite.py` checks this for every task, so a run that changed
nothing cannot pass.

## How the guards decide

The rules live in the suite file: `noise`, `metrics` (the floors) and `guards`. They can be
overridden per engine under `engine_overrides`. A run records the rules it was judged by.

1. **Aggregate per pass.** Over the tasks both runs measured:
   - `success_rate` = passing runs / runs;
   - `cache_share` = cache read / input tokens;
   - every other metric is the sum over tasks.

   A pass that lacks a task is not a sample of the suite, so it is left out.
2. **Mean and spread.** With N passes, each metric has N samples: mean, sample stdev, min, max.
3. **Noise band.** `band = max(abs_floor, rel_floor × |baseline mean|, k_stdev × max(stdev_baseline, stdev_candidate))`.
   - A difference within the band is `same`.
   - Nothing is called better or worse on noise.
   - With one pass the stdevs are 0, so only the floors apply. Run `--repeat 3` for a real engine.
4. **Guards.** A guard fails when the candidate is worse by more than its limit AND by more than
   the band. The limits are:
   - `max_drop` / `max_rise`: an absolute worsening;
   - `max_rise_pct`: a percentage of the baseline mean. A baseline of 0 allows no rise beyond the band.
5. **Verdict.**
   - `worse` when any guard fails (exit 1).
   - `better` when at least one metric is better and none is worse.
   - Otherwise `same`. An unguarded metric that got worse is reported, and keeps the verdict
     from being `better`.

The suite's guards today:

| Guard | All engines | Scripted only |
|---|---|---|
| `success_rate` | must not drop | must not drop |
| `cost_usd` | +15% at most | +15% at most |
| `wall_s` | +25% at most | none: a CI runner against a laptop would guard the hardware |
| `interventions` | must not rise | must not rise |
| `model_calls` | | must not rise |
| `turns` | | must not rise |
| `repair_rounds` | | must not rise |
| `seeded_bugs_caught` | | must not drop |
| `mutation_score` | | must not drop |
| `test_iterations_to_green` | | must not rise |

The scripted guards on calls, turns and rounds are exact, because that engine is deterministic.

## The regression it caught

Measured on the laptop at 216ae9646, 2026-11-10. The same suite and baseline ran three times:

| Run | What changed | Verdict | Exit |
|---|---|---|---|
| A | `--scripted-faults failing_test`: every task's first implementation fails its tests | WORSE: model_calls 61→68, turns 61→68, repair_rounds 2→9 (guards failed); tokens_in +27% | 1 |
| B | `--set code_review_inrun_max_rounds=0` | SAME. Correct: `effective_review_rounds` reads 0 as 2, and a blocker always gets one warm round, so the setting changes nothing | 0 |
| C | nothing (a rerun) | SAME: wall time +13.5 s and tokens_in −7 are both inside their bands | 0 |

`engine/tests/test_harness_bench_e2e.py` repeats run A on one task in every P1 run.

## Adding or changing a task

1. **Fixture.** Put a fixture under `bench/harness/fixtures/<name>`. Keep it small, with no
   dependencies to install: the runner's acceptance step installs nothing.
2. **Pin it.** Write the fixture's `sha256` in the suite. Print it with:
   ```bash
   PYTHONPATH=engine python3 -c "from boss_engine.harness_bench.suite import tree_sha256; from pathlib import Path; print(tree_sha256(Path('bench/harness/fixtures/<name>')))"
   ```
3. **Held tests.** Write them under `bench/harness/acceptance/<task>`. They must fail on the
   fixture and pass on a correct change. Nothing held may live inside a fixture or be named in a
   brief; the suite refuses both.
4. **Scripted solution.** Write the overlay under `bench/harness/solutions/<task>`: the files of a
   correct change. Tests go under `test/` or `tests/`; the scripted engine writes them at
   `write_tests` and the rest at `implement`.
5. **Seeded bugs** (optional, `quality.seeded_bugs`). Each must change behaviour the held tests
   check, and the fixture's original tests must not already catch it.
6. **Version.** Bump `version`.
7. **Baseline.** Run `--save-baseline scripted` (and `--level bare --save-baseline scripted-bare`), and commit the new baseline with the change.
   `test_harness_bench_suite.py` fails while the committed baseline was made on another suite hash.

## The template A/B (BOSSAPP-1579, T16)

**The question:** do agent templates (the Agency templates and their SKILL.md playbooks) improve
quality, where, and on which models? `scripts/harness-bench ab` answers it on the suite's own
tasks, held acceptance tests and measures. The matrix is `bench/harness/templates_ab.yaml`. It is
not part of the suite's sha256, so editing it never invalidates a baseline.

### The arms

| Arm | Place | What changes from A |
|---|---|---|
| A | baseline | nothing: BOSS's default builder, no template text |
| B | run time | the template's persona prose: the YAML system prompt, the playbook's intro, identity, voice and memory sections |
| C | run time | the procedural parts: the job, rules, output contract, and the playbook's rules, deliverables, workflow and success-metric sections, plus the names of the template's skills and MCP tools |
| DB | run time | B's token budget spent on project context: the KG extractor's code graph of the fixture (`knowledge.code_index.extract`), its conventions, past review findings, then the source of the files the brief points at |
| DC | run time | the same, at C's token budget |
| S | design time | build-agent staffing only: T4's pick (word shortlist, then one model judgment) chooses the build template, and the build runs as the shipped role it was written for. No template text, nothing installed |

- **One baseline.** The A/B installs nothing on the bench project for any arm: no template, no
  playbook guide skill, no MCP grant. A, B, C, DB and DC run as BOSS's default builder. S alone
  runs as the role it staffed, because who builds is what S changes. No arm's or task's text can
  reach another's prompts through the project.
- **Which template.** B, C and S take their templates from THE PICK T4 SHIPS
  (`step_staffing.judge_pools`, the code a run's start uses): per seat (build, review) a word
  shortlist of the best 8 templates plus the plain role agent, then ONE model judgment over both
  seats (`step_staffing.ask_model`, through BOSS's own routing on a project of the bench's
  `boss_test*` database), validated against each seat's shortlist, with separation of duties,
  falling back to the plain role agent (`weak`). A plain pick means no template: S then runs as
  the default builder and B/C carry no text for that seat. The plan prints, per task and seat,
  the shortlist, the pick and the model's reason. With no judgment (no model, no answer) the
  task's B, C, DB, DC and S say so and the run refuses: it never falls back to the words' top
  pick. The arm's record says which sections went in and which were left out (mission
  statements, capability claims and governance boilerplate are in no arm).
- **The judgment is asked once per task and kept** (`--staffing-cache`, default
  `~/.cache/boss-harness-bench/staffing-judgments.json`, keyed as step_staffing keys its own:
  prompt, stack, shortlists). The estimate makes the call; the dry run and the real run reuse the
  pick. The dry run never asks a model: without a kept judgment it uses a labelled scripted
  stand-in (the first shortlisted template), which is never kept.
- **The one seam.** A run-time arm's text goes into the build's shared task-context block
  (`governed_code_task_service._render_ctx_block`), which every stage sends. It is also added to
  the acceptance check (`acceptance_gate.acceptance_prompt`), the one stage that does not send
  that block. It is fenced the same way for every arm (`=== AGENT GUIDANCE ===`) and never says
  it is a benchmark. Only the bench sets it (`arms.injecting`); unset, both prompts are byte for
  byte what they were.
- **Coverage is checked.** The table prints, per stage, how many calls carried the text, from
  the input tokens each stage sent against A's. On the scripted engine this is exact. An implement
  repair round and the UI quality pass resume the implementer's session, which already holds the
  text; the table says so. For S it checks the reverse: every stage sends exactly A's prompt.
  That check is judged on the scripted engine only, whose token counts are exact; a real run
  reports it as not checked.
- **What S carries beyond A.** Since BOSSAPP-1585 a build carries the setup of the agent it
  runs as through one composition, `agent_instructions.for_build`: its boundaries (must /
  must not) and its operator-written work instructions, never its persona or mission, and never
  the role's memory pack (`pe_memory`). A runs as no agent and carries none; S runs as the
  staffed shipped role and carries that role's boundaries, as the product would. So S measures
  "who builds, as BOSS would run that agent", and its "sends A's prompts" line reports the
  boundaries as a difference. A test fails if a build starts calling `pe_memory`.

### Measures and the decision

Each (model, arm) is one harness-bench run stored like any other. Each build is a normal task
run measured on these:

- the hidden-acceptance pass rate;
- review findings, true and false where the task has a key (`review_keys`). These counts are
  approximate: a key entry is matched by words, not proven present in that build's diff;
- prompt and completion tokens;
- cost and wall time;
- the suite's other measures.

The decision table has one row per place (design time, run time) and model:

- **A gain** is the arm's hidden-acceptance pass rate minus A's, in points. It counts only
  strictly beyond `max(abs_floor_pp, 100 / tasks, k_stdev x the larger per-pass stdev)`. The
  `100 / tasks` term is in code: one task flipping is never a gain.
- **The one cost rule.** A gain is worth it when the added cost per build is at most
  `max_usd_per_pp` per point gained, or, where no price is known, the added input tokens are at
  most `max_tokens_per_pp` per point. The suite's cost and wall-time guards are not applied a
  second time. Only the success rate getting worse beyond noise vetoes an arm.
- **Run time:** keep the better of B and C when it is worth it, unless its token-matched context
  arm (DB for B, DC for C) beats it beyond the noise; then the row says "use project context
  instead". A context arm worth it on its own also says that. Otherwise the row says drop.
- **Design time:** keep S when it is worth it; otherwise drop. The design panel's seats (T8) are
  not measured, and the table says so.
- **What is not covered** is printed under the table: C's skills and MCP tools are named, not
  granted; S measures no panel seats.
- **The text each arm sent** is printed per task, in tokens; a context arm shows its budget too,
  because a small fixture can run out of project first (`ui-merge-duplicates`: DC sends 1,962 of
  2,558).
- **Fewer than 5 passes never says keep.** It says "provisional keep → re-run at N>=5".

### Running it

```bash
scripts/harness-bench ab --estimate --budget-usd <usd>   # spend per model and arm; builds nothing
scripts/harness-bench ab --dry-run                        # every lane on the scripted engine, $0
scripts/harness-bench ab --approve-spend <key> --budget-usd <usd> --allow-unisolated   # real
```

- **`--estimate`** multiplies, for every cell:
  - each lane's per-build token profile (`per_build` in the matrix);
  - plus the arm's measured text, re-sent on every turn;
  - by BOSS's own price table (`openai_adapter.price_for_model`). Cache reads cost 0.1x the input
    rate and cache writes 1.25x.
  plus the staffing judgment: one model call per task, made (or read from the kept picks) by the
  estimate itself, which therefore needs a `boss_test*` database the first time. It ends with a
  **spend key** naming exactly that plan: its cells, the sha256 of every arm's text, every task's
  picks and the budget.
- **A real run** is refused unless `--approve-spend` matches the key and `--budget-usd` is the
  one estimated: the operator approves the spend, and a changed plan, text or budget has a new
  key. The refusal never prints the key, only "run --estimate to see the cost and key", so an
  agent cannot copy it from an error and approve its own spend. It also needs the credential of every lane (the claude CLI's sign-in,
  `OPENROUTER_API_KEY`) and `--allow-unisolated` on a laptop.
- **`--dry-run`** runs the whole matrix through the real pipeline on the scripted engine, on a
  `boss_test*` database. It plays a reviewer BLOCKER on `svc-double-booking`, so the findings
  plumbing is exercised. That finding is about nothing real, so it must score false.
- `--arms`, `--models`, `--tasks` and `--repeat` narrow the matrix.
- The reports (one per model and arm) and `templates-ab.json` (the decision table and every
  arm's plan) go to `--out`.

### The first real run

The first run is the suite's fix on each realistic project (`ui-merge-duplicates`,
`svc-double-booking`, `be-redelivery`) × 6 arms × 3 models (the configured Claude engine,
DeepSeek and Qwen through OpenRouter) × **N = 3** = 162 builds.

- N = 3 is the smallest repeat with a real spread.
- On 3 tasks, one task flipping moves the pass rate 33 points and never counts as a gain, so
  this run screens for large effects only.
- Anything it finds is a provisional keep, re-run at N ≥ 5.

| Model | A | B | C | DB | DC | S | Total |
|---|---|---|---|---|---|---|---|
| claude (claude-opus-5-5 prices) | $28.26 | $29.91 | $32.91 | $29.86 | $32.54 | $28.26 | $181.74 |
| deepseek (deepseek-chat) | $3.99 | $4.28 | $4.81 | $4.27 | $4.75 | $3.99 | $26.09 |
| qwen (qwen-2.5-coder-32b) | $12.43 | $13.41 | $15.18 | $13.38 | $14.96 | $12.43 | $81.79 |
| **Total** | | | | | | | **$289.62**, about 50 hours of builds |

The profiles behind it:

- **Claude:** 2.0M input tokens per build (80% read from cache, 10% written to it), 35k output
  and 150 turns. That is about $3.1 per build, inside the $2–4 measured for these tasks.
- **The open-model lanes:** 1.5M input tokens, no prompt cache and 120 turns. With no cache, the
  estimate counts too much rather than too little.
- **Template text:** at most 3,000 tokens per arm, re-sent on every turn.

### Limits

- **Design time is build-agent staffing only.** On the code-task level, S changes who the build
  runs as. A code task holds no design meeting, so the design panel's seats (T8) are not
  measured: that needs a workflow-level run, which the bench does not have yet.
- **C names its skills and MCP tools; it does not grant them.** Installing them would put the
  template's whole playbook on a shared role and into other arms' prompts.
- **The staffing pool is the catalogue.** The shortlist is drawn from every template written
  for the kin's role keys, not a project's hired agents; the judgment then picks among them as it
  would on a run. A pick is one model's judgment, made once and kept: repeats measure the builds,
  not the pick's variance.
- **Review keys are a first cut.** True and false counts are approximate.
- **Token counts across engines.** Compare the open-model lanes on `cost_usd`, as above.

## Limits today

- **Where it runs.** It runs in the runner's process, like the engines gate. On a laptop the
  sandbox is not isolated. A container mode, the worker image next to a throwaway Postgres as in
  `scripts/e2e-gate.sh`, is a follow-up.
- **Timeouts.** The per-task time limit (`defaults.timeout_s`) cancels the build at its next stage
  boundary through `cancel_run`. A stage that never returns is not interrupted.
- **Token counts across engines.** `tokens_in` adds prompt, cache read and cache write tokens.
  That is right for Claude, whose prompt tokens exclude the cache. For an engine whose prompt
  tokens already include cached ones, it double-counts the cached part. Compare such engines on
  `cost_usd`, not on `tokens_in`.
- **The score has no screen yet.** It is in the API and the CLI only; the console row is a
  follow-up.
- **The scripted baseline's wall time** is reported but not guarded.
