#!/usr/bin/env bash
# THE BUILD RUNNER'S LIFECYCLE (Phase 0b-A, docs/community/BUILD_RUNNER.md).
#
# The build-runner service hosts every running build, so an upgrade must never recreate it while
# a build runs. It lives in its own compose profile (a plain `up -d` leaves it alone), and every
# lifecycle path (install.sh — and so upgrade.sh —, `boss update`/apply_env, remote.sh update)
# calls `swap` after the api is recreated:
#
#   * not running          -> start it;
#   * running, nothing in it -> recreate it now, on the current image and .env;
#   * running builds        -> DRAIN it (it starts no new build; new requests wait on disk) and
#                              recreate it in the background once its builds are done, or after
#                              BOSS_BUILD_RUNNER_SWAP_HOURS (default 2) at the latest, when the
#                              builds left resume from their checkpoints in the new runner.
#
#   build_runner.sh swap -- docker compose -f ... --env-file .env [--profile ...]
#   build_runner.sh status -- docker compose ...
#
# Sourced, `boss_build_runner_swap COMPOSE...` does the same.

boss_build_runner_running() {
  "$@" --profile build-runner ps --status running --services </dev/null 2>/dev/null | grep -qx build-runner
}

boss_build_runner_idle() {
  "$@" --profile build-runner exec -T build-runner python -m apps.api.build_runner status --idle \
    </dev/null >/dev/null 2>&1
}

boss_build_runner_recreate() {
  "$@" --profile build-runner up -d --no-deps --no-build --force-recreate build-runner </dev/null
}

boss_build_runner_swap() {
  if ! boss_build_runner_running "$@"; then
    echo "build-runner: starting it (builds run there, apart from the api)"
    "$@" --profile build-runner up -d --no-deps --no-build build-runner </dev/null
    return $?
  fi
  if boss_build_runner_idle "$@"; then
    echo "build-runner: no build running; recreating it on the new image"
    boss_build_runner_recreate "$@"
    return $?
  fi
  local hours="${BOSS_BUILD_RUNNER_SWAP_HOURS:-2}" log="${BOSS_BUILD_RUNNER_SWAP_LOG:-.boss/build-runner-swap.log}"
  "$@" --profile build-runner exec -T build-runner python -m apps.api.build_runner drain \
    </dev/null >/dev/null 2>&1 || true
  echo "build-runner: builds are running; it takes no new build and is recreated on the new image"
  echo "              when they finish (at most ${hours} h; then they resume from their checkpoints)."
  mkdir -p "$(dirname "$log")" 2>/dev/null || true
  # A subshell, not `bash -c`: it keeps the caller's functions (boss.sh passes its `compose`).
  (
    trap '' HUP
    deadline=$(( $(date +%s) + hours * 3600 ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
      boss_build_runner_idle "$@" && break
      sleep 30
    done
    echo "$(date -u +%FT%TZ) recreating build-runner"
    boss_build_runner_recreate "$@"
  ) >>"$log" 2>&1 </dev/null &
  disown 2>/dev/null || true
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -uo pipefail
  verb="${1:-}"; shift || true
  [[ "${1:-}" == "--" ]] && shift
  [[ $# -gt 0 ]] || { echo "usage: build_runner.sh swap|status -- COMPOSE..." >&2; exit 2; }
  case "$verb" in
    swap) boss_build_runner_swap "$@" ;;
    status) "$@" --profile build-runner exec -T build-runner python -m apps.api.build_runner status </dev/null ;;
    *) echo "usage: build_runner.sh swap|status -- COMPOSE..." >&2; exit 2 ;;
  esac
fi
