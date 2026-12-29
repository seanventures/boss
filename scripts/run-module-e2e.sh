#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PROFILE="m6"
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)
      PROFILE="${2:?missing value for --profile}"
      shift 2
      ;;
    --profile=*)
      PROFILE="${1#*=}"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: scripts/run-module-e2e.sh [--profile m6|m2|m3|m4|m5|m7] [extra pytest args...]

Profiles:
  m6  Baseline-ready opaque-box Tier 1-4 E2E suite (0 skips / 0 xfails enforced)
  m2  m6 + Agent Framework M2 acceptance deltas
  m3  m6 + MetaTron CLI M3 acceptance deltas
  m4  m6 + P1 Hardening M4 acceptance deltas
  m5  m6 + P1 Features M5 acceptance deltas
  m7  Full combined suite (m6 + m2 + m3 + m4 + m5)
EOF
      exit 0
      ;;
    --)
      shift
      EXTRA_ARGS+=("$@")
      break
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

PYTHON_BIN="python3"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT/.venv/bin/python"
fi

# The test Postgres: BOSS_TEST_PG_URL when given (CI's service container), else the credentials of
# the boss-community-db-test-1 container itself, read the way scripts/test-tier.sh reads them. A
# guessed default password made every test error with "Could not create private schema".
if [[ -z "${BOSS_TEST_PG_URL:-}" ]]; then
  DBC="${BOSS_TEST_DB_CONTAINER:-boss-community-db-test-1}"
  PGU=$(docker exec "$DBC" printenv POSTGRES_USER 2>/dev/null) || {
    echo "no $DBC container: start the test Postgres with \`boss dev up\` (or set BOSS_TEST_PG_URL)" >&2; exit 2; }
  PGP=$(docker exec "$DBC" printenv POSTGRES_PASSWORD)
  PORT=$(docker port "$DBC" 5432 | head -1 | awk -F: '{print $NF}')
  PW=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$PGP")
  export BOSS_TEST_PG_URL="postgresql://${PGU}:${PW}@127.0.0.1:${PORT}"
  unset PGP PW
fi
# ITS OWN DATABASE, boss_test_module (created when missing). Advisory locks are database-wide,
# not per schema: on the shared boss_test a gate running beside this suite held the owner-claim
# lock and the claim timed out (statement timeout on pg_advisory_xact_lock).
MODULE_DB="${BOSS_MODULE_TEST_DB:-boss_test_module}"
case "$MODULE_DB" in boss_test*) ;; *) echo "BOSS_MODULE_TEST_DB must start with boss_test" >&2; exit 2 ;; esac
BOSS_TEST_PG_URL="$("$PYTHON_BIN" - "$MODULE_DB" <<'PY'
import os, sys, urllib.parse
import psycopg
u = urllib.parse.urlsplit(os.environ["BOSS_TEST_PG_URL"])
name = sys.argv[1]
with psycopg.connect(f"{u.scheme}://{u.netloc}/postgres", autocommit=True) as c:
    if not c.execute("select 1 from pg_database where datname = %s", (name,)).fetchone():
        c.execute(f'CREATE DATABASE "{name}"')
print(urllib.parse.urlunsplit(u._replace(path="/" + name)))
PY
)" || { echo "cannot reach the test Postgres or create $MODULE_DB" >&2; exit 2; }
export BOSS_TEST_PG_URL
export COREPACK_ENABLE_DOWNLOAD_PROMPT=0
export PYTHONPATH="$ROOT:$ROOT/engine:$ROOT/apps/worker${PYTHONPATH:+:$PYTHONPATH}"

BASE_FILES=(
  "tests/e2e/module_suite/test_mt_baseline_t1_t2.py"
  "tests/e2e/module_suite/test_af_baseline_t1_t2.py"
  "tests/e2e/module_suite/test_p1_baseline_t1_t2.py"
  "tests/e2e/module_suite/test_cross_module_t3_t4.py"
)

TARGET_FILES=("${BASE_FILES[@]}")
case "$PROFILE" in
  m6) ;;
  m2) TARGET_FILES+=("tests/e2e/module_suite/deltas/test_m2_af_acceptance.py") ;;
  m3) TARGET_FILES+=("tests/e2e/module_suite/deltas/test_m3_metatron_acceptance.py") ;;
  m4) TARGET_FILES+=("tests/e2e/module_suite/deltas/test_m4_p1_hardening_acceptance.py") ;;
  m5) TARGET_FILES+=("tests/e2e/module_suite/deltas/test_m5_p1_features_acceptance.py") ;;
  m7)
    TARGET_FILES+=(
      "tests/e2e/module_suite/deltas/test_m2_af_acceptance.py"
      "tests/e2e/module_suite/deltas/test_m3_metatron_acceptance.py"
      "tests/e2e/module_suite/deltas/test_m4_p1_hardening_acceptance.py"
      "tests/e2e/module_suite/deltas/test_m5_p1_features_acceptance.py"
    )
    ;;
  *)
    echo "Unknown profile: $PROFILE (expected m6|m2|m3|m4|m5|m7)" >&2
    exit 2
    ;;
esac

set +e
OUTPUT="$("$PYTHON_BIN" -m pytest \
  --strict-markers \
  -p no:cacheprovider \
  -q \
  --tb=short \
  "${TARGET_FILES[@]}" \
  ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} \
  2>&1)"
PYTEST_RC=$?
set -e

printf '%s\n' "$OUTPUT"

if [[ $PYTEST_RC -ne 0 ]]; then
  echo "[run-module-e2e] pytest failed with exit code $PYTEST_RC for profile $PROFILE" >&2
  exit "$PYTEST_RC"
fi

if [[ "$PROFILE" == "m6" ]]; then
  if printf '%s\n' "$OUTPUT" | grep -E '[0-9]+ (skipped|xfailed|xpassed)' >/dev/null 2>&1; then
    echo "[run-module-e2e] REFUSED: profile $PROFILE had skipped/xfailed tests (zero-skip invariant violated)" >&2
    exit 2
  fi
  echo "[run-module-e2e] PASS profile=$PROFILE (0 failed, 0 skipped, 0 xfailed)"
else
  echo "[run-module-e2e] PASS profile=$PROFILE (0 failed)"
fi
