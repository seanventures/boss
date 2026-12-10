#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# boss — run one BOSS Community install's lifecycle from any directory.
#
# install.sh puts a small `boss` command on PATH that records the install directory and runs
# this file from that install, so the helper always matches the installed release. Every
# subcommand delegates to the reviewed helper that already does the job (checkup.sh,
# upgrade.sh, uninstall.sh, console_password.py, coding_subscriptions.py, connect_ollama.py);
# this file finds the install, chooses arguments, and writes exported provider keys into .env.
# It never prints a credential and never takes one as an argument.
set -euo pipefail
umask 077

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${BOSS_INSTALL_DIR:-$(cd "$SELF_DIR/../.." && pwd)}"

usage() {
  cat <<'EOF'
boss — manage this BOSS Community install

Usage: boss [--dir PATH] COMMAND [options]

Commands:
  mcp companion --config FILE [--check|--install]   Verify, run or install the workstation companion
  mcp pair [--copy]                 Pair this browser with the workstation companion
  mcp sync CLIENT --project ID [--config FILE] [--bind SOURCE=BOSS_NAME] [--apply]
                      Discover local Codex or Claude MCP servers. Default: export inventory JSON.
                      --link keeps the Mac inventory current. --publish takes a snapshot. --watch runs in foreground.
                      --apply publishes it to this BOSS project using your personal BOSS login.
  status              Install directory, release, services, and API health
  open                Print the Mission Control address
  stop                Stop every service of this install: web, monitoring and the optional
                      dev profiles too (test database, runner, toolchains). Data is kept
  start               Start the services this install has enabled, without a rebuild. The
                      optional dev profiles stay stopped: boss dev up / boss toolchains enable
  metatron [options]  Open Metatron, the BOSS terminal, on this machine (colours, keys and
                      the terminal's size work natively). Talks to the local API with the
                      host tools' key, never printed. Pass --rust for the native Rust
                      binary (default when installed; no Python needed), --legacy for the
                      Python TUI during retirement, or --install-binary to fetch and verify
                      the signed/checksummed release binary. --print 'COMMAND' [--json]
                      runs one command for scripts; --plain is plain text.
  password [reset]    Show the console password (terminal only), or rotate it
  doctor [--probe]    Check the install can do its job (runs checkup.sh). --repair lists the
                      known remedy for each failed check; --repair --apply runs the safe ones
                      (start what is stopped, restart a silent API) and checks again
  logs [-f] [SERVICE] Recent service logs (api, worker, web, db)
  connect [WHAT]      The Models step: find model keys, subscriptions, coding CLIs, and
                      Ollama on this machine, offer to connect each one (one question
                      each, terminal only), and when no model is usable offer to sign in
                      to a subscription or set up a free local model. Ends with a table.
                      --list               print what was found, change nothing
                      --summary            print the Models table only
                      --install-ollama     set up a local model end to end: install
                                           Ollama, start it, make it reachable from the
                                           containers, pull the model, connect it
                      --local-model NAME   the model to pull (default qwen2.5-coder:7b)
                      --no-local-model     never offer the local model
                      --rebind-ollama      allow moving an Ollama you already had from
                                           127.0.0.1 to the Docker bridge (Linux)
                      WHAT connects one explicitly:
                        keys    save provider keys exported in this shell into .env and
                                restart api and worker (OPENAI_, ANTHROPIC_, GOOGLE_, XAI_,
                                OPENROUTER_API_KEY; values are never printed or taken as
                                arguments)
                        codex   sign Codex in inside the BOSS container (terminal)
                        claude  sign Claude Code in inside the BOSS container (terminal)
                        grok    sign Grok Build in inside the BOSS container (terminal)
                        ollama  connect the Ollama on this machine as a BOSS model
                      A subscription signs in through the provider's own login inside
                      BOSS: open the link it prints and enter the code (Claude Code shows
                      a code to paste back). Then BOSS proves it with one test turn.
                      Nothing is copied from this machine.
                      --connect-found answers yes for everything found; a sign-in that
                      needs a person is still skipped without a terminal. --yes asks
                      nothing and installs nothing unless --install-ollama is given.
  upgrade [--to REF]  Back up, then move to the newest release (or REF). Never jumps to
                      main unless you installed from main or pass --to main. If the new
                      release cannot start, the previous one is put back (--no-rollback: don't).
                      Example: boss upgrade --to v1.4.0 (BOSS Community 1.4.0).
                      Also: --dry-run, --backup-dir PATH, --web, --no-web,
                      --channel stable|rc (follow final releases only, or release
                      candidates too; remembered in .boss-release)
  rollback            Put back the release that ran before the last upgrade, from the images
                      upgrade kept (prev-<tag>), in seconds and without a build. Refuses when
                      the upgrade changed the database schema, unless --restore-backup PATH
                      (the backup the upgrade printed) restores the pre-upgrade database first.
                      The kept images last BOSS_ROLLBACK_KEEP_HOURS (72) after a healthy
                      upgrade; then boss prune drops them and this names boss upgrade --to REF.
                      Also: --dry-run
  self-fix COMMAND    BOSS fixes itself: install the fixes you approved (scripts/install/
                      self_fix_installer.py). seed (record where BOSS is installed from
                      and mirror its source; every install and upgrade does it),
                      enable (enroll + watch as a service: what Govern › Self-fix asks
                      for; a development install does it itself),
                      enroll (this host's installer key, kept 0600, never printed),
                      watch [--once] (poll for approved installs; --install-service runs
                      it at login, --remove-service stops that), install SFX (run one
                      now), remove SFX / remove-all (run an approved removal), status,
                      plan-upgrade --to REF
  update              Re-apply configuration on the installed release: rerun the installer
                      so newly exported model keys and flags take effect. Does not change
                      the release. Accepts installer flags such as --web or --connect-found.
  uninstall [--purge] Stop BOSS and keep data. --purge also deletes data after a backup and
                      a typed confirmation, then removes the boss command the installer
                      put on PATH for this install. Also: --yes, --dry-run, --backup-dir PATH
  prune --yes [--dedicated]
                      Free disk BOSS used: stopped previews, unused preview images, BOSS image
                      tags other than the release and its prev-<tag> rollback point (that too
                      once past BOSS_ROLLBACK_KEEP_HOURS, 72, with a healthy API), the test
                      Postgres volume once no container uses it (boss dev up); caps the
                      build cache at BOSS_BUILD_CACHE_CAP_GB (10); above 75% disk on a BOSS-only
                      host (--dedicated) drops cache older than 72h too. Runs after every
                      upgrade and update. Without --yes it only says what it would remove.
  host-sample         macOS: post this Mac's swap and biggest memory users to BOSS's system
                      doctor, which cannot see past Docker Desktop's VM
  dev CMD             Developer tooling for the test Postgres (compose profile `dev`, db-test,
                      port 55700; never the install's database):
                        up | down             start or stop db-test; up prints the URL to export
                        sweep-test-db         drop boss_scratch_*_<stamp> databases and
                                              boss_test_*_<stamp> schemas older than 24 h, by the
                                              UTC stamp in the name, nothing else. --dry-run lists;
                                              --max-age-hours N; --include-unstamped also the API
                                              suite's legacy boss_test_<12 hex> schemas no session
                                              holds a lock in; --url for another test server
                        test-db-preflight     is max_locks_per_transaction big enough for the schema?
  steward CMD         The Infra Agent's host helper (pull-only; storage readings + signed, typed
                      cleanup jobs with a label gate): install | uninstall | status | run
  identity CMD        Named accounts, from the host shell:
                        setup-link            a new one-hour link to claim this BOSS (no Owner yet)
                        claim-status          claimed or not, and when the shared password stops
                        recover-owner --email E   a locked-out Owner gets back in (15-minute link)
                        host-key              issue a new key for these host tools (kept in .env)
                        legacy status         the shared credentials still in use, with end dates
                        posture | audit verify | migrate
  toolchains [list]   Build toolchains: which this install has (Python and Node always;
                      Java and Go on by default)
  toolchains enable java|go|security | disable java|go|security
                      Turn a toolchain on or off, keeping the others: saves
                      BOSS_TOOLCHAINS in .env (comma-separated, e.g. java,go), rebuilds the
                      api, worker and egress images and restarts them. With no BOSS_TOOLCHAINS line
                      the install has java,go. Java is a pinned Temurin JDK 21, Maven and
                      Gradle (about 0.5 GB); Go is Go 1.27 (about 0.25 GB); security
                      (opt-in) adds Semgrep, OSV-Scanner and OWASP ZAP on top of Java.
                      Turning off the last one saves BOSS_TOOLCHAINS=none, and that choice
                      is kept. See docs/community/TOOLCHAINS.md
  clone PROJECT [DIR] [--branch B] [--open]
                      A working copy of a local project's code (BOSS's git remote,
                      http://localhost:3000/git/PROJECT.git), in DIR (default ~/code/PROJECT).
                      Your personal access token (boss_pat_…: BOSS_TOKEN, the one boss login
                      stored, or asked once on the terminal; never the host tools' key) goes
                      to git's credential helper (the keychain on macOS), never into the URL
                      or .git/config. --open opens it in VS Code (or Finder).
  login [--with-token]
                      Keep your personal access token (make one in Account › Access tokens)
                      for this BOSS: asked hidden on the terminal, or read from stdin with
                      --with-token. BOSS checks it is a person's; it goes to git's credential
                      helper and is never printed.
  review comment N FILE:LINE "TEXT" [--severity must|should|nit]
  review list N | review reply N ID "TEXT" | review resolve N ID
                      Line comments on local change #N, in the same store as the console.
                      Run inside a working copy (the project is read from its remote) or
                      pass --project PROJECT. Signed by a person: the token boss clone or
                      boss login stored (or BOSS_TOKEN); refused without one.
  runs list|show|follow|tag|cancel|purge [--tag k=v] [--status S] [--workflow KEY] [--json]
                      Workflow runs from the terminal (scripts/install/boss_runs.py): find by
                      tag, status and workflow (--limit, --cursor, --all), show or follow one
                      run, tag one, and stop or purge every run a filter selects. cancel/purge
                      preview first and act for the count shown (asked, or --yes; --dry-run
                      only previews); purge needs --reason and is kept in the audit log.
                      --json prints the API's JSON for scripts. Signed by a person, like review
  targets list | targets hosts | targets add config --app NAME --env staging|production --dir PATH --health-url URL
                      Where this project deploys (scripts/install/boss_targets.py): list its
                      deploy targets or its machines and their host ids, or add a config folder
                      target ([--reload-command CMD] [--reload-url URL] [--host ID|NAME|ADDRESS]).
                      A run waiting on that target resumes by itself. Signed by a person, like
                      review; --json for scripts.
  check-onboarding [PATH] [--project P] [--default-branch] [--json]
                      Check a repository's .boss/ files before an onboarding run
                      (scripts/install/boss_check_onboarding.py): validators.yaml, the rulesets
                      and contract_tests.yaml, read by BOSS's own readers with this install's
                      sandbox allowlist, plus the project's config targets. PATH is a working
                      copy (default: here); --default-branch checks what is merged. Runs
                      nothing. Exit 1 when there are errors. Signed by a person.
  qa fault CASE --project P [--app A]
                      The test plan's fault cases, one command each (scripts/install/qa_fault.py):
                      clone a LOCAL test project, break its app the way ENT-CASE describes
                      (Node, Python or Go; another stack is refused), push it on
                      test/fault-<case> (BOSS opens a change) and say what to do next. Refuses
                      a project BOSS says ships to production. --list lists the cases;
                      --revert CASE puts it back (a revert change, or deletes the unmerged branch)
  qa disk-pressure warn|critical|floor|off [--hours H]
                      The low-disk cases (ENT-REC-29..31) without filling the disk: BOSS moves
                      the storage thresholds just above today's free space (only ever up),
                      marked on the Storage card, back by itself after H hours (24); off puts
                      back what the test moved. Refused on a production install
  qa report [--since T] [--project P] [--case ID] [--json]
                      The test ledger from BOSS's own records (read-only): one row per run of a
                      fault case — failure seen, green or draft change, time to fix, human
                      actions (unattended Y/N), the agent that acted, final state, diagnostics.
                      Markdown, or JSON with --json
  qa diagnostics RUN [--out FILE]
                      A run's diagnostics report (as Download diagnostics makes it, masked)
  version             Installed release and commit

Another install: boss --dir PATH. The installed boss command always runs its own install
and ignores an exported BOSS_INSTALL_DIR.
EOF
}

die() { printf 'boss: %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="${2:?--dir needs a path}"; shift 2 ;;
    -h|--help|help) usage; exit 0 ;;
    *) break ;;
  esac
done
[[ $# -gt 0 ]] || { usage; exit 0; }
COMMAND="$1"; shift

INSTALL_DIR="${INSTALL_DIR/#\~/$HOME}"
[[ -d "$INSTALL_DIR" ]] || die "no BOSS install at $INSTALL_DIR. Install with the one-line installer, or pass --dir."
INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"
ENV_FILE="$INSTALL_DIR/.env"
COMPOSE_FILE="$INSTALL_DIR/scripts/install/community-compose.yml"

need_install() {
  [[ -f "$COMPOSE_FILE" && -f "$ENV_FILE" ]] ||
    die "$INSTALL_DIR is not an installed BOSS Community checkout (.env or compose file missing)."
}

# .env is data, not shell code.
env_value() { grep -m 1 "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true; }
# The Docker context this install was made with (install.sh saves BOSS_DOCKER_CONTEXT): a Mac with
# Colima beside Docker Desktop otherwise acts on whichever daemon the shell happens to select.
if [[ -z "${DOCKER_CONTEXT:-}${DOCKER_HOST:-}" ]]; then
  _boss_saved_context="$(env_value BOSS_DOCKER_CONTEXT)"
  [[ -z "$_boss_saved_context" ]] || export DOCKER_CONTEXT="$_boss_saved_context"
fi

# THIS INSTALL'S COMPOSE PROJECT comes from its own .env (install.sh writes it), and it wins over
# whatever the shell exported: `boss` run for one install must never act on another's
# containers, volumes or database (stranger test, rc10.27: a second install's project name was
# never saved, so every later `boss` command fell back to boss-community, the FIRST install).
# Exported here, so every helper this command runs (checkup, backup, upgrade, uninstall) uses it.
# An .env from before the name was recorded: the shell's value, else the default.
_project="$(env_value COMPOSE_PROJECT_NAME)"
export COMPOSE_PROJECT_NAME="${_project:-${COMPOSE_PROJECT_NAME:-boss-community}}"
unset _project

# ---- scoped sudo Docker fallback ------------------------------------------
# Keep this small boundary identical in the installer and lifecycle helpers.
# sudo resets selection variables and uses root's Docker configuration.
boss_sudo_scope_safe() {
  _boss_docker_os="$(uname -s)" || return 1
  [ "$_boss_docker_os" = Linux ] || return 1
  [ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}${DOCKER_CONFIG:-}${DOCKER_TLS:-}${DOCKER_TLS_VERIFY:-}${DOCKER_CERT_PATH:-}" ] || return 1
  if [ "${2:-}" != restore ]; then
  [ "${COMPOSE_PROJECT_NAME:-boss-community}" = boss-community ] || return 1
  [ "${BOSS_COMMUNITY_IMAGE_TAG:-boss-community}" = boss-community ] || return 1
  if [ -f "$1" ]; then
    [ -r "$1" ] || return 1
    awk '
      NR == 1 { sub(/^\357\273\277/, "") }
      /^[[:space:]]*(export[[:space:]]+)?(COMPOSE_PROJECT_NAME|BOSS_COMMUNITY_IMAGE_TAG)([[:space:]]|=|:|$)/ {
        if ($0 !~ /^(COMPOSE_PROJECT_NAME|BOSS_COMMUNITY_IMAGE_TAG)=(boss-community)?$/) exit 1
        split($0, field, "="); if (seen[field[1]]++) exit 1
      }
    ' "$1" || return 1
  fi
  fi
  _boss_docker_context="$(docker context show 2>/dev/null)" || return 1
  [ "$_boss_docker_context" = default ] || return 1
  _boss_docker_endpoint="$(docker context inspect default --format '{{.Endpoints.docker.Host}}' 2>/dev/null)" || return 1
  [ "$_boss_docker_endpoint" = unix:///var/run/docker.sock ]
}
# A Mac or Windows has no sudo fallback: there, "Docker is unavailable" means Docker Desktop or the Colima
# profile is not running (or DOCKER_CONTEXT names another daemon). Say that, not the sudo text.
# Prints the guidance and returns 0 on macOS; returns 1 elsewhere (the caller then goes on).
boss_docker_unavailable_hint() {
  case "$(uname -s 2>/dev/null)" in Darwin|Windows) ;; *) return 1 ;; esac
  _boss_docker_context="$(docker context show 2>/dev/null || true)"
  echo "Docker is not running for the selected context${_boss_docker_context:+ ($_boss_docker_context)}. Start Docker Desktop, or your Colima profile (colima start <profile>), check 'docker context ls' and 'docker info', then run this again. See docs/community/COLIMA.md." >&2
  return 0
}
# ---- end scoped sudo Docker fallback --------------------------------------

docker_cmd() {
  if docker info >/dev/null 2>&1; then
    DOCKER=(docker)
  elif boss_docker_unavailable_hint; then
    exit 1
  elif boss_sudo_scope_safe "$ENV_FILE" && command -v sudo >/dev/null 2>&1 && sudo -n docker --host unix:///var/run/docker.sock info >/dev/null 2>&1; then
    DOCKER=(sudo -n docker --host unix:///var/run/docker.sock)
  else
    die "Docker is unavailable. Cannot safely use sudo for this Docker selection. Use direct Docker access for custom projects, contexts or connection settings."
  fi
}

compose() {
  docker_cmd
  # The company CA the containers mount read-only (installer's copy of BOSS_EXTRA_CA_FILE; empty
  # when none). Present before Compose runs, or Docker would create a directory in its place.
  [[ -e "$INSTALL_DIR/.boss/extra-ca.pem" ]] || { mkdir -p "$INSTALL_DIR/.boss" && : > "$INSTALL_DIR/.boss/extra-ca.pem" && chmod 644 "$INSTALL_DIR/.boss/extra-ca.pem"; } 2>/dev/null || true
  local profiles=()
  # The -f files come from the one resolver every lifecycle path uses (engine inner-sandbox
  # overlay when .env opts in; docs/community/ENGINE_SANDBOX.md).
  local BOSS_COMPOSE_FILES=(-f "$COMPOSE_FILE")
  # The compose verb, known before the files are resolved: a stop or a down never fails on a
  # refused BOSS_CONFIG_TARGET_DIRS folder (compose_files.sh).
  local _verb="" _a _skip=0
  for _a in "$@"; do
    if [[ "$_skip" -eq 1 ]]; then _skip=0; continue; fi
    case "$_a" in --profile) _skip=1 ;; -*) ;; *) _verb="$_a"; break ;; esac
  done
  if [[ -f "$INSTALL_DIR/scripts/install/compose_files.sh" ]]; then
    # shellcheck source=compose_files.sh
    source "$INSTALL_DIR/scripts/install/compose_files.sh"
    BOSS_COMPOSE_VERB="$_verb" boss_compose_files "$INSTALL_DIR" "$ENV_FILE" || die "fix $ENV_FILE (above), then run this again."
  fi
  # `up` (re)creates the worker: its memory cap goes into .env first when absent (BOSSAPP-1540),
  # measured on the Docker resolved above. Read-only commands never get here with `up`.
  if [[ "$_verb" == up && -f "$INSTALL_DIR/scripts/install/worker_mem_limit.sh" ]]; then
    BOSS_DOCKER_CMD="${DOCKER[*]}" bash "$INSTALL_DIR/scripts/install/worker_mem_limit.sh" "$ENV_FILE" || true
  fi
  [[ "$(env_value BOSS_COMMUNITY_WEB_ENABLED)" == 0 ]] || profiles+=(--profile web)
  [[ "$(env_value BOSS_COMMUNITY_SECRET_STORE)" != infisical ]] || profiles+=(--profile secrets)
  # The local test inbox runs only on an install that opted in (install.sh --with-mailpit).
  [[ -z "$(env_value BOSS_EMAIL_DEV_INBOX)" ]] || profiles+=(--profile mail)
  # `compose --build-images "svc svc"`: build them the installer's way (BOSSAPP-1458): each image
  # once, image families together, the finished family's cache dropped on a small disk.
  if [[ "${1:-}" == --build-images && -f "$INSTALL_DIR/scripts/install/build_images.sh" ]]; then
    COMPOSE_PROJECT_NAME="$COMPOSE_PROJECT_NAME" \
    BOSS_COMMUNITY_IMAGE_TAG="${BOSS_COMMUNITY_IMAGE_TAG:-$COMPOSE_PROJECT_NAME}" \
      bash "$INSTALL_DIR/scripts/install/build_images.sh" --dir "$INSTALL_DIR" --only "${2:-}" -- \
      "${DOCKER[@]}" compose "${BOSS_COMPOSE_FILES[@]}" --env-file "$ENV_FILE" ${profiles[@]+"${profiles[@]}"}
    return
  elif [[ "${1:-}" == --build-images ]]; then
    # shellcheck disable=SC2086 # a list of service names
    set -- build ${2:-}
  fi
  # The images are tagged with the compose project name (install.sh); without the same
  # default here Compose looks for boss-community-api:local, which was never built.
  COMPOSE_PROJECT_NAME="$COMPOSE_PROJECT_NAME" \
  BOSS_COMMUNITY_IMAGE_TAG="${BOSS_COMMUNITY_IMAGE_TAG:-$COMPOSE_PROJECT_NAME}" \
    "${DOCKER[@]}" compose "${BOSS_COMPOSE_FILES[@]}" --env-file "$ENV_FILE" ${profiles[@]+"${profiles[@]}"} "$@"
}

api_url() {
  local bind port
  bind="$(env_value BOSS_API_BIND)"; port="$(env_value BOSS_API_PORT)"; port="${port:-8000}"
  case "$bind" in
    ""|127.0.0.1|0.0.0.0) printf 'http://127.0.0.1:%s\n' "$port" ;;
    \[*) printf 'http://%s:%s\n' "$bind" "$port" ;;
    *:*) printf 'http://[%s]:%s\n' "$bind" "$port" ;;
    *) printf 'http://%s:%s\n' "$bind" "$port" ;;
  esac
}

# THE HOST TOOLS' KEY. Before named accounts every host tool used the shared BOSS_API_KEY, which
# loses people-and-access changes when the first Owner claims BOSS and stops working when the
# shared credentials end. These tools now use their own key: service account "Host tools", issued
# from the host shell and kept in .env as BOSS_HOST_API_KEY. A missing or refused key is issued
# again. Never printed, never on a command line (curl reads the header from stdin).
host_key() {
  local key code
  key="$(env_value BOSS_HOST_API_KEY)"
  if [[ -n "$key" ]]; then
    code="$(printf 'Authorization: Bearer %s\n' "$key" | curl -s -o /dev/null -w '%{http_code}' \
      --max-time 5 -H @- "$(api_url)/v1/identity/me" 2>/dev/null || true)"
    # 200, or the API is down or busy: keep it. Only a refusal means "issue a new one".
    [[ "$code" == 401 || "$code" == 403 ]] || { printf '%s' "$key"; return 0; }
  fi
  key="$(issue_host_key 2>/dev/null || true)"
  if [[ "$key" == boss_sak_* ]]; then
    printf '%s' "$key"
    return 0
  fi
  # An API too old to issue one, or no Docker access: the shared key, while it still works.
  env_value BOSS_API_KEY
}

issue_host_key() {
  local key
  key="$(compose exec -T -u boss api python -m boss_engine.identity.cli host-key --quiet </dev/null | tail -n 1)"
  [[ "$key" == boss_sak_* ]] || return 1
  set_env_value BOSS_HOST_API_KEY "$key"
  printf '%s' "$key"
}

release_line() {
  local ref channel commit follow
  ref="$(grep -m 1 '^BOSS_RELEASE_REF=' "$INSTALL_DIR/.boss-release" 2>/dev/null | cut -d= -f2- || true)"
  channel="$(grep -m 1 '^BOSS_RELEASE_CHANNEL=' "$INSTALL_DIR/.boss-release" 2>/dev/null | cut -d= -f2- || true)"
  # BOSSAPP-895: the releases a release install follows (stable | rc), when the operator chose.
  follow="$(grep -m 1 '^BOSS_CHANNEL=' "$INSTALL_DIR/.boss-release" 2>/dev/null | cut -d= -f2- || true)"
  commit="$(git -C "$INSTALL_DIR" rev-parse --short=12 HEAD 2>/dev/null ||
            head -c 12 "$INSTALL_DIR/.boss-shipped-commit" 2>/dev/null || echo unknown)"
  if [[ -n "$ref" ]]; then
    printf '%s (%s channel%s, commit %s)\n' "$ref" "${channel:-unknown}" \
      "${follow:+, follows $follow}" "$commit"
  else
    printf 'not recorded (installed before releases were recorded; '"$(hint_command)"' update records it), commit %s\n' "$commit"
  fi
}

cmd_version() {
  printf 'Install   %s\nRelease   %s\n' "$INSTALL_DIR" "$(release_line)"
}

# What Setup says (scripts/install/setup_state.py): `ready`, or the repository line.
setup_state() {
  BOSS_API_URL="$(api_url)" BOSS_API_KEY="$(host_key)" \
    python3 "$INSTALL_DIR/scripts/install/setup_state.py" "$1" 2>/dev/null </dev/null
}

# THE CONSOLE'S ADDRESS TO PRINT: the install's bound public origin (where its sessions and
# passkeys live; an install claimed on http://127.0.0.1:<port> before rc10 stays there), else
# http://localhost:<port>, the host the claim link prints (stranger test r3).
console_base() {
  local port bound
  port="$(env_value BOSS_WEB_PORT)"; port="${port:-3000}"
  bound="$(identity_cli console-origin 2>/dev/null | tail -n 1 | tr -d '\r' || true)"
  bound="${bound%/}"
  if [[ "$bound" =~ ^https?://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(:[0-9]+)?$ ]]; then
    printf '%s' "$bound"
  else
    printf 'http://localhost:%s' "$port"
  fi
}

cmd_open() {
  need_install
  [[ "$(env_value BOSS_COMMUNITY_WEB_ENABLED)" != 0 ]] ||
    die "Mission Control is not enabled on this install. Enable it with: $(hint_command) update --web"
  local port origin path=""
  port="$(env_value BOSS_WEB_PORT)"; origin="$(env_value BOSS_CONSOLE_PUBLIC_ORIGIN)"
  # UNTIL SETUP IS DONE, THE ADDRESS IS REPO AND MODELS: paste a token, connect a model, open a
  # first pull request. Once ready, the console's own front page.
  [[ "$(setup_state ready || true)" == ready ]] || path="/?area=setup"
  local claim
  claim="$(identity_cli claim-status 2>/dev/null | tail -n 1 || true)"
  # NOT CLAIMED YET: the claim comes first, with the command, then Setup. The same words as the
  # installer's card and `boss doctor` (scripts/install/next_step.sh).
  if [[ "$claim" != claimed* ]]; then
    bash "$INSTALL_DIR/scripts/install/next_step.sh" --claim "$claim" --boss "$(own_command)" \
      --setup-url "$(console_base)${path:-/?area=setup}" --origin "$origin"
    # BOSSAPP-813: from the server's own network (LAN, tailnet) the console's https address IS
    # the claim — the first visitor sets up the Owner on the site.
    [[ -z "$origin" ]] || printf 'Console origin:                  %s\n' "${origin%/}"
    return 0
  fi
  if [[ -n "$path" ]]; then
    printf 'Finish setup:                    %s%s\n' "$(console_base)" "$path"
  else
    printf 'Mission Control on this machine: %s\n' "$(console_base)"
  fi
  [[ -z "$origin" ]] || printf 'Console origin:                  %s%s\n' "${origin%/}" "$path"
  printf 'Sign in with your own account. Teammates without one yet: '"$(hint_command)"' password, until it stops.\n'
}

cmd_status() {
  need_install
  cmd_version
  local url code
  url="$(api_url)"
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$url/health" 2>/dev/null || true)"
  if [[ "$code" == 200 ]]; then
    printf 'API       ✓ healthy at %s\n' "$url"
  else
    printf 'API       ✗ not answering at %s (HTTP %s). Try: boss logs api\n' "$url" "${code:-000}"
  fi
  printf '\nServices\n'
  compose ps </dev/null
  [[ "$code" == 200 ]]
}

cmd_password() {
  need_install
  local action="${1:-show}"
  case "$action" in show|reset) ;; *) die "password takes show or reset" ;; esac
  BOSS_COMMAND="$(hint_command)" \
    python3 "$INSTALL_DIR/scripts/install/console_password.py" "$action" --env-file "$ENV_FILE"
}

cmd_doctor() {
  need_install
  BOSS_ENV_FILE="$ENV_FILE" BOSS_HOST_API_KEY="$(host_key 2>/dev/null || true)" \
    BOSS_COMMAND="$(own_command)" BOSS_CONSOLE_URL="$(console_base)" \
      bash "$INSTALL_DIR/scripts/install/checkup.sh" "$@"
}

cmd_logs() {
  need_install
  local args=(logs --tail 200)
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|--follow) args+=(-f); shift ;;
      -*) die "unknown logs option: $1" ;;
      *) [[ "$1" =~ ^[a-z][a-z0-9-]*$ ]] || die "not a service name: $1"; args+=("$1"); shift ;;
    esac
  done
  compose "${args[@]}" </dev/null
}

# EVERY PROFILE THIS INSTALL'S COMPOSE FILE NAMES (web, monitoring, mail, secrets, dev, runner,
# toolchains...). `docker compose stop` without them misses profiled services: the stranger test
# (r2, 2026-11-17) stopped an install that way and web, grafana and prometheus kept running.
all_profiles() {
  local name
  for name in $(grep -oE 'profiles:[[:space:]]*\[[^]]*\]' "$COMPOSE_FILE" | grep -oE '"[a-z0-9_-]+"' | tr -d '"' | sort -u); do
    printf -- '--profile\n%s\n' "$name"
  done
}

# boss stop: stop every service of THIS install's compose project, profiled ones included. Data,
# containers and images are kept; `boss start` brings it back.
cmd_stop() {
  need_install
  [[ $# -eq 0 ]] || die "boss stop takes no arguments"
  local profiles=() line
  while IFS= read -r line; do profiles+=("$line"); done < <(all_profiles)
  printf 'Stopping BOSS (%s, project %s)...\n' "$INSTALL_DIR" "$COMPOSE_PROJECT_NAME"
  compose ${profiles[@]+"${profiles[@]}"} stop </dev/null
  printf 'Stopped. Data is kept. Start again with: %s start\n' "$(own_command)"
}

# boss start: start this install's services again (the ones it runs: web, mail, secrets as
# configured), without rebuilding.
cmd_start() {
  need_install
  [[ $# -eq 0 ]] || die "boss start takes no arguments"
  printf 'Starting BOSS (%s, project %s)...\n' "$INSTALL_DIR" "$COMPOSE_PROJECT_NAME"
  compose up -d --no-build </dev/null
  printf 'Started. Check it with: %s status\n' "$(own_command)"
}

cmd_upgrade() {
  need_install
  local args=(--dir "$INSTALL_DIR")
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --to|--ref) args+=(--ref "${2:?--to needs a ref}"); shift 2 ;;
      --backup-dir) args+=(--backup-dir "${2:?--backup-dir needs a path}"); shift 2 ;;
      --channel) args+=(--channel "${2:?--channel needs stable or rc}"); shift 2 ;;
      --dry-run|--web|--no-web|--no-rollback|--skip-disk-check) args+=("$1"); shift ;;
      --without) args+=(--without "${2:?--without needs a self-fix id}"); shift 2 ;;
      *) die "unknown upgrade option: $1 (see boss help)" ;;
    esac
  done
  bash "$INSTALL_DIR/scripts/install/upgrade.sh" "${args[@]}"
  # The host tools' own key, ready before the shared key stops (best effort: the next boss
  # command issues it otherwise).
  [[ -n "$(env_value BOSS_HOST_API_KEY)" ]] || issue_host_key >/dev/null 2>&1 || true
  # MT-11: refresh the installed Rust Metatron binary on upgrade when a release source is configured.
  metatron_upgrade_binary || true
  post_deploy_prune
}

# EVERY DEPLOY LEAVES ~1.3 GB BEHIND (build cache, the previous images). Best effort: a prune
# that fails must never fail the update that preceded it.
post_deploy_prune() {
  [[ -x "$INSTALL_DIR/scripts/install/prune.sh" ]] || return 0
  BOSS_DEDICATED_HOST="$(env_value BOSS_DEDICATED_HOST)" \
    bash "$INSTALL_DIR/scripts/install/prune.sh" --dir "$INSTALL_DIR" \
      --install-id "$(env_value BOSS_INSTALL_ID)" --yes </dev/null || printf 'boss: prune skipped\n' >&2
}

# THE MAC UNDER DOCKER DESKTOP, which BOSS cannot see from inside its VM (stability spec §4c):
# swap and the biggest memory users, posted to the system doctor so its card can say "most of
# it is not BOSS" with numbers. macOS only; nothing is posted elsewhere. Run it on a schedule
# (e.g. every 5 min from launchd) to keep the reading fresh; it expires after 10 minutes.
# THE INFRA AGENT'S HOST HELPER (BOSSAPP-1157): the API cannot see this machine's disk or reach
# Docker; `boss steward` runs here every 30 s, posts a reading and pulls at most one signed, typed
# job, applying the label gate itself (scripts/install/steward.sh, steward.py).
cmd_steward() {
  need_install
  BOSS_INSTALL_DIR="$INSTALL_DIR" bash "$INSTALL_DIR/scripts/install/steward.sh" "$@"
}

cmd_host_sample() {
  need_install
  [[ "$(uname -s)" == Darwin ]] || die "host-sample reads macOS memory; on Linux BOSS measures the machine itself."
  local key url body
  key="$(host_key)"; [[ -n "$key" ]] || die "no API key for the host tools: run $(hint_command) identity host-key"
  url="$(api_url)"
  body="$(python3 - <<'PY'
import json, re, subprocess
swap = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True).stdout
def mb(name):
    m = re.search(name + r" = ([0-9.]+)M", swap)
    return float(m.group(1)) if m else 0.0
rows = subprocess.run(["ps", "-axo", "rss=,comm="], capture_output=True, text=True).stdout
apps = {}
for line in rows.splitlines():
    parts = line.strip().split(None, 1)
    if len(parts) != 2 or not parts[0].isdigit():
        continue
    name = parts[1].split("/Contents/")[0].rsplit("/", 1)[-1].replace(".app", "")
    name = "Docker" if "com.docker" in parts[1] or "Docker" in name else name
    apps[name] = apps.get(name, 0) + int(parts[0]) / 1024
top = sorted(({"name": k[:40], "mb": round(v)} for k, v in apps.items()), key=lambda r: -r["mb"])[:6]
print(json.dumps({"swap_used_mb": mb("used"), "swap_total_mb": mb("total"), "top": top}))
PY
)"
  printf 'Authorization: Bearer %s\n' "$key" | curl -fsS -m 10 -X POST "$url/v1/self/host-sample" -H @- \
    -H 'Content-Type: application/json' --data "$body" >/dev/null &&
    printf 'boss: host sample posted (%s)\n' "$(printf '%s' "$body" | head -c 80)…"
}

cmd_rollback() {
  need_install
  [[ -f "$INSTALL_DIR/scripts/install/rollback.sh" ]] ||
    die "this release has no rollback.sh; use: boss upgrade --to REF"
  local args=(--dir "$INSTALL_DIR")
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --restore-backup) args+=(--restore-backup "${2:?--restore-backup needs a path}"); shift 2 ;;
      --dry-run) args+=("$1"); shift ;;
      *) die "unknown rollback option: $1 (see boss help)" ;;
    esac
  done
  bash "$INSTALL_DIR/scripts/install/rollback.sh" "${args[@]}"
}

cmd_prune() {
  need_install
  # prune.sh fails when a step did not finish or the cache is still over its cap; the test
  # leftovers below are still checked, and `boss prune` then exits with its status.
  # This install, named (prune.sh refuses to guess one), and a dry run unless --yes.
  local rc=0
  BOSS_DEDICATED_HOST="$(env_value BOSS_DEDICATED_HOST)" \
    bash "$INSTALL_DIR/scripts/install/prune.sh" --dir "$INSTALL_DIR" \
      --install-id "$(env_value BOSS_INSTALL_ID)" "$@" || rc=$?
  # The test Postgres's volume, when no container uses it (BOSSAPP-1459): the steward, whose
  # label gate is the one place BOSS removes a volume. Also only with --yes.
  local dry=(--dry-run) arg
  for arg in "$@"; do
    case "$arg" in
      --cache-only) return "$rc" ;;
      --yes|-y) dry=() ;;
    esac
  done
  for arg in "$@"; do [[ "$arg" != --dry-run ]] || dry=(--dry-run); done
  python3 "$INSTALL_DIR/scripts/install/steward.py" --install-dir "$INSTALL_DIR" --test-leftovers \
    ${dry[@]+"${dry[@]}"} </dev/null || printf 'boss: test leftovers not checked\n' >&2
  return "$rc"
}

# ---- dev: the test Postgres (storage hygiene, BOSSAPP-1152/1162) -----------------------------
#
# Tests never run inside the install's database server. `db-test` (compose profile `dev`) is a
# second Postgres from the same image on port 55700 with its own volume; the suites refuse a
# database inside `db` unless it is named boss_test*/boss_scratch*. The sweeper and the preflight
# are boss_engine code (engine/boss_engine/dev/test_databases.py) and run inside the api
# container, which reaches db-test over the compose network; the password travels in the URL
# through the container's environment and is never printed (the engine redacts it).
cmd_dev() {
  need_install
  local action="${1:-}"; shift || true
  local port url
  port="$(env_value BOSS_TEST_POSTGRES_PORT)"; port="${port:-55700}"
  case "$action" in
    up)
      # The test Postgres's volume is labelled with this install's id (BOSSAPP-1193), so the id
      # must exist, and stay the same, before Compose first creates it. install.sh writes one; an
      # install from before it existed gets one here, in the installer's format.
      if [[ -z "$(env_value BOSS_INSTALL_ID)" ]]; then
        set_env_value BOSS_INSTALL_ID "inst_$(openssl rand -hex 8)"
      fi
      # Never a question from Compose (stdin is not a terminal): BOSS's own scripts must not put
      # "Recreate (data will be lost)?" to an operator.
      compose --profile dev up -d db-test </dev/null
      # db-test now runs on the labelled volume; the pre-label one it left is removed once
      # nothing mounts it (data volumes are never touched).
      if [[ -f "$INSTALL_DIR/scripts/install/steward.py" ]] && command -v python3 >/dev/null 2>&1; then
        python3 "$INSTALL_DIR/scripts/install/steward.py" --install-dir "$INSTALL_DIR" --relabel-volumes </dev/null || true
      fi
      printf 'Test Postgres is up. Point the suites at it:\n'
      printf '  export BOSS_TEST_DATABASE_URL=postgresql+psycopg://boss:$BOSS_DB_PASSWORD@localhost:%s/boss_test\n' "$port"
      printf '(BOSS_DB_PASSWORD is in %s/.env; never paste it into a chat or a ticket.)\n' "$INSTALL_DIR" ;;
    down)
      compose --profile dev stop db-test </dev/null ;;
    sweep-test-db|test-db-preflight)
      # Inside the compose network the test server is db-test:5432. --url overrides, e.g. for a
      # bench database on another server the tests were pointed at.
      url="postgresql+psycopg://boss:$(env_value BOSS_DB_PASSWORD)@db-test:5432/boss_test"
      compose exec -T -u boss -e "BOSS_TEST_DATABASE_URL=$url" api \
        python -m boss_engine dev "$action" "$@" </dev/null ;;
    *)
      printf 'boss dev: up | down | sweep-test-db [--dry-run] [--max-age-hours N] [--include-unstamped] [--url URL] | test-db-preflight [--url URL]\n' >&2
      exit 2 ;;
  esac
}

cmd_update() {
  need_install
  [[ -f "$INSTALL_DIR/install.sh" ]] || die "$INSTALL_DIR/install.sh is missing."
  local arg
  for arg in "$@"; do
    case "$arg" in
      --ref|--ref=*|--dir|--dir=*) die "update stays on the installed release. To change release use: boss upgrade --to REF" ;;
    esac
  done
  # The installer reads the remembered release from .boss-release, so this cannot move to main.
  bash "$INSTALL_DIR/install.sh" --dir "$INSTALL_DIR" --yes "$@"
  # The installer builds the release; the local BOSS self-fixes are re-applied on it.
  local stack_ref ref
  stack_ref="$(grep -m 1 '^BOSS_STACK_REF=' "$INSTALL_DIR/.boss-release" 2>/dev/null | cut -d= -f2- || true)"
  ref="$(grep -m 1 '^BOSS_RELEASE_REF=' "$INSTALL_DIR/.boss-release" 2>/dev/null | cut -d= -f2- || true)"
  if [[ -n "$stack_ref" && -n "$ref" && -f "$INSTALL_DIR/scripts/install/self_fix_installer.py" ]]; then
    BOSS_SELF_FIX_API="$(api_url)" python3 "$INSTALL_DIR/scripts/install/self_fix_installer.py" \
      --dir "$INSTALL_DIR" restack --to "$ref" ||
      printf 'The release runs without the local BOSS fixes; BOSS re-ports them.\n' >&2
  fi
  post_deploy_prune
}


# ---- toolchains ------------------------------------------------------------------------------

KNOWN_TOOLCHAINS=(java go security)
# What an install has when .env has no BOSS_TOOLCHAINS line (or an empty one): the same default as
# Dockerfile.community's ARG and community-compose.yml's ${BOSS_TOOLCHAINS:-java,go}. An explicit
# value, "none" included, always wins, so an install that turned them off stays off.
DEFAULT_TOOLCHAINS="java,go"

# BOSS_TOOLCHAINS is "none" or a comma-separated list of KNOWN_TOOLCHAINS ("java,go"), the same
# reading as Dockerfile.community's selectors. toolchains_with LIST NAME / toolchains_without
# LIST NAME print the normalised list (known order, no spaces, "none" when empty).
toolchains_normalise() {
  local list=",$(printf '%s' "${1:-}" | tr -d ' ' | tr 'A-Z' 'a-z')," out="" t
  for t in "${KNOWN_TOOLCHAINS[@]}"; do
    [[ "$list" == *",$t,"* ]] && out="${out:+$out,}$t"
  done
  printf '%s\n' "${out:-none}"
}
toolchains_with() { toolchains_normalise "${1:-},${2}"; }
toolchains_without() {
  local list=",$(printf '%s' "${1:-}" | tr -d ' ' | tr 'A-Z' 'a-z'),"
  toolchains_normalise "${list//,$2,/,}"
}

# EVERY SERVICE WHOSE IMAGE MUST CARRY THE SAME TOOLCHAINS. api and worker build with them;
# egress opens Maven Central, the Gradle portal and the Go proxy only when ITS OWN image's
# manifest lists the toolchain (apps/egress/boss_egress/connect.py), so an api with Go behind an
# egress without it fails every Go build at its first download (and the reverse leaves the Go
# proxy open after Go is gone). The runner builds too, when it runs. A toolchain change rebuilds
# and recreates all of them, never api and worker alone.
toolchain_services() {
  local s="api worker kg-mcp egress"
  compose --profile runner ps --services --status running </dev/null 2>/dev/null | grep -qx runner && s="$s runner"
  printf '%s\n' "$s"
}

# The running services whose toolchain manifest differs from the api's: one "SERVICE: MANIFEST"
# line each, nothing when they agree (or the api is not running). The manifests are written with
# sorted keys (Dockerfile.community), so equal toolchains are equal text.
toolchain_drift() {
  local ref svc m
  ref="$(compose exec -T api cat /opt/toolchains/manifest.json </dev/null 2>/dev/null | tr -d ' \n')" \
    || return 0
  [[ -n "$ref" ]] || return 0
  for svc in $(toolchain_services); do
    [[ "$svc" == api ]] && continue
    if [[ "$svc" == runner ]]; then
      m="$(compose --profile runner exec -T "$svc" cat /opt/toolchains/manifest.json </dev/null 2>/dev/null | tr -d ' \n')" \
        || continue
    else
      m="$(compose exec -T "$svc" cat /opt/toolchains/manifest.json </dev/null 2>/dev/null | tr -d ' \n')" \
        || continue
    fi
    [[ -z "$m" || "$m" == "$ref" ]] || printf '%s: %s\n' "$svc" "$m"
  done
}

cmd_toolchains() {
  need_install
  local action="${1:-list}" name="${2:-}" current wanted
  current="$(env_value BOSS_TOOLCHAINS)"; current="$(toolchains_normalise "${current:-$DEFAULT_TOOLCHAINS}")"
  case "$action" in
    list|status)
      if [[ -n "$(env_value BOSS_TOOLCHAINS)" ]]; then
        printf 'Configured in .env: BOSS_TOOLCHAINS=%s\n' "$current"
      else
        printf 'Configured:         BOSS_TOOLCHAINS=%s (the default; .env has no line)\n' "$current"
      fi
      printf 'Always installed:   python, node\n'
      printf 'Known toolchains:   %s\n' "${KNOWN_TOOLCHAINS[*]}"
      printf 'In the running image: '
      compose exec -T api cat /opt/toolchains/manifest.json </dev/null 2>/dev/null \
        || printf '(api not running)\n'
      local drift
      drift="$(toolchain_drift)"
      if [[ -n "$drift" ]]; then
        printf '  ! These services run an image with different toolchains than the api:\n'
        printf '%s\n' "$drift" | sed 's/^/      /'
        printf '    Rebuild them together: '"$(hint_command)"' update\n'
        return 1
      fi
      return 0 ;;
    enable|disable) ;;
    *) die "unknown toolchains action: $action (list, enable NAME, disable NAME)" ;;
  esac
  [[ " ${KNOWN_TOOLCHAINS[*]} " == *" $name "* ]] \
    || die "unknown toolchain: ${name:-(none given)}. Known: ${KNOWN_TOOLCHAINS[*]}"
  if [[ "$action" == disable && "$name" == java && ",$current," == *",security,"* ]]; then
    # The security scanners are built on the Java stage (ZAP needs its JRE): an install with
    # security has Java whatever the list says, so removing java alone would change nothing.
    printf 'BOSS_TOOLCHAINS=%s includes security, and the security scanners include Java (OWASP ZAP\n' "$current"
    printf 'needs its JRE), so Java stays installed while security is on. To remove Java, turn the\n'
    printf 'scanners off too:\n  boss toolchains disable security\n'
    [[ ",$current," == *",java,"* ]] && printf '  boss toolchains disable java\n'
    return 1
  fi
  if [[ "$action" == enable ]]; then
    wanted="$(toolchains_with "$current" "$name")"
  else
    wanted="$(toolchains_without "$current" "$name")"
  fi
  if [[ "$current" == "$wanted" ]]; then
    printf 'BOSS_TOOLCHAINS is already %s; nothing to change.\n' "$wanted"
    return 0
  fi
  set_env_value BOSS_TOOLCHAINS "$wanted"
  local services extra
  services="$(toolchain_services)"
  printf 'Saved BOSS_TOOLCHAINS=%s in .env. Rebuilding: %s...\n' "$wanted" "$services"
  # shellcheck disable=SC2086 # a list of service names
  if ! compose --build-images "$services" </dev/null; then
    printf '  ✗ The image build failed. .env says BOSS_TOOLCHAINS=%s; fix the cause and run: '"$(hint_command)"' update\n' "$wanted"
    return 1
  fi
  # apply_env recreates api and worker; the other toolchain services are recreated here.
  extra="${services#api worker}"
  local -a profile_flags=()
  [[ " $services " == *" runner "* ]] && profile_flags=(--profile runner)
  # shellcheck disable=SC2086
  if [[ -n "${extra// /}" ]] && ! compose ${profile_flags[@]+"${profile_flags[@]}"} up -d --no-deps --no-build --force-recreate $extra </dev/null; then
    printf '  ✗ %s were not restarted, so they still run the old toolchains; apply it with: '"$(hint_command)"' update\n' "${extra# }"
    return 1
  fi
  apply_env "Toolchains ($wanted)"
}


# ---- uninstall -------------------------------------------------------------------------------

BOSS_COMMAND_MARKER="# BOSS Community command (generated by install.sh)"

# The launcher install.sh wrote for THIS install, if it is still on disk. Another program's
# `boss`, a symlink, or a launcher that manages another install is never returned.
own_launcher() {
  local candidate raw expected
  expected="$(printf '%q' "$INSTALL_DIR")"
  for candidate in "${BOSS_LAUNCHER:-}" "$(command -v boss 2>/dev/null || true)"; do
    [[ -n "$candidate" && -f "$candidate" && ! -L "$candidate" ]] || continue
    [[ "$(sed -n 2p "$candidate" 2>/dev/null)" == "$BOSS_COMMAND_MARKER" ]] || continue
    raw="$(grep -m 1 '^BOSS_INSTALL_DIR_DEFAULT=' "$candidate" 2>/dev/null | cut -d= -f2- || true)"
    [[ "$raw" == "$expected" ]] || continue
    printf '%s\n' "$candidate"
    return 0
  done
  return 1
}

# THE COMMAND THAT RUNS THIS INSTALL, to print in hints. Plain `boss` only when `boss` on PATH is
# this install's own launcher in a default place (~/.local/bin, /usr/local/bin); a second install
# (BOSS_BIN_DIR elsewhere) gets its launcher's full path, because plain `boss` on that machine is
# the FIRST install (stranger test r2, 2026-11-17: doctor and /claim said `boss identity
# setup-link`, which would have claimed the other BOSS). No launcher: the helper itself.
own_command() {
  local launcher on_path
  launcher="$(own_launcher 2>/dev/null || true)"
  if [[ -z "$launcher" ]]; then
    printf 'bash %s/scripts/install/boss.sh' "$INSTALL_DIR"
    return 0
  fi
  on_path="$(command -v boss 2>/dev/null || true)"
  case "$(dirname "$launcher")" in
    "$HOME/.local/bin"|/usr/local/bin)
      if [[ "$on_path" == "$launcher" ]]; then printf 'boss'; return 0; fi ;;
  esac
  printf '%s' "$launcher"
}

# THE COMMAND NAMED IN A HINT ("Retry: boss connect codex"). The installer passes the command it is
# about to install (BOSS_HINT_COMMAND) before the launcher exists; otherwise this install's own
# command. Plain `boss` in a second install's hints ran the FIRST install (stranger test r3).
hint_command() {
  if [[ -n "${BOSS_HINT_COMMAND:-}" ]]; then printf '%s' "$BOSS_HINT_COMMAND"; return 0; fi
  own_command
}

cmd_uninstall() {
  need_install
  local args=(--dir "$INSTALL_DIR") purge=0 dry=0 launcher=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --purge|--purge-data) args+=(--purge-data); purge=1; shift ;;
      --dry-run) args+=("$1"); dry=1; shift ;;
      --yes|-y|--skip-backup) args+=("$1"); shift ;;
      --backup-dir|--confirm-purge) args+=("$1" "${2:?$1 needs a value}"); shift 2 ;;
      *) die "unknown uninstall option: $1 (see boss help)" ;;
    esac
  done
  [[ "$purge" -eq 0 ]] || launcher="$(own_launcher || true)"
  # uninstall.sh asks for the typed confirmation. A refusal or a failure stops here, so the
  # boss command is removed only after the data purge itself succeeded.
  bash "$INSTALL_DIR/scripts/install/uninstall.sh" "${args[@]}"
  [[ "$purge" -eq 1 && -n "$launcher" ]] || return 0
  if [[ "$dry" -eq 1 ]]; then
    printf 'Would also remove the boss command: %s\n' "$launcher"
    return 0
  fi
  rm -f -- "$launcher"
  printf 'Removed the boss command: %s\n' "$launcher"
}

# ---- connect ---------------------------------------------------------------------------------

have_tty() { [[ -r /dev/tty ]] && (: </dev/tty) 2>/dev/null; }

# Consent is one question per change. Nothing is copied or connected without a yes, or --yes
# together with --connect-found.
ask_yes() {
  local reply
  have_tty || return 1
  printf '%s [y/N] ' "$1" >/dev/tty
  read -r reply </dev/tty || return 1
  [[ "$reply" == y || "$reply" == Y || "$reply" == yes ]]
}

run_subscriptions() {
  local key
  key="$(host_key)"
  [[ -n "$key" ]] || die "no API key for the host tools: run $(hint_command) identity host-key"
  (cd "$INSTALL_DIR" && BOSS_API_KEY="$key" python3 scripts/install/coding_subscriptions.py \
     --api-url "$(api_url)" "$@" </dev/null)
}

PROVIDER_KEYS=(OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY XAI_API_KEY OPENROUTER_API_KEY)

# Write the provider keys exported in this shell into the install's private .env. Values pass
# through one python process's environment, never argv, and only names are printed. The file is
# replaced atomically with mode 0600. Status: 0 .env changed, 1 nothing to change, 2 error.
save_exported_keys() {
  local report state name changed=1
  report="$(python3 - "$ENV_FILE" "${PROVIDER_KEYS[@]}" <<'PY'
import os
import sys

path, names = sys.argv[1], sys.argv[2:]
with open(path, encoding="utf-8") as stream:
    lines = stream.read().splitlines()
changed = False
for name in names:
    value = os.environ.get(name, "").strip()
    if not value:
        continue
    if any(char in value for char in "\r\n\0"):
        print(f"refused {name}")
        continue
    wanted = f"{name}={value}"
    current = [index for index, line in enumerate(lines) if line.startswith(name + "=")]
    if [lines[index] for index in current] == [wanted]:
        print(f"unchanged {name}")
        continue
    print(f"{'updated' if current else 'saved'} {name}")
    if current:
        lines[current[0]] = wanted
        for index in reversed(current[1:]):
            del lines[index]
    else:
        lines.append(wanted)
    changed = True
if changed:
    temporary = f"{path}.writing.{os.getpid()}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
PY
)" || { printf '  ✗ Could not update %s; nothing was changed.\n' "$ENV_FILE"; return 2; }
  while read -r state name; do
    case "$state" in
      saved) printf '  saved     %s in .env (value not shown)\n' "$name"; changed=0 ;;
      updated) printf '  updated   %s in .env (value not shown)\n' "$name"; changed=0 ;;
      unchanged) printf '  kept      %s (already in .env)\n' "$name" ;;
      refused) printf '  ✗ %s contains a line break and was not saved\n' "$name" ;;
    esac
  done <<<"$report"
  return "$changed"
}

# Recreate only api and worker so they read the new .env. The database and console keep running.
apply_env() {
  local what="${1:-Settings}" url i
  printf 'Restarting api and worker so they read the updated .env...\n'
  if ! compose up -d --no-deps --no-build --force-recreate api worker </dev/null; then
    printf '  ✗ api and worker were not restarted. The change is saved in .env; apply it with: '"$(hint_command)"' update\n'
    return 1
  fi
  url="$(api_url)"
  for i in $(seq 1 40); do
    if curl -fsS --max-time 5 "$url/health" >/dev/null 2>&1; then
      printf '  ✓ %s applied; API healthy at %s\n' "$what" "$url"
      return 0
    fi
    [[ "$i" -eq 40 ]] || sleep 3
  done
  printf '  ✗ API did not answer after the restart. See: boss logs api\n'
  return 1
}

connect_keys() {
  local rc=0 name exported=0
  for name in "${PROVIDER_KEYS[@]}"; do
    [[ -z "${!name:-}" ]] || exported=1
  done
  if [[ "$exported" -eq 0 ]]; then
    printf '  none      No provider key is exported in this shell (%s).\n' "${PROVIDER_KEYS[*]}"
    return 0
  fi
  save_exported_keys || rc=$?
  if [[ "$rc" -eq 0 ]] && [[ -n "${OPENAI_API_KEY:-}" ]] &&
     python3 "$INSTALL_DIR/scripts/install/local_model.py" chat-hosted "$ENV_FILE" </dev/null; then
    printf '  Chat and the other OPENAI_* surfaces move from the local Ollama to the OpenAI key\n'
  fi
  [[ "$rc" -ne 0 ]] || release_local_default
  case "$rc" in
    0) apply_env Keys ;;
    1) printf '  nothing   .env already holds these keys; no restart needed\n' ;;
    *) return 1 ;;
  esac
}

claude_blocked() {
  if [[ -n "$(env_value ANTHROPIC_API_KEY)" ]]; then
    printf '  ✗ Claude Code: .env holds ANTHROPIC_API_KEY, which would be used instead of the subscription. Remove that line from %s, run '"$(hint_command)"' update, then: '"$(hint_command)"' connect claude\n' "$ENV_FILE"
    return 0
  fi
  if [[ -n "$(env_value CLAUDE_CODE_OAUTH_TOKEN)" ]]; then
    printf '  ✗ Claude Code: .env holds a legacy CLAUDE_CODE_OAUTH_TOKEN. Remove that line from %s, run '"$(hint_command)"' update, then: '"$(hint_command)"' connect claude\n' "$ENV_FILE"
    return 0
  fi
  return 1
}

# 0 signed in inside the API container, 3 not signed in, 4 BOSS cannot say (for example, down).
container_login_state() {
  local rc=0
  run_subscriptions --local-status "$1" >/dev/null 2>&1 || rc=$?
  return "$rc"
}

provider_label() {
  case "$1" in codex) printf 'Codex' ;; claude) printf 'Claude Code' ;; grok) printf 'Grok Build' ;; esac
}

# THE ONE SUBSCRIPTION ROUTE (BOSSAPP-769). Codex, Claude Code and Grok Build sign in inside the
# BOSS container, as the boss user, through the provider's own login: coding_subscriptions.py
# --sign-in asks BOSS to start it (POST /v1/setup/sign-in), prints the link and code, waits, and
# then connects and proves it (POST /v1/setup/models). No host login file or token passes
# through BOSS, and nothing from the session is printed. Status: 0 connected and proved,
# 1 failed, 2 skipped (needs a person at a terminal).
sign_in() {
  local name="$1" label state=0 rc=0
  label="$(provider_label "$name")"
  if [[ "$name" == claude ]] && claude_blocked; then
    return 1
  fi
  if ! have_tty; then
    container_login_state "$name" || state=$?
    if [[ "$state" -ne 0 ]]; then
      printf '  skipped   %s sign-in needs a person at a terminal. Run: '"$(hint_command)"' connect %s\n' "$label" "$name"
      return 2
    fi
  fi
  run_subscriptions --sign-in "$name" || rc=$?
  case "$rc" in
    0) printf '  ✓ %s is signed in inside BOSS and connected: it answered one test turn\n' "$label" ;;
    2) return 2 ;;
    *) printf '  ✗ %s was not connected; the reason is above. Retry: '"$(hint_command)"' connect %s\n' "$label" "$name"
       return 1 ;;
  esac
}

# A login found on this machine: one question, then the in-container sign-in. Already signed in
# inside BOSS means nothing to ask. $2 is 1 when --connect-found (or --yes) answered for the user.
offer_sign_in() {
  local name="$1" assume="$2" label state=0
  label="$(provider_label "$name")"
  if [[ "$name" == claude ]] && claude_blocked; then
    return 1
  fi
  container_login_state "$name" || state=$?
  if [[ "$state" -eq 0 ]]; then
    printf '  ✓ %s is already signed in inside BOSS\n' "$label"
    return 0
  fi
  if ! have_tty; then
    printf '  next      %s: signing in needs a person at a terminal. Run: '"$(hint_command)"' connect %s\n' "$label" "$name"
    return 2
  fi
  if [[ "$assume" -ne 1 && "${NO_QUESTIONS:-0}" -eq 1 ]]; then
    printf '  next      %s login found, not signed in (an unattended run signs nothing in without --connect-found). Run: '"$(hint_command)"' connect %s\n' "$label" "$name"
    return 2
  fi
  if [[ "$assume" -ne 1 ]] &&
     ! ask_yes "Sign $label in inside the BOSS container now? $label runs its own login there; nothing is copied from this machine."; then
    printf '  skipped   %s. Later: '"$(hint_command)"' connect %s\n' "$label" "$name"
    return 2
  fi
  sign_in "$name"
}

# ---- Ollama: connect one that is running, or set up a local model end to end ------------------

OLLAMA_DEFAULT_MODEL="qwen2.5-coder:7b"
OLLAMA_INSTALLER_URL="https://ollama.com/install.sh"

host_os() { uname -s 2>/dev/null || echo unknown; }

# Root for a system service change: directly as root, through sudo at a terminal, and only
# noninteractive sudo otherwise. Never used for the per-user parts.
as_root() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  elif have_tty; then
    sudo "$@"
  else
    sudo -n "$@"
  fi
}

# Where Ollama answers on this machine: the environment, then .env (set when BOSS bound Ollama to
# the Docker bridge), then the default loopback address.
ollama_url() {
  local url="${BOSS_OLLAMA_URL:-}"
  [[ -n "$url" ]] || url="$(env_value BOSS_OLLAMA_URL)"
  [[ -n "$url" ]] || url="$(boss_dropin_url || true)"
  printf '%s\n' "${url:-http://127.0.0.1:11434}"
}

# The address an earlier BOSS install bound Ollama to (its own systemd drop-in), so a reinstall
# after a purge finds the Ollama that is still running there. Only BOSS's drop-in is read.
boss_dropin_url() {
  local file hostport
  file="${BOSS_OLLAMA_DROPIN_DIR:-/etc/systemd/system/ollama.service.d}/boss-docker-bridge.conf"
  [[ -r "$file" ]] || return 1
  hostport="$(sed -n 's/^Environment="OLLAMA_HOST=\([0-9.]*:[0-9]*\)"$/\1/p' "$file" | head -n 1)"
  [[ -n "$hostport" ]] || return 1
  printf 'http://%s\n' "$hostport"
}

ollama_port() {
  local url
  url="$(ollama_url)"
  [[ "$url" =~ ^http://[^/]+:([0-9]{1,5})/?$ ]] || return 1
  printf '%s\n' "${BASH_REMATCH[1]}"
}

ollama_hostport() { local url; url="$(ollama_url)"; url="${url#http://}"; printf '%s\n' "${url%/}"; }

# The models Ollama has pulled, one per line; status 1 when no Ollama answers on this machine.
ollama_models() {
  python3 "$INSTALL_DIR/scripts/install/discover_models.py" --ollama-models "$(ollama_url)" \
    </dev/null 2>/dev/null
}

ollama_up() { ollama_models >/dev/null; }

valid_model_name() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$ ]]; }

gigabytes() { awk -v b="$1" 'BEGIN { printf "%.1f", b / 1073741824 }'; }

# A value that is not a secret (an address) into .env, replacing its line. Atomic, mode 0600.
set_env_value() {
  BOSS_ENV_VALUE="$2" python3 - "$ENV_FILE" "$1" <<'PY'
import os
import sys

path, name = sys.argv[1], sys.argv[2]
value = os.environ["BOSS_ENV_VALUE"]
with open(path, encoding="utf-8") as stream:
    lines = [line for line in stream.read().splitlines() if not line.startswith(name + "=")]
lines.append(f"{name}={value}")
temporary = f"{path}.writing.{os.getpid()}"
descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
    stream.write("\n".join(lines) + "\n")
os.replace(temporary, path)
PY
}

# Can the BOSS API container read Ollama's model list (and see MODEL, when given)?
container_sees_ollama() {
  compose exec -T api python -c '
import json, sys, urllib.request
body = json.load(urllib.request.urlopen(sys.argv[1] + "/api/tags", timeout=5))
names = [m.get("name") for m in body.get("models", []) if isinstance(m, dict)]
sys.exit(0 if len(sys.argv) < 3 or sys.argv[2] in names else 3)' "$@" </dev/null >/dev/null 2>&1
}

install_ollama() {
  local script
  if command -v ollama >/dev/null 2>&1; then
    printf '  ✓ Ollama is installed\n'
    return 0
  fi
  case "$(host_os)" in
    Linux)
      printf 'Installing Ollama with its official installer (%s)...\n' "$OLLAMA_INSTALLER_URL"
      script="$(mktemp)"
      # Download first: a failed or partial download never runs.
      if ! curl -fsSL --proto '=https' --tlsv1.2 "$OLLAMA_INSTALLER_URL" -o "$script" ||
         [[ "$(head -c 2 "$script" 2>/dev/null)" != '#!' ]]; then
        rm -f "$script"
        printf '  ✗ Could not download the Ollama installer from %s. Nothing was installed.\n' "$OLLAMA_INSTALLER_URL"
        return 1
      fi
      if have_tty; then sh "$script" </dev/tty; else sh "$script" </dev/null; fi || {
        rm -f "$script"
        printf '  ✗ The Ollama installer failed; the reason is above. Retry: '"$(hint_command)"' connect --install-ollama\n'
        return 1
      }
      rm -f "$script"
      ;;
    Darwin)
      if ! command -v brew >/dev/null 2>&1; then
        printf '  ✗ Install the Ollama app from https://ollama.com/download and open it once, then run: '"$(hint_command)"' connect --install-ollama\n'
        return 1
      fi
      printf 'Installing Ollama with Homebrew (brew install ollama)...\n'
      brew install ollama </dev/null || {
        printf '  ✗ brew install ollama failed; the reason is above. Retry: '"$(hint_command)"' connect --install-ollama\n'
        return 1
      }
      ;;
    Windows)
      if ! command -v winget >/dev/null 2>&1; then
        printf '  ✗ Install Ollama for Windows from https://ollama.com/download and open it once, then run: '"$(hint_command)"' connect --install-ollama\n'
        return 1
      fi
      # Pinned to one package: the exact id Ollama.Ollama (-e: no fuzzy or name match) from the
      # community `winget` source only, so another configured source cannot answer for that id.
      # The version is the latest, as with brew and Ollama's Linux script.
      printf 'Installing Ollama with winget (package id Ollama.Ollama, exact, from the winget source)...\n'
      winget install --id Ollama.Ollama --exact --source winget --accept-package-agreements --accept-source-agreements </dev/null || {
        printf '  ✗ winget install Ollama.Ollama failed; the reason is above. Retry: '"$(hint_command)"' connect --install-ollama\n'
        return 1
      }
      # winget does not change this shell's PATH; the app lands in the user's Programs folder.
      [[ -z "${LOCALAPPDATA:-}" ]] || PATH="$(cygpath -u "$LOCALAPPDATA")/Programs/Ollama:$PATH"
      ;;
    *)
      printf '  ✗ BOSS can set up Ollama on Linux, macOS and Windows only. Install it from https://ollama.com/download, then: '"$(hint_command)"' connect ollama\n'
      return 1
      ;;
  esac
  hash -r
  if ! command -v ollama >/dev/null 2>&1; then
    printf '  ✗ Ollama was installed, but the ollama command is not on PATH. Open a new shell, then: '"$(hint_command)"' connect --install-ollama\n'
    return 1
  fi
  printf '  ✓ Ollama installed\n'
}

# Keep a non-default Ollama address in .env so the next command and the containers use it.
remember_ollama_url() {
  local url
  url="$(ollama_url)"
  [[ "$url" != http://127.0.0.1:11434 && -z "$(env_value BOSS_OLLAMA_URL)" && -f "$ENV_FILE" ]] || return 0
  set_env_value BOSS_OLLAMA_URL "$url"
}

start_ollama_serve() {
  mkdir -p "$HOME/.ollama"
  printf '  Running ollama serve in the background (log: ~/.ollama/boss-serve.log). It does not start again after a reboot.\n'
  OLLAMA_HOST="$(ollama_hostport)" nohup ollama serve >"$HOME/.ollama/boss-serve.log" 2>&1 </dev/null &
}

start_ollama() {
  local i
  if ollama_up; then
    printf '  ✓ Ollama is running at %s\n' "$(ollama_url)"
    remember_ollama_url
    return 0
  fi
  printf 'Starting Ollama...\n'
  case "$(host_os)" in
    Linux)
      if command -v systemctl >/dev/null 2>&1 && systemctl cat ollama.service >/dev/null 2>&1; then
        as_root systemctl enable --now ollama.service </dev/null || true
      else
        start_ollama_serve
      fi
      ;;
    Darwin)
      if command -v brew >/dev/null 2>&1 && brew list --formula ollama >/dev/null 2>&1; then
        brew services start ollama </dev/null >/dev/null || true
      elif [[ -d /Applications/Ollama.app ]]; then
        open -a Ollama || true
      else
        start_ollama_serve
      fi
      ;;
    Windows)
      # The Ollama app serves on 127.0.0.1:11434, which Docker Desktop's host.docker.internal
      # reaches. Start the app when it is installed; otherwise a background `ollama serve`.
      local app=""
      [[ -z "${LOCALAPPDATA:-}" ]] || app="$(cygpath -u "$LOCALAPPDATA")/Programs/Ollama/ollama app.exe"
      if [[ -n "$app" && -f "$app" ]]; then
        "$app" >/dev/null 2>&1 </dev/null &
      else
        start_ollama_serve
      fi
      ;;
    *) start_ollama_serve ;;
  esac
  for i in $(seq 1 30); do
    if ollama_up; then
      printf '  ✓ Ollama is running at %s\n' "$(ollama_url)"
      remember_ollama_url
      return 0
    fi
    [[ "$i" -eq 30 ]] || sleep 1
  done
  printf '  ✗ Ollama did not start. Start it (ollama serve), then: '"$(hint_command)"' connect --install-ollama\n'
  return 1
}

# The containers reach the host as host.docker.internal. Docker Desktop forwards that to the
# host's loopback. Docker Engine on Linux maps it to the Docker bridge gateway, where an Ollama
# listening on 127.0.0.1 cannot be reached. With $1=1 or 2 (the full setup), BOSS then binds the
# Ollama service to the bridge gateway: reachable from this machine and its containers, not from
# the network. Never 0.0.0.0. Without it, the fix is printed and nothing changes.
reach_ollama() {
  local rebind="$1" port container gateway dropin i
  port="$(ollama_port)" || { printf '  ✗ BOSS_OLLAMA_URL must look like http://127.0.0.1:11434\n'; return 1; }
  container="http://host.docker.internal:$port"
  if container_sees_ollama "$container"; then
    return 0
  fi
  if [[ "$rebind" -eq 0 || "$(host_os)" != Linux ]] || ! command -v systemctl >/dev/null 2>&1 ||
     ! systemctl cat ollama.service >/dev/null 2>&1; then
    printf '  ✗ The BOSS containers cannot reach Ollama at %s. Ollama must listen on an address the Docker bridge reaches; on Linux run: '"$(hint_command)"' connect --install-ollama (it binds Ollama to the bridge address). See docs/community/MODEL_CONNECTIONS.md. Nothing was changed.\n' "$container"
    return 1
  fi
  docker_cmd
  gateway="$("${DOCKER[@]}" network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}' </dev/null 2>/dev/null || true)"
  if [[ ! "$gateway" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ || "$gateway" == 0.0.0.0 ]]; then
    printf '  ✗ Could not read the Docker bridge address. Set OLLAMA_HOST=<bridge address>:%s for the Ollama service, then: '"$(hint_command)"' connect ollama\n' "$port"
    return 1
  fi
  dropin="${BOSS_OLLAMA_DROPIN_DIR:-/etc/systemd/system/ollama.service.d}"
  # $1=2: this Ollama was here before this run. Other programs may use it on 127.0.0.1, so
  # moving it needs a yes at a terminal (default no) or --rebind-ollama.
  if [[ "$rebind" -eq 2 && "$REBIND_OLLAMA" -ne 1 ]] &&
     ! ask "Your Ollama already runs on 127.0.0.1, which the BOSS containers cannot reach. Move it to the Docker bridge address $gateway:$port? Programs that use 127.0.0.1:$port would then need OLLAMA_HOST=$gateway:$port."; then
    printf '  ✗ Your existing Ollama was left on 127.0.0.1, so the BOSS containers cannot reach it. Nothing was changed. To move it: '"$(hint_command)"' connect --install-ollama --rebind-ollama (or set OLLAMA_HOST=%s:%s for the service yourself, then: '"$(hint_command)"' connect ollama)\n' "$gateway" "$port"
    return 1
  fi
  printf 'Ollama listens on 127.0.0.1, which containers cannot reach on Linux. Binding it to the Docker bridge address %s:%s: this machine and its containers reach it, your network does not.\n' "$gateway" "$port"
  if ! as_root mkdir -p "$dropin" </dev/null ||
     ! printf '[Unit]\nAfter=docker.service\n\n[Service]\nEnvironment="OLLAMA_HOST=%s:%s"\n' "$gateway" "$port" |
         as_root tee "$dropin/boss-docker-bridge.conf" >/dev/null ||
     ! as_root systemctl daemon-reload </dev/null || ! as_root systemctl restart ollama.service </dev/null; then
    printf '  ✗ Could not change the Ollama service (this needs sudo). Set OLLAMA_HOST=%s:%s for it yourself, then: '"$(hint_command)"' connect ollama\n' "$gateway" "$port"
    return 1
  fi
  set_env_value BOSS_OLLAMA_URL "http://$gateway:$port"
  export BOSS_OLLAMA_URL="http://$gateway:$port"
  printf '  Ollama now listens on %s:%s (%s/boss-docker-bridge.conf). For the ollama command use: export OLLAMA_HOST=%s:%s\n' "$gateway" "$port" "$dropin" "$gateway" "$port"
  for i in $(seq 1 30); do
    if ollama_up && container_sees_ollama "$container"; then
      return 0
    fi
    [[ "$i" -eq 30 ]] || sleep 1
  done
  printf '  ✗ The BOSS containers still cannot reach Ollama at %s. Check: systemctl status ollama, then: '"$(hint_command)"' connect ollama\n' "$container"
  return 1
}

pull_local_model() {
  local model="$1" bytes dir free_kb need_kb
  if ollama_models | grep -qxF -- "$model"; then
    printf '  ✓ %s is already pulled\n' "$model"
    return 0
  fi
  bytes="$(python3 "$INSTALL_DIR/scripts/install/local_model.py" size "$model" </dev/null 2>/dev/null || echo unknown)"
  dir="${OLLAMA_MODELS:-}"
  if [[ -z "$dir" ]]; then
    if [[ -d /usr/share/ollama ]]; then dir=/usr/share/ollama; else dir="$HOME"; fi
  fi
  free_kb="$(df -Pk "$dir" 2>/dev/null | awk 'NR==2 {print $4}')"
  if [[ "$bytes" =~ ^[0-9]+$ ]]; then
    need_kb=$(( bytes / 1024 + 2 * 1024 * 1024 ))
    printf 'Model %s: about %s GB to download.\n' "$model" "$(gigabytes "$bytes")"
  else
    need_kb=$(( 10 * 1024 * 1024 ))
    printf 'Model %s: the Ollama registry did not say how large it is, so BOSS asks for 10 GB free.\n' "$model"
  fi
  if [[ "$free_kb" =~ ^[0-9]+$ ]]; then
    printf 'Disk: %s GB free in %s, %s GB needed.\n' "$(gigabytes $(( free_kb * 1024 )))" "$dir" "$(gigabytes $(( need_kb * 1024 )))"
    if (( free_kb < need_kb )); then
      printf '  ✗ Not enough disk space; nothing was downloaded. Free space, or choose a smaller model: '"$(hint_command)"' connect --install-ollama --local-model NAME\n'
      return 1
    fi
  else
    printf 'Disk: could not read free space in %s; pulling anyway.\n' "$dir"
  fi
  printf 'Pulling %s with ollama pull...\n' "$model"
  local pull_ok=0
  if [[ -t 1 ]]; then
    OLLAMA_HOST="$(ollama_hostport)" ollama pull "$model" </dev/null && pull_ok=1
  else
    # Not a terminal (a log, CI, a pipe): the progress spinner would fill it with escape codes.
    local pull_log
    pull_log="$(mktemp)"
    if OLLAMA_HOST="$(ollama_hostport)" ollama pull "$model" </dev/null >"$pull_log" 2>&1; then
      pull_ok=1
    else
      tail -n 5 "$pull_log" | sed 's/\x1b\[[0-9;?]*[A-Za-z]//g'
    fi
    rm -f "$pull_log"
  fi
  if [[ "$pull_ok" -ne 1 ]]; then
    printf '  ✗ ollama pull %s failed; the reason is above. Retry: '"$(hint_command)"' connect --install-ollama --local-model %s\n' "$model" "$model"
    return 1
  fi
  printf '  ✓ %s pulled\n' "$model"
}

# Register through POST /v1/setup/model, make it every role's model when no hosted model is
# connected, price it at zero, and check from the API container that the model is there.
# Container reachability must already be established.
register_ollama() {
  local model="$1" key port container result result_copy rc=0 args
  port="$(ollama_port)" || return 1
  container="http://host.docker.internal:$port"
  key="$(host_key)"
  [[ -n "$key" ]] || { printf '  ✗ no API key for the host tools; run '"$(hint_command)"' identity host-key\n'; return 1; }
  result="$(mktemp)"
  args=(--api-url "$(api_url)" --container-url "$container/v1" --default-if-no-hosted --env-file "$ENV_FILE")
  [[ -z "$model" ]] || args+=(--model "$model")
  BOSS_MODELS_RESULT="$result" BOSS_API_KEY="$key" BOSS_OLLAMA_URL="$(ollama_url)" \
    python3 "$INSTALL_DIR/scripts/install/connect_ollama.py" "${args[@]}" </dev/null || rc=$?
  model="$(grep -m 1 '^ollama_model=' "$result" | cut -d= -f2- || true)"
  result_copy="$(cat "$result")"
  [[ -z "${BOSS_MODELS_RESULT:-}" ]] || cat "$result" >> "$BOSS_MODELS_RESULT"
  rm -f "$result"
  [[ "$rc" -eq 0 && -n "$model" ]] || return 1
  local hosted restart=0
  hosted="$(printf '%s\n' "$result_copy" | grep -m 1 '^hosted=' | cut -d= -f2- || true)"
  rc=0
  python3 "$INSTALL_DIR/scripts/install/local_model.py" price-zero "$model" "$container/v1" "$ENV_FILE" </dev/null || rc=$?
  case "$rc" in
    0) printf '  Priced %s at zero for %s/v1 only (BOSS_MODEL_PRICES_JSON in .env)\n' "$model" "$container"; restart=1 ;;
    3) ;;
    *) printf '  ✗ %s was connected but not priced at zero; BOSS counts it at its default rate.\n' "$model" ;;
  esac
  # Nothing hosted: chat and the other surfaces that read OPENAI_* use the local model too.
  if [[ "$hosted" == no ]]; then
    rc=0
    python3 "$INSTALL_DIR/scripts/install/local_model.py" chat-local "$model" "$container/v1" "$ENV_FILE" </dev/null || rc=$?
    case "$rc" in
      0) printf '  Chat and the other OPENAI_* surfaces now use %s too (no hosted model is connected)\n' "$model"; restart=1 ;;
      3) ;;
      4) printf '  Chat keeps the OpenAI key in .env\n' ;;
      *) printf '  ✗ Chat was not pointed at %s; the reason is above.\n' "$model" ;;
    esac
  fi
  if [[ "$restart" -eq 1 ]]; then
    apply_env "Local model" || return 1
  fi
  if container_sees_ollama "$container" "$model"; then
    printf '  ✓ Checked: the BOSS API container sees %s in Ollama. No completion was run: Community setup makes no model calls; the first governed job verifies it.\n' "$model"
  else
    printf '  ✗ The BOSS API container does not see %s in Ollama. Check: ollama list, then: '"$(hint_command)"' connect ollama\n' "$model"
    return 1
  fi
}

# A hosted model is connected: the roles the Ollama fallback set go back to their defaults.
release_local_default() {
  local key
  key="$(host_key)"
  [[ -n "$key" ]] || return 0
  BOSS_API_KEY="$key" python3 "$INSTALL_DIR/scripts/install/connect_ollama.py" --release-default \
    --api-url "$(api_url)" --env-file "$ENV_FILE" </dev/null || true
}

# A running Ollama, found on this machine. Status: 0 connected, 1 failed, 2 skipped.
connect_ollama() {
  local assume="$1" model="${2:-}"
  if [[ "$assume" -ne 1 ]] &&
     ! ask "Connect the Ollama on this machine as a BOSS model? The BOSS containers reach it as host.docker.internal; no port is opened."; then
    printf '  skipped   Ollama (nothing was changed). Later: '"$(hint_command)"' connect ollama\n'
    return 2
  fi
  reach_ollama 0 || return 1
  register_ollama "$model"
}

# The whole local setup: install, start, reach from the containers, pull, register, check.
setup_local_model() {
  local model="$1" existing=1
  printf 'Setting up a local model: Ollama with %s\n' "$model"
  # An Ollama that was already installed or running belongs to the user: moving it needs consent.
  if ! command -v ollama >/dev/null 2>&1 && ! ollama_up; then
    existing=0
  fi
  install_ollama || return 1
  start_ollama || return 1
  reach_ollama "$([[ "$existing" -eq 1 ]] && echo 2 || echo 1)" || return 1
  pull_local_model "$model" || return 1
  register_ollama "$model"
}

# ---- the Models step: detect, connect what was found, offer to install when nothing is usable ---

ASSUME=0           # --connect-found / --yes: yes for found items (never for installs)
NO_QUESTIONS=0     # --yes / an unattended installer: ask nothing
INSTALL_OLLAMA=0   # --install-ollama: the whole local setup, unattended allowed
NO_LOCAL_MODEL=0   # --no-local-model: never offer the local setup
REBIND_OLLAMA=0    # --rebind-ollama: an existing Ollama may be moved to the Docker bridge
LOCAL_MODEL="$OLLAMA_DEFAULT_MODEL"
LOCAL_MODEL_SET=0
FROM_INSTALLER=0   # the installer already saved keys and handled Codex
FOUND_FILE=""

# Ask unless told not to. Every question defaults to No: Enter never downloads or installs
# anything (stranger test, rc10.27: Enter on the local-model question pulled ~4.4 GB).
ask() { [[ "$NO_QUESTIONS" -eq 0 ]] && ask_yes "$1"; }

model_state() {
  local key rc=0
  key="$(host_key)"
  BOSS_API_KEY="$key" python3 "$INSTALL_DIR/scripts/install/model_status.py" \
    --api-url "$(api_url)" --env-file "$ENV_FILE" "$@" </dev/null >/dev/null 2>&1 || rc=$?
  return "$rc"
}

# 0 a model BOSS can use is connected, 3 none, 4 BOSS cannot say.
usable_model() {
  local rc=0
  model_state --hosted || rc=$?
  [[ "$rc" -ne 0 ]] || return 0
  [[ "$rc" -ne 4 ]] || return 4
  rc=0
  model_state --local || rc=$?
  return "$rc"
}

print_model_rows() {
  local found="$1" key
  key="$(host_key)"
  BOSS_API_KEY="$key" python3 "$INSTALL_DIR/scripts/install/model_status.py" \
    --api-url "$(api_url)" --env-file "$ENV_FILE" ${found:+--found "$found"} \
    --boss "$(hint_command)" </dev/null
}

models_step() {
  local summary own_summary=0 key rc=0 size failed=0
  if [[ -n "$FOUND_FILE" ]]; then
    summary="$FOUND_FILE"
  else
    printf 'Looking for model keys, subscriptions, coding CLIs, and Ollama on this machine (read only)...\n'
    summary="$(mktemp)"; own_summary=1
    BOSS_OLLAMA_URL="$(ollama_url)" python3 "$INSTALL_DIR/scripts/install/discover_models.py" --summary "$summary" </dev/null
  fi
  state() { grep -m 1 "^$1=" "$summary" | cut -d= -f2-; }

  if [[ "$FROM_INSTALLER" -eq 0 ]]; then
    for key in openai anthropic google xai openrouter; do
      if [[ "$(state "${key}_key")" == found ]]; then
        connect_keys || true
        break
      fi
    done
  fi
  # A Codex, Claude Code or Grok Build login on this machine says which subscription you use.
  # Nothing is copied from it: BOSS offers to sign that subscription in inside BOSS.
  if [[ "$(state codex_login)" == found ]]; then
    offer_sign_in codex "$ASSUME" || true
  fi
  if [[ "$(state claude_login)" == found ]]; then
    offer_sign_in claude "$ASSUME" || true
  fi
  if [[ "$(state grok_login)" == found ]]; then
    offer_sign_in grok "$ASSUME" || true
  fi

  if [[ "$INSTALL_OLLAMA" -eq 1 ]]; then
    setup_local_model "$LOCAL_MODEL" || failed=1
  elif [[ "$(state ollama)" == found ]]; then
    if ollama_models | grep -qxF -- "$LOCAL_MODEL"; then
      connect_ollama "$ASSUME" "$LOCAL_MODEL" || true
    else
      connect_ollama "$ASSUME" || true
    fi
  fi

  release_local_default
  usable_model || rc=$?
  if [[ "$rc" -eq 3 ]]; then
    printf '\nNo model is connected yet, so BOSS cannot run model work.\n'
    # SIGN-IN IS OFFERED ONLY FOR A LOGIN FOUND ON THIS MACHINE (offered above). The stranger
    # test (r3) was asked three sign-in questions right after each tool was reported "not found";
    # the rest is one line, and Setup › Models signs any subscription in later.
    local missing=()
    for key in codex claude grok; do
      [[ "$(state "${key}_login")" == found ]] || missing+=("$(provider_label "$key")")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
      local joined
      joined="$(printf '%s, ' "${missing[@]}")"; joined="${joined%, }"
      printf '  Not found: %s — you can sign in to a subscription later in Setup › Models.\n' "$joined"
    fi
    rc=0
    usable_model || rc=$?
  fi
  if [[ "$rc" -eq 3 && "$NO_LOCAL_MODEL" -eq 0 && "$INSTALL_OLLAMA" -eq 0 ]]; then
    size="$(python3 "$INSTALL_DIR/scripts/install/local_model.py" size "$LOCAL_MODEL" </dev/null 2>/dev/null || echo unknown)"
    [[ "$size" =~ ^[0-9]+$ ]] && size="about $(gigabytes "$size") GB" || size="size unknown"
    # Optional and large: asked with No as the default; unattended runs never install it
    # unless --install-ollama asks for it.
    if ask "Optional: set up a free local model ($size download)? BOSS installs Ollama if needed and downloads $LOCAL_MODEL. Slow on CPU; a subscription or API key works without it."; then
      setup_local_model "$LOCAL_MODEL" || true
    else
      printf '  next      A free local model: '"$(hint_command)"' connect --install-ollama  (or --local-model NAME)\n'
    fi
  fi
  if [[ "$FROM_INSTALLER" -eq 0 ]]; then
    if [[ "$(state codex_login)" != found ]]; then
      printf '  next      Codex: '"$(hint_command)"' connect codex  (signs in inside BOSS through Codex'"'"'s own login)\n'
    fi
    printf '\nModels\n'
    print_model_rows "$summary" || true
  fi
  [[ "$own_summary" -eq 0 ]] || rm -f "$summary"
  # An explicit --install-ollama that did not finish is a failure, not a note.
  return "$failed"
}

cmd_connect() {
  local what="" offer=0 mode=steps summary
  need_install
  while [[ $# -gt 0 ]]; do
    case "$1" in
      codex|claude|grok|ollama|keys) what="$1"; shift ;;
      --connect-found) ASSUME=1; shift ;;
      --yes|-y) ASSUME=1; NO_QUESTIONS=1; shift ;;
      --accept-database-fallback)
        die "--accept-database-fallback is not needed: a subscription signs in inside BOSS through its own login ($(hint_command) connect codex|claude|grok); nothing is copied or stored from this machine." ;;
      --install-ollama) INSTALL_OLLAMA=1; shift ;;
      --local-model)
        LOCAL_MODEL="${2:-}"; LOCAL_MODEL_SET=1; shift 2 || die "--local-model needs a model name"
        valid_model_name "$LOCAL_MODEL" || die "--local-model takes an Ollama model name such as $OLLAMA_DEFAULT_MODEL" ;;
      --no-local-model) NO_LOCAL_MODEL=1; shift ;;
      --rebind-ollama) REBIND_OLLAMA=1; shift ;;
      --list) mode=list; shift ;;
      --summary) mode=summary; shift ;;
      # Used by the installer.
      --offer) offer=1; shift ;;
      --no-questions) NO_QUESTIONS=1; shift ;;
      --from-installer) FROM_INSTALLER=1; shift ;;
      --found) FOUND_FILE="${2:?--found needs a file}"; shift 2 ;;
      *) die "connect does not take that argument (see boss help). Model keys are read from the environment, never from arguments, so the argument is not repeated here." ;;
    esac
  done
  case "$mode" in
    list)
      printf 'Model keys, subscriptions, coding CLIs, and Ollama on this machine (read only):\n'
      BOSS_OLLAMA_URL="$(ollama_url)" python3 "$INSTALL_DIR/scripts/install/discover_models.py" </dev/null
      return ;;
    summary)
      summary="$(mktemp)"
      BOSS_OLLAMA_URL="$(ollama_url)" python3 "$INSTALL_DIR/scripts/install/discover_models.py" --summary "$summary" </dev/null >/dev/null
      print_model_rows "$summary"
      rm -f "$summary"
      return ;;
  esac
  case "$what" in
    keys) connect_keys; return ;;
    ollama)
      if [[ "$INSTALL_OLLAMA" -eq 1 ]]; then
        setup_local_model "$LOCAL_MODEL"
      elif [[ "$offer" -eq 1 ]]; then
        connect_ollama "$ASSUME"
      else
        connect_ollama 1 "$([[ "${LOCAL_MODEL_SET:-0}" -eq 1 ]] && printf '%s' "$LOCAL_MODEL")"
      fi
      return ;;
    codex|claude|grok)
      if [[ "$offer" -eq 1 ]]; then
        offer_sign_in "$what" "$ASSUME"
      else
        sign_in "$what"
      fi
      return ;;
  esac
  models_step
}

# ---- BOSS fixes itself -------------------------------------------------------------------------

# The self-installer runs on THIS host (never in a container), with python3 and nothing else.
cmd_self_fix() {
  need_install
  [[ $# -gt 0 ]] || die "self-fix needs a command: seed, enable, enroll, watch [--install-service], install SFX, remove SFX, remove-all, status, plan-upgrade --to REF"
  command -v python3 >/dev/null 2>&1 || die "python3 is needed on this machine for the self-installer"
  case "$1" in
    enroll)
      # The installer's own key (sys_self_installer): written 0600 beside .env, never printed.
      local key_file="$INSTALL_DIR/.boss/self-installer.key" key
      mkdir -p "$INSTALL_DIR/.boss" && chmod 700 "$INSTALL_DIR/.boss"
      key="$(compose exec -T -u boss api python -m boss_engine.identity.cli self-installer-key --quiet </dev/null)" ||
        die "BOSS did not issue a key. Is the api service running ($(hint_command) status)?"
      [[ "$key" == boss_sak_* ]] || die "BOSS did not issue a key."
      (umask 077 && printf '%s\n' "$key" > "$key_file")
      printf 'This host can now install the self-fixes you approve. The key is in %s.\n' "$key_file" ;;
    enable)
      # The installer mints its key through `docker compose exec`: with this host's Docker.
      docker_cmd
      BOSS_SELF_FIX_DOCKER="${DOCKER[*]}" BOSS_SELF_FIX_API="$(api_url)" \
        python3 "$INSTALL_DIR/scripts/install/self_fix_installer.py" --dir "$INSTALL_DIR" "$@" ;;
    *)
      local api
      api="$(api_url)"
      BOSS_SELF_FIX_API="$api" python3 "$INSTALL_DIR/scripts/install/self_fix_installer.py" \
        --dir "$INSTALL_DIR" "$@" ;;
  esac
}

# ---- the terminal -----------------------------------------------------------------------------

# METATRON, NATIVELY (BOSSAPP-761). Colours, keys and the terminal's size work as they do for any
# program on this machine, not through `docker compose exec`. The host tools' key reaches it
# through the environment, never a command line, and is never printed. Rich and prompt_toolkit
# live in a virtualenv of their own outside the install directory, rebuilt when their pins change;
# if they cannot be installed Metatron still runs, as plain text. `make metatron` still runs it
# inside the API container.
metatron_python() {
  local py req venv want stamp
  py="$(command -v python3 || true)"
  [[ -n "$py" ]] || die "Metatron needs python3 on this machine. Or run it in the container: cd $INSTALL_DIR && make metatron"
  "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null ||
    die "Metatron needs Python 3.9 or newer here. Or run it in the container: cd $INSTALL_DIR && make metatron"
  req="$INSTALL_DIR/scripts/metatron-requirements.txt"
  if [[ ! -f "$req" || -n "${BOSS_METATRON_NO_INSTALL:-}" ]]; then
    printf '%s\n' "$py"; return 0
  fi
  venv="${BOSS_METATRON_VENV:-${XDG_DATA_HOME:-$HOME/.local/share}/boss/metatron-venv}"
  want="$(cksum <"$req" | cut -d' ' -f1)"
  stamp="$venv/.boss-requirements"
  if [[ ! -x "$venv/bin/python" || "$(cat "$stamp" 2>/dev/null || true)" != "$want" ]]; then
    printf 'Setting up the terminal once (Rich, prompt_toolkit) in %s\n' "$venv" >&2
    if mkdir -p "$(dirname "$venv")" && "$py" -m venv "$venv" >/dev/null 2>&1 &&
       "$venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$req" >/dev/null 2>&1; then
      printf '%s\n' "$want" >"$stamp"
    else
      printf 'boss: could not install Rich and prompt_toolkit; Metatron runs as plain text.\n' >&2
      printf '%s\n' "$py"; return 0
    fi
  fi
  printf '%s\n' "$venv/bin/python"
}

metatron_rust_bin() {
  local cand
  if [[ -n "${BOSS_METATRON_BIN:-}" && -x "${BOSS_METATRON_BIN}" ]]; then
    printf '%s\n' "$BOSS_METATRON_BIN"; return 0
  fi
  for cand in \
    "$INSTALL_DIR/bin/metatron" \
    "${XDG_DATA_HOME:-$HOME/.local/share}/boss/bin/metatron" \
    "$INSTALL_DIR/metatron/target/release/metatron"
  do
    if [[ -x "$cand" ]]; then
      printf '%s\n' "$cand"; return 0
    fi
  done
  cand="$(command -v metatron 2>/dev/null || true)"
  if [[ -n "$cand" && -x "$cand" ]]; then
    printf '%s\n' "$cand"; return 0
  fi
  return 1
}

metatron_install_binary() {
  local installer="$INSTALL_DIR/metatron/scripts/install-metatron.sh"
  [[ -x "$installer" || -f "$installer" ]] ||
    die "Metatron binary installer not found at $installer"
  local bin_dir="${BOSS_METATRON_BIN_DIR:-$INSTALL_DIR/bin}"
  bash "$installer" --bin-dir "$bin_dir" "$@"
}

metatron_upgrade_binary() {
  local installer="$INSTALL_DIR/metatron/scripts/install-metatron.sh"
  [[ -f "$installer" ]] || return 0
  local bin_dir="${BOSS_METATRON_BIN_DIR:-$INSTALL_DIR/bin}"
  if [[ -n "${BOSS_METATRON_RELEASE_DIR:-}" && -d "${BOSS_METATRON_RELEASE_DIR}" ]]; then
    bash "$installer" --bin-dir "$bin_dir" --from-dir "$BOSS_METATRON_RELEASE_DIR" >/dev/null 2>&1 ||
      printf 'boss: metatron binary upgrade skipped (checksum or install error)\n' >&2
  elif [[ -n "${BOSS_METATRON_RELEASE_URL:-}" ]]; then
    bash "$installer" --bin-dir "$bin_dir" --base-url "$BOSS_METATRON_RELEASE_URL" >/dev/null 2>&1 ||
      printf 'boss: metatron binary upgrade skipped (download or verification error)\n' >&2
  fi
  return 0
}

cmd_metatron() {
  need_install
  local client_mode="${BOSS_METATRON_CLIENT:-auto}"
  local install_mode=0
  local pass_args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --rust) client_mode=rust; shift ;;
      --legacy) client_mode=legacy; shift ;;
      --install-binary) install_mode=1; shift ;;
      *) pass_args+=("$1"); shift ;;
    esac
  done

  if [[ "$install_mode" -eq 1 ]]; then
    metatron_install_binary ${pass_args[@]+"${pass_args[@]}"}
    return 0
  fi

  local key project rust_bin=""
  key="$(host_key)"
  [[ -n "$key" ]] || die "no key for the host tools. Is the api service running ($(hint_command) status)? Then: $(hint_command) identity host-key"
  project="${BOSS_PROJECT_ID:-$(env_value BOSS_DEFAULT_PROJECT_ID)}"
  project="${project:-boss-dogfood}"

  if [[ "$client_mode" != "legacy" ]]; then
    rust_bin="$(metatron_rust_bin || true)"
  fi

  if [[ "$client_mode" == "rust" ]]; then
    [[ -n "$rust_bin" ]] || die "Rust Metatron binary not found. Install it with: $(hint_command) metatron --install-binary (or build: make metatron-build)"
    BOSS_API_URL="$(api_url)" BOSS_API_KEY="$key" BOSS_PROJECT_ID="$project" \
      exec "$rust_bin" ${pass_args[@]+"${pass_args[@]}"}
  fi

  if [[ "$client_mode" == "auto" && -n "$rust_bin" ]]; then
    BOSS_API_URL="$(api_url)" BOSS_API_KEY="$key" BOSS_PROJECT_ID="$project" \
      exec "$rust_bin" ${pass_args[@]+"${pass_args[@]}"}
  fi

  # Legacy Python TUI path (MT-11: retained behind --legacy during transition, then removed).
  [[ -f "$INSTALL_DIR/scripts/metatron_tui.py" ]] || die "this release has no legacy Python Metatron terminal; install the Rust binary with: $(hint_command) metatron --install-binary"
  if [[ "$client_mode" == "legacy" ]]; then
    printf 'boss: using legacy Python Metatron TUI (--legacy); scheduled for removal after one release.\n' >&2
  fi
  local py
  py="$(metatron_python)"
  BOSS_API_URL="$(api_url)" BOSS_API_KEY="$key" BOSS_PROJECT_ID="$project" \
    exec "$py" "$INSTALL_DIR/scripts/metatron_tui.py" ${pass_args[@]+"${pass_args[@]}"}
}

# ---- identity ---------------------------------------------------------------------------------

# The identity CLI inside the api container, as the boss user (never root: files it writes must
# stay the boss user's).
identity_cli() {
  local tty=(-T)
  [[ -t 0 && -t 1 ]] && tty=()
  compose exec ${tty[@]+"${tty[@]}"} -u boss api python -m boss_engine.identity.cli "$@"
}

cmd_identity() {
  need_install
  [[ $# -gt 0 ]] || die "identity needs a command: setup-link, claim-status, recover-owner, host-key, legacy, posture, audit, migrate (see boss help)"
  case "$1" in
    # The console address the host tools print (console_base), for the installer's card.
    console-url) shift; console_base; printf '\n' ;;
    host-key)
      shift
      [[ $# -eq 0 ]] || die "host-key takes no options"
      issue_host_key >/dev/null || die "BOSS did not issue a key. Is the api service running ($(hint_command) status)?"
      printf 'A new key for the host tools is in %s as BOSS_HOST_API_KEY. Earlier ones stopped working.\n' "$ENV_FILE" ;;
    scrub-env)
      shift
      python3 -m boss_engine.services.worker_credentials scrub --env-file "$ENV_FILE" "$@" ;;
    mcp-key|egress-key|seed-test-accounts)
      die "$1 prints a credential, which this command never does. Use make mcp-setup for MCP, or run it in the container (see docs/community/IDENTITY_ADMIN.md)." ;;
    *) identity_cli "$@" ;;
  esac
}

# ---- the local git remote and local review (BOSSAPP-948) ------------------------------------
# A token is never printed, never an argument of a process, never in a URL or .git/config: it goes
# to git's credential helper on stdin, and to curl as a header on stdin.

git_remote_base() {
  local base="${BOSS_GIT_REMOTE_BASE:-}" port
  if [[ -z "$base" ]]; then
    port="$(env_value BOSS_WEB_PORT)"; base="http://localhost:${port:-3000}"
  fi
  printf '%s' "${base%/}"
}

credential_helper() {
  if [[ -n "${BOSS_GIT_CREDENTIAL_HELPER:-}" ]]; then printf '%s' "$BOSS_GIT_CREDENTIAL_HELPER"; return; fi
  if [[ "$(host_os)" == Darwin ]]; then printf 'osxkeychain'; return; fi
  # Git for Windows ships Git Credential Manager, which keeps it in Windows Credential Manager.
  if [[ "$(host_os)" == Windows ]]; then printf 'manager'; return; fi
  if [[ -x "$(git --exec-path 2>/dev/null)/git-credential-libsecret" ]] || command -v git-credential-libsecret >/dev/null 2>&1; then
    printf 'libsecret'; return
  fi
  # No keychain on this machine: git keeps it in memory for a day, never on disk.
  printf 'cache --timeout=86400'
}

PERSON_TOKEN_REFUSAL='Run `boss clone <project>` or `boss login` first: comments are signed by a person.'

# A PERSON's token: a personal access token (boss_pat_…), never this machine's host tools key —
# what that key signs reads as no person's (BOSSAPP-948). Only the shape is checked here (no
# network, nothing printed); `boss login` asks BOSS who it belongs to.
is_person_token() {
  local token="$1" host
  [[ "$token" == boss_pat_* ]] || return 1
  host="$(env_value BOSS_HOST_API_KEY)"
  [[ -z "$host" || "$token" != "$host" ]]
}

# The person's BOSS token: what is stored for this BOSS (stored_token), else asked once on the
# terminal (hidden). Never the host tools' key. Printed to stdout for a $(...) capture only —
# never echoed to the terminal; the caller exits when this fails.
person_token() {
  local token
  token="$(stored_token)"
  if [[ -z "$token" ]] && have_tty; then
    printf 'Your personal BOSS access token (boss_pat_…, from Account › Access tokens): ' >/dev/tty
    IFS= read -rs token </dev/tty || token=""
    printf '\n' >/dev/tty
  fi
  [[ -n "$token" ]] || die "no personal BOSS token: set BOSS_TOKEN, run boss login, or run this on a terminal."
  is_person_token "$token" || die "that is not a personal access token (boss_pat_…): the host tools' key and other keys cannot sign for a person. Make one in Account › Access tokens."
  printf '%s' "$token"
}

# Keep TOKEN in git's credential helper (the keychain on macOS), keyed by this BOSS's address.
remember_token() {
  local token="$1" base proto hostport
  base="$(git_remote_base)"; proto="${base%%://*}"; hostport="${base#*://}"; hostport="${hostport%%/*}"
  printf 'protocol=%s\nhost=%s\nusername=boss\npassword=%s\n\n' "$proto" "$hostport" "$token" |
    git -c credential.helper= -c "credential.helper=$(credential_helper)" credential approve
}

# One call to the API, signed with TOKEN (read from the header on stdin, never an argument).
api_call() {
  local token="$1" method="$2" path="$3" body="${4:-}"
  if [[ -n "$body" ]]; then
    printf 'Authorization: Bearer %s\n' "$token" | curl -sS -m 30 -X "$method" "$(api_url)$path" \
      -H @- -H 'Content-Type: application/json' --data-binary "$body" -w '\n%{http_code}'
  else
    printf 'Authorization: Bearer %s\n' "$token" | curl -sS -m 30 -X "$method" "$(api_url)$path" \
      -H @- -w '\n%{http_code}'
  fi
}

json_of() { python3 -c 'import json,sys; print(json.dumps(dict(zip(sys.argv[1::2], sys.argv[2::2]))))' "$@"; }

cmd_clone() {
  need_install
  local project="" dir="" branch="" open_it=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --branch) branch="${2:?--branch needs a name}"; shift 2 ;;
      --open) open_it=1; shift ;;
      -*) die "clone: unknown option $1" ;;
      *) if [[ -z "$project" ]]; then project="$1"; elif [[ -z "$dir" ]]; then dir="$1"; else die "clone takes PROJECT [DIR]"; fi; shift ;;
    esac
  done
  [[ -n "$project" ]] || die "clone needs the project: boss clone PROJECT [DIR] [--branch B]"
  local base url helper token
  token="$(person_token)" || exit 1
  # A person types what the console shows: the project's name, slug or id, in any case. The
  # clone URL needs the exact id, so resolve it among the projects this person can read; an
  # exact id always wins, and a name two projects share is refused rather than guessed.
  local listing resolved
  listing="$(api_call "$token" GET /v1/projects 2>/dev/null)" || listing=""
  if [[ "${listing##*$'\n'}" == 200 ]]; then
    resolved="$(python3 -c '
import json, sys
value = sys.argv[1]
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit()
rows = data if isinstance(data, list) else (
    data.get("items", data.get("projects")) if isinstance(data, dict) else None)
if not isinstance(rows, list):
    sys.exit()
rows = [r for r in rows if isinstance(r, dict)]
ids = {str(r.get("id")) for r in rows if r.get("id")}
if value in ids:
    print(value)
    sys.exit()
want = value.casefold()
hits = {str(r["id"]) for r in rows if r.get("id") and want in
        {str(r.get(k) or "").casefold() for k in ("id", "name", "slug")}}
if len(hits) > 1:
    sys.exit(2)
print(next(iter(hits), ""))
' "$project" <<<"${listing%$'\n'*}")" || {
      [[ $? -eq 2 ]] && die "More than one project is named $project. Use the project id from its BOSS page."
      resolved=""
    }
    [[ -z "$resolved" ]] || project="$resolved"
  fi
  [[ "$project" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$ ]] || die "No accessible project id for that name. Use the project id from its BOSS page."
  dir="${dir:-$HOME/code/$project}"
  dir="${dir/#\~/$HOME}"
  [[ ! -e "$dir" || -z "$(ls -A "$dir" 2>/dev/null)" ]] || die "$dir already exists and is not empty. Pick another folder."
  base="$(git_remote_base)"; url="$base/git/$project.git"; helper="$(credential_helper)"
  # The token goes to the credential helper (the keychain), keyed by this BOSS's address.
  remember_token "$token"
  mkdir -p "$(dirname "$dir")"
  git -c credential.helper= -c "credential.helper=$helper" clone ${branch:+--branch "$branch"} "$url" "$dir" ||
    die "the clone did not complete (is BOSS running, and is $project a local project?)"
  git -C "$dir" config credential.helper "$helper"
  printf 'Cloned %s into %s%s\n' "$project" "$dir" "${branch:+ on $branch}"
  local said code
  said="$(api_call "$token" POST "/v1/projects/$project/local-repo/working-copies" \
    "$(json_of path "$dir" branch "${branch:-}" machine "$(hostname -s 2>/dev/null || hostname)")" 2>/dev/null || true)"
  code="${said##*$'\n'}"
  [[ "$code" == 200 ]] && printf 'The change page lists it under Working copy.\n' ||
    printf 'BOSS did not record the working copy (HTTP %s); the clone is fine.\n' "${code:-000}"
  if [[ "$open_it" -eq 1 ]]; then
    if command -v code >/dev/null 2>&1; then code "$dir" || true
    elif [[ "$(host_os)" == Darwin ]]; then open "$dir" || true
    elif [[ "$(host_os)" == Windows ]]; then explorer.exe "$(cygpath -w "$dir")" || true
    fi
  fi
}

# The person's token for review commands: BOSS_TOKEN, else what boss clone / boss login stored
# for this BOSS's address. Empty when there is none — never the host tools' key.
stored_token() {
  local base proto hostport out
  [[ -n "${BOSS_TOKEN:-}" ]] && { printf '%s' "$BOSS_TOKEN"; return; }
  base="$(git_remote_base)"; proto="${base%%://*}"; hostport="${base#*://}"; hostport="${hostport%%/*}"
  out="$(printf 'protocol=%s\nhost=%s\nusername=boss\n\n' "$proto" "$hostport" |
    GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false \
    git -c credential.helper= -c "credential.helper=$(credential_helper)" credential fill 2>/dev/null || true)"
  out="$(printf '%s\n' "$out" | sed -n 's/^password=//p' | head -n 1)"
  printf '%s' "$out"
}

# boss login: keep a person's own access token for this BOSS, so `boss review` signs as them.
# The token is asked for hidden on the terminal (or read from stdin with --with-token, or
# BOSS_TOKEN), checked with BOSS (GET /v1/identity/me: it must be a person's), and handed to git's
# credential helper — never printed, never an argument, never in a file BOSS writes.
cmd_login() {
  need_install
  local token="${BOSS_TOKEN:-}" from_stdin=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --with-token) from_stdin=1; shift ;;
      *) die "login: unknown option $1 (boss login [--with-token < file])" ;;
    esac
  done
  if [[ -z "$token" && "$from_stdin" -eq 1 ]]; then
    IFS= read -r token || true
  elif [[ -z "$token" ]]; then
    have_tty || die "boss login needs a terminal, BOSS_TOKEN, or --with-token on stdin."
    printf 'Make a personal access token in the console (Account › Access tokens), then paste it.\n' >/dev/tty
    printf 'Personal access token (boss_pat_…, hidden): ' >/dev/tty
    IFS= read -rs token </dev/tty || token=""
    printf '\n' >/dev/tty
  fi
  token="${token//[[:space:]]/}"
  [[ -n "$token" ]] || die "no token given."
  is_person_token "$token" || die "that is not a personal access token (boss_pat_…): the host tools' key and other keys cannot sign for a person."
  local said code
  said="$(api_call "$token" GET "/v1/identity/me" 2>/dev/null || true)"
  code="${said##*$'\n'}"; said="${said%$'\n'*}"
  case "$code" in
    200) ;;
    401|403) die "BOSS refused that token (HTTP $code): it is expired, revoked or mistyped." ;;
    *) die "could not reach BOSS at $(api_url) to check the token (HTTP ${code:-000}). Is BOSS running?" ;;
  esac
  local who
  who="$(python3 -c '
import json, sys
try:
    me = json.loads(sys.stdin.read() or "{}")
except ValueError:
    me = {}
if me.get("kind") != "user":
    sys.exit(3)
print(me.get("display_name") or me.get("email") or me.get("principal_id") or "you")
' <<<"$said")" || die "that token is not a person's: comments are signed by a person."
  remember_token "$token"
  printf 'Signed in as %s. The token is kept by git'"'"'s credential helper (%s), for git and boss review.\n' \
    "$who" "$(credential_helper)"
}

project_from_remote() {
  local remote
  remote="$(git remote get-url origin 2>/dev/null || true)"
  [[ "$remote" =~ /git/([A-Za-z0-9._-]+)(/[A-Za-z0-9._-]+)?\.git/?$ ]] && printf '%s' "${BASH_REMATCH[1]}"
}

cmd_review() {
  need_install
  local project="" severity="" args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --project) project="${2:?--project needs an id}"; shift 2 ;;
      --severity) severity="${2:?--severity needs must, should or nit}"; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  set -- "${args[@]+"${args[@]}"}"
  [[ $# -ge 2 ]] || die "review needs: comment N FILE:LINE TEXT | list N | reply N ID TEXT | resolve N ID"
  local action="$1" number="$2"; shift 2
  [[ "$number" =~ ^[0-9]+$ ]] || die "the change number is a number: $number"
  project="${project:-$(project_from_remote)}"
  [[ -n "$project" ]] || die "which project? Run this inside a working copy from boss clone, or pass --project."
  local token said code body base="/v1/projects/$project/local-changes/$number"
  token="$(stored_token)"
  # Signed by a person or not at all: no fallback to the host tools' key (BOSSAPP-948).
  [[ -n "$token" ]] && is_person_token "$token" || die "$PERSON_TOKEN_REFUSAL"
  case "$action" in
    comment)
      [[ $# -eq 2 ]] || die "review comment N FILE:LINE \"TEXT\""
      local anchor="$1" text="$2" file line
      file="${anchor%:*}"; line="${anchor##*:}"
      [[ "$anchor" == *:* && "$line" =~ ^[0-9]+$ ]] || { file="$anchor"; line=""; }
      case "$severity" in ""|must|must_fix) severity="must fix" ;; should|should_fix) severity="should fix" ;; nit) ;; *) die "--severity is must, should or nit" ;; esac
      if [[ -n "$line" ]]; then
        body="$(python3 -c 'import json,sys; print(json.dumps({"path": sys.argv[1], "line": int(sys.argv[2]), "body": sys.argv[3], "severity": sys.argv[4], "origin": "cli"}))' "$file" "$line" "$text" "$severity")"
      else
        body="$(python3 -c 'import json,sys; print(json.dumps({"path": sys.argv[1], "body": sys.argv[2], "severity": sys.argv[3], "origin": "cli"}))' "$file" "$text" "$severity")"
      fi
      said="$(api_call "$token" POST "$base/comments" "$body")" ;;
    list) said="$(api_call "$token" GET "$base/comments")" ;;
    reply)
      [[ $# -eq 2 && "$1" =~ ^[0-9]+$ ]] || die "review reply N ID \"TEXT\""
      said="$(api_call "$token" POST "$base/comments/$1/reply" "$(json_of body "$2" origin cli)")" ;;
    resolve)
      [[ $# -eq 1 && "$1" =~ ^[0-9]+$ ]] || die "review resolve N ID"
      said="$(api_call "$token" POST "$base/comments/$1/resolve" '{}')" ;;
    *) die "review: comment, list, reply or resolve" ;;
  esac
  code="${said##*$'\n'}"; said="${said%$'\n'*}"
  BOSS_REVIEW_ACTION="$action" BOSS_REVIEW_NUMBER="$number" BOSS_REVIEW_CODE="$code" python3 -c '
import json, os, sys
action, number, code = os.environ["BOSS_REVIEW_ACTION"], os.environ["BOSS_REVIEW_NUMBER"], os.environ["BOSS_REVIEW_CODE"]
try:
    data = json.loads(sys.stdin.read() or "{}")
except ValueError:
    data = {}
if code != "200":
    detail = data.get("detail")
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("error")
    msg = data.get("message") or (detail if isinstance(detail, str) else "") or data.get("error") or ("HTTP " + code)
    print("boss: " + str(msg), file=sys.stderr); sys.exit(1)
def where(c):
    return (c.get("path") or "(the change)") + (":" + str(c["line"]) if c.get("line") else "")
if action == "list":
    for t in data.get("items", []):
        print("  %-10s %-24s %-40s %s" % (t["state"], where(t), (t["body"][:38] + "…") if len(t["body"]) > 39 else t["body"], t["author"]))
    if not data.get("items"):
        print("  no comments on change #" + number)
else:
    verb = {"comment": "comment", "reply": "reply", "resolve": "resolved"}[action]
    print("✓ %s %s on change #%s · %s · %s · %s" % (verb, data.get("id"), number, where(data), data.get("severity_words", ""), data.get("state", "")))
' <<<"$said"
}

# ---- the test plan's fault kit (scripts/install/qa_fault.py) ---------------------------------
# Signed by a person (their token, never the host tools' key): the kit pushes as them and reads
# what they may read. The token reaches the helper on stdin and git through the credential helper.
cmd_qa() {
  need_install
  local what="${1:-}"; shift || true
  case "$what" in
    fault|disk-pressure|report|diagnostics) ;;
    *) die "qa: fault, disk-pressure, report or diagnostics (boss qa fault --list)" ;;
  esac
  if [[ "$what" == fault ]] && [[ " $* " == *" --list "* ]]; then
    python3 "$SELF_DIR/qa_fault.py" fault --list; return
  fi
  local token
  if [[ "$what" == disk-pressure ]]; then
    # The host's own disk, from the host shell: the Host tools key, as the storage readings are.
    token="$(host_key)" || die "BOSS did not give the host tools a key. Is the api service running ($(hint_command) status)?"
  else
    token="$(person_token)" || exit 1
  fi
  [[ "$what" == fault ]] && remember_token "$token"
  printf '%s\n' "$token" | BOSS_QA_API="$(api_url)" BOSS_QA_REMOTE="$(git_remote_base)" \
    BOSS_QA_HELPER="$(credential_helper)" \
    python3 "$SELF_DIR/qa_fault.py" "$what" "$@"
}

# ---- boss runs (scripts/install/boss_runs.py) -------------------------------------------------
# Signed by a person: their token reaches the helper on stdin, never an argument. The project is
# --project, else the working copy's remote, else BOSS_PROJECT.
cmd_runs() {
  need_install
  local project="${BOSS_PROJECT:-}" args=() token
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --project) project="${2:?--project needs an id}"; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  [[ -n "$project" ]] || project="$(project_from_remote)"
  token="$(person_token)" || exit 1
  printf '%s\n' "$token" | BOSS_RUNS_API="$(api_url)" BOSS_RUNS_PROJECT="$project" \
    python3 "$SELF_DIR/boss_runs.py" "${args[@]+"${args[@]}"}"
}

cmd_targets() {
  need_install
  local project="${BOSS_PROJECT:-}" args=() token
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --project) project="${2:?--project needs an id}"; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  [[ -n "$project" ]] || project="$(project_from_remote)"
  token="$(person_token)" || exit 1
  printf '%s\n' "$token" | BOSS_RUNS_API="$(api_url)" BOSS_RUNS_PROJECT="$project" \
    python3 "$SELF_DIR/boss_targets.py" "${args[@]+"${args[@]}"}"
}

cmd_check_onboarding() {
  need_install
  local project="${BOSS_PROJECT:-}" args=() token
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --project) project="${2:?--project needs an id}"; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  [[ -n "$project" ]] || project="$(project_from_remote)"
  token="$(person_token)" || exit 1
  printf '%s\n' "$token" | BOSS_RUNS_API="$(api_url)" BOSS_RUNS_PROJECT="$project" \
    python3 "$SELF_DIR/boss_check_onboarding.py" "${args[@]+"${args[@]}"}"
}

cmd_mcp() {
  if [[ "${1:-}" == companion ]]; then
    shift
    local py="${BOSS_MCP_PYTHON:-$HOME/.local/share/boss-personal-mcp/venv/bin/python}"
    [[ -x "$py" ]] || py="$(command -v python3)"
    (cd "$INSTALL_DIR" && "$py" -m tools.mcp_workstation "$@")
    return
  fi
  if [[ "${1:-}" == pair ]]; then
    shift
    python3 "$SELF_DIR/mcp_pair.py" "$@"
    return
  fi
  [[ "${1:-}" == sync ]] || die "use boss mcp sync codex|claude|other --project ID"
  shift
  local manifest token result code opt apply=false
  export BOSS_INSTALL_DIR="$INSTALL_DIR"
  for opt in "$@"; do
    case "$opt" in
      --watch|--publish|--link|--unlink) python3 "$SELF_DIR/mcp_sync.py" "$@"; return ;;
      --apply) apply=true ;;
    esac
  done
  manifest="$(python3 "$SELF_DIR/mcp_sync.py" "$@")" || return $?
  if [[ "$apply" == false ]]; then printf '%s\n' "$manifest"; return; fi
  token="$(person_token)"
  result="$(api_call "$token" POST /v1/mcp/sync "$manifest")"
  code="${result##*$'\n'}"
  if [[ "$code" != 200 ]]; then
    die "MCP sync returned HTTP $code. Check your BOSS permissions. For browser authorization, publish the inventory with --publish and select Sync MCP in the project’s MCP library."
  fi
  printf '%s\n' "${result%$'\n'*}" | python3 -m json.tool
}

case "$COMMAND" in
  mcp) cmd_mcp "$@" ;;
  clone) cmd_clone "$@" ;;
  login) cmd_login "$@" ;;
  review) cmd_review "$@" ;;
  status) cmd_status "$@" ;;
  metatron|terminal) cmd_metatron "$@" ;;
  identity) cmd_identity "$@" ;;
  open) cmd_open "$@" ;;
  stop) cmd_stop "$@" ;;
  start) cmd_start "$@" ;;
  password) cmd_password "$@" ;;
  doctor|checkup) cmd_doctor "$@" ;;
  logs) cmd_logs "$@" ;;
  connect) cmd_connect "$@" ;;
  upgrade) cmd_upgrade "$@" ;;
  rollback) cmd_rollback "$@" ;;
  update) cmd_update "$@" ;;
  uninstall) cmd_uninstall "$@" ;;
  prune) cmd_prune "$@" ;;
  host-sample) cmd_host_sample "$@" ;;
  dev) cmd_dev "$@" ;;
  steward) cmd_steward "$@" ;;
  toolchains) cmd_toolchains "$@" ;;
  self-fix) cmd_self_fix "$@" ;;
  qa) cmd_qa "$@" ;;
  runs) cmd_runs "$@" ;;
  targets) cmd_targets "$@" ;;
  check-onboarding) cmd_check_onboarding "$@" ;;
  version|--version) cmd_version ;;
  *) printf 'boss: unknown command %s\n\n' "$COMMAND" >&2; usage >&2; exit 2 ;;
esac
