#!/bin/bash
# Event written -> visible in the console, p95, and the requests each live page makes while idle
# (BOSSAPP-1510), on a PRIVATE dev stack: an API on :18611 against a test-named database, this
# checkout's console on :3611 and, with BASE, another checkout's (e.g. origin/main) on :3612.
#
#   DATABASE_URL=postgresql+psycopg://…/boss_test_<name> [BASE=/path/to/base/worktree] \
#     [SAMPLES=30] [IDLE=60] scripts/live-stream-latency.sh
#
# A headless browser of its own (scripts/live_stream_latency.py): no install, no operator
# session. Results land in $LIVE_PROOF_DIR (default ./live-proof) as result-<label>.json.
# Everything started here is stopped here; next dev's rewrites of tsconfig are undone.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
: "${DATABASE_URL:?set DATABASE_URL to a boss_test_* database}"
case "$DATABASE_URL" in *boss_test_*) ;; *) echo "refusing: not a test database" >&2; exit 2 ;; esac
export LIVE_PROOF_DIR="${LIVE_PROOF_DIR:-$PWD/live-proof}"; mkdir -p "$LIVE_PROOF_DIR"
export PYTHONPATH="$ROOT:$ROOT/engine:$ROOT/apps/api"
export BOSS_EDITION=community BOSS_AUTHZ_MODE=shadow BOSS_ARTIFACTS_DIR="$LIVE_PROOF_DIR/artifacts"
P="$LIVE_PROOF_DIR"
pids=()
cleanup() {
  for p in "${pids[@]}"; do kill "$p" 2>/dev/null; pkill -P "$p" 2>/dev/null; done
  pkill -f "next dev --webpack -p 361" 2>/dev/null
  for w in "$ROOT" ${BASE:-}; do
    git -C "$w" checkout -q -- apps/web/tsconfig.json apps/web/next-env.d.ts; rm -f "$w/apps/web/AGENTS.md"
  done
}
trap cleanup EXIT
cd "$P"   # no .env here: the API reads only what this script sets (auth off EXPLICITLY: a loopback bench)
python3 -c "from boss_engine.db import ensure_schema, get_engine; ensure_schema(get_engine())" || exit 1
SEED_ONLY=1 python3 "$ROOT/scripts/live_stream_latency.py" x after || exit 1
[ -n "${BASE:-}" ] && { SEED_ONLY=1 python3 "$ROOT/scripts/live_stream_latency.py" x before || exit 1; }
BOSS_REQUIRE_API_AUTH=false python3 -m uvicorn apps.api.app.main:app --host 127.0.0.1 --port 18611 --log-level warning > "$P/api.log" 2>&1 &
pids+=($!)
for i in $(seq 1 120); do curl -sf http://127.0.0.1:18611/health >/dev/null && break; sleep 1; done
start_web() {  # checkout port log
  for attempt in 1 2; do   # next dev stops once to print an upgrade notice, then runs
    (cd "$1/apps/web" && BOSS_API_URL=http://127.0.0.1:18611 BOSS_CONSOLE_AUTH=network \
       NEXT_TELEMETRY_DISABLED=1 npx next dev --webpack -p "$2" >> "$3" 2>&1) &
    pids+=($!)
    for i in $(seq 1 240); do curl -s -o /dev/null "http://localhost:$2/" && break; sleep 1; done
    sleep 2
    curl -s -o /dev/null "http://localhost:$2/" && return 0
  done
  return 1
}
start_web "$ROOT" 3611 "$P/web-after.log" && \
  python3 "$ROOT/scripts/live_stream_latency.py" http://localhost:3611 after \
    --samples "${SAMPLES:-20}" --idle "${IDLE:-60}"
pkill -f "next dev --webpack -p 3611"; sleep 3
if [ -n "${BASE:-}" ]; then
  start_web "$BASE" 3612 "$P/web-before.log" && \
    python3 "$ROOT/scripts/live_stream_latency.py" http://localhost:3612 before \
      --samples "${SAMPLES:-20}" --idle "${IDLE:-60}"
fi
