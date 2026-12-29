#!/usr/bin/env bash
# EVERY CONTAINER'S MEMORY CAP, FROM THE HOST'S REAL MEMORY (Phase 0b-B; WS1 memory 2026-12-28).
#
# The one plan is engine/boss_engine/services/host_sizing.py (8, 16 and 32 GB profiles; the API
# gets what is left, so the caps sum to the machine less a headroom). This helper measures the
# Docker engine's memory the way worker_mem_limit.sh does and APPENDS to .env the cap of every
# container that has none yet: db, build-services, egress, model-gateway, mcp-tools, kg-mcp, web,
# db-test and the API. The worker's own line stays worker_mem_limit.sh's (run it first).
#
# AN OPERATOR'S VALUE IS KEPT: a non-empty line in .env, or a value exported in this shell, is
# never changed, and the plan is made around it (the API's share is what is left after it). `0`
# means "no cap". Caps already in .env that leave the API too little for builds leave the API
# uncapped and are named in the verdict, so an upgrade never starts stopping builds that run.
#
# .ENV HOLDS EVERY SECRET, SO IT IS NEVER REWRITTEN: lines are APPENDED under the same mkdir
# lock as worker_mem_limit.sh, with no temporary copy. Docker's memory or python3 unreadable:
# nothing is written (compose's defaults stay) and the helper says so.
#
# Run:     host_mem_limits.sh ENV_FILE        appends the missing caps; prints the verdict
# Sourced: boss_host_mem_verdict ENV_FILE     prints "<ok|run-only|too-small>\t<sentence>"
# Messages go to stderr only (stdout stays clean for callers that capture it).

_BOSS_HML_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/install/worker_mem_limit.sh
. "$_BOSS_HML_DIR/worker_mem_limit.sh"
BOSS_HOST_SIZING_PY="${BOSS_HOST_SIZING_PY:-$_BOSS_HML_DIR/../../engine/boss_engine/services/host_sizing.py}"
BOSS_HOST_MEM_KEYS="BOSS_DB_MEM_LIMIT BOSS_WORKER_MEM_LIMIT BOSS_BUILD_SERVICES_MEM_LIMIT BOSS_EGRESS_MEM_LIMIT BOSS_MODEL_GATEWAY_MEM_LIMIT BOSS_MCP_TOOLS_MEM_LIMIT BOSS_KG_MCP_MEM_LIMIT BOSS_WEB_MEM_LIMIT BOSS_TEST_DB_MEM_LIMIT BOSS_API_MEM_LIMIT"

_boss_hml_value_in() {  # ENV_FILE KEY: the last value, quotes and spaces stripped
  local raw
  raw="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$2=" "$1" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  printf '%s' "$raw" | tr -d "\"' \t\r"
}

# The plan's arguments from .env and this shell: which caps are kept, and which optional
# services run (the test database, monitoring, the secret store).
_boss_hml_args() {
  local env_file="$1" key value profiles
  for key in $BOSS_HOST_MEM_KEYS; do
    value="$(_boss_hml_value_in "$env_file" "$key")"
    [[ -n "$value" ]] || value="${!key:-}"
    [[ -z "$value" ]] || printf -- '--kept\n%s=%s\n' "$key" "$value"
  done
  profiles="${COMPOSE_PROFILES:-$(_boss_hml_value_in "$env_file" COMPOSE_PROFILES)}"
  [[ ",$profiles," != *",dev,"* ]] || printf -- '--dev\n'
  [[ -n "$(_boss_hml_value_in "$env_file" BOSS_GRAFANA_PORT)" ]] || printf -- '--no-monitoring\n'
  [[ "$(_boss_hml_value_in "$env_file" BOSS_COMMUNITY_SECRET_STORE)" != infisical ]] || printf -- '--secret-store\n'
}

_boss_hml_python() {  # CMD ENV_FILE DOCKER_MB
  local -a args=()
  local line
  while IFS= read -r line; do args+=("$line"); done < <(_boss_hml_args "$2")
  python3 -I "$BOSS_HOST_SIZING_PY" "$1" --docker-mb "$3" "${args[@]}" 2>/dev/null </dev/null
}

boss_host_mem_verdict() {
  local env_file="$1" mb
  command -v python3 >/dev/null 2>&1 && [[ -f "$BOSS_HOST_SIZING_PY" ]] || return 0
  mb="$(boss_docker_mem_mb "$env_file")"
  [[ -n "$mb" ]] || return 0
  _boss_hml_python verdict "$env_file" "$mb"
}

boss_ensure_host_mem_limits() {
  local env_file="$1" name mb lines missing="" key value lock token rc line
  [[ -f "$env_file" ]] || return 0
  name="$(basename "$env_file")"
  for key in $BOSS_HOST_MEM_KEYS; do
    [[ "$key" == BOSS_WORKER_MEM_LIMIT ]] && continue
    [[ -n "$(_boss_hml_value_in "$env_file" "$key")" ]] || missing="$missing $key"
  done
  [[ -n "$missing" ]] || return 0
  if ! command -v python3 >/dev/null 2>&1 || [[ ! -f "$BOSS_HOST_SIZING_PY" ]]; then
    echo "Memory caps: python3 or host_sizing.py is missing, so compose's defaults stay." >&2
    return 0
  fi
  mb="$(boss_docker_mem_mb "$env_file")"
  if [[ -z "$mb" ]]; then
    echo "Memory caps: Docker's memory could not be read, so compose's defaults stay; run boss update once Docker answers." >&2
    return 0
  fi
  lines="$(_boss_hml_python env "$env_file" "$mb")" || lines=""
  [[ -n "$lines" ]] || { echo "Memory caps: no plan for this machine; compose's defaults stay." >&2; return 0; }
  if [[ ! -w "$env_file" ]]; then
    echo "Memory caps: $name is read-only, so it was left as it is." >&2
    return 0
  fi
  lock="$env_file.workermem.lock"
  token="$$ ${RANDOM}${RANDOM}"
  _boss_wml_lock "$lock" "$token"; rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "Memory caps: could not hold the lock on $name; left as it is." >&2
    return 0
  fi
  local out="" written=""
  while IFS= read -r line; do
    key="${line%%=*}"; value="${line#*=}"
    [[ " $missing " == *" $key "* ]] || continue
    # Exported in this shell: the operator's value, written as it is.
    [[ -z "${!key:-}" ]] || value="${!key}"
    # Written by another run while this one waited: kept.
    [[ -z "$(_boss_hml_value_in "$env_file" "$key")" ]] || continue
    out+="$key=$value"$'\n'
    written+=" $key=$value"
  done <<< "$lines"
  if [[ -n "$out" ]] && _boss_wml_owns "$lock" "$token"; then
    if [[ -s "$env_file" ]] && [[ -n "$(tail -c 1 "$env_file" 2>/dev/null)" ]]; then
      { printf '\n'; } 2>/dev/null >> "$env_file" || rc=1
    fi
    [[ "$rc" -ne 0 ]] || { { printf '%s' "$out"; } 2>/dev/null >> "$env_file" || rc=1; }
  fi
  _boss_wml_unlock "$lock" "$token"
  if [[ "$rc" -ne 0 ]]; then
    echo "Memory caps: could not append to $name (is the disk full?); compose's defaults stay." >&2
  elif [[ -n "$written" ]]; then
    echo "Memory caps written to $name for Docker's $(awk -v m="$mb" 'BEGIN { printf "%.1f", m / 1024 }') GB:$written" >&2
  fi
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -uo pipefail
  [[ $# -eq 1 ]] || { echo "usage: host_mem_limits.sh ENV_FILE" >&2; exit 2; }
  [[ -f "$1" ]] || { echo "host_mem_limits.sh: no $1" >&2; exit 2; }
  boss_ensure_host_mem_limits "$1"
  verdict="$(boss_host_mem_verdict "$1")"
  [[ -z "$verdict" ]] || echo "Memory: ${verdict#*$'\t'}" >&2
  exit 0
fi
