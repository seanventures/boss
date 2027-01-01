#!/bin/sh
# Start the claims desk on $PORT (the app runtime contract): one process serves the API, the
# portal's claim-status API and the screens. With DATABASE_URL it migrates and seeds first
# (idempotent); without one it runs on an in-memory store seeded the same way.
set -eu
cd "$(dirname "$0")"
# The app imports the BOSS engine's public pack interfaces (boss_engine.packs and
# boss_engine.connectors.packs). Inside the BOSS repository they sit three levels up.
ENGINE="${BOSS_ENGINE_PATH:-$(cd ../../.. && pwd)/engine}"
export PYTHONPATH="$PWD:$ENGINE${PYTHONPATH:+:$PYTHONPATH}"
export CLAIMS_SANDBOX="${CLAIMS_SANDBOX:-1}"
export CLAIMS_DEMO_LOGIN="${CLAIMS_DEMO_LOGIN:-$CLAIMS_SANDBOX}"
if [ "$CLAIMS_SANDBOX" = "1" ]; then
  # Sandbox only (synthetic data): a known portal credential so the shared portal can connect.
  export CLAIMS_PORTAL_TOKEN="${CLAIMS_PORTAL_TOKEN:-sandbox-portal-token}"
fi
if [ -n "${DATABASE_URL:-}" ]; then
  python3 -m claims_app.seed
fi
exec python3 -m claims_app.main
