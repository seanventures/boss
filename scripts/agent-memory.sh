#!/usr/bin/env bash
# What one thinking agent costs the worker (BOSSAPP-1512): scripts/agent_memory.py in a throwaway
# container of the installed WORKER image (Linux, glibc, its CLIs), this checkout mounted
# read-only, against a SCRATCH test database it writes agent runs into.
#
#   BOSS_AGENT_MEMORY_DATABASE_URL=postgresql+psycopg://boss:…@host.docker.internal:55700/boss_test_agentmem \
#     ~/boss-ops/heavy.sh scripts/agent-memory.sh [--n 1,4,16] [--think 3]
#
# The database must be test-named (boss_test_*); the script refuses anything else.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
url="${BOSS_AGENT_MEMORY_DATABASE_URL:?set BOSS_AGENT_MEMORY_DATABASE_URL to a scratch boss_test_* database}"
image="${BOSS_AGENT_MEMORY_IMAGE:-boss-community-worker:boss-community}"
exec docker run --rm --memory "${BOSS_AGENT_MEMORY_LIMIT:-3g}" --entrypoint python3 \
  -v "$here":/src:ro -w /src \
  -e PYTHONPATH=/src:/src/engine -e DATABASE_URL="$url" -e BOSS_ARTIFACTS_DIR=/tmp/artifacts \
  -e MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}" -e BOSS_DB_MAX_OVERFLOW=40 \
  "$image" scripts/agent_memory.py "$@"
