#!/bin/sh
# Serve the fixture's static screens on $PORT (the app runtime contract).
cd "$(dirname "$0")"
exec python3 -m http.server "${PORT:-8000}" --bind 127.0.0.1 --directory web
