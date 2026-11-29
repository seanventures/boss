#!/usr/bin/env bash
# THE WORKER'S MEMORY CAP, ON EVERY PATH THAT (RE)CREATES IT (BOSSAPP-1512, BOSSAPP-1540).
#
# A workflow's parallel agent steps think in the worker container (a CLI brain ~300 MB each), and
# light admission counts agents against the cap the worker reports. compose's fallback is
# `mem_limit: ${BOSS_WORKER_MEM_LIMIT:-512m}`: one CLI-sized agent at a time. Only install.sh used
# to derive the value, so an install upgraded with `remote.sh update` (which never runs
# install.sh) kept 512m — boss-1, 2026-11-29: one agent at once instead of ~16.
#
# The derivation lives here, once: 35% of the Docker engine's memory (16 GB → room for 16
# CLI-sized agents), between 512 MiB and 8 GiB. The one compose-file resolver
# (compose_files.sh), which every lifecycle path runs before compose, calls
# boss_ensure_worker_mem_limit, so install.sh, upgrade.sh, boss.sh, rollback.sh, restore.sh,
# checkup.sh --repair, self_fix_installer.py, mcp_access.py and remote.sh update (on the remote
# host, in the shipped tree) all write it into .env when it is absent. remote.sh update also
# calls it by name, before the build, so the line is said.
#
# AN OPERATOR'S VALUE IS KEPT: a non-empty BOSS_WORKER_MEM_LIMIT line in .env is never changed;
# with none, an exported BOSS_WORKER_MEM_LIMIT is what gets written. When Docker's memory cannot
# be read nothing is written (compose's 512m stays, and Setup's system doctor names it), so an
# unreadable Docker never seals the small default into .env.
#
# Sourced: boss_worker_mem_limit_derive [DOCKER_MB]   prints e.g. 5734m (measures when no arg;
#                                                     prints nothing when it cannot measure)
#          boss_ensure_worker_mem_limit ENV_FILE      writes the line when absent; never fails
# Run:     worker_mem_limit.sh ENV_FILE               the same as ensure; says what it did.
# Messages go to stderr only: compose_files.sh's stdout is compose's -f arguments.

BOSS_WORKER_MEM_SHARE_PCT=35
BOSS_WORKER_MEM_MIN_MB=512
BOSS_WORKER_MEM_MAX_MB=8192

# The Docker engine's memory in MiB (`docker info` MemTotal: the VM's on Docker Desktop/Colima,
# the host's on Linux); nothing when it cannot be read. Tries sudo -n the way upgrade.sh does.
boss_docker_mem_mb() {
  local bytes
  bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null </dev/null || true)"
  if ! [[ "$bytes" =~ ^[0-9]+$ ]] || [[ "$bytes" -eq 0 ]]; then
    bytes="$(sudo -n docker info --format '{{.MemTotal}}' 2>/dev/null </dev/null || true)"
  fi
  [[ "$bytes" =~ ^[0-9]+$ ]] && [[ "$bytes" -gt 0 ]] || return 0
  echo $(( bytes / 1048576 ))
}

boss_worker_mem_limit_derive() {
  local mb="${1:-}" worker
  [[ -n "$mb" ]] || mb="$(boss_docker_mem_mb)"
  [[ "$mb" =~ ^[0-9]+$ ]] && [[ "$mb" -gt 0 ]] || return 0
  worker=$(( mb * BOSS_WORKER_MEM_SHARE_PCT / 100 ))
  [[ "$worker" -lt "$BOSS_WORKER_MEM_MIN_MB" ]] && worker=$BOSS_WORKER_MEM_MIN_MB
  [[ "$worker" -gt "$BOSS_WORKER_MEM_MAX_MB" ]] && worker=$BOSS_WORKER_MEM_MAX_MB
  echo "${worker}m"
}

# The value of BOSS_WORKER_MEM_LIMIT in ENV_FILE (the last line wins, as compose reads it),
# quotes and spaces stripped; empty when absent or empty.
boss_worker_mem_limit_in() {
  local raw
  raw="$(grep -E '^[[:space:]]*BOSS_WORKER_MEM_LIMIT=' "$1" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  printf '%s' "$raw" | tr -d "\"' \t\r"
}

boss_ensure_worker_mem_limit() {
  local env_file="$1" value how tmp
  [[ -f "$env_file" ]] || return 0
  [[ -z "$(boss_worker_mem_limit_in "$env_file")" ]] || return 0
  if [[ -n "${BOSS_WORKER_MEM_LIMIT:-}" ]]; then
    value="$BOSS_WORKER_MEM_LIMIT"; how="the value exported in this shell"
  else
    local mb; mb="$(boss_docker_mem_mb)"
    value="$(boss_worker_mem_limit_derive "$mb")"
    if [[ -z "$value" ]]; then
      echo "BOSS_WORKER_MEM_LIMIT: Docker's memory could not be read, so the worker keeps compose's 512m (one agent at a time); set BOSS_WORKER_MEM_LIMIT in $env_file (e.g. 4g) and run boss update." >&2
      return 0
    fi
    how="${BOSS_WORKER_MEM_SHARE_PCT}% of Docker's $(awk -v m="$mb" 'BEGIN { printf "%.1f", m / 1024 }') GB"
  fi
  tmp="$env_file.workermem.$$"
  if { grep -vE '^[[:space:]]*BOSS_WORKER_MEM_LIMIT=' "$env_file" || true; } > "$tmp" 2>/dev/null; then
    if [[ -s "$tmp" ]] && [[ -n "$(tail -c 1 "$tmp")" ]]; then printf '\n' >> "$tmp"; fi
    printf 'BOSS_WORKER_MEM_LIMIT=%s\n' "$value" >> "$tmp"
    # cat >, not mv: the file keeps its owner and mode (.env is 600).
    if cat "$tmp" > "$env_file" 2>/dev/null; then
      rm -f "$tmp"
      echo "BOSS_WORKER_MEM_LIMIT=$value written to $(basename "$env_file") ($how): the worker's cap for agents at once." >&2
      return 0
    fi
  fi
  rm -f "$tmp"
  echo "BOSS_WORKER_MEM_LIMIT: could not write $env_file; the worker keeps compose's 512m (one agent at a time)." >&2
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -uo pipefail
  [[ $# -eq 1 ]] || { echo "usage: worker_mem_limit.sh ENV_FILE" >&2; exit 2; }
  [[ -f "$1" ]] || { echo "worker_mem_limit.sh: no $1" >&2; exit 2; }
  before="$(boss_worker_mem_limit_in "$1")"
  boss_ensure_worker_mem_limit "$1"
  [[ -z "$before" ]] || echo "BOSS_WORKER_MEM_LIMIT=$before kept (already in $(basename "$1"))." >&2
  exit 0
fi
