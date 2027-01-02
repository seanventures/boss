#!/usr/bin/env bash
# The performance budget tier (tests/e2e/perf_budget/run.py; scripts/e2e-gate.sh perf_budget): on
# a disposable stack (the e2e harness's: real API, worker and console from `next build`, the
# scripted engine and model, no spend, no outside network) seeded with a realistic dataset, the key
# console pages' time to interactive and the p95 of the read APIs they call, once idle and once
# while a repository index and two scripted builds run, against tests/e2e/perf_budget/budgets.yaml.
# Prints a table of the slowest items and the database's slowest statements; exit 1 on any item
# over budget. Torn down afterwards.
#
#   scripts/perf-budget.sh                        BOSS under test = this checkout
#   scripts/perf-budget.sh --boss-root DIR        BOSS under test = another checkout; the checks
#                                                 and budgets are always this checkout's
#   scripts/perf-budget.sh --stack latest         against the stack `scripts/e2e.sh up` left up
#   scripts/perf-budget.sh --report FILE          every item and check as JSON
#
# Heavy (next build, Chromium, a ~1M-edge seed): it runs in CI (core-smoke.yml perf-budget) and in
# the cloud gate (scripts/ci/cloud_gate.sh), not on a shared laptop.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON_BIN:-python3}"
[[ -x "$ROOT/.venv/bin/python" && -z "${PYTHON_BIN:-}" ]] && PYTHON="$ROOT/.venv/bin/python"

BOSS_ROOT="$ROOT"
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --boss-root) BOSS_ROOT="$(cd "${2:?--boss-root needs a directory}" && pwd)"; shift 2 ;;
    --enterprise-env) shift 2 ;;   # the cloud gate passes it to every tier; this stack runs on the host
    *) args+=("$1"); shift ;;
  esac
done
[ -f "$BOSS_ROOT/engine/boss_engine/__init__.py" ] || {
  echo "perf-budget: $BOSS_ROOT is not a BOSS checkout" >&2; exit 2; }
stack_latest=0
for a in ${args[@]+"${args[@]}"}; do [ "$a" = latest ] && stack_latest=1; done
if [ "$stack_latest" = 0 ]; then
  # The console is built from the checkout under test with its own node_modules (core-smoke.sh
  # says why: Turbopack refuses a node_modules symlinked from another checkout).
  command -v pnpm >/dev/null || { echo "perf-budget: pnpm is needed to build the console" >&2; exit 2; }
  (cd "$BOSS_ROOT" && { pnpm install --frozen-lockfile --offline >/dev/null 2>&1 ||
                        pnpm install --frozen-lockfile --prefer-offline >/dev/null; }) ||
    { echo "perf-budget: pnpm install failed in $BOSS_ROOT" >&2; exit 2; }
  free_gb=$(df -Pk "$BOSS_ROOT" | awk 'NR==2 {print int($4/1048576)}')
  if [ "${free_gb:-0}" -lt 5 ]; then echo "perf-budget: only ${free_gb} GB free; need 5 GB" >&2; exit 2; fi
fi
cd "$ROOT"
BOSS_E2E_BOSS_ROOT="$BOSS_ROOT" PYTHONPATH="$ROOT:$ROOT/engine" \
  exec "$PYTHON" tests/e2e/perf_budget/run.py ${args[@]+"${args[@]}"}
