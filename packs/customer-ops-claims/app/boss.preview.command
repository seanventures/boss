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
if [ -z "${CLAIMS_SESSION_SECRET:-}" ] && [ -z "${CLAIMS_SESSION_SECRET_FILE:-}" ]; then
  if [ "$CLAIMS_SANDBOX" = "1" ]; then
    # Sandbox only: generate the signing key ONCE and reuse it, so restarts and workers share
    # it. A real install passes CLAIMS_SESSION_SECRET from the vault (the installer makes it).
    STATE="${CLAIMS_STATE_DIR:-$PWD/.claims-state}"
    mkdir -p "$STATE"
    if [ ! -s "$STATE/session-secret" ]; then
      (umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$STATE/session-secret")
    fi
    export CLAIMS_SESSION_SECRET_FILE="$STATE/session-secret"
  fi
fi
if [ -n "${DATABASE_URL:-}" ]; then
  python3 -m claims_app.seed
fi
exec python3 -m claims_app.main
