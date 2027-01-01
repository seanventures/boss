#!/usr/bin/env bash
# IS THIS INSTALL SET UP TO MAKE NO OUTBOUND CALL? (Phase 6, docs/enterprise/AIR-GAPPED-INSTALL.md)
#
#   deploy/airgap/offline-check.sh [--env FILE] [--images [--tag TAG] [--only-core]]
#
# Reads the install's .env (default: ./.env) WITHOUT printing any value, and fails when a setting
# would send something out of the boundary:
#   * BOSS_TELEMETRY must be off (or DO_NOT_TRACK=1): nothing leaves, as a setting;
#   * BOSS_TELEMETRY_URL must be empty;
#   * BOSS_EGRESS_CONNECT_DEFAULTS must be off: the fence allows only the hosts you list;
#   * BOSS_UPSTREAM_PROXY must be empty (no way out to chain through);
#   * no hosted-model key (ANTHROPIC/OPENAI/GOOGLE/XAI/OPENROUTER_API_KEY, CLAUDE_CODE_OAUTH_TOKEN)
#     may be set: they only work by calling out;
#   * with --images: every image of deploy/airgap/images.txt is loaded in this Docker (--only-core:
#     not the optional services', as export-images.sh --only-core).
# It opens no connection itself. Exit 0: ready; 1: the findings above, one per line.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ENV_FILE=".env"
IMAGES=0
TAG="boss-community"
CORE_ONLY=0
OPTIONAL_RE='^(axllent/mailpit|registry|infisical/infisical|redis|boss-community-runner):'
DOCKER="${BOSS_DOCKER:-docker}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env) ENV_FILE="${2:?--env needs a file}"; shift 2 ;;
    --images) IMAGES=1; shift ;;
    --tag) TAG="${2:?--tag needs a value}"; shift 2 ;;
    --only-core) CORE_ONLY=1; shift ;;
    *) printf 'offline-check: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ -f "$ENV_FILE" ]] || { printf 'offline-check: no %s\n' "$ENV_FILE" >&2; exit 2; }

value() {  # KEY: its last value in the env file, quotes and spaces stripped (never printed)
  local raw
  raw="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  printf '%s' "$raw" | tr -d "\"' \t\r"
}
findings=()
telemetry="$(value BOSS_TELEMETRY | tr '[:upper:]' '[:lower:]')"
[[ "$telemetry" == off || "$(value DO_NOT_TRACK)" == 1 ]] ||
  findings+=("BOSS_TELEMETRY is not off: set BOSS_TELEMETRY=off so nothing leaves as a setting")
[[ -z "$(value BOSS_TELEMETRY_URL)" ]] || findings+=("BOSS_TELEMETRY_URL is set: empty it")
[[ "$(value BOSS_EGRESS_CONNECT_DEFAULTS | tr '[:upper:]' '[:lower:]')" == off ]] ||
  findings+=("BOSS_EGRESS_CONNECT_DEFAULTS is not off: the fence still allows its built-in public hosts")
[[ -z "$(value BOSS_UPSTREAM_PROXY)" ]] || findings+=("BOSS_UPSTREAM_PROXY is set: an air-gapped install has no proxy out")
for key in ANTHROPIC_API_KEY OPENAI_API_KEY GOOGLE_API_KEY XAI_API_KEY OPENROUTER_API_KEY CLAUDE_CODE_OAUTH_TOKEN; do
  [[ -z "$(value "$key")" ]] || findings+=("$key is set: a hosted model only works by calling out; use a local model")
done
if [[ "$IMAGES" -eq 1 ]]; then
  while IFS= read -r line; do
    line="${line%%#*}"; line="$(printf '%s' "$line" | tr -d '[:space:]')"
    [[ -n "$line" ]] || continue
    ref="${line//\{tag\}/$TAG}"
    if [[ "$CORE_ONLY" -eq 1 ]] && [[ "$ref" =~ $OPTIONAL_RE ]]; then continue; fi
    "$DOCKER" image inspect "$ref" >/dev/null 2>&1 || findings+=("image $ref is not loaded (import-images.sh)")
  done < "$HERE/images.txt"
fi
if [[ ${#findings[@]} -gt 0 ]]; then
  printf 'Not ready for an offline install:\n' >&2
  printf '  - %s\n' "${findings[@]}" >&2
  exit 1
fi
printf 'Ready: nothing in %s sends anything out of the boundary.\n' "$ENV_FILE"
