# The app runtime contract (docs/community/APP_RUNTIME_CONTRACT.md): one public port, $PORT.
# The pack-connector framework (boss_engine.connectors.packs) is BOSS's; outside a BOSS
# checkout point BOSS_ENGINE_PATH at it.
export PYTHONPATH="${BOSS_ENGINE_PATH:-$(cd "$(dirname "$0")/../../../engine" && pwd)}:$(cd "$(dirname "$0")" && pwd)${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m uvicorn disputes_app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
