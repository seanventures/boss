# shellcheck shell=bash
# NO TEST TOUCHES THE REAL HOME — the shell runners' half (the pytest half is
# engine/boss_engine/dev/test_home.py). Source it, then call boss_test_home_enter before running
# any test: HOME (and the XDG directories, and git's global config) become a fresh temporary
# directory, so "$HOME/boss-backups", "$HOME/.boss", `~` and an install's default paths resolve
# inside it, never in the real home (2026-12-03: a test run trimmed the operator's ~/boss-backups).
# BOSS's own path overrides (BOSS_BACKUP_DIR, BOSS_INSTALL_DIR) are dropped for the run. It
# refuses to go on if HOME still names the real home. The directory is removed on exit.

boss_test_home_real() {
  # The account's home from the password database, whatever HOME says now.
  local who
  who="$(id -un 2>/dev/null)" || return 0
  eval "printf '%s' ~$who" 2>/dev/null
}

boss_test_home_enter() {
  local real dir
  real="$(boss_test_home_real)"
  # Python finds the user's site-packages (pip install --user) from HOME when it starts: pinned
  # here, before HOME moves, so every Python the tests start still imports them (a SAML guard
  # failed on `import lxml` under the temporary HOME, 2026-12-04).
  if [ -z "${PYTHONUSERBASE:-}" ] && command -v python3 >/dev/null 2>&1; then
    PYTHONUSERBASE="$(python3 -c 'import site; print(site.getuserbase())' 2>/dev/null || true)"
    [ -z "$PYTHONUSERBASE" ] || export PYTHONUSERBASE
  fi
  dir="$(mktemp -d "${TMPDIR:-/tmp}/boss-test-home.XXXXXX")" || {
    printf 'test_home: could not make a temporary HOME; not running tests\n' >&2
    return 1
  }
  BOSS_TEST_HOME="$(cd "$dir" && pwd -P)"
  export BOSS_TEST_HOME
  export HOME="$BOSS_TEST_HOME"
  export XDG_CONFIG_HOME="$HOME/.config" XDG_CACHE_HOME="$HOME/.cache"
  export XDG_DATA_HOME="$HOME/.local/share" XDG_STATE_HOME="$HOME/.local/state"
  printf '[user]\n\tname = BOSS Test\n\temail = boss-test@example.invalid\n[init]\n\tdefaultBranch = main\n' \
    > "$HOME/.gitconfig"
  export GIT_CONFIG_GLOBAL="$HOME/.gitconfig"
  unset BOSS_BACKUP_DIR BOSS_INSTALL_DIR BOSS_HOME
  # The runner's OWN docker calls (the test Postgres) keep the Docker CLI's context, which lives in
  # the real ~/.docker: through this function, which no test process inherits (the tests see the
  # temporary HOME's Docker config, i.e. none).
  _BOSS_RUNNER_DOCKER_CONFIG="${DOCKER_CONFIG:-}"
  if [ -z "$_BOSS_RUNNER_DOCKER_CONFIG" ] && [ -n "$real" ] && [ -d "$real/.docker" ]; then
    _BOSS_RUNNER_DOCKER_CONFIG="$real/.docker"
  fi
  unset DOCKER_CONFIG
  docker() {
    if [ -n "$_BOSS_RUNNER_DOCKER_CONFIG" ]; then
      DOCKER_CONFIG="$_BOSS_RUNNER_DOCKER_CONFIG" command docker "$@"
    else
      command docker "$@"
    fi
  }
  if [ -n "$real" ] && [ "$real" != "/" ]; then
    case "$HOME/" in
      "$real/"|"$real"/boss*|"$real"/.boss*)
        printf 'test_home: HOME still names the real home (%s); not running tests\n' "$real" >&2
        return 1 ;;
    esac
  fi
  # shellcheck disable=SC2064 — the directory is fixed now, on purpose.
  trap "rm -rf '$BOSS_TEST_HOME'" EXIT
}
