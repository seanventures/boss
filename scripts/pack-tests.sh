#!/usr/bin/env bash
# Run every Solution Pack's own tests (packs/<name>/). Packs are apps under the app runtime
# contract, outside the engine/API suites, so CI runs them here (.github/workflows/ci.yml):
#
#   scripts/pack-tests.sh python   each pack's tests/ with pytest (the engine on PYTHONPATH, the
#                                  pack's app/ too); Postgres-backed tests run when
#                                  CLAIMS_TEST_DATABASE_URL / a pack's own variable is set
#   scripts/pack-tests.sh web      each pack's app/web vitest suite, on apps/web's vitest
#
# A pack with nothing of a kind is skipped; a pack whose tests fail fails the run.
set -euo pipefail
cd "$(dirname "$0")/.."
kind="${1:-python}"
status=0
ran=0
for pack in packs/*/; do
  pack="${pack%/}"
  case "$kind" in
    python)
      [ -d "$pack/tests" ] || continue
      ran=$((ran + 1))
      echo "== $pack (pytest)"
      PYTHONPATH="$PWD/engine:$PWD/$pack/app${PYTHONPATH:+:$PYTHONPATH}" \
        python -m pytest -q -p no:cacheprovider "$pack/tests" || status=1
      ;;
    web)
      [ -f "$pack/app/web/vitest.config.mjs" ] || continue
      ran=$((ran + 1))
      echo "== $pack (vitest)"
      apps/web/node_modules/.bin/vitest run --root "$pack/app/web" || status=1
      ;;
    *)
      echo "usage: scripts/pack-tests.sh python|web" >&2
      exit 2
      ;;
  esac
done
echo "pack-tests ($kind): $ran pack(s)"
exit "$status"
