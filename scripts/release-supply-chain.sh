#!/usr/bin/env bash
# Release supply-chain integrity CLI wrapper for BOSS (BOSSAPP-1533).
#
# Subcommands:
#   ./scripts/release-supply-chain.sh sbom --out ./release-out --checksums
#   ./scripts/release-supply-chain.sh checksums --verify --manifest ./release-out/SHA256SUMS
#   ./scripts/release-supply-chain.sh sign --out ./release-out --method ed25519 file1 file2
#   ./scripts/release-supply-chain.sh verify --bundle-dir ./release-out --method ed25519 --public-key key.pub.pem
#   ./scripts/release-supply-chain.sh audit-ci docs/maintainers/ci/release-supply-chain.workflow.yaml
#   ./scripts/release-supply-chain.sh audit-images Dockerfile.community
#   ./scripts/release-supply-chain.sh audit-deps-sast --json report.json --markdown summary.md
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
  echo "release-supply-chain: python3 not found (set PYTHON_BIN or activate a Python 3.11+ venv)" >&2
  exit 2
fi

export PYTHONPATH="${ROOT}${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" "$ROOT/scripts/release_supply_chain.py" "$@"
