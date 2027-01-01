#!/usr/bin/env bash
# Every Solution Pack's web suite, as CI runs it (the web job, after pnpm install): for each
# packs/*/app/web with a vitest config, the type check (when it has a tsconfig.json) and its
# vitest run. The pack apps borrow apps/web's node_modules, so there is no second install.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/apps/web/node_modules/.bin"
found=0
for web in "$ROOT"/packs/*/app/web; do
  [ -f "$web/vitest.config.mjs" ] || continue
  found=1
  echo "== ${web#"$ROOT"/}"
  if [ -f "$web/tsconfig.json" ]; then "$BIN/tsc" -p "$web"; fi
  (cd "$web" && "$BIN/vitest" run --reporter=dot)
done
[ "$found" = 1 ] || echo "no pack web suites"
