"""THE HARNESS BENCHMARK (BOSSAPP-959, phase 0 of the harness kernel epic BOSSAPP-958).

One fixed suite of tasks (bench/harness/suite.yaml), run through BOSS's REAL governed build
pipeline on one engine, measured from BOSS's own records (llm_calls, agent_turns, code_task_runs,
quality_gates, events, decisions) and from acceptance checks the benchmark runs itself, stored
(harness_bench_runs / harness_bench_results and a JSON report), and compared with a named
baseline under stated noise and guard rules. Every later harness change is accepted or rejected
by this comparison, so nothing here takes an agent's word for anything.

    suite.py    load, validate and fingerprint the suite (fixtures pinned by sha256)
    metrics.py  what one task run measured, read from the database
    compare.py  baseline vs candidate: means, spread, noise bands, guards, verdict
    store.py    the two tables, the JSON report, baselines, and the harness score per engine
    bare.py     the bare level (BOSSAPP-977): the plain-coding-agent baseline, in dollars
    quality.py  what the build's own tests are worth (BOSSAPP-1578): tests added, seeded bugs
                caught, mutation score
    arms.py     the template A/B's arms (BOSSAPP-1579): persona, procedure, project context,
                staffing; the one run-time seam their text reaches every model call through
    matrix.py   the A/B matrix: fixture x arm x model x repeat, its spend estimate, and the
                per-place, per-model keep / drop / use-project-context decision table

The runner (it needs the e2e harness's local GitHub) is scripts/harness_bench.py, entered as
`scripts/harness-bench`. docs/architecture/HARNESS_BENCHMARK.md explains how to use it.
"""
from __future__ import annotations

LEVELS = ("delegate", "bare")
"""Scaffold levels a run can be measured at. `delegate` hands the engine the work through BOSS's
governed pipeline and verifies it. `bare` (BOSSAPP-977) hands the task brief to the engine's OWN
loop — no pipeline at all — and is the plain-coding-agent baseline BOSS must beat on time, tokens
and quality. Phase 3 adds `guided` and `stepwise` (docs/architecture/HARNESS_BENCHMARK.md)."""

ARMS = ("core", "templates")
"""The arm a run is measured in (`--arm`, BOSSAPP-1578): `core` runs BOSS's own agents, as every
run before arms did; `templates` is the agent-templates arm the A/B of BOSSAPP-1579 (T16) runs.
On `run` the arm is a label only: it is part of the run's config and fingerprint, and two runs
in different arms are compared only with --cross-arm. The template A/B itself (T16) is
`scripts/harness-bench ab`: arms.py says what each of its arms (A, B, C, D, S) puts in front of
the model, matrix.py runs the matrix, estimates its spend and makes the decision table."""

REPORT_SCHEMA = "boss-harness-bench/1"
