#!/usr/bin/env bash
# The core use cases smoke check (tests/e2e/core/smoke.py): schema, workflows from a template and
# from scratch (start, step by step, approval, retry, cancel), a build to its PR, API statements
# per page and the latency budget, and every main console page in a headless browser — on a
# disposable stack (the e2e harness's: real API, worker and console, the scripted model, no
# spend, no outside network), torn down afterwards. One PASS/FAIL line per check; exit 1 on any.
#
#   scripts/core-smoke.sh                        BOSS under test = this checkout
#   scripts/core-smoke.sh --boss-root DIR        BOSS under test = another checkout (an older
#                                                commit, a PR merged onto main); the checks are
#                                                always this checkout's
#   scripts/core-smoke.sh --api-only             no console: skips `next build` and the browser
#   scripts/core-smoke.sh --stack latest         against the stack `scripts/e2e.sh up` left up
#   scripts/core-smoke.sh --known <check>        report a check expected to fail as KNOWN-FAIL
#                                                (also BOSS_CORE_SMOKE_KNOWN=a,b); never relaxed
#
# On the shared laptop wrap it: ~/boss-ops/heavy.sh scripts/core-smoke.sh …
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON_BIN:-python3}"
[[ -x "$ROOT/.venv/bin/python" && -z "${PYTHON_BIN:-}" ]] && PYTHON="$ROOT/.venv/bin/python"

BOSS_ROOT="$ROOT"
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --boss-root) BOSS_ROOT="$(cd "${2:?--boss-root needs a directory}" && pwd)"; shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
[ -f "$BOSS_ROOT/engine/boss_engine/__init__.py" ] || {
  echo "core-smoke: $BOSS_ROOT is not a BOSS checkout" >&2; exit 2; }
api_only=0
for a in ${args[@]+"${args[@]}"}; do [ "$a" = --api-only ] && api_only=1; done
if [ "$api_only" = 0 ]; then
  # The console is built from the checkout under test, with its own node_modules: Turbopack
  # refuses a node_modules symlinked from another checkout ("the symlink target leaves the
  # filesystem root"). pnpm links them from its store in seconds when the lockfile's packages
  # are already there, and fetches only what is missing — every run, so a lockfile the change
  # under test moved (a new Next) is what gets built.
  command -v pnpm >/dev/null || { echo "core-smoke: pnpm is needed to build the console (or pass --api-only)" >&2; exit 2; }
  (cd "$BOSS_ROOT" && { pnpm install --frozen-lockfile --offline >/dev/null 2>&1 ||
                        pnpm install --frozen-lockfile --prefer-offline >/dev/null; }) ||
    { echo "core-smoke: pnpm install failed in $BOSS_ROOT" >&2; exit 2; }
  free_gb=$(df -Pk "$BOSS_ROOT" | awk 'NR==2 {print int($4/1048576)}')
  if [ "${free_gb:-0}" -lt 5 ]; then echo "core-smoke: only ${free_gb} GB free; need 5 GB" >&2; exit 2; fi
fi
cd "$ROOT"
BOSS_E2E_BOSS_ROOT="$BOSS_ROOT" PYTHONPATH="$ROOT:$ROOT/engine" \
  exec "$PYTHON" tests/e2e/core/smoke.py ${args[@]+"${args[@]}"}
