#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# THE ONE COMPOSE-FILE RESOLVER. Every path that creates or recreates BOSS's containers (boss.sh,
# install.sh, upgrade.sh, rollback.sh, restore.sh, remote.sh update, checkup.sh --repair,
# self_fix_installer.py, mcp_access.py) gets its `-f` arguments here, so an install's opt-ins
# survive every lifecycle step. Before, only `boss` knew about the engine-sandbox overlay and a
# rollback, restore, remote update or self-fix install silently recreated the containers without
# it.
#
# Engine inner-sandbox support (docs/community/ENGINE_SANDBOX.md) is read from the install's .env
# ONLY, never from the shell's environment:
#
#   BOSS_ENGINE_INNER_SANDBOX=            off (the default): the base compose file alone
#   BOSS_ENGINE_INNER_SANDBOX=seccomp     + BOSS's seccomp profile (Docker Desktop, no AppArmor)
#   BOSS_ENGINE_INNER_SANDBOX=seccomp+apparmor
#                                         + the AppArmor profile boss-engine (Colima, Ubuntu)
#
# When it is on, the overlay is written to <install>/.boss/engine-sandbox.compose.yml with the
# seccomp file's absolute path (Compose does not resolve a relative seccomp= path). It applies to
# api, worker, runner and build-runner, the services that run coding engines, and adds only security_opt and
# one environment variable: never a capability, privileged, or an unconfined profile.
#
# Sourced: boss_compose_files INSTALL_DIR [ENV_FILE] sets the array BOSS_COMPOSE_FILES.
# Run:     compose_files.sh INSTALL_DIR [ENV_FILE] prints the arguments, one per line.
# INSTALL_DIR is used as given in the -f paths ("." gives relative ones).

boss_engine_sandbox_mode() {
  local env_file="$1" raw
  raw="$(grep -E '^[[:space:]]*BOSS_ENGINE_INNER_SANDBOX=' "$env_file" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  raw="$(printf '%s' "$raw" | tr -d "\"' \t\r" | tr '[:upper:]' '[:lower:]')"
  case "$raw" in
    ""|0|off|false|no|none) echo off ;;
    seccomp) echo seccomp ;;
    seccomp+apparmor|apparmor+seccomp) echo seccomp+apparmor ;;
    *)
      echo "BOSS_ENGINE_INNER_SANDBOX=$raw in $env_file is not one of: seccomp, seccomp+apparmor (or empty for off). docs/community/ENGINE_SANDBOX.md" >&2
      return 1 ;;
  esac
}

_boss_yaml_path() {  # a YAML double-quoted scalar Compose will not interpolate
  local s="$1"
  s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; s="${s//\$/\$\$}"
  printf '"%s"' "$s"
}

boss_compose_files() {
  local dir="$1" env_file="${2:-$1/.env}" mode abs overlay tmp prefix
  prefix="${dir%/}/"; [[ "$dir" != . ]] || prefix=""
  BOSS_COMPOSE_FILES=(-f "${prefix}scripts/install/community-compose.yml")
  # Preserve the local host companion's existing trust configuration on lifecycle operations.
  if [[ -f "$env_file" ]] && grep -qx 'BOSS_PERSONAL_MCP_OVERLAY=1' "$env_file"; then
    local personal="${prefix}.boss/personal-mcp.compose.yml"
    [[ -f "$personal" ]] || { echo "Configured host companion overlay is missing: $personal" >&2; return 1; }
    BOSS_COMPOSE_FILES+=(-f "$personal")
  fi
  # A runtime that cannot LOWER a container's OOM score (nested Docker, rootless and hardened
  # setups: the write to /proc/self/oom_score_adj needs CAP_SYS_RESOURCE the runtime does not
  # have) refuses to create every service community-compose.yml protects with a negative
  # oom_score_adj. The installer detects that exact refusal at first start and records
  # BOSS_NO_NEGATIVE_OOM=1 in .env; from then on every lifecycle command overrides the negative
  # values to 0 (positive ones still apply: builds die before BOSS's own services). The trade is
  # reduced OOM protection for db/api on such a machine, never a failed install.
  if [[ -f "$env_file" ]] && grep -qx 'BOSS_NO_NEGATIVE_OOM=1' "$env_file"; then
    local oom_abs oom_tmp
    oom_abs="$(cd "$dir" && pwd -P)" || return 1
    mkdir -p "$oom_abs/.boss" || return 1
    oom_tmp="$oom_abs/.boss/.no-negative-oom.compose.yml.$$"
    awk 'BEGIN { print "# Generated from BOSS_NO_NEGATIVE_OOM=1 in .env by scripts/install/compose_files.sh:"
                 print "# this machine cannot lower a container'\''s OOM score, so the negative oom_score_adj"
                 print "# values are overridden to 0. Rewritten on every lifecycle command; edit .env, not this."
                 print "services:" }
         /^  [A-Za-z0-9_-]+:[[:space:]]*$/ { svc=$1; sub(/:$/, "", svc) }
         /^    oom_score_adj:[[:space:]]*-/ { if (svc != "") { print "  " svc ":"; print "    oom_score_adj: 0" } }
    ' "$oom_abs/scripts/install/community-compose.yml" > "$oom_tmp" &&
      mv -f "$oom_tmp" "$oom_abs/.boss/no-negative-oom.compose.yml" || { rm -f "$oom_tmp"; return 1; }
    BOSS_COMPOSE_FILES+=(-f "${prefix}.boss/no-negative-oom.compose.yml")
  fi
  # BOSS's built-in TLS proxy (BOSS_TLS=internal|files, opt-in; docs/community/tls.md):
  # tls_proxy.py writes .boss/tls/Caddyfile and the overlay from .env. Off: nothing is added and a
  # stale overlay is removed, so turning TLS off in .env takes the proxy away on the next start.
  local tls_abs tls_raw tls_overlay
  tls_abs="$(cd "$dir" && pwd -P)" || return 1
  tls_raw=""
  [[ ! -f "$env_file" ]] || tls_raw="$(grep -E '^[[:space:]]*BOSS_TLS=' "$env_file" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  tls_raw="$(printf '%s' "${tls_raw%%#*}" | tr -d "\"' \t\r" | tr '[:upper:]' '[:lower:]')"
  case "$tls_raw" in
    ""|0|off|false|no|none) rm -f "$tls_abs/.boss/tls-proxy.compose.yml" ;;
    *)
      [[ -f "$tls_abs/scripts/install/tls_proxy.py" ]] || {
        echo "BOSS_TLS is set but $tls_abs/scripts/install/tls_proxy.py is missing" >&2; return 1; }
      command -v python3 >/dev/null 2>&1 || {
        echo "BOSS_TLS is set and needs python3 on this machine to write the proxy's config" >&2; return 1; }
      if tls_overlay="$(python3 "$tls_abs/scripts/install/tls_proxy.py" render "$tls_abs" "$env_file")"; then
        [[ -z "$tls_overlay" ]] || BOSS_COMPOSE_FILES+=(-f "${prefix}.boss/tls-proxy.compose.yml")
      else
        case "${BOSS_COMPOSE_VERB:-}" in
          stop|down|ps|logs|exec|kill|rm|top|port|pause|unpause|images|config|ls|cp|events|version)
            echo "Warning: BOSS's TLS proxy is not configured (above); fix $env_file before the next start." >&2
            [[ ! -f "$tls_abs/.boss/tls-proxy.compose.yml" ]] ||
              BOSS_COMPOSE_FILES+=(-f "${prefix}.boss/tls-proxy.compose.yml") ;;
          *)
            echo "Fix the BOSS_TLS settings in $env_file (above). docs/community/tls.md" >&2
            return 1 ;;
        esac
      fi ;;
  esac
  # Host folders "This machine" config targets write into (BOSS_CONFIG_TARGET_DIRS, opt-in):
  # config_target_dirs.sh validates them and writes the overlay; unset, nothing is added.
  local ct_abs ct_out
  ct_abs="$(cd "$dir" && pwd -P)" || return 1
  if [[ -f "$ct_abs/scripts/install/config_target_dirs.sh" ]]; then
    # shellcheck source=config_target_dirs.sh
    source "$ct_abs/scripts/install/config_target_dirs.sh"
    # A command that creates no container (stop, down, ps, logs, exec, …: BOSS_COMPOSE_VERB, set by
    # `boss`) never stops on a refused folder: it goes on without the mount, and says so.
    if ct_out="$(boss_config_target_overlay "$ct_abs" "$env_file")"; then
      [[ -z "$ct_out" ]] || BOSS_COMPOSE_FILES+=(-f "${prefix}.boss/config-targets.compose.yml")
    else
      case "${BOSS_COMPOSE_VERB:-}" in
        stop|down|ps|logs|exec|kill|rm|top|port|pause|unpause|images|config|ls|cp|events|version)
          echo "Warning: the BOSS_CONFIG_TARGET_DIRS folders are not mounted (above); fix $env_file before the next start." >&2 ;;
        *)
          echo "Fix BOSS_CONFIG_TARGET_DIRS in $env_file (above). docs/community/DEPLOY_CONFIG.md" >&2
          return 1 ;;
      esac
    fi
  fi
  mode="$(boss_engine_sandbox_mode "$env_file")" || return 1
  [[ "$mode" != off ]] || return 0
  abs="$(cd "$dir" && pwd -P)" || return 1
  [[ -f "$abs/scripts/sandbox/engine-seccomp.json" ]] || {
    echo "BOSS_ENGINE_INNER_SANDBOX is set but $abs/scripts/sandbox/engine-seccomp.json is missing" >&2
    return 1; }
  overlay="${prefix}.boss/engine-sandbox.compose.yml"
  mkdir -p "$abs/.boss" || return 1
  tmp="$abs/.boss/.engine-sandbox.compose.yml.$$"
  {
    echo "# Generated from BOSS_ENGINE_INNER_SANDBOX=$mode in .env by scripts/install/compose_files.sh."
    echo "# Rewritten on every lifecycle command; edit .env, not this file. docs/community/ENGINE_SANDBOX.md"
    echo "x-boss-engine-sandbox: &boss-engine-sandbox"
    echo "  security_opt:"
    echo "    - $(_boss_yaml_path "seccomp=$abs/scripts/sandbox/engine-seccomp.json")"
    [[ "$mode" != seccomp+apparmor ]] || echo "    - \"apparmor=boss-engine\""
    echo "  environment:"
    echo "    BOSS_ENGINE_INNER_SANDBOX: \"$mode\""
    echo "services:"
    echo "  api: *boss-engine-sandbox"
    echo "  worker: *boss-engine-sandbox"
    echo "  runner: *boss-engine-sandbox"
    echo "  build-runner: *boss-engine-sandbox"
  } > "$tmp" && mv -f "$tmp" "$abs/.boss/engine-sandbox.compose.yml" || { rm -f "$tmp"; return 1; }
  BOSS_COMPOSE_FILES+=(-f "$overlay")
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  [[ $# -ge 1 ]] || { echo "usage: compose_files.sh INSTALL_DIR [ENV_FILE]" >&2; exit 2; }
  boss_compose_files "$@" || exit 1
  printf '%s\n' "${BOSS_COMPOSE_FILES[@]}"
fi
