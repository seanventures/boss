#!/usr/bin/env bash
# The cloud merge gate: one PR's head, judged the way the operator's merge gate judges main.
#
#   scripts/ci/cloud_gate.sh PR_NUMBER [--repo OWNER/NAME] [--keep] [--only LIST]
#
# Fetches the PR's head, checks it out into a throwaway git worktree, and runs there:
#
#   * the P0 and web tiers of tests/tiers.yaml (scripts/test-tier.sh P0, every suite CI's two
#     jobs run: engine, api, worker, scripts, tools, runner, and web — the PR's OWN tiers.yaml
#     and known-failures baselines judge it, as CI's would);
#   * the end-to-end gate tiers (scripts/e2e-gate.sh): plumbing, engines, onboarding_chain,
#     complex_app and perf_budget (the console's speed on a seeded dataset, idle and under load;
#     it runs on this machine, not in a container) — the PR's checkout under test (--boss-root / --under-test), in a throwaway
#     container of the local install's images, on the scripted engine (no model, no spend).
#     The HARNESS (e2e-gate.sh and tests/e2e/gate) is THIS checkout's, like the operator's
#     merge gate running from the operator's own checkout: the gate's machinery is pinned,
#     the PR's BOSS is what it judges.
#
# Last line on stdout, always:
#   PASS <pr> <sha>
#   FAIL <pr>: <reason>; <reason>; ...
# Exit 0 only on PASS; 1 on FAIL; 2 when the gate could not run at all.
#
# Needs: a BOSS checkout (run it from one), docker with the install's images built
# (boss-community-api:…; `install.sh` builds them), a test Postgres named by BOSS_TEST_PG_URL
# (postgresql://user:pass@host:port — the same one CI's p0 job uses), gh authenticated for the
# repository, pnpm and a Python 3.11 venv with apps/api + engine + apps/worker requirements.
# The gate never prints an env value or a credential; logs stay under the run directory it names.
#
#   TEST_TIER_DB_PREFIX   test databases for this gate run (default boss_test_gate)
#   BOSS_GATE_OUT         where run logs go (default: a fresh mktemp -d)
#   BOSS_GATE_ENTERPRISE_ENV  an install .env whose enterprise-network block (proxy, extra CA,
#                         mirrors) the e2e gate containers need on this machine; passed to
#                         every e2e tier as --enterprise-env (a sandboxed build's npm install
#                         inside onboarding_chain and complex_app needs the way out too)
#   BOSS_GATE_ENV_BASELINE  tests THIS MACHINE cannot run (file prefixes, # comments), judged
#                         against test-tier's failed.txt; default: cloud_gate_env_baseline.txt
#                         next to this script. A failure matching the baseline is reported as
#                         ENV-SKIP, not a gate failure; anything else still fails.
#   --only LIST           comma-separated subset of: tiers,plumbing,engines,onboarding_chain,
#                         complex_app,perf_budget (default: all of them)
set -uo pipefail

PR="${1:-}"; shift || true
case "$PR" in ''|*[!0-9]*) echo "usage: scripts/ci/cloud_gate.sh PR_NUMBER [--repo OWNER/NAME] [--keep] [--only LIST]" >&2; exit 2 ;; esac
REPO="seanventures/boss"
KEEP=0
ONLY="tiers,plumbing,engines,onboarding_chain,complex_app,perf_budget"
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:?--repo needs OWNER/NAME}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --only) ONLY="${2:?--only needs a list}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
command -v gh >/dev/null 2>&1 || { echo "FAIL $PR: gh is not installed"; exit 2; }
[ -n "${BOSS_TEST_PG_URL:-}" ] || { echo "FAIL $PR: set BOSS_TEST_PG_URL to the test Postgres (postgresql://user:pass@host:port)"; exit 2; }

SHA="$(gh api "repos/$REPO/pulls/$PR" -q .head.sha 2>/dev/null)" || SHA=""
[ -n "$SHA" ] || { echo "FAIL $PR: could not read the PR's head from $REPO"; exit 2; }
STATE="$(gh api "repos/$REPO/pulls/$PR" -q .state 2>/dev/null || echo unknown)"
[ "$STATE" = open ] || echo "note: PR #$PR is $STATE" >&2

OUT="${BOSS_GATE_OUT:-$(mktemp -d -t boss-cloud-gate-XXXX)}"
mkdir -p "$OUT"
WT="$OUT/head"
echo "cloud gate: PR #$PR head $SHA → $WT (logs in $OUT)" >&2

git fetch --quiet origin "pull/$PR/head" || { echo "FAIL $PR: git fetch of the PR head failed"; exit 2; }
git rev-parse --verify --quiet "$SHA^{commit}" >/dev/null || { echo "FAIL $PR: fetched head does not contain $SHA (force-push mid-gate?)"; exit 2; }
git worktree add --detach "$WT" "$SHA" >/dev/null 2>&1 || { echo "FAIL $PR: could not create a worktree at $SHA"; exit 2; }

cleanup() {
  if [ "$KEEP" != 1 ]; then
    git -C "$ROOT" worktree remove --force "$WT" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

REASONS=()
run_check() {  # NAME LOG CMD...
  local name="$1" log="$2"; shift 2
  local started rc
  started=$(date +%s)
  echo "── $name (log: $log)" >&2
  if ( cd "$WT" && "$@" ) >"$log" 2>&1; then
    rc=0
  else
    rc=$?
  fi
  echo "── $name: $([ $rc -eq 0 ] && echo PASS || echo "FAIL (rc=$rc)") in $(( $(date +%s) - started ))s" >&2
  if [ $rc -ne 0 ]; then
    REASONS+=("$name failed (rc=$rc, log $log)")
    tail -n 25 "$log" >&2 || true
  fi
  return $rc
}

wants() { case ",$ONLY," in *,"$1",*) return 0 ;; *) return 1 ;; esac; }

# ---- the tiers: P0 + web of the PR's own tests/tiers.yaml ---------------------------------------
if wants tiers; then
  (
    cd "$WT"
    # The PR's web suite needs its node modules; a lockfile mismatch is a finding, not a crash.
    pnpm install --frozen-lockfile >"$OUT/pnpm-install.log" 2>&1
  ) || REASONS+=("web dependencies: pnpm install --frozen-lockfile failed (log $OUT/pnpm-install.log)")
  mkdir -p "$OUT/tier-out"
  DBP="${TEST_TIER_DB_PREFIX:-boss_test_gate}"
  ( cd "$WT" && python3 scripts/ci_apply_schema.py "$DBP" ) >"$OUT/schema.log" 2>&1 \
    || REASONS+=("schema: ci_apply_schema failed (log $OUT/schema.log)")
  if ! TEST_TIER_SUITES="engine,api,worker,scripts,tools,runner,web" \
       TEST_TIER_DB_PREFIX="$DBP" \
       TEST_TIER_OUT="$OUT/tier-out" \
       run_check "tiers P0+web" "$OUT/tier-p0.log" scripts/test-tier.sh P0; then
    # This machine cannot run everything (its env baseline says what and why). A red tier whose
    # every failure the baseline covers is an ENV-SKIP note, not a gate failure.
    BASELINE="${BOSS_GATE_ENV_BASELINE:-$(dirname "$0")/cloud_gate_env_baseline.txt}"
    if [ -s "$OUT/tier-out/failed.txt" ] && [ -f "$BASELINE" ]; then
      UNMATCHED="$(python3 - "$BASELINE" "$OUT/tier-out/failed.txt" <<'PY'
import sys
prefixes = [l.strip() for l in open(sys.argv[1]) if l.strip() and not l.lstrip().startswith("#")]
for line in open(sys.argv[2]):
    test = line.strip()
    if test and not any(test == p or test.startswith(p + "::") for p in prefixes):
        print(test)
PY
)"
      if [ -z "$UNMATCHED" ]; then
        unset 'REASONS[${#REASONS[@]}-1]'
        echo "── tiers P0+web: ENV-SKIP only — every failure is in $(basename "$BASELINE"):" >&2
        sed 's/^/     ENV-SKIP /' "$OUT/tier-out/failed.txt" >&2
      fi
    fi
  fi
fi

# ---- the end-to-end gate tiers, on the scripted engine ------------------------------------------
# THIS checkout's harness, the PR's BOSS: e2e-gate.sh and the gate tests come from $ROOT (so the
# gate's machinery — including the enterprise plumbing for the onboarding worker container — is
# the gate's own, as the operator's merge gate runs from the operator's checkout), while the BOSS
# under test is the PR worktree: --boss-root for the tiers that take it, --under-test for
# onboarding_chain (which deliberately ignores --boss-root and tests the named checkout).
for TIER in plumbing engines onboarding_chain complex_app perf_budget; do
  wants "$TIER" || continue
  if [ "$TIER" = onboarding_chain ]; then
    EXTRA=(--under-test "$WT")
  else
    EXTRA=(--boss-root "$WT")
  fi
  # On a machine behind a proxy / TLS inspection, the gate containers need the install's
  # enterprise-network block (e2e-gate.sh --enterprise-env reads only that block).
  [ -z "${BOSS_GATE_ENTERPRISE_ENV:-}" ] || EXTRA+=(--enterprise-env "$BOSS_GATE_ENTERPRISE_ENV")
  # A cloud box is slower than the operator's machine, not different: give each onboarding
  # workflow run more time than the harness default before it is called stuck (overridable).
  BOSS_ONBOARDING_RUN_TIMEOUT_S="${BOSS_ONBOARDING_RUN_TIMEOUT_S:-420}" \
    run_check "e2e $TIER" "$OUT/e2e-$TIER.log" "$ROOT/scripts/e2e-gate.sh" "$TIER" "${EXTRA[@]}" || true
done

if [ ${#REASONS[@]} -eq 0 ]; then
  echo "PASS $PR $SHA"
  exit 0
fi
printf 'FAIL %s: ' "$PR"
( IFS='; '; printf '%s\n' "${REASONS[*]}" )
exit 1
