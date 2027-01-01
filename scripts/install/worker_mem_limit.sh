#!/usr/bin/env bash
# THE WORKER'S MEMORY CAP, ON EVERY PATH THAT (RE)CREATES IT (BOSSAPP-1512, BOSSAPP-1540).
#
# A workflow's parallel agent steps think in the worker container (a CLI brain ~300 MB each), and
# light admission counts agents against the cap the worker reports. compose's fallback is
# `mem_limit: ${BOSS_WORKER_MEM_LIMIT:-512m}`: one CLI-sized agent at a time. Only install.sh used
# to derive the value, so an install upgraded with `remote.sh update` (which never runs
# install.sh) kept 512m — boss-1, 2026-11-29: one agent at once instead of ~16.
#
# The derivation lives here, once: the worker's share in host_sizing.py's profiles (Phase 0b-B:
# every container's cap sums to the machine), 768m below 15 GB of Docker memory, 3g from 15 GB
# (~10 CLI-sized agents), 8g from 28 GB. test_host_memory_is_sized_for_every_container checks
# these numbers against host_sizing.py. It is called by name from the paths that create
# or recreate the worker: install.sh (and so upgrade.sh and `boss update`), `boss` when it runs
# `compose up`, rollback.sh, checkup.sh --repair, self_fix_installer.py's `up`, and remote.sh
# update (on the remote host). Read-only commands (`boss status`, logs, the resolver
# compose_files.sh) never call it, so they never touch Docker's info or .env.
#
# AN OPERATOR'S VALUE IS KEPT: a non-empty BOSS_WORKER_MEM_LIMIT line in .env (`export ` prefix
# allowed) is never changed here (host_mem_limits.sh re-sizes it only while it is the value this
# helper recorded in .env.mem-auto, i.e. BOSS's own, when Docker's memory changes); with none, an exported BOSS_WORKER_MEM_LIMIT is what gets written.
# When Docker's memory cannot be read nothing is written (compose's 512m stays, and Setup's system
# doctor names it), so an unreadable Docker never seals the small default into .env.
#
# .ENV HOLDS EVERY SECRET, SO IT IS NEVER REWRITTEN: the line is APPENDED (compose reads the last
# one, so an earlier empty line is harmless), after a newline when the file lacks a final one,
# under a mkdir lock, with no temporary copy. A failed append leaves at most that newline.
#
# Which Docker: BOSS_DOCKER_CMD (the command the caller resolved, e.g. "sudo -n docker --host
# unix:///var/run/docker.sock"); else `docker` on DOCKER_CONTEXT, or the .env's
# BOSS_DOCKER_CONTEXT when the shell names none; else `sudo -n docker` on the default socket.
#
# Sourced: boss_worker_mem_limit_derive [DOCKER_MB]   prints e.g. 5734m (measures when no arg;
#                                                     prints nothing when it cannot measure)
#          boss_ensure_worker_mem_limit ENV_FILE      appends the line when absent; never fails
# Run:     worker_mem_limit.sh ENV_FILE               the same as ensure; says what it did.
# Messages go to stderr only.

# host_sizing.PROFILE_FROM_MB / PROFILES["*"]["worker"], as (from MB, worker MB) pairs.
BOSS_WORKER_MEM_PROFILES="0:768 15360:3072 28672:8192"
_BOSS_WML_KEY='^[[:space:]]*(export[[:space:]]+)?BOSS_WORKER_MEM_LIMIT='

_boss_wml_info() {  # MemTotal bytes from `<docker words...> info`, or nothing
  "$@" info --format '{{.MemTotal}}' 2>/dev/null </dev/null || true
}

# The Docker engine's memory in MiB (the VM's on Docker Desktop/Colima, the host's on Linux);
# nothing when it cannot be read. ENV_FILE (optional) supplies BOSS_DOCKER_CONTEXT.
boss_docker_mem_mb() {
  local env_file="${1:-}" bytes="" ctx
  if [[ -n "${BOSS_DOCKER_CMD:-}" ]]; then
    # shellcheck disable=SC2086 # the caller's resolved command, as words
    bytes="$(_boss_wml_info $BOSS_DOCKER_CMD)"
  else
    ctx="${DOCKER_CONTEXT:-}"
    if [[ -z "$ctx" && -z "${DOCKER_HOST:-}" && -n "$env_file" ]]; then
      ctx="$(grep -E '^[[:space:]]*(export[[:space:]]+)?BOSS_DOCKER_CONTEXT=' "$env_file" 2>/dev/null \
             | tail -n 1 | cut -d= -f2- | tr -d "\"' \t\r" || true)"
    fi
    if [[ -n "$ctx" ]]; then
      bytes="$(_boss_wml_info docker --context "$ctx")"
    else
      bytes="$(_boss_wml_info docker)"
      if ! [[ "$bytes" =~ ^[0-9]+$ ]] || [[ "$bytes" -eq 0 ]]; then
        bytes="$(_boss_wml_info sudo -n docker --host unix:///var/run/docker.sock)"
      fi
    fi
  fi
  [[ "$bytes" =~ ^[0-9]+$ ]] && [[ "$bytes" -gt 0 ]] || return 0
  echo $(( bytes / 1048576 ))
}

boss_worker_mem_limit_derive() {
  local mb="${1:-}" worker
  [[ -n "$mb" ]] || mb="$(boss_docker_mem_mb)"
  [[ "$mb" =~ ^[0-9]+$ ]] && [[ "$mb" -gt 0 ]] || return 0
  local pair worker=768
  for pair in $BOSS_WORKER_MEM_PROFILES; do
    [[ "$mb" -ge "${pair%%:*}" ]] && worker="${pair#*:}"
  done
  echo "${worker}m"
}

# The value of BOSS_WORKER_MEM_LIMIT in ENV_FILE (the last line wins, as compose reads it),
# quotes and spaces stripped; empty when absent or empty.
boss_worker_mem_limit_in() {
  local raw
  raw="$(grep -E "$_BOSS_WML_KEY" "$1" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  printf '%s' "$raw" | tr -d "\"' \t\r"
}

# THE CAPS BOSS WROTE ARE RECORDED (fix/memory-caps-follow-docker): ENV_FILE.mem-auto lists each
# cap a helper wrote as KEY=VALUE (no secret in it). A cap whose .env value is still the recorded
# one is BOSS's, and host_mem_limits.sh re-sizes it to Docker's memory on every start, upgrade
# and install; a cap edited by hand no longer matches and is the operator's, kept as it is.
boss_mem_auto_file() { printf '%s.mem-auto' "$1"; }

boss_mem_auto_value() {  # ENV_FILE KEY: the recorded value, or nothing
  local raw
  raw="$(grep -E "^$2=" "$(boss_mem_auto_file "$1")" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  printf '%s' "$raw" | tr -d "\"' \t\r"
}

# ENV_FILE KEY=VALUE...: record these caps as BOSS's (replacing their earlier record). The
# record holds no secret and is a few lines, so it is built first and written in one go (callers
# hold the .env lock). 0 only when it landed.
boss_mem_auto_record() {
  local env_file="$1" file pair keys="" body=""
  shift
  [[ $# -gt 0 ]] || return 0
  file="$(boss_mem_auto_file "$env_file")"
  for pair in "$@"; do keys="$keys|${pair%%=*}"; done
  [[ ! -f "$file" ]] || body="$(grep -Ev "^(${keys#|})=" "$file" 2>/dev/null || true)"
  [[ -z "$body" ]] || body+=$'\n'
  body+="$(printf '%s\n' "$@")"$'\n'
  { printf '%s' "$body"; } 2>/dev/null > "$file" || return 1
  chmod 600 "$file" 2>/dev/null || true
  return 0
}

_boss_wml_append() {  # ENV_FILE VALUE: append only, never rewrite; 0 only when the line landed
  local env_file="$1" value="$2"
  # stderr goes first, so a failed open says nothing in the shell's words (the caller says it).
  if [[ -s "$env_file" ]] && [[ -n "$(tail -c 1 "$env_file" 2>/dev/null)" ]]; then
    { printf '\n'; } 2>/dev/null >> "$env_file" || return 1
  fi
  { printf 'BOSS_WORKER_MEM_LIMIT=%s\n' "$value"; } 2>/dev/null >> "$env_file" || return 1
  # Prove it: the last value must now be the one written.
  [[ "$(boss_worker_mem_limit_in "$env_file")" == "$value" ]]
}

# ONE WRITER AT A TIME. mkdir is atomic; the holder writes "<pid> <token>" into it. A lock whose
# pid is gone (or, with no owner yet, older than a minute) is a killed writer's. Clearing it is a
# RENAME to a name of this run's own, which only one run can win for a given lock; the winner
# checks it took the stale lock it judged (same owner) and otherwise puts it back. The holder
# checks it still owns the lock right before it appends. 0: held; 1: busy; 2: cannot be made.
_boss_wml_lock() {
  local lock="$1" token="$2" i owner pid stale moved
  moved="$lock.stale.${token// /.}"
  for i in $(seq 1 100); do
    if mkdir "$lock" 2>/dev/null; then
      { printf '%s\n' "$token"; } 2>/dev/null > "$lock/owner" || { rmdir "$lock" 2>/dev/null; return 2; }
      return 0
    fi
    [[ -e "$lock" ]] || return 2          # mkdir failed with no lock there: full or read-only disk
    owner="$(cat "$lock/owner" 2>/dev/null || true)"; pid="${owner%% *}"
    stale=0
    if [[ -n "$pid" ]]; then
      kill -0 "$pid" 2>/dev/null || stale=1
    elif [[ -n "$(find "$lock" -maxdepth 0 -mmin +1 2>/dev/null)" ]]; then
      stale=1
    fi
    if [[ "$stale" -eq 1 ]] && mv "$lock" "$moved" 2>/dev/null; then
      if [[ "$(cat "$moved/owner" 2>/dev/null || true)" != "$owner" && ! -e "$lock" ]]; then
        mv "$moved" "$lock" 2>/dev/null   # a live lock taken by mistake goes back
      fi
      rm -rf "$moved" 2>/dev/null
      continue
    fi
    sleep 0.1
  done
  return 1
}

_boss_wml_owns() { [[ "$(cat "$1/owner" 2>/dev/null || true)" == "$2" ]]; }

_boss_wml_unlock() {
  _boss_wml_owns "$1" "$2" || return 0
  rm -f "$1/owner" 2>/dev/null; rmdir "$1" 2>/dev/null; return 0
}

boss_ensure_worker_mem_limit() {
  local env_file="$1" value how lock token i rc=0 name
  [[ -f "$env_file" ]] || return 0
  [[ -z "$(boss_worker_mem_limit_in "$env_file")" ]] || return 0
  if [[ -n "${BOSS_WORKER_MEM_LIMIT:-}" ]]; then
    value="$BOSS_WORKER_MEM_LIMIT"; how="the value exported in this shell"
  else
    local mb; mb="$(boss_docker_mem_mb "$env_file")"
    value="$(boss_worker_mem_limit_derive "$mb")"
    if [[ -z "$value" ]]; then
      echo "BOSS_WORKER_MEM_LIMIT: Docker's memory could not be read, so the worker keeps compose's 512m (one agent at a time); set BOSS_WORKER_MEM_LIMIT in $(basename "$env_file") (e.g. 4g) and run boss update." >&2
      return 0
    fi
    how="the host profile for Docker's $(awk -v m="$mb" 'BEGIN { printf "%.1f", m / 1024 }') GB"
  fi
  name="$(basename "$env_file")"
  if [[ ! -w "$env_file" ]]; then
    echo "BOSS_WORKER_MEM_LIMIT: $name is read-only, so it was left as it is; the worker keeps compose's 512m (one agent at a time). Add BOSS_WORKER_MEM_LIMIT=$value to it by hand and run boss update." >&2
    return 0
  fi
  lock="$env_file.workermem.lock"
  token="$$ ${RANDOM}${RANDOM}"
  for i in 1 2 3; do
    _boss_wml_lock "$lock" "$token"; rc=$?
    case "$rc" in
      1) echo "BOSS_WORKER_MEM_LIMIT: another run is writing $name; left as it is." >&2; return 0 ;;
      2) echo "BOSS_WORKER_MEM_LIMIT: no room to write next to $name (is the disk full?); left as it is, so the worker keeps compose's 512m." >&2; return 0 ;;
    esac
    # Another run may have written it while this one waited.
    if [[ -n "$(boss_worker_mem_limit_in "$env_file")" ]]; then
      _boss_wml_unlock "$lock" "$token"; return 0
    fi
    _boss_wml_owns "$lock" "$token" && break   # still ours: append; else wait again
    rc=3
  done
  [[ "$rc" -eq 0 ]] || { echo "BOSS_WORKER_MEM_LIMIT: could not hold the lock on $name; left as it is." >&2; return 0; }
  _boss_wml_append "$env_file" "$value" || rc=1
  # Derived here (not the operator's exported value): BOSS's, so it follows Docker's memory.
  if [[ "$rc" -eq 0 && -z "${BOSS_WORKER_MEM_LIMIT:-}" ]]; then
    boss_mem_auto_record "$env_file" "BOSS_WORKER_MEM_LIMIT=$value" || true
  fi
  _boss_wml_unlock "$lock" "$token"
  if [[ "$rc" -eq 0 ]]; then
    echo "BOSS_WORKER_MEM_LIMIT=$value written to $name ($how): the worker's cap for agents at once." >&2
  else
    echo "BOSS_WORKER_MEM_LIMIT: could not append to $name (is the disk full?); the worker keeps compose's 512m (one agent at a time)." >&2
  fi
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
