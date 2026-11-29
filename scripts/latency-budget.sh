#!/usr/bin/env bash
# The workflow engine's latency budget before a release (BOSSAPP-1511): a synthetic no-op workflow
# set (10 sequential steps, a 16-way fan-out and join, an Approval gate decided programmatically,
# a timer, a child run, a hook resumed by a signed delivery) run end to end on a SCRATCH database,
# no model and no outside work. It prints p50/p95/p99 per boundary and exits 1 when any is over
# its threshold.
#
#   BOSS_LATENCY_BUDGET_DATABASE_URL=postgresql+psycopg://boss:…@127.0.0.1:55700/boss_test_latency \
#     ~/boss-ops/heavy.sh scripts/latency-budget.sh [--report latency.json] [--rounds 5]
#
# The database must be test-named (boss_test_*); the suite's own guard refuses the install's.
# Runs in about a minute. `--mode tick` measures the legacy 20 s worker tick instead (report only).
#
# `--throughput` runs the throughput budget instead (engine/tests/test_workflow_throughput_budget.py,
# about 6 minutes): workflows/hour on a rising start rate, light agent steps/hour and scripted-engine
# builds/hour, with CPU, memory and Postgres load. `--report` names its JSON; it fails only when
# BOSS_THROUGHPUT_MIN_WORKFLOWS_PER_HOUR is set and not met.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
url="${BOSS_LATENCY_BUDGET_DATABASE_URL:-${BOSS_TEST_DATABASE_URL:-}}"
[ -n "$url" ] || { echo "set BOSS_LATENCY_BUDGET_DATABASE_URL (or BOSS_TEST_DATABASE_URL) to a scratch boss_test_* database" >&2; exit 2; }
case "${url##*/}" in boss_test_*) ;; *) echo "refused: the database must be named boss_test_*" >&2; exit 2 ;; esac
report="" rounds="" mode="event" suite="engine/tests/test_workflow_latency_budget.py"
while [ $# -gt 0 ]; do
  case "$1" in
    --report) report="$2"; shift 2 ;;
    --rounds) rounds="$2"; shift 2 ;;
    --mode) mode="$2"; shift 2 ;;
    --throughput) suite="engine/tests/test_workflow_throughput_budget.py"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
# THE THRESHOLDS (ms). The targets of epic BOSSAPP-1507; a regression past any of them fails the
# release. Raise one only on purpose, in the release notes, never to make a run pass.
thresholds='{
  "run_start.p50": 500,
  "step_boundary.p50": 250, "step_boundary.p99": 1000,
  "decision_resume.p50": 500, "decision_resume.p99": 1000,
  "timer_late.p50": 500,
  "child_resume.p50": 500,
  "hook_resume.p50": 500,
  "fanout_last.p50": 2000
}'
# THE THROUGHPUT FLOOR (workflows/hour sustained on the event path): half the laptop's measured
# 3,600 (docs/benchmarks/WORKFLOW_BENCHMARK.md), so a regression that halves it fails the release.
if [ "$suite" = "engine/tests/test_workflow_throughput_budget.py" ] && [ "$mode" = "event" ]; then
  export BOSS_THROUGHPUT_MIN_WORKFLOWS_PER_HOUR="${BOSS_THROUGHPUT_MIN_WORKFLOWS_PER_HOUR:-1800}"
fi
cd "$here"
exec env PYTHONPATH="$here:$here/engine" DATABASE_URL="$url" BOSS_TEST_DATABASE_URL="$url" \
  BOSS_LATENCY_MODE="$mode" BOSS_LATENCY_THRESHOLDS="${BOSS_LATENCY_THRESHOLDS:-$thresholds}" \
  ${rounds:+BOSS_LATENCY_ROUNDS="$rounds"} ${report:+BOSS_LATENCY_REPORT="$report"} \
  ${report:+BOSS_THROUGHPUT_REPORT="$report"} \
  python3 -m pytest "$suite" -q -s -p no:cacheprovider
