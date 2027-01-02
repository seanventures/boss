#!/usr/bin/env bash
# EVERY CONTAINER'S MEMORY CAP, FROM THE HOST'S REAL MEMORY (Phase 0b-B; WS1 memory 2026-12-28).
#
# The one plan is engine/boss_engine/services/host_sizing.py (8, 16 and 32 GB profiles; the API
# gets what is left, so the caps sum to the machine less a headroom). This helper measures the
# Docker engine's memory the way worker_mem_limit.sh does and APPENDS to .env the cap of every
# container that has none yet: db, build-services, egress, model-gateway, mcp-tools, kg-mcp, web,
# db-test and the API. The worker's own line stays worker_mem_limit.sh's (run it first).
# POSTGRES'S OWN MEMORY follows its cap the same way (perf/postgres-sizing): BOSS_PG_SHARED_BUFFERS,
# _EFFECTIVE_CACHE_SIZE, _WORK_MEM, _MAINTENANCE_WORK_MEM and _MAX_CONNECTIONS (host_sizing.
# postgres_settings), recorded, re-sized and kept exactly like the caps; compose's `db` reads them.
#
# BOSS'S CAPS FOLLOW DOCKER'S MEMORY (fix/memory-caps-follow-docker): the caps a helper writes
# are recorded in ENV_FILE.mem-auto (worker_mem_limit.sh's boss_mem_auto_*). A cap whose value
# is still the recorded one is re-sized, on every run, to the profile for Docker's memory now;
# the change is said ("Docker now has 16.0 GB; raised ..."). Installs from before the record:
# a cap equal to what a profile writes counts as BOSS's (host_sizing.resize).
#
# AN OPERATOR'S VALUE IS KEPT: a cap edited by hand (no longer the recorded value, or not a
# profile's on an older install), or a value exported in this shell, is never changed, and the
# plan is made around it (the API's share is what is left after it). `0` means "no cap". Caps already in .env that leave the API too little for builds leave the API
# uncapped and are named in the verdict, so an upgrade never starts stopping builds that run.
#
# .ENV HOLDS EVERY SECRET, SO IT IS NEVER REWRITTEN: lines are APPENDED under the same mkdir
# lock as worker_mem_limit.sh, with no temporary copy. Docker's memory or python3 unreadable:
# nothing is written (compose's defaults stay) and the helper says so.
#
# Run:     host_mem_limits.sh ENV_FILE        appends the missing and re-sized caps; prints the verdict
# Sourced: boss_host_mem_verdict ENV_FILE     prints "<ok|run-only|too-small>\t<sentence>"
# Messages go to stderr only (stdout stays clean for callers that capture it).

_BOSS_HML_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/install/worker_mem_limit.sh
. "$_BOSS_HML_DIR/worker_mem_limit.sh"
BOSS_HOST_SIZING_PY="${BOSS_HOST_SIZING_PY:-$_BOSS_HML_DIR/../../engine/boss_engine/services/host_sizing.py}"
BOSS_HOST_MEM_KEYS="BOSS_DB_MEM_LIMIT BOSS_WORKER_MEM_LIMIT BOSS_BUILD_SERVICES_MEM_LIMIT BOSS_EGRESS_MEM_LIMIT BOSS_MODEL_GATEWAY_MEM_LIMIT BOSS_MCP_TOOLS_MEM_LIMIT BOSS_KG_MCP_MEM_LIMIT BOSS_WEB_MEM_LIMIT BOSS_TEST_DB_MEM_LIMIT BOSS_API_MEM_LIMIT BOSS_PG_SHARED_BUFFERS BOSS_PG_EFFECTIVE_CACHE_SIZE BOSS_PG_WORK_MEM BOSS_PG_MAINTENANCE_WORK_MEM BOSS_PG_MAX_CONNECTIONS"

_boss_hml_value_in() {  # ENV_FILE KEY: the last value, quotes and spaces stripped
  local raw
  raw="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$2=" "$1" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  printf '%s' "$raw" | tr -d "\"' \t\r"
}

# The plan's arguments from .env and this shell: which caps are kept, and which optional
# services run (the test database, monitoring, the secret store).
_boss_hml_args() {
  local env_file="$1" key value
  for key in $BOSS_HOST_MEM_KEYS; do
    value="$(_boss_hml_value_in "$env_file" "$key")"
    [[ -n "$value" ]] || value="${!key:-}"
    [[ -z "$value" ]] || printf -- '--kept\n%s=%s\n' "$key" "$value"
  done
  _boss_hml_flags "$env_file"
}

_boss_hml_flags() {  # ENV_FILE: which optional services run (--dev, --no-monitoring, ...)
  local env_file="$1" profiles
  profiles="${COMPOSE_PROFILES:-$(_boss_hml_value_in "$env_file" COMPOSE_PROFILES)}"
  [[ ",$profiles," != *",dev,"* ]] || printf -- '--dev\n'
  [[ -n "$(_boss_hml_value_in "$env_file" BOSS_GRAFANA_PORT)" ]] || printf -- '--no-monitoring\n'
  [[ "$(_boss_hml_value_in "$env_file" BOSS_COMMUNITY_SECRET_STORE)" != infisical ]] || printf -- '--secret-store\n'
}

_boss_hml_python() {  # CMD ENV_FILE DOCKER_MB
  local -a args=()
  local line
  while IFS= read -r line; do args+=("$line"); done < <(_boss_hml_args "$2")
  python3 -I "$BOSS_HOST_SIZING_PY" "$1" --docker-mb "$3" ${args[@]+"${args[@]}"} 2>/dev/null </dev/null
}

boss_host_mem_verdict() {
  local env_file="$1" mb
  command -v python3 >/dev/null 2>&1 && [[ -f "$BOSS_HOST_SIZING_PY" ]] || return 0
  mb="$(boss_docker_mem_mb "$env_file")"
  [[ -n "$mb" ]] || return 0
  _boss_hml_python verdict "$env_file" "$mb"
}

# Each cap's standing, one line per key present or exported: "auto KEY=VALUE" (BOSS wrote it
# and it is unchanged), "legacy KEY=VALUE" (in .env with no record: an install from before the
# record), "kept KEY=VALUE" (the operator's: edited by hand, or exported in this shell).
_boss_hml_standing() {
  local env_file="$1" key value exported recorded
  for key in $BOSS_HOST_MEM_KEYS; do
    value="$(_boss_hml_value_in "$env_file" "$key")"
    exported="${!key:-}"
    if [[ -z "$value" ]]; then
      [[ -z "$exported" ]] || printf 'kept %s=%s\n' "$key" "$exported"
      continue
    fi
    recorded="$(boss_mem_auto_value "$env_file" "$key")"
    if [[ -n "$exported" && "$exported" != "$value" ]]; then
      printf 'kept %s=%s\n' "$key" "$value"
    elif [[ -n "$recorded" && "$recorded" == "$value" ]]; then
      printf 'auto %s=%s\n' "$key" "$value"
    elif [[ -n "$recorded" ]]; then
      printf 'kept %s=%s\n' "$key" "$value"
    else
      printf 'legacy %s=%s\n' "$key" "$value"
    fi
  done
}

_boss_hml_resize() {  # ENV_FILE DOCKER_MB: host_sizing.py resize's lines (KEY|NEW|OLD|KIND)
  local -a args=()
  local line kind pair
  while IFS= read -r line; do
    kind="${line%% *}"; pair="${line#* }"
    args+=("--$kind" "$pair")
  done < <(_boss_hml_standing "$1")
  while IFS= read -r line; do args+=("$line"); done < <(_boss_hml_flags "$1")
  python3 -I "$BOSS_HOST_SIZING_PY" resize --docker-mb "$2" ${args[@]+"${args[@]}"} 2>/dev/null </dev/null
}

_boss_hml_gb() { awk -v m="$1" 'BEGIN { printf "%.1f", m / 1024 }'; }

# APPEND THE MISSING CAPS AND RE-SIZE BOSS'S OWN (fix/memory-caps-follow-docker): Docker Desktop's
# memory raised (or lowered) after the install moves every cap BOSS wrote to the profile for
# Docker's memory now; a cap the operator set stays as it is, and the plan is made around it.
# A changed cap is a new line appended under the lock (compose reads the last one), so .env is
# still never rewritten, and the change is said: "Docker now has 12.0 GB; raised ...".
boss_ensure_host_mem_limits() {
  local env_file="$1" name mb lines key value lock token rc line
  [[ -f "$env_file" ]] || return 0
  name="$(basename "$env_file")"
  if ! command -v python3 >/dev/null 2>&1 || [[ ! -f "$BOSS_HOST_SIZING_PY" ]]; then
    echo "Memory caps: python3 or host_sizing.py is missing, so compose's defaults stay." >&2
    return 0
  fi
  mb="$(boss_docker_mem_mb "$env_file")"
  if [[ -z "$mb" ]]; then
    echo "Memory caps: Docker's memory could not be read, so the caps stay as they are; run boss update once Docker answers." >&2
    return 0
  fi
  lines="$(_boss_hml_resize "$env_file" "$mb")" || lines=""
  [[ -n "$lines" ]] || return 0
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
  local out="" written="" raised="" lowered="" kept="" new old kind now
  local -a record=()
  while IFS='|' read -r key new old kind; do
    [[ -n "$key" ]] || continue
    now="$(_boss_hml_value_in "$env_file" "$key")"
    case "$kind" in
      kept)
        kept+=", $key"
        ;;
      new)
        # Already in .env (the operator's value, or written by another run meanwhile): kept.
        if [[ -n "$now" ]]; then kept+=", $key"; continue; fi
        # The worker's line is worker_mem_limit.sh's.
        [[ "$key" != BOSS_WORKER_MEM_LIMIT ]] || continue
        out+="$key=$new"$'\n'
        written+=" $key=$new"
        # The operator's exported value is theirs; only a value the plan chose is BOSS's.
        [[ -n "${!key:-}" ]] || record+=("$key=$new")
        ;;
      resize)
        [[ "$now" == "$old" ]] || continue          # changed by another run meanwhile
        out+="$key=$new"$'\n'
        record+=("$key=$new")
        if [[ "$(_boss_hml_cmp "$new" "$old")" == up ]]; then
          raised+=", $key $old -> $new"
        else
          lowered+=", $key $old -> $new"
        fi
        ;;
      mark)
        if [[ "$now" == "$old" ]]; then record+=("$key=$old"); fi
        ;;
    esac
  done <<< "$lines"
  rc=0
  if [[ -n "$out" ]] && _boss_wml_owns "$lock" "$token"; then
    if [[ -s "$env_file" ]] && [[ -n "$(tail -c 1 "$env_file" 2>/dev/null)" ]]; then
      { printf '\n'; } 2>/dev/null >> "$env_file" || rc=1
    fi
    [[ "$rc" -ne 0 ]] || { { printf '%s' "$out"; } 2>/dev/null >> "$env_file" || rc=1; }
  fi
  if [[ "$rc" -eq 0 && ${#record[@]} -gt 0 ]]; then
    boss_mem_auto_record "$env_file" "${record[@]}" \
      || echo "Memory caps: could not record which caps BOSS sized (next to $name); they stay as they are." >&2
  fi
  _boss_wml_unlock "$lock" "$token"
  if [[ "$rc" -ne 0 ]]; then
    echo "Memory caps: could not append to $name (is the disk full?); compose's defaults stay." >&2
    return 0
  fi
  [[ -z "$written" ]] || echo "Memory caps written to $name for Docker's $(_boss_hml_gb "$mb") GB:$written" >&2
  if [[ -n "$raised$lowered" ]]; then
    local msg="Memory caps: Docker now has $(_boss_hml_gb "$mb") GB"
    [[ -z "$raised" ]] || msg+="; raised ${raised#, }"
    [[ -z "$lowered" ]] || msg+="; lowered ${lowered#, }"
    [[ -z "$kept" ]] || msg+=". Caps you set by hand are kept: ${kept#, }"
    echo "$msg." >&2
  fi
  return 0
}

_boss_hml_cmp() {  # NEW OLD: "up" when NEW is the larger cap (0, no cap, is the largest)
  local n o
  n="$(_boss_hml_mb "$1")"; o="$(_boss_hml_mb "$2")"
  if [[ "$n" -eq 0 ]] || { [[ "$o" -ne 0 ]] && [[ "$n" -gt "$o" ]]; }; then echo up; else echo down; fi
}

_boss_hml_mb() {  # a value written by the plan ("3072m", "512MB", "200", "0") in MB or a count
  local v="${1%MB}"
  v="${v%m}"
  [[ "$v" =~ ^[0-9]+$ ]] && echo "$v" || echo 0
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
