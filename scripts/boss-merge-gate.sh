#!/usr/bin/env bash
# Reproducible in-repo CI merge gate wrapper (`boss/merge-gate`, BOSSAPP-1547).
#
# Examples:
#   ./scripts/boss-merge-gate.sh
#   ./scripts/boss-merge-gate.sh --only markers,schema-x2,py3.11
#   ./scripts/boss-merge-gate.sh --database-url "$DATABASE_URL" --json report.json --markdown summary.md
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ -n "${PYTHON_BIN:-}" ]; then
  PY="$PYTHON_BIN"
elif [ -n "${VIRTUAL_ENV:-}" ] && [ -x "${VIRTUAL_ENV}/bin/python" ]; then
  PY="${VIRTUAL_ENV}/bin/python"
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
  PY="$(command -v python)"
else
  echo "boss-merge-gate: python3 not found (set PYTHON_BIN or activate a Python 3.11+ venv)" >&2
  exit 2
fi

exec "$PY" "$ROOT/scripts/boss_merge_gate.py" "$@"
